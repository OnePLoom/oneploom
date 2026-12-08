"""등록 파일의 기존 내용 보존, 후보 배치와 중단 뒤 같은 파일 식별의 대조."""

from dataclasses import asdict
import hashlib
import os
from pathlib import Path
import uuid

from ..errors import Problem
from ..platforms.windows.files import (FileObservation, candidate_file, copy_verified_file,
                                       observe_file, place_verified_file)
from .store import EffectKind


def observation(path):
    """부재와 읽기 실패를 구분한다. 링크/특수 파일은 기존 파일 API가 거부한다."""
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    return observe_file(path)


def prepare_publication(journal, attempt, subject, target, *, before, body=None, source=None, detach=False):
    """허용된 등록 위치에 쓸 내용/원본과 변경 전 파일을 먼저 DB에 고정한다."""
    root = Path(journal.record()["root"])
    if target not in (root / "registration.json", root / "bin" / "oneploom.exe"):
        raise Problem("invalid_registration_target", "등록 파일과 명령 이외의 위치는 이 경로로 변경할 수 없습니다.", 2)
    if body is not None and source is not None:
        raise Problem("invalid_registration_target", "새 파일의 본문 또는 확인한 원본 중 하나만 필요합니다.", 2)
    source_observed = observation(source) if source is not None else None
    intent = {"target": target.relative_to(root).as_posix(), "before": asdict(before) if before else None,
              "source": str(source) if source else None, "source_observation": asdict(source_observed) if source_observed else None,
              "body": body.decode("utf-8") if body is not None else None,
              "sha256": hashlib.sha256(body).hexdigest() if body is not None else source_observed.sha256 if source_observed else None}
    effects = [effect for effect in journal.effects() if effect["subject"] == subject]
    if effects:
        if len(effects) != 1 or effects[0]["intent"] != intent:
            raise Problem("registration_changed", "기존 파일 변경 계획과 이번 내용이 다릅니다. 파일과 기록을 보존해 주세요.", 3)
        return effects[0]
    return journal.prepare_effect(attempt, EffectKind.DETACH if detach else EffectKind.FILE, subject, intent)


