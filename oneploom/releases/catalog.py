"""공식 저장소의 공개 릴리스만 조회한다. 사용자 인증이나 프로젝트 원격은 사용하지 않는다."""

from dataclasses import dataclass, field
from datetime import datetime
from http import HTTPStatus
from http.client import HTTPException
import json
import re
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from ..errors import Problem


REPOSITORY = "OnePLoom/oneploom"
REPOSITORY_ID = 1469659058
API = f"https://api.github.com/repos/{REPOSITORY}"
ASSET_HOSTS = {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}
PAGE_SIZE = 100
MAX_PAGES = 10
MAX_METADATA = 8 * 1024 * 1024
MAX_ZIP = 32 * 1024 * 1024
TIMEOUT_SECONDS = 20
SUPPORTED_MAJOR = 1
STABLE_TAG = re.compile(r"v(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")


@dataclass(frozen=True)
class Asset:
    version: str
    identifier: int
    size: int
    sha256: str
    newer_major: bool
    checked_at: str = field(default_factory=lambda: datetime.now().astimezone().isoformat(timespec="seconds"))


class _AssetRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if (not req.full_url.startswith(API + "/releases/assets/") or target.scheme != "https"
                or target.netloc not in ASSET_HOSTS or target.fragment):
            raise Problem("release_source", "배포 자료의 이동 경로를 신뢰할 수 없습니다. 공식 릴리스 주소를 확인하세요.", 3)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _invalid():
    return Problem("release_metadata", "공식 릴리스 정보가 불완전합니다. 설치하지 않고 중단합니다. 공식 배포 상태를 확인하세요.", 3)


def _request(path, limit, *, binary=False):
    headers = {"Accept": "application/octet-stream" if binary else "application/vnd.github+json",
               "User-Agent": "OnepLoom"}
    try:
        request = Request(API + path, headers=headers)
        with build_opener(_AssetRedirect()).open(request, timeout=TIMEOUT_SECONDS) as response:
            if response.status != 200:
                raise _invalid()
            body = response.read(limit + 1)
            length = response.headers.get("Content-Length")
            if len(body) > limit or (length is not None and int(length) != len(body)):
                raise _invalid()
            return body if binary else json.loads(body)
    except (ValueError, RecursionError) as error:
        raise _invalid() from error


def _get(path, limit, *, binary=False):
    """시간 초과나 일시적인 서버 장애만 한 번 더 조회한다. 검증 실패는 재시도하지 않는다."""
    for attempt in range(2):
        try:
            return _request(path, limit, binary=binary)
        except (OSError, HTTPException) as error:
            if isinstance(error, HTTPError):
                transient = error.code in (HTTPStatus.BAD_GATEWAY, HTTPStatus.SERVICE_UNAVAILABLE,
                                           HTTPStatus.GATEWAY_TIMEOUT) and "Retry-After" not in error.headers
                error.close()
            else:
                reason = error.reason if isinstance(error, URLError) else error
                transient = isinstance(reason, (TimeoutError, ConnectionResetError))
            if attempt or not transient:
                raise Problem("release_unavailable", "공식 배포 서버에 연결할 수 없습니다. 네트워크와 GitHub 요청 제한을 확인한 뒤 "
                              "다시 시도하거나 미리 받은 공식 ZIP을 사용하세요.", 3) from error
            sleep(1)


def _releases():
    repository = _get("", MAX_METADATA)
    if not isinstance(repository, dict) or repository.get("id") != REPOSITORY_ID or repository.get("full_name") != REPOSITORY:
        raise Problem("release_source", "공식 배포 저장소를 확인하지 못했습니다. 저장소와 게시 상태를 확인하세요.", 3)
    for page in range(1, MAX_PAGES + 1):
        rows = _get(f"/releases?per_page={PAGE_SIZE}&page={page}", MAX_METADATA)
        if not isinstance(rows, list) or len(rows) > PAGE_SIZE:
            raise _invalid()
        yield from rows
        if len(rows) < PAGE_SIZE:
            return
    raise _invalid()


def _asset(row, version, newer_major):
    assets = row.get("assets")
    if row.get("immutable") is not True or not isinstance(assets, list) or not all(isinstance(a, dict) for a in assets):
        raise _invalid()
    matches = [a for a in assets if a.get("name") == f"oneploom-{version}.zip"]
    if len(matches) != 1:
        raise _invalid()
    item = matches[0]
    size, identifier, digest = item.get("size"), item.get("id"), item.get("digest")
    if (type(size) is not int or not 0 < size <= MAX_ZIP or type(identifier) is not int or identifier <= 0
            or item.get("state") != "uploaded" or not isinstance(digest, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)):
        raise _invalid()
    return Asset(version, identifier, size, digest.removeprefix("sha256:"), newer_major)


def select_release(*, pending=None):
    """선택한 정식 버전의 검사가 실패하면 다른 파일이나 이전 버전으로 대체하지 않는다."""
    candidates = {}
    newer_major = False
    for row in _releases():
        if (not isinstance(row, dict) or type(row.get("draft")) is not bool
                or type(row.get("prerelease")) is not bool or not isinstance(row.get("tag_name"), str)):
            raise _invalid()
        tag = STABLE_TAG.fullmatch(row["tag_name"])
        if row["draft"] or row["prerelease"] or not tag:
            continue
        key = tuple(map(int, tag.groups()))
        newer_major |= key[0] > SUPPORTED_MAJOR
        if key[0] != SUPPORTED_MAJOR or (pending is not None and tag[0][1:] != pending):
            continue
        if key in candidates:
            raise _invalid()
        candidates[key] = row
    if not candidates:
        if pending is not None:
            raise Problem("release_pending", "중단된 버전을 찾을 수 없습니다. 당시 사용한 공식 ZIP으로 재개하세요.", 3)
        if newer_major:
            raise Problem("release_incompatible", "새 주 버전의 설치 조건을 공식 안내에서 확인하세요. 호환 배포본이 없습니다.", 5)
        raise Problem("release_missing", "설치 가능한 정식 릴리스가 없습니다. 공식 릴리스 게시 후 다시 시도하세요.", 3)
    row = candidates[max(candidates)]
    return _asset(row, row["tag_name"][1:], newer_major)


def download(asset):
    return _get(f"/releases/assets/{asset.identifier}", asset.size, binary=True)
