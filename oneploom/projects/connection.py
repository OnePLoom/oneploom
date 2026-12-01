"""설정 값을 소비해 실제 WIKI 위치와 읽기 가능 여부를 확인한다."""

from dataclasses import asdict, dataclass
from pathlib import Path

from ..errors import Problem
from ..platforms.windows.files import file_state, protected_file
from ..platforms.windows.paths import check_local_path
from .config import Module, parse_settings


@dataclass
class Connection:
    """현재 확인한 위치. Codex의 접근 권한이나 실행 준비 완료를 뜻하지 않는다."""

    wiki_root: Path
    map_path: Path
    codex_path: Path | None
    launch: dict | None


def read_map_state(path: Path):
    """확인 전후의 위치표를 같은 파일 식별과 본문 해시로 대조한다. 의미 검증은 별도다."""
    try:
        with protected_file(path) as stream:
            return {"path": str(path), **asdict(file_state(stream))}
    except OSError as error:
        raise Problem("wiki_map_access_failed", "위치표 본문을 끝까지 읽지 못했습니다. 기존 연결을 보존합니다.") from error


def resolve_connection(root: Path, module: Module, settings: dict) -> Connection:
    """받은 운영 선택으로 실제 WIKI를 확인한다. JSON과 DB 중 원본을 고르는 책임은 호출자에게 있다."""
    external, codex, launch = parse_settings(settings)
    internal = module.wiki["path"] is not None
    if internal:
        if external is not None:
            raise Problem("connection_conflict", "내부 WIKI 설정과 외부 WIKI 연결이 함께 있습니다. 연결 변경에서 사용할 위치를 확인해 주세요.", 3)
        candidate = root / module.wiki["path"]
    else:
        if external is None:
            raise Problem("wiki_not_connected", "외부 WIKI 위치가 아직 연결되지 않았습니다. 이 작업 사본의 WIKI 경로를 먼저 등록해 주세요.", 3)
        candidate = external

    try:
        wiki = candidate.resolve(strict=True)
        # 연결된 폴더 자체가 다른 위치를 가리킬 수 있으므로 실제 대상도 검사한다.
        check_local_path(wiki)
        if internal and (wiki == root or not wiki.is_relative_to(root)):
            raise Problem("wiki_outside_project", "내부 WIKI의 실제 위치가 프로젝트 영역 밖입니다.")
        if not wiki.is_dir():
            raise Problem("invalid_wiki", "등록한 WIKI 위치가 디렉토리가 아닙니다.")
    except FileNotFoundError as error:
        raise Problem("wiki_not_found", "등록한 WIKI 폴더가 없습니다. 기존 연결을 보존하고 위치를 확인해 주세요.", 3) from error
    except ValueError as error:
        raise Problem("unsupported_wiki_location", "WIKI의 실제 위치는 지원하는 Windows 로컬 경로여야 합니다.", 5) from error
    except OSError as error:
        raise Problem("wiki_access_failed", "WIKI 위치에 접근하지 못했습니다. 기존 연결과 접근 권한을 확인해 주세요.") from error

    try:
        mapping = (wiki / module.wiki["map"]).resolve(strict=True)
        if mapping == wiki or not mapping.is_relative_to(wiki):
            raise Problem("map_outside_wiki", "위치표의 실제 위치가 등록한 WIKI 영역 밖입니다.")
        if not mapping.is_file():
            raise Problem("invalid_wiki_map", "위치표 위치가 일반 파일이 아닙니다.")
        # 이번 단계는 위치와 읽기 가능 여부만 확인한다. 위치표 내용의 계약은 별도 소비자가 검사한다.
        with mapping.open("rb") as stream:
            stream.read(1)
    except FileNotFoundError as error:
        raise Problem("wiki_map_not_found", "등록한 위치표 파일이 없습니다. 다른 파일을 대신 선택하지 않습니다.", 3) from error
    except OSError as error:
        raise Problem("wiki_map_access_failed", "등록한 위치표를 읽을 수 없습니다. 파일과 접근 권한을 확인해 주세요.") from error

    return Connection(wiki, mapping, codex, launch)
