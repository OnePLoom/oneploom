"""선택한 작업 사본과 실제 GitHub 브랜치가 같은 변경을 가리키는지 확인한다."""

from dataclasses import dataclass
import re

from ..errors import Problem
from ..projects.git import GitQuery
from ..projects.loading import load_connection
from . import client


_REMOTE = re.compile(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                     r"([A-Za-z0-9-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?", re.IGNORECASE)


def shares_root(root, wiki):
    if not wiki.is_relative_to(root):
        return False
    while wiki != root:
        if (wiki / ".git").exists():
            return False
        wiki = wiki.parent
    return True


def _origin(git):
    fetch = git.run("remote", "get-url", "--all", "origin", allowed=(0, 2))
    if fetch.returncode:
        return "none", None
    push = git.run("remote", "get-url", "--push", "--all", "origin")
    mirror = git.run("config", "--bool", "--get", "remote.origin.mirror", allowed=(0, 1))
    names = []
    for raw in (fetch.stdout, push.stdout):
        urls = raw.decode("utf-8", errors="replace").splitlines()
        match = _REMOTE.fullmatch(urls[0]) if len(urls) == 1 else None
        if not match:
            return "unverified", None
        names.append(match[1])
    if names[0].casefold() != names[1].casefold() or mirror.stdout.strip() == b"true":
        return "unverified", None
    return "github", names[0]


def location(root, role):
    """원격을 호출하거나 주소를 출력하지 않고 요청한 역할의 소속만 확인한다."""
    directory = root if role == "code" else load_connection(root).wiki_root
    git = GitQuery(directory)
    top = git.top_level()
    if top is None:
        return {"scope": "folder", "origin": None, "message": "Git 저장소가 없는 폴더입니다. 로컬에서 쓸 수 있습니다."}
    if not top.samefile(directory) and not top.samefile(root):
        return {"scope": "subdirectory", "origin": None,
                "message": "다른 저장소의 하위 폴더입니다. 상위 저장소에 대신 게시하지 않습니다."}
    shared = role == "wiki" and top.samefile(root)
    state, _ = _origin(git)
    head = git.run("rev-parse", "--verify", "--quiet", "HEAD^{commit}", allowed=(0, 1))
    message = "코드와 같은 Git 저장소입니다. " if shared else "독립된 Git 저장소입니다. "
    message += {"github": "GitHub origin이 설정돼 있습니다. 접근 권한은 조회하지 않았습니다.",
                "none": "origin이 없습니다. 로컬 커밋은 가능합니다.",
                "unverified": "GitHub origin의 단일 조회 및 게시 대상을 확인하세요."}[state]
    if head.returncode:
        message += " 현재 브랜치의 첫 커밋을 확인하세요."
    return {"scope": "shared" if shared else "repository", "origin": state,
            "has_commit": not head.returncode, "message": message}


def checkout(directory):
    git = GitQuery(directory)
    top = git.top_level()
    if top is None:
        raise Problem("git_folder", "이 폴더에는 Git 저장소가 없습니다. 로컬에서 계속 쓰거나 게시할 저장소를 먼저 연결하세요.", 3)
    if not top.samefile(directory):
        raise Problem("pr_remote", "하위 폴더만 별도 저장소로 게시할 수 없습니다. 문서가 코드와 같은 Git을 "
                      "사용하면 코드 PR에 함께 요청하세요.", 3)
    state, name = _origin(git)
    if state == "none":
        raise Problem("git_no_origin", "origin이 없습니다. 로컬 작업을 계속하거나 공유할 저장소를 먼저 연결하세요.", 3)
    if not name:
        raise Problem("pr_remote", "조회와 push가 같은 GitHub 저장소 하나를 가리키는지 확인하세요.", 3)
    return git, name


def conflict(roles):
    label = ", ".join("코드" if role == "code" else "WIKI" for role in roles)
    return Problem("pr_conflict", f"⚠️ {label} PR이 대상 브랜치와 충돌합니다. "
                   "직접 해결한 뒤 ‘이어서 진행해’라고 알려 주세요.", 3)


