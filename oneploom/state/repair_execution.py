"""준비된 백업 사본 복구를 실제 파일과 대조하며 재개한다. 사용자 승인/CLI는 호출자가 맡는다."""

from pathlib import Path, PureWindowsPath
from uuid import uuid4

from ..errors import Problem
from ..platforms.windows.files import (FileObservation, copy_verified_file, directory_identity,
                                       observe_file, place_verified_file, verified_file)
from ..platforms.windows.ownership import directory_ownership
from .database import SCHEMA_VERSION, transaction
from .handoff import database_fingerprint, read_handoff_references
from .repair import validate_repair_sources
from .repair_records import (RepairPhase, check_repair_window, finish_backup_repair, prepare_repair_candidate,
                             read_repair_candidates, read_repair_request, record_repair_observation)


class BackupRecovery:
    """하나의 준비된 시도를 실행한다. 각 저장은 짧은 별도 트랜잭션이다.

    호출 전에 프로젝트 소유/허가를 확인해야 한다. 이 객체는 디렉토리 소유를
    조정하지만 정리나 파일시스템의 모든 외부 편집을 동결하지 않는다.
    """

    def __init__(self, state_root: Path, *, db_id: str, attempt_id: str):
        self.root = state_root
        self.db_id = db_id
        self.attempt_id = attempt_id

    def _load(self):
        with transaction(self.root / "state.db", db_id=self.db_id, schema_version=SCHEMA_VERSION) as db:
            request = read_repair_request(db, self.attempt_id)
            check_repair_window(db, request["handoff_id"])
            candidates = read_repair_candidates(db, self.attempt_id)
            attempt = db.execute("SELECT state,cancel_requested_at,unresolved_reason FROM attempts WHERE id=?",
                                 (self.attempt_id,)).fetchone()
            references = read_handoff_references(db, handoff_id=request["handoff_id"])
            if attempt[1] is not None or attempt[2] is not None:
                raise Problem("repair_not_runnable", "취소되거나 보류된 복구의 파일을 새로 변경하지 않습니다.", 3)
            if attempt[0] != "ended":
                holds = {row["id"]: row for row in references.records["resource_holds"] if row["released_at"] is None}
                for suffix, key in ((":repair-target", "backup_id"), (":repair-source", "source_backup_id")):
                    hold = holds.get(self.attempt_id + suffix)
                    if hold is None or hold["backup_id"] != request[key]:
                        raise Problem("repair_hold_missing", "진행 중 복구의 백업 사용 의존이 없습니다.", 3)
        validate_repair_sources(self.root, references, request)
        return request, candidates, attempt[0], references

    def _save(self, request, references, operation):
        if directory_identity(self.root) != request["root_identity"]:
            raise Problem("state_identity_changed", "복구 도중 상태 폴더가 바뀌었습니다.", 3)
        with transaction(self.root / "state.db", db_id=self.db_id, schema_version=SCHEMA_VERSION, write=True) as db:
            check_repair_window(db, request["handoff_id"])
            if database_fingerprint(db, handoff_id=request["handoff_id"]) != references.database_sha256:
                raise Problem("repair_input_changed", "파일 확인 뒤 DB 기록이 달라졌습니다. 기존 후보를 보존하고 재확인해 주세요.", 3)
            operation(db)

    def _path(self, relative):
        return self.root.joinpath(*PureWindowsPath(relative).parts)

    def _observe(self, relative):
        try:
            return observe_file(self._path(relative))
        except Problem as error:
            if error.reason == "file_not_found":
                return None
            raise

    def _record(self, candidate, phase, observed):
        request, _, _, references = self._load()
        self._save(request, references, lambda db: record_repair_observation(
            db, observation_id=uuid4().hex, candidate_id=candidate.id, phase=phase, observed=observed))

    def run(self) -> FileObservation:
        """한 번의 실행에서 새 복사는 최대 한 번 한다. 불명확한 파일은 보존하고 멈춘다."""
        with directory_ownership(self.root):
            request, candidates, state, _ = self._load()
            for candidate in candidates:
                if candidate.phase is RepairPhase.RETAINED and self._observe(candidate.path) != candidate.observation:
                    raise Problem("repair_candidate_changed", "보존한 이전 후보가 달라졌습니다. 임의로 제외하지 않습니다.", 3)
            current = candidates[-1] if candidates else None
            target = self._observe(request["target_path"])
            placed = (current is not None
                      and ((current.phase is RepairPhase.VERIFIED
                            and current.observation.matches_after_rename(target))
                           or (current.phase is RepairPhase.PLACED and target == current.observation)))
            if placed:
                if self._observe(current.path) is not None:
                    raise Problem("repair_candidate_conflict", "배치 대상과 후보가 함께 남아 있어 자동 완료하지 않습니다.", 3)
                return self._finish(current, target)
            if target is not None:
                raise Problem("repair_target_exists", "복구 대상에 다른 파일이 있습니다. 같은 내용이어도 덮거나 완료로 채택하지 않습니다.", 3)
            if state == "ended" or (current and current.phase is RepairPhase.PLACED):
                raise Problem("repair_result_missing", "배치한 복구 결과가 없습니다. 기존 이력을 보존하고 새 복구를 판단해야 합니다.", 3)

            if current and current.phase is RepairPhase.CREATED:
                observed = self._observe(current.path)
                if (observed is None or observed.identity != current.observation.identity
                        or observed.file_id != current.observation.file_id):
                    raise Problem("repair_candidate_changed", "생성한 복구 후보의 식별을 확인하지 못했습니다.", 3)
                if (observed.sha256, observed.size) == (request["expected_sha256"], request["expected_size"]):
                    self._record(current, RepairPhase.VERIFIED, observed)
                else:
                    self._record(current, RepairPhase.RETAINED, observed)
                request, candidates, _, _ = self._load()
                current = candidates[-1]

            if current is None or current.phase is RepairPhase.RETAINED:
                request, _, _, references = self._load()
                path = PureWindowsPath(request["target_path"]).parent / (".oneploom-repair-" + uuid4().hex + ".candidate")
                identifier = uuid4().hex
                self._save(request, references, lambda db: prepare_repair_candidate(
                    db, attempt_id=self.attempt_id, candidate_id=identifier, path=path.as_posix()))
                request, candidates, _, _ = self._load()
                current = candidates[-1]

            if current.phase is None:
                if self._observe(current.path) is not None:
                    raise Problem("repair_candidate_unowned", "생성 관측이 없는 후보 파일이 있습니다. 기존 파일을 보존하고 확인해 주세요.", 3)
                expected = FileObservation(**request["source"])
                copied = copy_verified_file(self._path(request["source_path"]), self._path(current.path),
                                            expected=expected, on_created=lambda observed: self._record(
                                                current, RepairPhase.CREATED, observed))
                self._record(current, RepairPhase.VERIFIED, copied)
                request, candidates, _, _ = self._load()
                current = candidates[-1]

            if current.phase is not RepairPhase.VERIFIED:
                raise Problem("repair_not_runnable", "이어갈 수 있는 후보 관측이 아닙니다.", 3)
            placed = place_verified_file(self._path(current.path), self._path(request["target_path"]),
                                         expected=current.observation)
            return self._finish(current, placed)

    def _finish(self, candidate, placed):
        request, _, _, _ = self._load()
        with verified_file(self._path(request["target_path"]), expected=placed):
            if candidate.phase is not RepairPhase.PLACED:
                self._record(candidate, RepairPhase.PLACED, placed)
            request, _, _, references = self._load()
            self._save(request, references, lambda db: finish_backup_repair(db, self.attempt_id))
        return placed
