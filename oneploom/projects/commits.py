"""선택한 인덱스 항목으로만 커밋한다. 원래 인덱스와 작업 파일은 그대로 둔다."""

import hashlib
import json
from pathlib import Path, PurePosixPath
import subprocess
from tempfile import TemporaryDirectory

from ..commands.inputs import read_json
from ..errors import Problem
from .git import GitQuery
from .loading import load_connection
from .privacy import credentials_present, private_source_reason


def _request(source, stream):
    try:
        data = read_json(source, stream)
        if (not isinstance(data, dict) or set(data) != {"role", "branch", "head", "paths", "message"}
                or data["role"] not in ("code", "wiki") or not isinstance(data["paths"], list)
                or not data["paths"] or not all(isinstance(s, str) and s.strip() and "\0" not in s
                                               for s in [data["branch"], data["head"], data["message"], *data["paths"]])
                or len(set(data["paths"])) != len(data["paths"])):
            raise ValueError
        paths = [PurePosixPath(name) for name in data["paths"]]
        for name, path in zip(data["paths"], paths):
            if (not path.name or path.is_absolute() or "\\" in name or ":" in name
                    or ".." in path.parts or path.as_posix() != name):
                raise ValueError
    except (OSError, ValueError, RecursionError) as error:
        raise Problem("commit_input", "작업 대상, 현재 브랜치와 HEAD, 스테이징한 파일 목록과 메시지를 확인하세요.", 2) from error
    if credentials_present(data["message"]) or any(private_source_reason(path) for path in paths):
        raise Problem("commit_private", "개인 파일과 비밀값을 제출 범위에서 제외하세요.", 3)
    return data


