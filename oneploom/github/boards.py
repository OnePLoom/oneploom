"""선택한 기존 Project에 이슈만 등록한다. 상태 필드와 팀 자동화는 유지한다."""

import hashlib
import json

from ..errors import Problem
from . import client


MEMBERSHIP = """
query($project:ID!, $issue:ID!) {
  viewer { login }
  project:node(id:$project) { ...on ProjectV2 { id title closed public viewerCanUpdate url } }
  issue:node(id:$issue) { ...on Issue {
    id number
    repository { id nameWithOwner visibility isArchived hasIssuesEnabled }
    projectItems(first:100, includeArchived:true) {
      nodes { id isArchived project { id } }
      pageInfo { hasNextPage }
    }
  } }
}
"""

ADD = """
mutation($project:ID!, $issue:ID!) {
  addProjectV2ItemById(input:{projectId:$project,contentId:$issue}) { item { id } }
}
"""


def _membership(ids, repo):
    """등록 전후 같은 기준으로 전체 조회 여부와 현재 항목을 확인한다."""
    data = client.graphql(MEMBERSHIP, ids)
    project = data.get("project") or {}
    # 이슈 번호로 찾은 ID가 같아도 다른 저장소로 이관됐거나 공개 범위가 바뀔 수 있다.
    issue = data.get("issue") or {}
    origin = issue.get("repository") or {}
    if (issue.get("id") != ids["issue"] or issue.get("number") != repo["issue"]["number"]
            or any(origin.get(key) != repo[key] for key in ("id", "nameWithOwner", "visibility"))
            or origin.get("isArchived") is not False or origin.get("hasIssuesEnabled") is not True):
        raise Problem("project_changed", "이슈의 소속 저장소와 공개 범위를 다시 확인하세요.", 3)
    items = issue.get("projectItems") or {}
    nodes = items.get("nodes")
    if (project.get("id") != ids["project"] or not isinstance(nodes, list)
            or (items.get("pageInfo") or {}).get("hasNextPage") is not False
            or any(not n or not n.get("id") or not (n.get("project") or {}).get("id")
                   or type(n.get("isArchived")) is not bool for n in nodes)):
        raise Problem("project_unknown", "지정한 Project와 이슈의 등록 내역을 모두 조회할 수 있는지 확인하세요.", 3)
    current = [n for n in nodes if n["project"]["id"] == project["id"]]
    if project.get("closed") is not False or any(n["isArchived"] for n in current):
        raise Problem("project_inactive", "종료된 Project 또는 보관된 항목입니다. 팀 정책을 확인하세요.", 3)
    if len(current) > 1:
        raise Problem("project_unknown", "같은 Project에 여러 항목이 있습니다. 현재 이슈의 등록 내역을 확인하세요.", 3)
    return data, current[0]["id"] if current else None


def attach(repo, project_id, approval, *, structured=False):
    issue = repo["issue"]
    ids = {"issue": issue["id"], "project": project_id}
    data, current = _membership(ids, repo)
    project = data["project"]
    info = {"operation": "git.project", "project": project["url"], "issue": issue["url"]}
    if current:
        return info | {"status": "existing", "message": "이미 등록된 이슈입니다. 기존 필드를 보존했습니다."}, 0
    if not project["viewerCanUpdate"] or (project["public"] and repo["visibility"] != "PUBLIC"):
        raise Problem("project_restricted", "Project 편집 권한과 이슈의 공개 범위를 확인하세요.", 3)
    plan = hashlib.sha256(json.dumps([info, data["viewer"], ids, project, repo["visibility"]],
                                     sort_keys=True).encode()).hexdigest()
    if approval is None:
        message = "이슈를 등록할 Project를 확인하세요." if structured else f"{issue['url']} → {project['url']}\n--apply {plan}"
        return info | {"status": "preview", "plan": plan, "message": message}, 0
    if approval != plan:
        raise Problem("project_changed", "Project 또는 이슈의 연결 조건이 달라졌습니다. 다시 확인하세요.", 3)
    try:
        result = client.graphql(ADD, ids).get("addProjectV2ItemById") or {}
        added = (result.get("item") or {}).get("id")
    except Problem as error:
        if error.reason != "github_unavailable":
            raise
        added = None
    # 응답이 끊겨도 등록 자체는 성공했을 수 있다. 추가 요청을 반복하지 않는다.
    pending = Problem("project_pending", f"이슈 #{issue['number']}의 Project 등록 여부를 확인하지 못했습니다. "
                      "새 이슈를 만들지 말고 같은 이슈 번호와 Project로 등록 상태부터 조회하세요.", 3)
    try:
        _, observed = _membership(ids, repo)
    except Problem as error:
        raise pending from error
    if not observed or (added and observed != added):
        raise pending
    if not added:
        return info | {"status": "existing", "message": "응답을 받지 못했지만 같은 이슈가 Project에 등록돼 있습니다."}, 0
    return info | {"status": "added", "message": "지정한 Project에 이슈 등록을 확인했습니다."}, 0