def publish_file(journal, effect):
    """기록한 파일 이동만 재개한다. 현재 경로의 다른 파일을 덮거나 추정 복원하지 않는다."""
    root = Path(journal.record()["root"])
    intent = effect["intent"]
    target = root / intent["target"]
    if target not in (root / "registration.json", root / "bin" / "oneploom.exe"):
        raise Problem("invalid_registration_target", "기록한 파일 대상이 명령 등록 범위를 벗어납니다.", 3)
    retained = target.with_name(f".oneploom-{effect['id']}.before")
    before = FileObservation(**intent["before"]) if intent["before"] else None
    progress = dict(effect["progress"] or {})
    candidate_name = progress.get("candidate_name", f".oneploom-{effect['id']}.new")
    if Path(candidate_name).name != candidate_name or not candidate_name.startswith(".oneploom-") or not candidate_name.endswith(".new"):
        raise Problem("invalid_registration_record", "후보 경로가 등록 폴더 밖을 가리킵니다.", 3)
    candidate = target.with_name(candidate_name)
    if effect["result"] is not None:
        expected = FileObservation(**effect["result"]["observation"]) if effect["result"]["observation"] else None
        if observation(target) != expected:
            raise Problem("registration_changed", "이미 배치한 등록 파일이 달라졌습니다. 이후 변경을 덮지 않습니다.", 3)
        return expected

    if intent["sha256"] is not None:
        expected = FileObservation(**progress["candidate"]) if "candidate" in progress else None
        found = observation(candidate)
        placed = expected is not None and expected.matches_after_rename(observation(target)) and found is None
        created = progress.get("created")
        broken = (expected is not None and found != expected and not placed) or (
            expected is None and (found is not None or created is not None)
            and (found is None or created is None or found.file_id != created["file_id"] or found.sha256 != intent["sha256"]))
        if broken:
            # 미완성/유실 후보는 승인된 같은 본문에서 다시 만든다. 남은 파일은 덮거나 지우지 않는다.
            progress.setdefault("retained_candidates", []).append(candidate.name)
            candidate = target.with_name(f".oneploom-{uuid.uuid4().hex}.new")
            progress["candidate_name"] = candidate.name
            progress.pop("candidate", None)
            progress.pop("created", None)
            journal.observe(effect["id"], progress=progress)

    if intent["sha256"] is not None and "candidate" not in progress:
        found = observation(candidate)
        created = progress.get("created")
        if found is not None:
            # 생성 직후 기록이 없는 파일은 같은 이름/내용이어도 우리 파일이라고 추정하지 않는다.
            if created is None or found.file_id != created["file_id"] or found.sha256 != intent["sha256"]:
                raise Problem("registration_changed", "새 후보 위치가 준비 도중 바뀌었습니다. 같은 명령으로 다시 확인해 주세요.", 3)
            progress["candidate"] = asdict(found)
            journal.observe(effect["id"], progress=progress)
        else:
            def remember(observed):
                progress["created"] = asdict(observed)
                journal.observe(effect["id"], progress=progress)

            if intent["body"] is not None:
                body = intent["body"].encode("utf-8")
                if hashlib.sha256(body).hexdigest() != intent["sha256"]:
                    raise Problem("invalid_registration_record", "후보 본문과 기록한 해시가 다릅니다.", 3)
                with candidate_file(candidate) as stream:
                    # 열린 파일의 식별은 같은 핸들에서 기록한다. 다른 핸들로 다시 열지 않는다.
                    from ..platforms.windows.files import file_api, file_identity
                    import msvcrt
                    handle = msvcrt.get_osfhandle(stream.fileno())
                    progress["created"] = {"file_id": hashlib.sha256(file_identity(file_api(), handle)).hexdigest()}
                    journal.observe(effect["id"], progress=progress)
                    if stream.write(body) != len(body):
                        raise Problem("registration_write_failed", "등록 후보의 본문 전체를 쓰지 못했습니다.", 3)
                    stream.flush()
                    os.fsync(stream.fileno())
                copied = observe_file(candidate)
            else:
                copied = copy_verified_file(Path(intent["source"]), candidate,
                                            expected=FileObservation(**intent["source_observation"]), on_created=remember)
            if copied.sha256 != intent["sha256"] or copied.file_id != progress["created"]["file_id"]:
                raise Problem("registration_changed", "후보의 식별이나 내용이 준비한 결과와 다릅니다.", 3)
            progress["candidate"] = asdict(copied)
            journal.observe(effect["id"], progress=progress)

    actual, backup = observation(target), observation(retained)
    if before is not None:
        if backup is None:
            if actual != before:
                raise Problem("registration_changed", "교체 전 파일이 달라졌거나 유실됐습니다. 현재 파일을 보존합니다.", 3)
            backup = place_verified_file(target, retained, expected=before)
            actual = None
        elif not before.matches_after_rename(backup):
            raise Problem("registration_changed", "보존 위치의 파일이 이전 파일과 다릅니다. 덮거나 지우지 않습니다.", 3)
        if progress.get("retained") != asdict(backup):
            progress["retained"] = asdict(backup)
            journal.observe(effect["id"], progress=progress)
    elif backup is not None:
        raise Problem("registration_changed", "예정에 없는 이전 파일이 있습니다. 새 파일을 배치하지 않습니다.", 3)

    expected = FileObservation(**progress["candidate"]) if "candidate" in progress else None
    if expected is None:
        if actual is not None:
            raise Problem("registration_changed", "제거할 경로에 다른 파일이 있습니다. 해당 파일을 보존합니다.", 3)
        result = None
    elif actual is None:
        result = place_verified_file(candidate, target, expected=expected)
    elif expected.matches_after_rename(actual) and observation(candidate) is None:
        result = actual  # 이동 성공 뒤 DB 관측 전에 끊긴 경우.
    else:
        raise Problem("registration_changed", "배치할 위치에 다른 파일이 있습니다. 사용자의 파일을 덮지 않습니다.", 3)
    journal.observe(effect["id"], progress=progress, result={"observation": asdict(result) if result else None})
    return result
