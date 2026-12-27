"""DB에 남은 참조와 후속 기록 중 재개에 쓰는 파일만 선택한다."""

from dataclasses import asdict, dataclass
import hashlib
from pathlib import PureWindowsPath
import re

from ..errors import Problem
from ..followup.catalog import read_catalog, task_path
from ..followup.workspace import record_from_observation
from ..plans.validation import json_object
from ..platforms.windows.files import FileObservation, directory_identity, observe_file, observe_stream, protected_file
from ..platforms.windows.paths import windows_path
from ..projects.layout import LOCAL_DIRECTORY
from ..state.manifest import BackupPresence, BackupRoot


@dataclass(frozen=True)
class Source:
    relative: str
    role: str
    artifact_id: str | None = None
    sha256: str | None = None
    required: bool = False
    generated_stamp: str | None = None

    def check_generated(self, stream, observation):
        """자동 기록 원본에만 등록 당시 조건을 적용한다. 복원본과 사용자 메모는 제외한다."""
        record = record_from_observation(stream, observation)
        if record.access_changed(self.generated_stamp):
            raise Problem("backup_access_changed", f"{self.relative}의 접근 조건이 달라졌습니다. "
                          "기존 작업에서 허용된 범위와 현재 파일을 다시 확인한 뒤 백업하세요.", 3)
        if record.stamp != self.generated_stamp:
            raise Problem("backup_reference_changed", f"{self.relative} 파일이 등록 당시와 다릅니다. "
                          "바뀐 파일을 보존하고 원래 기록을 확인한 뒤 다시 백업하세요.", 3)

    def entry(self, observed):
        artifact = self.artifact_id is not None
        item = {"role": self.role, "root": BackupRoot.STATE.value if artifact else BackupRoot.CODE.value,
                "original_path": self.relative.removeprefix("state/") if artifact
                else f"{LOCAL_DIRECTORY}/{self.relative}"}
        if artifact:
            item["artifact_id"] = self.artifact_id
        if observed is None:
            return {**item, "presence": BackupPresence.ABSENT.value, "reason": "not_present"}
        return {**item, "presence": BackupPresence.PRESENT.value, "path": f"files/{self.relative}",
                "sha256": observed.sha256, "size": observed.size}


def _artifact_path(path, role, plan, attempt):
    try:
        parsed = windows_path(path, relative=True)
        if path.replace("\\", "/") != parsed.as_posix() or ".." in parsed.parts:
            raise ValueError
        parts = parsed.parts
        # 파일 변경 전 사본 또는 해당 계획·시도의 전용 자료만 허용한다.
        if (len(parts) == 2 and parts[1] == "before" and role == "before_image"
                and re.fullmatch("edit-[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", parts[0])):
            return parsed.as_posix()
        if len(parts) >= 3 and parts[:2] in (("plans", plan), ("runs", attempt)):
            return parsed.as_posix()
    except (TypeError, ValueError):
        pass
    raise Problem("invalid_backup_source", "등록된 복구 파일의 소유 범위를 확인할 수 없습니다. "
                  "원래 작업의 파일 위치를 확인한 뒤 다시 백업하세요.", 3)


