"""프로젝트의 실제 이슈 양식과 게시 기록을 대조한다."""

from contextlib import nullcontext
import hashlib
import json

from ..commands.inputs import read_json
from ..errors import Problem
from ..platforms.windows.ownership import directory_ownership
from ..projects.exclusion import protected_state_exclusion
from ..projects.loading import load_connection
from ..projects.sharing import check_publication
from . import boards, branches, client, drafts, records


PREPARE = """
    id nameWithOwner visibility isArchived hasIssuesEnabled viewerCanCreateIssues isBlankIssuesEnabled
    forms:object(expression:"HEAD:.github/ISSUE_TEMPLATE") { ...on Tree { entries { name } } }
    issueTemplates {
      filename title body type { id name }
      labels(first:100) { nodes { id name } pageInfo { hasNextPage } }
      assignees(first:100) { nodes { id login } pageInfo { hasNextPage } }
    }
    issues(first:50,orderBy:{field:CREATED_AT,direction:DESC}) {
      nodes { number title state author { login } }
    }
"""

LOOKUP = """
    id nameWithOwner visibility isArchived hasIssuesEnabled
    issue(number:$number) { id number state url title @include(if:$content) body @include(if:$content) }
"""

CREATE = """
mutation($input:CreateIssueInput!) {
  createIssue(input:$input) { issue { number } }
}
"""


def _request(source, stream):
    try:
        data = read_json(source, stream)
        if (not isinstance(data, dict) or data.get("role") not in ("code", "wiki")
                or not isinstance(data.get("repo"), str)):
            raise ValueError
        if "number" in data:
            if (data.keys() - {"repo", "role", "number", "project"} or type(data["number"]) is not int
                    or not 0 < data["number"] < 2**31):
                raise ValueError
            if "project" in data and (not isinstance(data["project"], str) or not data["project"].strip()):
                raise ValueError
        elif (data.keys() - {"repo", "role", "title", "body", "template"}
              or any(not isinstance(v, str) or "\0" in v for v in data.values())
              or not data.get("title", "").strip() or len(data["title"].splitlines()) != 1
              or len(data["title"]) > 256 or len(data.get("body", "")) > 65000):
            raise ValueError
        return data
    except (OSError, ValueError, RecursionError) as error:
        raise Problem("issue_input", "대상 role과 repo, 새 이슈의 title 또는 기존 이슈의 number를 확인하세요.", 2) from error


def _check_repository(name, repo):
    if (not isinstance(repo, dict) or (repo.get("nameWithOwner") or "").casefold() != name.casefold()
            or repo.get("isArchived") is not False or type(repo.get("hasIssuesEnabled")) is not bool):
        raise Problem("issue_repository", "대상 저장소와 접근 권한, 보관 상태를 확인하세요.", 3)
    if not repo["hasIssuesEnabled"]:
        raise Problem("issues_disabled", "저장소의 이슈 기능이 꺼져 있습니다. 팀의 이슈 관리 위치를 확인하세요.", 3)


def query(name, number, *, content):
    return client.RepositoryQuery(name, LOOKUP, {"number": ("Int!", number), "content": ("Boolean!", content)},
                                  _check_repository)


def checked_issue(repo, number):
    if not repo.get("issue") or repo["issue"]["number"] != number:
        raise Problem("issue_missing", "이슈 번호와 접근 권한을 확인하세요.", 3)
    return repo["issue"]


def lookup(name, number, *, content=False):
    result = client.repositories({"repository": query(name, number, content=content)})["repository"]
    checked_issue(result, number)
    return result


def _template(repo, data):
    entries = (repo["forms"] or {}).get("entries", [])
    forms = [item["name"] for item in entries if item["name"].lower().endswith((".yaml", ".yml"))
             and item["name"].lower() not in ("config.yml", "config.yaml")]
    templates = repo["issueTemplates"] or []
    if "template" in data:
        templates = [t for t in templates if t["filename"] == data["template"]]
        if len(templates) != 1 or data["template"] in forms:
            raise Problem("issue_template", "지정한 Markdown 양식이 없습니다. 필수 입력 폼은 GitHub에서 작성하세요.", 3)
    elif forms or len(templates) > 1:
        raise Problem("issue_template", "대상 Markdown 양식을 지정하거나 GitHub의 필수 입력 폼을 사용하세요.", 3)
    if not repo["isBlankIssuesEnabled"] and (not templates or not (templates[0]["body"] or "").strip()):
        raise Problem("issue_blank", "자유 작성을 허용하지 않습니다. 팀의 이슈 접수 절차를 확인하세요.", 3)
    return templates[0] if templates else None


