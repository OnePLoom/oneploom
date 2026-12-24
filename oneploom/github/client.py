"""인증된 GitHub CLI로 선택한 작업에 필요한 GraphQL 요청만 보낸다."""

from collections.abc import Callable
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess

from ..errors import Problem


def graphql(query, variables, *, on_error=None):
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
        if response.returncode or result.get("errors"):
            if on_error:
                on_error(data)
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

BY_BRANCH = """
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
""" % FIELDS

BY_NUMBER = """
    id nameWithOwner visibility
    pullRequest(number:$number) { %s }
""" % FIELDS

CREATE = """
mutation($input:CreatePullRequestInput!) {
  createPullRequest(input:$input) { pullRequest { number } }
}
"""


@dataclass(frozen=True)
class RepositoryQuery:
    name: str
    fields: str
    arguments: dict
    check: Callable | None = None


def pulls(name, *, number=None, head=None, base=None, templates=False):
    if number:
        return RepositoryQuery(name, BY_NUMBER, {"number": ("Int!", number)})
    return RepositoryQuery(name, BY_BRANCH, {
        "head": ("String!", head), "base": ("String!", base), "templates": ("Boolean!", templates),
        "headRef": ("String!", "refs/heads/" + head), "baseRef": ("String!", "refs/heads/" + base),
    })


def repositories(queries, *, viewer=False):
    """한 번의 게시 판단에 쓰는 자료를 같은 GraphQL 요청에서 받는다."""
    parameters, variables = [], {}
    selections = ["viewer { login }"] if viewer else []
    for alias, query in queries.items():
        # 별칭과 필드는 제품이 정한다. 브랜치, 저장소 이름 등 입력값은 변수로만 전송한다.
        owner, name = query.name.split("/")
        args = {"owner": ("String!", owner), "name": ("String!", name), **query.arguments}
        prefix = alias + "_" if len(queries) > 1 else ""
        for key, (kind, value) in args.items():
            variable = prefix + key
            parameters.append(f"${variable}:{kind}")
            variables[variable] = value
        fields = query.fields.replace("$", "$" + prefix)
        selections.append(f"{alias}:repository(owner:${prefix}owner,name:${prefix}name) {{ {fields} }}")
    document = "query(" + ", ".join(parameters) + ") {\n" + "\n".join(selections) + "\n}"

    def check_data(data):
        for alias, query in queries.items():
            if query.check:
                query.check(query.name, data.get(alias))

    result = graphql(document, variables, on_error=check_data)
    check_data(result)
    identities = {}
    for alias, query in queries.items():
        repo = result.get(alias)
        name = query.name.casefold()
        if (not isinstance(repo, dict) or (repo.get("nameWithOwner") or "").casefold() != name
                or repo.get("isArchived")):
            raise Problem("repository_changed", "프로젝트의 원격 주소와 저장소 접근 및 보관 상태를 확인하세요.", 3)
        # 이슈와 PR이 같은 저장소를 가리키면 응답 안에서도 소속과 공개 범위가 일치해야 한다.
        identity = repo.get("id"), repo.get("visibility")
        if identities.setdefault(name, identity) != identity:
            raise Problem("pr_identity", "저장소 또는 공개 범위가 달라졌습니다. 연결을 다시 검토하세요.", 3)
    return result


def create(target, title, body):
    request = {"repositoryId": target["id"], "baseRefName": target["base"], "headRefName": target["head"],
               "title": title, "body": body}
    result = graphql(CREATE, {"input": request}).get("createPullRequest")
    if not result or not result.get("pullRequest"):
        raise Problem("pr_unconfirmed", "PR 생성 결과가 불확실합니다. 기존 PR부터 다시 확인하세요.", 3)
    return result["pullRequest"]["number"]
