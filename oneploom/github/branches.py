"""선택한 작업 사본과 실제 GitHub 브랜치가 같은 변경을 가리키는지 확인한다."""

from pathlib import Path
import re

from ..errors import Problem
from ..projects.git import GitQuery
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


def checkout(directory):
    git = GitQuery(directory)
    top = git.run("rev-parse", "--show-toplevel").stdout.decode("utf-8").strip()
    remote = git.run("remote", "get-url", "--all", "origin").stdout.decode("utf-8").strip()
    match = _REMOTE.fullmatch(remote)
    if not match or not Path(top).samefile(directory):
        raise Problem("pr_remote", "대상 Git 루트와 github.com의 단일 origin을 확인하세요. "
                      "로컬 전용 WIKI는 별도 PR 대상에서 제외하세요.", 3)
    return git, match[1]


def prepare(directory, request):
    git, name = checkout(directory)
    if name.casefold() != request["repo"].casefold():
        raise Problem("pr_remote_changed", "요청한 저장소와 현재 origin이 다릅니다. 공개 대상을 다시 확인하세요.", 3)
    head = git.run("branch", "--show-current").stdout.decode("utf-8").strip()
    sha = git.run("rev-parse", "--verify", "HEAD^{commit}").stdout.decode("ascii").strip()
    base = request["base"]
    if not head or head == base or git.run("check-ref-format", "refs/heads/" + base, allowed=(0, 1)).returncode:
        raise Problem("pr_branch", "작업 브랜치에서 실제 병합 대상 브랜치를 지정하세요.", 3)
    repo = client.repository(name, head=head, base=base, templates=True)
    if not repo["head"] or not repo["base"] or repo["head"]["target"]["oid"] != sha:
        raise Problem("pr_head_changed", "원격 작업 브랜치와 현재 커밋, 병합 대상을 확인하세요. "
                      "원격에 없는 변경은 먼저 검토하고 직접 push해야 합니다.", 3)
    base_sha = repo["base"]["target"]["oid"]
    # 로컬에 없는 원격 기준 커밋을 임의로 가져오거나 미커밋 변경을 섞지 않는다.
    if git.run("cat-file", "-e", base_sha + "^{commit}", allowed=(0, 1, 128)).returncode:
        raise Problem("pr_fetch_required", "최신 병합 대상의 이력이 없습니다. git fetch origin 후 다시 확인하세요.", 3)
    diff = git.run("diff", "--no-ext-diff", "--no-textconv", "--quiet", base_sha + "..." + sha,
                   "--", allowed=(0, 1))
    if not diff.returncode:
        raise Problem("pr_empty", "제출할 파일 변경이 없습니다. 해당 저장소를 제외하거나 기존 작업 번호로 조회하세요.", 3)
    target = {"repo": name, "id": repo["id"], "visibility": repo["visibility"],
              "head": head, "sha": sha, "base": base, "base_sha": base_sha}
    return target, repo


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


def observe(target, number):
    name = target["repo"]
    if number:
        repo = client.repository(name, number=number)
        pr = repo["pullRequest"]
    else:
        repo = client.repository(name, head=target["head"], base=target["base"])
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
            "review": pr["reviewDecision"] if same else None, "mergeability": pr["mergeStateStatus"] if same else None,
            "checks": (commit["statusCheckRollup"] or {}).get("state") if same else None}