def _merge_status(git, base, head, role):
    if not git.run("merge-base", "--is-ancestor", base, head, allowed=(0, 1)).returncode:
        return
    if not git.run("merge-base", "--is-ancestor", head, base, allowed=(0, 1)).returncode:
        raise Problem("pr_empty", "기준 브랜치에 이미 포함된 변경입니다. 기존 PR의 결과를 확인하세요.", 3)
    # 사용자 병합 도구나 필터를 실행하지 않고 Git 자체로 확인할 수 있는 경우만 미리 본다.
    drivers = git.run("config", "--name-only", "--get-regexp", r"^merge\..*\.driver$", allowed=(0, 1))
    normalize = git.run("config", "--bool", "--get", "merge.renormalize", allowed=(0, 1))
    if (drivers.stdout or normalize.stdout.strip() == b"true"
            or git.run("rev-parse", "--is-shallow-repository").stdout.strip() != b"false"):
        raise Problem("pr_merge_unknown", "이 작업 사본의 병합 설정 또는 제한된 이력으로는 자동으로 확인할 수 없습니다. "
                      "현재 변경을 보존하고 팀 절차로 병합 가능 여부를 확인하세요.", 3)
    merge = git.run("merge-tree", "--write-tree", "--quiet", base, head, allowed=(0, 1, 128, 129))
    if merge.returncode == 1:
        raise conflict([role])
    if merge.returncode:
        raise Problem("pr_merge_unknown", "병합 여부를 확인할 수 없습니다. Git의 merge-tree 지원과 "
                      "두 브랜치의 공통 이력을 확인하세요.", 3)


def check_wiki_history(root, wiki, target):
    """최종 차이에서 지워졌어도 기준 브랜치에 없는 커밋에는 문서가 남을 수 있다."""
    if not wiki.is_relative_to(root):
        return
    git = GitQuery(root)
    path = wiki.relative_to(root).as_posix()
    if (wiki == root or git.run("rev-parse", "--is-shallow-repository").stdout.strip() != b"false"
            or git.run("rev-list", "--full-history", "-1", target["sha"], "^" + target["base_sha"],
                       "--", f":(top,literal,icase){path}").stdout):
        raise Problem("pr_wiki_history", "코드만 제출할 수 있는지 확인이 필요합니다. 기준에 없는 커밋의 WIKI "
                      "변경과 이력 범위를 검토하세요. 이미 push한 내용은 원격에 남습니다.", 3)


@dataclass(frozen=True)
class Branch:
    git: GitQuery
    name: str
    head: str
    base: str
    sha: str


def select(directory, request):
    git, name = checkout(directory)
    if name.casefold() != request["repo"].casefold():
        raise Problem("pr_remote_changed", "요청한 저장소와 현재 origin이 다릅니다. 공개 대상을 다시 확인하세요.", 3)
    head = git.run("branch", "--show-current").stdout.decode("utf-8").strip()
    sha = git.ready_head()
    base = request["base"]
    if not head or head == base or git.run("check-ref-format", "refs/heads/" + base, allowed=(0, 1)).returncode:
        raise Problem("pr_branch", "작업 브랜치에서 실제 병합 대상 브랜치를 지정하세요.", 3)
    return Branch(git, name, head, base, sha)


def prepare(branch, repo, *, role):
    git, name = branch.git, branch.name
    head, base, sha = branch.head, branch.base, branch.sha
    if not repo["head"] or not repo["base"] or repo["head"]["target"]["oid"] != sha:
        raise Problem("pr_head_changed", "원격 작업 브랜치와 현재 커밋, 병합 대상을 확인하세요. "
                      "원격에 없는 변경은 먼저 검토하고 직접 push해야 합니다.", 3)
    opened = repo.get("opened")
    if opened and (opened["pageInfo"]["hasNextPage"] or any(
            pull["baseRefName"] != base and (not pull["headRepository"] or pull["headRepository"]["id"] == repo["id"])
            for pull in opened["nodes"])):
        raise Problem("pr_base_changed", "같은 작업 브랜치에 열린 PR의 병합 대상을 먼저 확인하세요.", 3)
    base_sha = repo["base"]["target"]["oid"]
    # 로컬에 없는 원격 기준 커밋을 임의로 가져오거나 미커밋 변경을 섞지 않는다.
    if git.run("cat-file", "-e", base_sha + "^{commit}", allowed=(0, 1, 128)).returncode:
        raise Problem("pr_fetch_required", "최신 병합 대상의 이력이 없습니다. git fetch origin 후 다시 확인하세요.", 3)
    _merge_status(git, base_sha, sha, role)
    diff = git.run("diff", "--no-ext-diff", "--no-textconv", "--quiet", base_sha + "..." + sha,
                   "--", allowed=(0, 1))
    if not diff.returncode:
        raise Problem("pr_empty", "제출할 파일 변경이 없습니다. 해당 저장소를 제외하거나 기존 작업 번호로 조회하세요.", 3)
    target = {"repo": name, "id": repo["id"], "visibility": repo["visibility"],
              "head": head, "sha": sha, "base": base, "base_sha": base_sha}
    return target