def _head(git, data):
    branch = git.run("branch", "--show-current").stdout.decode().strip()
    head = git.run("rev-parse", "--verify", "HEAD^{commit}").stdout.decode().strip()
    if (branch, head) != (data["branch"], data["head"]):
        raise Problem("commit_head", "브랜치나 HEAD가 달라졌습니다. 기존 커밋이 있는지 먼저 확인하세요.", 3)
    metadata = Path(git.run("rev-parse", "--absolute-git-dir").stdout.decode().strip())
    if any((metadata / item).exists() for item in
           ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer")):
        raise Problem("commit_busy", "진행 중인 Git 작업을 마친 후 다시 확인하세요.", 3)


def _path_groups(paths):
    # Git은 파일 이름도 폴더로 해석한다. 하위 경로는 제외하고, 함께 맡긴 자식은 따로 조회한다.
    # Windows의 명령줄 한도(32,767 UTF-16 단위) 안에 실행 파일과 고정 인자가 들어갈 공간을 남긴다.
    group, names, length = [], set(), 0
    for name in sorted(paths):
        pair = (f":(literal){name}", f":(exclude,literal){name}/")
        size = len(subprocess.list2cmdline(pair).encode("utf-16-le")) // 2 + 1
        if group and (length + size > 30_000 or any(str(p) in names for p in PurePosixPath(name).parents)):
            yield group
            group, names, length = [], set(), 0
        group.extend(pair)
        names.add(name)
        length += size
    yield group


def _selection(git, data):
    _head(git, data)
    # 다른 작업의 충돌은 이름이나 본문을 받지 않고 종료 상태로만 확인한다.
    diff = ("diff", "--cached", "--no-renames", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none")
    if git.run(*diff, "--quiet", "--diff-filter=U", data["head"], "--", allowed=(0, 1)).returncode:
        raise Problem("commit_conflict", "충돌을 해결한 뒤 다시 선택하세요.", 3)
    entries = {}
    for paths in _path_groups(data["paths"]):
        raw = git.run(*diff, "--raw", "--no-abbrev", "-z", data["head"], "--", *paths).stdout
        fields = raw.split(b"\0")[:-1]
        for meta, name in zip(fields[::2], fields[1::2], strict=True):
            old_mode, mode, old_oid, oid, change = meta.split()
            if change == b"U":
                raise Problem("commit_conflict", "충돌을 해결한 뒤 다시 선택하세요.", 3)
            suffix = b"\t" + name + b"\0"
            entries[name.decode("utf-8")] = (old_mode.removeprefix(b":") + b" " + old_oid + suffix,
                                              mode + b" " + oid + suffix)
    if entries.keys() != set(data["paths"]):
        raise Problem("commit_selection", "요청한 모든 파일이 스테이징됐는지 확인하세요. 폴더 대신 정확한 파일 이름이 필요합니다.", 3)
    names = b"".join(name.encode() + b"\0" for name in entries)
    if git.run("check-ignore", "--no-index", "--stdin", "-z", input=names, allowed=(0, 1)).stdout:
        raise Problem("commit_ignored", "Git 제외 대상이 포함돼 있습니다. 제출할 파일을 다시 확인하세요.", 3)
    # 파일과 폴더가 자리를 바꿀 때도 양방향 모두 삭제를 먼저 적용한다.
    before, after = zip(*entries.values())
    return b"".join(sorted(before)), b"".join(sorted(after))


def _write(git, scratch, data, selected):
    # 경로를 git commit에 넘기면 같은 파일의 미스테이징 내용까지 들어간다.
    # HEAD에서 시작한 임시 인덱스에 검토한 Git 객체만 올린다. 사용자 훅과 서명 설정은 유지한다.
    env = git.environment | {"GIT_INDEX_FILE": str(scratch / "index")}

    def execute(*args, content=b""):
        return subprocess.run([git.git, *args], cwd=git.directory, env=env, input=content,
                              capture_output=True, check=True).stdout.strip()

    execute("read-tree", data["head"])
    before, after = selected
    execute("update-index", "-z", "--index-info", content=after)
    expected = execute("write-tree")
    # --index-info는 경로가 겹치면 선택하지 않은 파일도 제거할 수 있다.
    # 임시 인덱스에서 검토한 변경만 거꾸로 적용해 원래 트리 전체가 복원되는지 확인한다.
    execute("update-index", "-z", "--index-info", content=before)
    if execute("write-tree") != execute("rev-parse", data["head"] + "^{tree}"):
        raise Problem("commit_overlap", "선택한 변경을 저장하면 다른 파일까지 바뀝니다. 파일과 폴더가 "
                      "서로 바뀐 경로의 추가와 삭제를 함께 검토하세요. 저장하지 않았습니다.", 3)
    execute("read-tree", expected.decode("ascii"))
    if _selection(git, data) != selected:
        raise Problem("commit_changed", "준비 중 선택한 내용이 달라졌습니다. 변경을 다시 확인하세요.", 3)
    execute("commit", "-F", "-", content=data["message"].encode())
    header, _, message = execute("log", "-1", "--encoding=UTF-8", "--format=%H %P %T%x00%B").partition(b"\0")
    sha, parent, tree = header.split()
    if parent.decode() != data["head"] or tree != expected or execute("branch", "--show-current").decode() != data["branch"]:
        raise Problem("commit_result", "저장 결과가 계획과 다릅니다. 다시 커밋하거나 push하지 말고 HEAD와 훅을 확인하세요.", 3)
    if message.replace(b"\r\n", b"\n") != data["message"].encode().replace(b"\r\n", b"\n").rstrip():
        raise Problem("commit_message_changed", f"로컬 커밋 {sha.decode()}을 저장했지만 검토한 메시지와 다릅니다. "
                      "다시 커밋하거나 push하지 말고 해당 커밋의 메시지와 팀 훅을 확인하세요.", 3)
    return sha.decode()


def commit(root, state_dir, args, stream):
    data = _request(args.input, stream)
    directory = root if data["role"] == "code" else load_connection(root).wiki_root
    git = GitQuery(directory)
    if not Path(git.run("rev-parse", "--show-toplevel").stdout.decode().strip()).samefile(directory):
        raise Problem("commit_root", "대상 Git 루트를 확인하세요. 내부 WIKI는 코드와 함께 선택하세요.", 3)
    selected = _selection(git, data)
    identity = json.dumps([str(directory), data], sort_keys=True).encode()
    plan = hashlib.sha256(b"\0".join((identity, *selected))).hexdigest()
    if args.apply is None:
        return {"operation": "git.commit", "status": "preview", "plan": plan, "selection": data,
                "message": "검토할 스테이징 범위입니다. 원격에 공유하지 않습니다.\n" + "\n".join(data["paths"])
                           + "\n" + data["message"] + "\n--apply " + plan}, 0
    if args.apply != plan:
        raise Problem("commit_changed", "선택한 변경이나 메시지가 달라졌습니다. 다시 검토하세요.", 3)
    try:
        with TemporaryDirectory(dir=state_dir) as folder:
            sha = _write(git, Path(folder), data, selected)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise Problem("commit_unconfirmed", "저장 여부를 확인하지 못했습니다. 다시 커밋하기 전에 HEAD와 "
                      "선택한 변경을 대조하세요. 필요하면 팀 훅과 서명 설정을 확인하세요.", 3) from error
    return {"operation": "git.commit", "status": "committed", "sha": sha,
            "message": f"선택한 변경을 로컬에 저장했습니다. {sha}"}, 0