def sources(db):
    if db.execute("SELECT 1 FROM file_edits WHERE result_json IS NULL LIMIT 1").fetchone():
        raise Problem("backup_edit_pending", "저장 중인 파일이 있습니다. 원래 파일 저장을 마친 뒤 다시 백업하세요.", 3)
    catalog = read_catalog(db, None)
    if catalog.pending:
        raise Problem("backup_followup_pending", "진행 메모를 저장하다 멈췄습니다. 중단된 작업을 먼저 확인한 뒤 백업하세요.", 3)
    files = []
    if catalog.index_stamp:
        files.append(Source("followup/active.md", "task_index", required=True, generated_stamp=catalog.index_stamp))
    for task in catalog.tasks.values():
        folder = "followup/" + task.folder
        files.extend([Source(folder + "active.md", "active", required=True),
                      Source(folder + "scope.json", "scope", required=True)])
        if compact := task.files.get("precompact.json"):
            files.append(Source(folder + "precompact.json", "precompact", required=True, generated_stamp=compact))
    rows = db.execute(
        "SELECT id,role,root,path,sha256,plan_id,attempt_id FROM artifacts a "
        "WHERE NOT EXISTS (SELECT 1 FROM retired_artifacts r WHERE r.id=a.id) ORDER BY id")
    for key, role, root, path, digest, plan, attempt in rows:
        if root != BackupRoot.STATE:
            raise Problem("external_backup_source", "프로젝트 원문에 의존하는 복구 자료가 있습니다. "
                          "해당 작업의 보존 범위를 확인하세요. 외부 원문은 복사하지 않았습니다.", 3)
        relative = _artifact_path(path, role, plan, attempt)
        files.append(Source(f"state/{relative}", role, key, digest))
    return files


def required_task_files(db, *, original=None):
    """복사 목록과 독립적으로 DB의 미완료 작업 각각에 필요한 실물을 대조한다."""
    required = set()
    rows = db.execute("SELECT id,at_root,json_extract(files_json,'$.directory'),"
                      """json_extract(files_json,'$."precompact.json"') FROM followup_tasks""")
    for key, main, identity, compact in rows:
        folder = "followup/" + ("" if main else task_path(key))
        if original and directory_identity(original / folder) != identity:
            raise Problem("backup_reference_changed", "작업 폴더가 바뀌었습니다. 기존 기록을 먼저 확인하세요.", 3)
        required.update((folder + "active.md", folder + "scope.json"))
        if compact:
            required.add(folder + "precompact.json")
    if db.execute("SELECT 1 FROM followup_registry WHERE index_stamp IS NOT NULL").fetchone():
        required.add("followup/active.md")
    return required


def observe_sources(local, files, *, original=False):
    observations = {}
    names = set()
    identities = set()
    for ref in files:
        name = PureWindowsPath(ref.relative)
        if name in names and ref.relative not in observations:
            raise Problem("backup_name_conflict", "복구 파일의 경로가 겹칩니다. 등록 위치를 확인하세요.", 3)
        if ref.relative not in observations:
            names.add(name)
            try:
                path = local / ref.relative
                if original and ref.generated_stamp:
                    with protected_file(path) as stream:
                        value, _ = observe_stream(stream, path)
                        ref.check_generated(stream, value)
                else:
                    value = observe_file(path)
            except Problem as error:
                if error.reason != "file_not_found":
                    raise
                value = None
            if value is not None:
                if value.file_id in identities:
                    raise Problem("backup_name_conflict", "여러 경로가 같은 복구 파일을 가리킵니다. 경로를 확인하세요.", 3)
                identities.add(value.file_id)
            observations[ref.relative] = value
        item = observations[ref.relative]
        if ((ref.required and (item is None or not item.size))
                or ref.artifact_id is not None and (item is None or item.sha256 != ref.sha256)):
            raise Problem("backup_reference_changed", "DB가 참조하는 복구 파일이 없거나 내용이 다릅니다. "
                          "원래 작업의 보존본을 확인한 뒤 다시 백업하세요.", 3)
    return observations


def source_digest(observations: dict[str, FileObservation | None]):
    data = {name: asdict(item) if item else None for name, item in observations.items()}
    return hashlib.sha256(json_object(data).encode("utf-8")).hexdigest()


def manifest_body(request, snapshot, files, observations, database):
    data = {"id": request.id, "attempt_id": request.id, "created_at": request.created, **snapshot,
            "database": {"path": "state.db", "sha256": database.sha256, "size": database.size},
            "files": [ref.entry(observations[ref.relative]) for ref in files],
            "excluded": [{"scope": "code_and_wiki"}, {"scope": "previous_backups"},
                         {"scope": "retired_and_unregistered_files"}]}
    return json_object(data).encode("utf-8")
