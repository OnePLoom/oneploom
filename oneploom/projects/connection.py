"""사용자별 연결 값으로 실제 WIKI 폴더를 확인한다."""

from dataclasses import dataclass
from pathlib import Path

from ..errors import Problem
from ..platforms.windows.paths import check_local_path
from .config import parse_settings
from .layout import LOCAL_DIRECTORY


@dataclass
class Connection:
    """확인한 위치. 문서 분석 완료나 Codex의 실제 접근 권한을 뜻하지 않는다."""

    wiki_root: Path
    codex_path: Path | None


def resolve_connection(root: Path, settings: dict) -> Connection:
    """내부와 외부 WIKI에 같은 경로 검사를 적용한다. 생성하거나 문서를 고치지 않는다."""
    candidate, codex = parse_settings(settings)
    if candidate is None:
        raise Problem("wiki_not_connected", "WIKI 위치가 아직 연결되지 않았습니다. 해당 프로젝트에서 connect로 WIKI 경로를 등록해 주세요.", 3)
    try:
        wiki = candidate.resolve(strict=True)
        check_local_path(wiki)
        if not wiki.is_dir():
            raise Problem("invalid_wiki", "WIKI 경로가 폴더를 가리키지 않습니다. 문서를 보관할 폴더를 선택해 주세요.", 3)
        if wiki == root or wiki.is_relative_to(root / LOCAL_DIRECTORY):
            raise Problem("invalid_wiki", "프로젝트 루트나 OnepLoom의 개인 상태 폴더는 WIKI로 연결하지 않습니다. 문서를 보관한 폴더를 선택해 주세요.", 3)
    except FileNotFoundError as error:
        raise Problem("wiki_not_found", "등록한 WIKI 폴더가 없습니다. 기존 연결은 보존합니다. 폴더 위치를 확인하고 connect로 현재 경로를 등록해 주세요.", 3) from error
    except ValueError as error:
        raise Problem("unsupported_wiki_location", "WIKI의 실제 위치는 지원하는 Windows 로컬 경로여야 합니다.", 5) from error
    except OSError as error:
        raise Problem("wiki_access_failed", "WIKI 위치에 접근하지 못했습니다. 기존 연결과 접근 권한을 확인해 주세요.") from error
    return Connection(wiki, codex)
