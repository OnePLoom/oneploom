"""인증된 GitHub CLI로 선택한 작업에 필요한 GraphQL 요청만 보낸다."""

import json
import os
from pathlib import Path
import subprocess

from ..errors import Problem


def graphql(query, variables, *, check_data=None):
    # 작업 사본 안의 동명 실행 파일과 셸, 인자/디버그 로그로의 본문 전달을 피한다.
    home = Path(os.environ.get("SystemRoot", "C:/Windows"))
    # Windows의 실행 파일 검색이 현재 폴더를 PATH보다 먼저 확인하는 경우를 피한다.
    candidates = (Path(p) / "gh.exe" for p in os.get_exec_path() if Path(p).is_absolute())
    gh = next((candidate for candidate in candidates if candidate.is_file()), None)
    if not gh:
        raise Problem("gh_missing", "GitHub CLI가 필요합니다. 설치와 gh auth status를 확인하세요.", 3)
    env = os.environ.copy()
    for key in ("GH_DEBUG", "DEBUG", "GH_REPO", "GH_HOST", "GH_FORCE_TTY"):
        env.pop(key, None)
    env["GH_PROMPT_DISABLED"] = "1"
    try:
        response = subprocess.run(
            [gh, "api", "graphql", "--hostname", "github.com", "--input", "-"],
            input=json.dumps({"query": query, "variables": variables}).encode("utf-8"),
            capture_output=True, cwd=home, env=env, check=False, timeout=30,
        )
        result = json.loads(response.stdout)
        data = result.get("data")
        if not isinstance(data, dict):
            raise ValueError("incomplete response")
        # gh는 조회 오류와 확인된 필드를 함께 보낼 수 있다. 실패 사유만 구별하고 부분 결과는 반환하지 않는다.
        if check_data is not None:
            check_data(data)
        if response.returncode or result.get("errors"):
            raise ValueError("incomplete response")
        return data
    except (subprocess.SubprocessError, OSError, ValueError, AttributeError) as error:
        raise Problem("github_unavailable", "GitHub 응답을 확인하지 못했습니다. gh auth status와 저장소 권한, "
                      "연결을 확인한 뒤 요청한 작업의 실제 결과부터 조회하세요.", 3) from error


FIELDS = """
    number state headRefName headRefOid headRepository { id } baseRefName baseRefOid
    mergeCommit { oid } reviewDecision mergeStateStatus mergeable isDraft
    commits(last:1) { nodes { commit { oid statusCheckRollup { state } } } }
"""

LOOKUP = """
query($owner:String!,$name:String!,$head:String!,$base:String!,$headRef:String!,$baseRef:String!,$templates:Boolean!) {
  repository(owner:$owner,name:$name) {
    id nameWithOwner visibility isArchived
    pullRequestTemplates @include(if:$templates) { filename body }
    base:ref(qualifiedName:$baseRef) { target { oid } }
    head:ref(qualifiedName:$headRef) { target { oid } }
    opened:pullRequests(first:20,headRefName:$head,states:[OPEN]) @include(if:$templates) {
      pageInfo { hasNextPage }
      nodes { headRepository { id } baseRefName }
    }
    pulls:pullRequests(first:20,headRefName:$head,baseRefName:$base,orderBy:{field:CREATED_AT,direction:DESC}) {
      pageInfo { hasNextPage }
      nodes { %s }
    }
  }
}
""" % FIELDS

BY_NUMBER = """
query($owner:String!,$name:String!,$number:Int!) {
  repository(owner:$owner,name:$name) {
    id nameWithOwner visibility
    pullRequest(number:$number) { %s }
  }
}
""" % FIELDS

CREATE = """
mutation($input:CreatePullRequestInput!) {
  createPullRequest(input:$input) { pullRequest { number } }
}
"""


def is_public(name):
    """본문이 실제로 참조하는 연결 저장소의 공개 여부만 확인한다."""
    owner, repo = name.split("/")
    data = graphql("""
        query($owner:String!, $name:String!) {
          repository(owner:$owner, name:$name) { nameWithOwner visibility }
        }
    """, {"owner": owner, "name": repo})
    remote = data.get("repository") or {}
    return (remote.get("nameWithOwner") or "").casefold() == name.casefold() and remote.get("visibility") == "PUBLIC"


def repository(name, *, number=None, head=None, base=None, templates=False):
    owner, repo = name.split("/")
    variables = {"owner": owner, "name": repo}
    if number:
        data = graphql(BY_NUMBER, variables | {"number": number})
    else:
        data = graphql(LOOKUP, variables | {"head": head, "base": base, "templates": templates,
                                             "headRef": "refs/heads/" + head, "baseRef": "refs/heads/" + base})
    value = data.get("repository")
    if not value or value["nameWithOwner"].casefold() != name.casefold() or value.get("isArchived"):
        raise Problem("repository_changed", "프로젝트의 원격 주소와 저장소 접근 및 보관 상태를 확인하세요.", 3)
    return value


def create(target, title, body):
    request = {"repositoryId": target["id"], "baseRefName": target["base"], "headRefName": target["head"],
               "title": title, "body": body}
    result = graphql(CREATE, {"input": request}).get("createPullRequest")
    if not result or not result.get("pullRequest"):
        raise Problem("pr_unconfirmed", "PR 생성 결과가 불확실합니다. 기존 PR부터 다시 확인하세요.", 3)
    return result["pullRequest"]["number"]