def _candidates(repo, target, *, recovering=False):
    pulls = repo["pulls"]
    if pulls["pageInfo"]["hasNextPage"]:
        raise Problem("pr_ambiguous", "같은 브랜치 조합의 이력이 많습니다. 기존 PR과 작업 브랜치를 확인하세요.", 3)
    candidates = []
    for pull in pulls["nodes"]:
        source = pull["headRepository"]
        if source and source["id"] != target["id"]:
            continue
        if pull["state"] == "OPEN" or pull["headRefOid"] == target["sha"]:
            if not source or pull["headRefOid"] != target["sha"]:
                raise Problem("pr_version_unknown", "기존 PR의 제출 저장소와 커밋을 확인한 뒤 다시 시도하세요.", 3)
            candidates.append(pull)
    if recovering and len(candidates) > 1:
        raise Problem("pr_ambiguous", "같은 버전의 PR이 여러 개입니다. 실제 번호와 병합 결과를 확인하세요.", 3)
    return candidates


def find_pull(repo, target, *, recovering=False):
    """새 게시를 준비할 때는 열린 PR만 재사용한다."""
    candidates = _candidates(repo, target, recovering=recovering)
    opened = [pr for pr in candidates if pr["state"] == "OPEN"]
    if len(opened) == 1:
        return opened[0]
    if candidates:
        raise Problem("pr_history", "동일 변경의 닫힌 PR 또는 여러 후보가 있습니다. 기존 작업 번호와 PR 상태를 확인하세요.", 3)
    return None


def observe(target, number, repo):
    if number:
        pr = repo["pullRequest"]
    else:
        # 번호를 받기 전에 응답이 끊겼다면 이후 병합되거나 닫힌 결과도 조회한다.
        candidates = _candidates(repo, target, recovering=True)
        pr = candidates[0] if candidates else None
    if repo["id"] != target["id"] or repo["visibility"] != target["visibility"]:
        raise Problem("pr_identity", "저장소 또는 공개 범위가 달라졌습니다. 연결을 다시 검토하세요.", 3)
    if not pr or (number and pr["number"] != number):
        return {"state": "unconfirmed"}
    return review(target, pr)


def review(target, pr):
    """현재 PR 전체의 결과와 사용자가 검토한 버전의 결과를 구분한다."""
    merged = pr["state"] == "MERGED"
    nodes = pr["commits"]["nodes"]
    if not nodes:
        return {"state": "unconfirmed", "number": pr["number"]}
    commit = nodes[-1]["commit"]
    same = (pr["headRefOid"] == commit["oid"] == target["sha"]
            and pr["headRefName"] == target["head"] and pr["baseRefName"] == target["base"]
            and (merged or pr["baseRefOid"] == target["base_sha"])
            and (pr["headRepository"] or {}).get("id") == target["id"])
    url = f"https://github.com/{target['repo']}/pull/{pr['number']}"
    merge_oid = (pr["mergeCommit"] or {}).get("oid")
    if not same:
        state = "changed"
    elif merged and not merge_oid:
        state = "unconfirmed"
    else:
        state = pr["state"].lower()
    # 다른 버전도 PR 번호와 현재 커밋은 알려 주되, 그 버전의 승인과 검사를 이 작업에 귀속하지 않는다.
    return {"number": pr["number"], "url": url, "state": state, "draft": pr["isDraft"],
            "sha": pr["headRefOid"], "base_sha": pr["baseRefOid"], "merge_sha": merge_oid if same else None,
            "conflict": pr["state"] == "OPEN" and (pr.get("mergeable") == "CONFLICTING" or pr["mergeStateStatus"] == "DIRTY"),
            "review": pr["reviewDecision"] if same else None, "mergeability": pr["mergeStateStatus"] if same else None,
            "checks": (commit["statusCheckRollup"] or {}).get("state") if same else None}
