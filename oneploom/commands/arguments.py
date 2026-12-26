"""프로젝트 명령의 입력 문법. 실행 환경과 운영 DB를 불러오지 않는다."""

import argparse
import re
import sys

from ..errors import Problem
from .._version import __version__
from ..wiki.mapping import Role


class Version(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        margin = "\n" if sys.stdout.isatty() else ""
        print(f"{margin}OnepLoom {__version__}{margin}")
        parser.exit()


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse의 오류 인자 원문을 출력하지 않아 전달받은 비밀값을 노출하지 않는다.
        raise Problem("invalid_input", "명령이나 옵션을 확인해 주세요. --help에서 사용법을 볼 수 있습니다.", 2)


def single_project_path(paths):
    if paths is None:
        return None
    if len(paths) != 1 or not paths[0].strip():
        raise Problem("invalid_input", "--project에는 비어 있지 않은 프로젝트 경로를 한 번만 지정해 주세요.", 2)
    return paths[0]


def parse_args(argv):
    parser = Parser(prog="oneploom", description="프로젝트의 WIKI를 연결하고 현재 Codex로 시작합니다.", allow_abbrev=False)
    parser.add_argument("--version", action=Version, nargs=0, help="현재 OnepLoom 버전 확인")
    commands = parser.add_subparsers(dest="command")
    for name, description in (
        ("start", "프로젝트 대상 확인"),
        ("resume", "재개 대상의 프로젝트 확인"),
        ("reconstruct", "Codex 대화에서 WIKI 복원 시작. 범위와 답변은 대화에서 입력"),
    ):
        command = commands.add_parser(
            name, help=description, description=description, allow_abbrev=False,
            epilog="Codex 옵션은 -- 뒤에 긴 이름으로 전달합니다. 값은 --model=NAME처럼 붙입니다. "
                   "예: oneploom start -- --sandbox=workspace-write. 옵션 오류는 Codex가 안내합니다.")
        if name == "resume":
            command.add_argument("session", nargs="?", help="재개할 대화 식별자")
        target = command.add_mutually_exclusive_group()
        target.add_argument("--project", action="append", metavar="PATH", help="프로젝트 경로")
        target.add_argument("--select", action="store_true", help="등록 목록에서 선택")
        command.add_argument("--preview", action="store_true", help="실행 없이 확인")
        command.add_argument("--json", action="store_true", help="미리보기 결과를 JSON으로 반환")
        command.add_argument("--codex", action="append", metavar="PATH", help="공식 codex.exe 또는 npm codex.cmd의 절대 경로. cmd 본문의 추가 명령은 실행하지 않음")
    connection = commands.add_parser("connect", help="작업 사본의 WIKI 연결 준비와 적용", allow_abbrev=False)
    connection.add_argument("--project", action="append", metavar="PATH", help="프로젝트 경로")
    connection.add_argument("--input", metavar="FILE", help="UTF-8 JSON 파일 또는 표준 입력(-)")
    mode = connection.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true", help="기록을 만들지 않고 위치 확인")
    mode.add_argument("--prepare", action="store_true", help="확인할 연결 계획만 저장")
    mode.add_argument("--apply", action="store_true", help="준비한 계획과 사용자 확인 적용")
    mode.add_argument("--cancel", action="store_true", help="미확인 계획 또는 대상 변경으로 적용할 수 없는 연결 계획을 확인하고 취소")
    connection.add_argument("--json", action="store_true", help="질문 없이 JSON 결과 반환")
    connection.add_argument("--chat", action="store_true", help="대화에서 연결 계획 전체 대신 확인값으로 대조 (--json)")
    connection.set_defaults(select=False)
    documents = commands.add_parser("docs", help="WIKI 원문 위치 조회와 검토 범위의 변경 대조", allow_abbrev=False,
                                    epilog="기본은 위치 조회입니다. 원문과 절의 의미는 직접 확인합니다.")
    documents.add_argument("--project", action="append", metavar="PATH", help="프로젝트 경로")
    query = documents.add_mutually_exclusive_group(required=True)
    query.add_argument("--role", action="append", choices=[role.value for role in Role], help="찾을 문서 역할. 반복 지정 가능")
    query.add_argument("--list", action="store_true", help="지원 역할과 등록 범위 조회")
    documents.add_argument("--scope", action="append", metavar="NAME", help="공통 자료에 더할 정확한 기능/흐름 이름")
    review = documents.add_mutually_exclusive_group()
    review.add_argument("--changes", action="store_true", help="코드 경로를 지정하면 기본으로 수행하는 변경 대조")
    review.add_argument("--record", action="append", metavar="TOKEN", help="검토를 마친 결과의 비교 기준만 갱신")
    documents.add_argument("--code-path", action="append", metavar="PATH",
                           help="현재 폴더나 /로 끝나는 경로는 하위 전체, 그 외는 파일만 대조. 반복 지정 가능")
    documents.add_argument("--code-file", action="append", metavar="FILE",
                           help="이름이 같은 폴더 안을 제외하고 지정한 코드 파일만 대조. 반복 지정 가능")
    documents.add_argument("--json", action="store_true", help="질문 없이 JSON 결과 반환")
    documents.set_defaults(select=False)
    initialize = commands.add_parser("init", help="WIKI 연결과 프로젝트 하네스의 최초 준비", allow_abbrev=False)
    initialize.add_argument("--explainers", action="store_true", help="설명·학습 문서 작성 스킬을 최초 준비하거나 기존 설치에 추가")
    initialize.add_argument("--project", action="append", metavar="PATH", help="프로젝트 경로")
    initialize.add_argument("--codex", action="append", metavar="PATH", help="최초 의미 분석에 사용할 공식 Codex 경로")
    initialize.add_argument("--input", metavar="FILE", help="확인한 plan_ref/evidence의 JSON 파일 또는 표준 입력(-)")
    mode = initialize.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true", help="파일 변경 없이 범위 조회")
    mode.add_argument("--prepare", action="store_true", help="Codex 분석으로 확인할 계획만 저장. AI 사용량 발생")
    mode.add_argument("--apply", action="store_true", help="준비한 범위와 사용자 확인 적용")
    mode.add_argument("--cancel", action="store_true", help="파일 적용 전의 계획을 확인하고 취소")
    initialize.add_argument("--json", action="store_true", help="질문 없이 JSON 결과 반환")
    initialize.set_defaults(select=False)
    git = commands.add_parser("git", help="작업 사본의 Git 자동화, 선택 커밋과 GitHub 이슈 및 PR 관리", allow_abbrev=False)
    git.add_argument("action", choices=("on", "off", "status", "code", "wiki", "issue", "commit", "pr"))
    git.add_argument("sharing", nargs="?", choices=("local", "allow"),
                     help="code 또는 wiki의 게시 제한. 생략하면 연결 상태만 확인")
    git.add_argument("--project", action="append", metavar="PATH")
    git.add_argument("--json", action="store_true")
    git.add_argument("--input", metavar="FILE", help="작업 요청 JSON 파일 또는 표준 입력(-)")
    git.add_argument("--apply", metavar="SHA256", help="방금 검토한 계획의 식별값으로 적용")
    git.add_argument("--check", type=int, metavar="ID", help="저장한 PR 작업의 실제 상태 확인")
    git.add_argument("--recent", action="store_true", help="status에서 최근 PR 작업 번호와 연결 정보도 조회")
    git.set_defaults(select=False)
    update = commands.add_parser("update", help="공식 배포본으로 사용자 명령과 현재 하네스 갱신",
                                 description="계정의 명령과 현재 프로젝트의 하네스 적용을 따로 확인합니다.",
                                 allow_abbrev=False)
    update_mode = update.add_mutually_exclusive_group()
    update_mode.add_argument("--check", action="store_true", help="공식 호환 버전과 현재 명령만 비교")
    update_mode.add_argument("--retry", action="store_true", help="현재 프로젝트에서 중단한 하네스 갱신 재시도")
    update_mode.add_argument("--restore", action="store_true", help="중단한 하네스 갱신 직전 상태로 복원")
    update.add_argument("--json", action="store_true", help="--check 결과를 JSON으로 반환")
    detach = commands.add_parser("detach", help="현재 프로젝트에서만 하네스 적용 해제", allow_abbrev=False)
    detach.add_argument("--project", action="append", metavar="PATH", help="해제할 프로젝트 루트 경로")
    recovery = detach.add_mutually_exclusive_group()
    recovery.add_argument("--retry", action="store_true", help="중단한 해제 또는 정리를 이어서 진행")
    recovery.add_argument("--restore", action="store_true", help="정리 시작 전에 해제 직전 구성으로 복원")
    mode = detach.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="대상과 현재 진행 상태만 표시")
    mode.add_argument("--apply", action="store_true", help="검토한 계획과 실행 종료 확인을 --input으로 전달")
    detach.add_argument("--input", action="append", metavar="FILE|-", help="계획 참조와 실제 확인이 있는 UTF-8 JSON")
    detach.add_argument("--json", action="store_true", help="대화형 승인 없이 구조화된 결과 출력")
    detach.set_defaults(select=False)
    backup = commands.add_parser("backup", help="프로젝트 복구 자료의 로컬 백업과 별도 복원 검사",
                                 description="현재 DB와 재개 파일만 다룹니다. 코드와 WIKI 전체는 포함하지 않습니다.",
                                 allow_abbrev=False)
    backup_actions = backup.add_subparsers(dest="action", required=True)
    for name, purpose in (("create", "현재 복구 자료를 보관하거나 중단된 생성을 재개"),
                          ("list", "등록한 백업과 중단·정리 상태 확인"),
                          ("cleanup", "이전 백업 하나 또는 해제한 설치의 수정 전 사본 확인과 정리"),
                          ("verify", "별도 위치에 복원해 검사하고 현용 DB와 원본 유지")):
        action = backup_actions.add_parser(name, help=purpose, description=purpose, allow_abbrev=False)
        action.add_argument("--project", action="append", metavar="PATH", help="프로젝트 경로")
        action.add_argument("--json", action="store_true", help="JSON으로 결과 반환")
        action.set_defaults(select=False)
        if name == "verify":
            action.add_argument("identifier", nargs="?", metavar="ID", help="목록의 백업 ID. 생략하면 마지막 등록본")
        if name == "cleanup":
            target = action.add_mutually_exclusive_group(required=True)
            target.add_argument("identifier", nargs="?", metavar="ID", help="목록에서 고른 이전 백업 하나")
            target.add_argument("--edits", action="store_true", help="해제가 확인된 이전 설치의 수정 전 사본")
            mode = action.add_mutually_exclusive_group()
            mode.add_argument("--check", action="store_true", help="정리 대상과 남길 복원본만 확인")
            mode.add_argument("--apply", action="store_true", help="--input으로 전달한 확인 범위만 적용")
            mode.add_argument("--resume", action="store_true", help="승인한 정리의 남은 항목 재대조 후 계속")
            mode.add_argument("--cancel", action="store_true", help="승인 후 중단된 정리의 남은 파일 보존")
            action.add_argument("--input", action="append", metavar="FILE|-", help="확인한 계획과 응답을 담은 UTF-8 JSON")
    followup = commands.add_parser("followup", help="프로젝트 복구 표시와 Codex 이벤트 처리", allow_abbrev=False)
    followup.add_argument("mode", choices=("list", "read", "create", "select", "check", "save", "finish", "recover",
                                           "status", "mark", "pre-compact", "post-compact", "session-start"))
    followup.add_argument("--project", action="append", metavar="PATH", help="프로젝트 경로")
    followup.set_defaults(select=False, json=True)
    projects = commands.add_parser("projects", help="현재 Windows 계정의 프로젝트 목록 관리", allow_abbrev=False)
    actions = projects.add_subparsers(dest="action")
    listing = actions.add_parser("list", help="등록 목록 조회", allow_abbrev=False)
    listing.add_argument("--json", action="store_true", help="JSON으로 반환")
    for name, description in (("add", "준비한 작업 사본을 목록에 등록"),
                              ("remove", "목록에서만 제거. 프로젝트, WIKI와 시작 명령은 유지")):
        action = actions.add_parser(name, help=description, description=description, allow_abbrev=False)
        action.add_argument("--project", action="append", required=True, metavar="PATH", help="프로젝트 루트 경로")
        action.add_argument("--json", action="store_true", help="JSON으로 반환")
    reconnect = actions.add_parser("reconnect", help="옮긴 작업 사본의 WIKI 연결과 기존 등록 갱신", allow_abbrev=False)
    reconnect.add_argument("--project", action="append", required=True, metavar="PATH", help="이동 후 프로젝트 루트")
    reconnect.add_argument("--wiki", action="append", metavar="PATH", help="WIKI도 별도로 옮긴 경우 같은 폴더의 현재 위치")
    mode = reconnect.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true", help="저장 없이 이전과 현재 위치 확인")
    mode.add_argument("--prepare", action="store_true", help="확인할 위치와 plan_ref 반환 (--json)")
    mode.add_argument("--apply", action="store_true", help="확인한 이동 적용 (--json --input -)")
    reconnect.add_argument("--input", choices=("-",), help="사용자 확인을 표준 입력으로 전달")
    reconnect.add_argument("--json", action="store_true", help="질문 없이 JSON으로 반환. 기본은 미리보기")
    tokens = list(argv) if argv else ["start"]
    forwarded = []
    if "--" in tokens:
        index = tokens.index("--")
        forwarded = tokens[index + 1:]
        tokens = tokens[:index]
        if not tokens or tokens[0] not in ("start", "resume", "init", "reconstruct"):
            parser.error("separator")
    args = parser.parse_args(tokens)
    args.forwarded = forwarded
    if args.command == "update" and args.json and not args.check:
        parser.error("update json requires check")
    if args.command == "projects" and args.action is None:
        projects.print_help()
        return None
    if hasattr(args, "project"):
        args.project = single_project_path(args.project)
        if args.command == "projects" and args.action == "reconnect":
            if args.wiki is not None:
                if len(args.wiki) != 1 or not args.wiki[0].strip():
                    parser.error("wiki")
                args.wiki = args.wiki[0]
            if (args.apply != bool(args.input) or (args.prepare or args.apply) and not args.json
                    or args.apply and args.wiki is not None):
                parser.error("reconnect")
        if args.command in ("start", "resume", "reconstruct") and args.json and not args.preview:
            parser.error("json requires preview")
        if args.command in ("start", "resume", "init", "reconstruct") and args.codex is not None:
            if len(args.codex) != 1 or not args.codex[0].strip():
                parser.error("codex")
            args.codex = args.codex[0]
        if args.command == "backup" and args.action == "cleanup":
            if not args.edits and not re.fullmatch("[0-9a-f]{32}", args.identifier):
                raise Problem("invalid_backup_id", "oneploom backup list에서 정리할 백업 ID 하나를 선택하세요.", 2)
            if args.apply != bool(args.input) or args.input and (len(args.input) != 1 or not args.input[0].strip()):
                parser.error("cleanup input")
            if args.input:
                args.input = args.input[0]
        if args.command == "detach":
            if args.apply != bool(args.input) or args.input and (len(args.input) != 1 or not args.input[0].strip()):
                parser.error("detach input")
            if args.input:
                args.input = args.input[0]
        if args.command == "git":
            if args.sharing and args.action not in ("code", "wiki"):
                parser.error("sharing requires code or wiki")
            if args.recent and args.action != "status":
                parser.error("recent requires git status")
            if args.action == "pr":
                if (args.input is None) == (args.check is None) or (args.check is not None and
                        (args.apply is not None or not 0 < args.check < 2**63)):
                    parser.error("PR input or work number")
            elif args.action in ("issue", "commit"):
                if not args.input or args.check is not None:
                    parser.error("git input")
            elif args.input is not None or args.check is not None or (args.apply is not None and args.action != "on"):
                parser.error("git options")
            if args.apply is not None and not re.fullmatch("[a-f0-9]{64}", args.apply):
                parser.error("plan hash")
        if args.command == "connect":
            if args.apply and args.input is None:
                parser.error("apply requires input")
            if args.chat and not args.json:
                parser.error("chat requires json")
        if args.command == "init" and (args.apply != (args.input is not None)):
            parser.error("init input requires apply")
        if args.command == "resume" and args.session is not None and not args.session.strip():
            parser.error("session")
        if args.command == "docs":
            comparison = args.code_path or args.code_file
            if args.list and (args.scope or comparison):
                parser.error("document query")
            if (args.changes or args.record is not None) and not comparison:
                parser.error("missing code path")
            if comparison and len(args.scope or ()) > 1:
                parser.error("one reviewed scope at a time")
            if args.record is not None:
                if len(args.record) != 1 or not re.fullmatch(r"[0-9a-f]{64}", args.record[0]):
                    parser.error("record")
                args.record = args.record[0]
    return args
