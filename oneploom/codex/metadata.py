"""선택한 Codex의 짧은 stdio 조회. 대화 시작/재개나 AI 요청은 보내지 않는다."""

import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
import uuid

from ..errors import Problem
from ..projects.config import parse_json
from ..projects.discovery import resolve_project
from ..platforms.windows.paths import windows_path


class MetadataSession:
    """한 조회에 소유한 프로세스만 닫는다. 일반 TUI에는 이 시간 제한을 쓰지 않는다."""

    def __init__(self, command, root, *, arguments=(), timeout=30):
        self.command = [*command, *arguments, "app-server", "--stdio"]
        self.root = root
        self.timeout = timeout
        self.child = None
        self.reader = None
        self.messages = queue.Queue()
        self.sequence = 0

    def __enter__(self):
        try:
            self.child = subprocess.Popen(self.command, cwd=self.root, stdin=subprocess.PIPE,
                                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                          text=True, encoding="utf-8", bufsize=1,
                                          creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            self.reader = threading.Thread(target=self._receive, daemon=True)
            self.reader.start()
            # 대화 목록/식별 조회에는 안정 API만 필요하다. 실험 기능을 함께 켜지 않는다.
            self.request("initialize", {"clientInfo": {"name": "oneploom", "version": "0.0.0"}})
            self._send({"method": "initialized"})
            return self
        except OSError as error:
            self.__exit__(None, None, None)
            raise Problem("codex_query_failed", "Codex 조회 프로세스를 시작하지 못했습니다. 설치와 권한을 확인해 주세요.", 3) from error
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def _receive(self):
        try:
            for line in self.child.stdout:
                self.messages.put(line)
        except (OSError, UnicodeError) as error:
            self.messages.put(error)
        finally:
            self.messages.put(None)

    def _send(self, message):
        try:
            self.child.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            self.child.stdin.flush()
        except (OSError, UnicodeError) as error:
            raise Problem("codex_query_failed", "Codex 조회 연결에 요청을 전달하지 못했습니다. 설정과 기록은 보존합니다.", 3) from error

    def request(self, method, params=None):
        self.sequence += 1
        identifier = self.sequence
        message = {"id": identifier, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise queue.Empty
                line = self.messages.get(timeout=remaining)
            except queue.Empty as error:
                raise Problem("codex_query_timeout", "Codex의 사전 조회가 시간 안에 끝나지 않았습니다. 대화를 실행하지 않았으므로 같은 요청을 다시 확인해 주세요.", 3) from error
            if line is None or isinstance(line, Exception):
                raise Problem("codex_query_failed", "Codex의 사전 조회 연결이 종료됐습니다. 현재 설치본의 조회 지원과 상태를 확인해 주세요.", 3)
            try:
                message = parse_json(line)
            except (ValueError, RecursionError) as error:
                raise Problem("codex_query_invalid", "Codex 조회 응답을 해석하지 못했습니다. 일부 응답으로 실행을 허용하지 않습니다.", 3) from error
            if not isinstance(message, dict):
                raise Problem("codex_query_invalid", "Codex 조회 응답 형식을 확인하지 못했습니다.", 3)
            if "method" in message and "id" in message:
                raise Problem("codex_query_requires_action", "조회 중 별도 요청이 발생했습니다. 자동 승인하거나 대화를 대신 실행하지 않습니다.", 3)
            if "id" not in message:
                continue
            # 첫 요청 번호 1과 JSON의 true는 Python에서 같은 값으로 비교된다.
            if type(message["id"]) is not int or message["id"] != identifier:
                raise Problem("codex_query_invalid", "현재 요청과 다른 Codex 조회 응답입니다.", 3)
            if "error" in message:
                error = message["error"]
                unsupported = isinstance(error, dict) and error.get("code") == -32601
                raise Problem("codex_query_unsupported" if unsupported else "codex_query_failed",
                              "현재 Codex에서 필요한 메타데이터를 조회하지 못했습니다. 대화 본문을 읽거나 다른 대화로 대신하지 않습니다.", 3)
            if not isinstance(message.get("result"), dict):
                raise Problem("codex_query_invalid", "Codex 조회 결과의 객체가 없습니다.", 3)
            return message["result"]

    def __exit__(self, *_):
        if self.child is None:
            return
        try:
            self.child.stdin.close()
        except OSError:
            pass
        try:
            self.child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            # npm 진입의 자식도 같은 조회에 속한다. 이름으로 전체 Codex를 종료하지 않는다.
            if os.name == "nt":
                taskkill = Path(os.environ["SystemRoot"]) / "System32/taskkill.exe"
                stopped = subprocess.run([str(taskkill), "/PID", str(self.child.pid), "/T", "/F"],
                                         capture_output=True, timeout=10, check=False,
                                         creationflags=subprocess.CREATE_NO_WINDOW)
                if stopped.returncode and self.child.poll() is None:
                    raise Problem("codex_query_cleanup_failed", "이번 조회 프로세스를 종료하지 못했습니다. 일반 Codex 서버는 건드리지 않았습니다.")
            else:
                self.child.kill()
            self.child.wait(timeout=5)
        finally:
            if self.reader is not None:
                self.reader.join(timeout=1)
            self.child.stdout.close()


def thread_identity(thread, root):
    if not isinstance(thread, dict) or not isinstance(thread.get("id"), str) or not isinstance(thread.get("cwd"), str):
        raise Problem("codex_thread_invalid", "대화의 식별자와 작업 위치를 확인하지 못했습니다.", 3)
    try:
        identifier = str(uuid.UUID(thread["id"]))
        windows_path(thread["cwd"], absolute=True)
        recorded = resolve_project(thread["cwd"], root)
    except (ValueError, Problem) as error:
        raise Problem("codex_thread_invalid", "대화에 기록된 프로젝트 위치를 확인하지 못했습니다. 다른 프로젝트로 바꾸어 재개하지 않습니다.", 3) from error
    if recorded != root:
        raise Problem("session_project_mismatch", "선택한 대화는 다른 프로젝트에 속합니다. 해당 프로젝트에서 재개하거나 대상을 다시 선택해 주세요.", 3)
    return identifier


def resolve_session(installation, root, selected, options):
    """ID 또는 유일한 정확한 이름을 확인한다. 목록 제목으로 프로젝트를 추정하지 않는다."""
    try:
        identifier = str(uuid.UUID(selected))
    except (ValueError, AttributeError):
        identifier = None
    by_name = identifier is None
    # 프로필을 빼서 조회 성공을 만들지 않는다. 현재 설치본이 지원하는 경우에만 사용한다.
    query_arguments = (*options.query_arguments, "--profile", options.profile) if options.profile is not None else options.query_arguments
    with MetadataSession(installation.command, root, arguments=query_arguments) as host:
        if identifier is None:
            matches, cursors = {}, set()
            cursor = None
            while True:
                response = host.request("thread/list", {"searchTerm": selected, "cursor": cursor,
                                                       "useStateDbOnly": True})
                if not isinstance(response.get("data"), list) or "nextCursor" not in response:
                    raise Problem("codex_thread_invalid", "대화 목록의 범위나 이어 조회 정보를 확인하지 못했습니다.", 3)
                for thread in response["data"]:
                    if not isinstance(thread, dict):
                        raise Problem("codex_thread_invalid", "대화 목록의 항목 형식이 올바르지 않습니다.", 3)
                    if thread.get("name") == selected:
                        value = thread.get("id")
                        if not isinstance(value, str):
                            raise Problem("codex_thread_invalid", "이름이 일치하는 대화의 식별자가 없습니다.", 3)
                        matches[value] = thread
                cursor = response["nextCursor"]
                if cursor is None:
                    break
                if not isinstance(cursor, str) or not cursor or cursor in cursors:
                    raise Problem("codex_thread_invalid", "대화 목록의 이어 조회가 반복되거나 올바르지 않습니다.", 3)
                cursors.add(cursor)
            if len(matches) != 1:
                raise Problem("session_selection_required", "정확한 이름의 유일한 대화를 확인하지 못했습니다. 대화 ID 또는 ID 없는 resume 선택 화면을 사용해 주세요.", 3)
            identifier = thread_identity(next(iter(matches.values())), root)
        response = host.request("thread/read", {"threadId": identifier, "includeTurns": False})
        actual = thread_identity(response.get("thread"), root)
        if actual != identifier:
            raise Problem("codex_thread_invalid", "조회 결과의 대화 식별자가 요청과 다릅니다.", 3)
        if by_name and response["thread"].get("name") != selected:
            raise Problem("codex_thread_changed", "조회 중 대화 이름이 달라졌습니다. ID 또는 재개 선택 화면으로 다시 확인해 주세요.", 3)
        return actual


def _check_registration(category, item):
    """항목을 거르기 전에 등록을 구별하고 사용 여부를 판단할 값부터 확인한다."""
    if not isinstance(item, dict) or not isinstance(item.get("enabled"), bool):
        raise ValueError(category)
    if category == "skills":
        fields = ("name", "path")
    else:
        fields = ("eventName", "handlerType", "sourcePath", "trustStatus")
        if not isinstance(item.get("isManaged"), bool):
            raise ValueError(category)
        if item.get("matcher") is not None and not isinstance(item["matcher"], str):
            raise ValueError(category)
        if item.get("handlerType") == "command":
            fields += ("command",)
            if not isinstance(item.get("async", False), bool):
                raise ValueError(category)
    if any(not isinstance(item.get(key), str) or not item[key].strip() for key in fields):
        raise ValueError(category)


def listing(host, root, category):
    """요청한 폴더의 실제 등록만 받는다. 두 형식 병용 권고와 로드 실패는 구별한다."""
    params = {"cwds": [str(root)]}
    if category == "skills":
        params["forceReload"] = True
    entry, = host.request(category + "/list", params)["data"]
    items = entry[category]
    if Path(entry["cwd"]) != root or entry["errors"] != [] or not isinstance(items, list):
        raise ValueError(category)
    for item in items:
        _check_registration(category, item)
    # hooks/list는 경고가 없어도 빈 목록을 보낸다. skills/list에는 이 필드가 없다.
    warnings = entry["warnings"] if category == "hooks" else entry.get("warnings", [])
    if warnings != []:
        directory = root / ".codex"
        sources = {directory / "hooks.json", directory / "config.toml"}
        advisory = (f"loading hooks from both {directory / 'hooks.json'} and {directory / 'config.toml'}; "
                    "prefer a single representation for this layer")
        if (category != "hooks" or warnings != [advisory]
                or not sources.issubset({Path(item["sourcePath"]) for item in items})):
            raise ValueError(category)
    return items