def _draft(repo, data):
    template = _template(repo, data)
    title = data["title"].strip()
    body = data.get("body", "").strip()
    fields = {}
    if template:
        original = (template["body"] or "").strip()
        if original and (not body or body == original):
            raise Problem("issue_body", "이슈 양식에 맞춰 작업 목적과 확인 조건을 작성하세요.", 3)
        prefix = template["title"] or ""
        if (prefix and not title.startswith(prefix)) or any(
                (template[k] or {}).get("pageInfo", {}).get("hasNextPage") for k in ("labels", "assignees")):
            raise Problem("issue_defaults", "팀의 이슈 제목과 기본 라벨 및 담당자 범위를 확인하세요.", 3)
        for key, field in (("labels", "labelIds"), ("assignees", "assigneeIds")):
            if template[key]:
                fields[field] = [n["id"] for n in template[key]["nodes"]]
        if template["type"]:
            fields["issueTypeId"] = template["type"]["id"]
    if not body:
        body = f"## 작업 목적\n\n{title}\n\n## 확인 조건\n\n- [ ] 요청한 변경의 동작과 영향 확인"
    content = {"title": title, "body": body}
    drafts.checked_text(content)
    return {"repositoryId": repo["id"], **content, **fields}, template


def _current(repo, login, draft, saved):
    if saved and saved[0]:
        return saved[0]
    matches = [n for n in repo["issues"]["nodes"] if n["title"].strip().casefold() == draft["title"].casefold()]
    if not matches and not saved:
        return None
    if len(matches) == 1 and (matches[0]["author"] or {}).get("login") == login:
        return matches[0]["number"]
    raise Problem("issue_ambiguous", "이미 등록됐을 수 있습니다. 기존 이슈와 요청 결과를 확인한 뒤 번호로 이어가세요.", 3)


def _matches(result, repo, draft):
    issue = result["issue"]
    return (result["id"] == repo["id"] and issue["state"] == "OPEN" and issue["title"] == draft["title"]
            and issue["body"].strip().replace("\r\n", "\n") == draft["body"].replace("\r\n", "\n"))


def _result(issue, *, status="existing"):
    return {"operation": "git.issue", "status": status, "number": issue["number"], "state": issue["state"],
            "url": issue["url"], "message": "확인한 이슈  " + issue["url"]}, 0


def _create(root, base, name, data, approval, *, structured=False, limited=()):
    queries = {"repository": client.RepositoryQuery(name, PREPARE, {}, _check_repository)}
    text = {"title": data["title"], "body": data.get("body", "")}
    companion = drafts.check_companion(root, data["role"], name, text, queries=queries, local=bool(limited))
    info = client.repositories(queries, viewer=True)
    repo = info["repository"]
    draft, template = _draft(repo, data)
    key = hashlib.sha256(json.dumps([repo["id"], draft["title"].casefold()]).encode()).hexdigest()
    number = _current(repo, info["viewer"]["login"], draft, records.issue_number(base, key))
    if number:
        existing = lookup(name, number, content=True)
        issue = existing["issue"]
        if not _matches(existing, repo, draft):
            raise Problem("issue_changed", "같은 제목의 이슈가 있습니다. 기존 본문과 상태를 확인하고 번호로 이어가세요.", 3)
        return _result(issue)
    if not repo["viewerCanCreateIssues"]:
        raise Problem("issue_forbidden", "현재 계정의 이슈 등록 권한을 확인하세요.", 3)
    snapshot = [info["viewer"], name, repo["visibility"], draft, template, data["role"], companion]
    plan = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    if approval is None:
        return {"operation": "git.issue", "status": "preview", "plan": plan, "repo": name,
                "draft": draft, "template": template, "visibility": repo["visibility"],
                "message": (drafts.REVIEW if structured else
                            f"{name}\n{draft['title']}\n{draft['body']}\n{drafts.REVIEW}\n--apply {plan}")}, 0
    if approval != plan:
        raise Problem("issue_plan_changed", "대상, 본문 또는 팀 양식이 변경됐습니다. 다시 검토하세요.", 3)
    records.reserve_issue(base, key)
    response = client.graphql(CREATE, {"input": draft}).get("createIssue")
    number = ((response or {}).get("issue") or {}).get("number")
    if not number:
        raise Problem("issue_pending", "이슈 번호를 받지 못했습니다. 기존 이슈부터 조회하세요.", 3)
    records.save_issue(base, key, number)
    created = lookup(name, number, content=True)
    if not _matches(created, repo, draft):
        raise Problem("issue_result", "등록한 이슈가 검토한 내용과 다릅니다. 기존 이슈를 먼저 확인하세요.", 3)
    return _result(created["issue"], status="created")


def run(root, base, args, stream):
    data = _request(args.input, stream)
    writing = "number" not in data or "project" in data
    applying = writing and args.apply is not None
    with (directory_ownership(root) if applying else nullcontext(),
          protected_state_exclusion(root) if applying else nullcontext()):
        limited = check_publication(base, {data["role"]}) if writing else ()
        directory = root if data["role"] == "code" else load_connection(root).wiki_root
        _, name = branches.checkout(directory)
        if data["repo"].casefold() != name.casefold():
            raise Problem("issue_origin", "현재 origin과 요청한 이슈 저장소가 다릅니다.", 3)
        if "number" not in data:
            return _create(root, base, name, data, args.apply, structured=args.json, limited=limited)
        if args.apply is not None and "project" not in data:
            raise Problem("issue_read_only", "이슈 번호 조회에는 적용 옵션을 사용하지 않습니다.", 2)
        current = lookup(name, data["number"])
        if "project" in data:
            return boards.attach(current, data["project"], args.apply, structured=args.json)
        return _result(current["issue"])
