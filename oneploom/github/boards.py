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


def attach(repo, project_id, approval):
    issue = repo["issue"]
    ids = {"issue": issue["id"], "project": project_id}
    data = client.graphql(MEMBERSHIP, ids)
    project = data.get("project")
    items = (data.get("issue") or {}).get("projectItems")
    if not project or not project.get("id") or not items or items["pageInfo"]["hasNextPage"]:
        raise Problem("project_unknown", "지정한 Project와 이슈의 등록 내역을 모두 조회할 수 있는지 확인하세요.", 3)
    current = [n for n in items["nodes"] if (n["project"] or {}).get("id") == project["id"]]
    if project["closed"] or any(n["isArchived"] for n in current):
        raise Problem("project_inactive", "종료된 Project 또는 보관된 항목입니다. 팀 정책을 확인하세요.", 3)
    info = {"operation": "git.project", "project": project["url"], "issue": issue["url"]}
    if current:
        return info | {"status": "existing", "message": "이미 등록된 이슈입니다. 기존 필드를 보존했습니다."}, 0
    if not project["viewerCanUpdate"] or (project["public"] and repo["visibility"] != "PUBLIC"):
        raise Problem("project_restricted", "Project 편집 권한과 이슈의 공개 범위를 확인하세요.", 3)
    plan = hashlib.sha256(json.dumps([info, data["viewer"], ids, project, repo["visibility"]],
                                     sort_keys=True).encode()).hexdigest()
    if approval is None:
        return info | {"status": "preview", "plan": plan, "message": f"{issue['url']} → {project['url']}\n--apply {plan}"}, 0
    if approval != plan:
        raise Problem("project_changed", "Project 또는 이슈의 연결 조건이 달라졌습니다. 다시 확인하세요.", 3)
    added = client.graphql(ADD, ids)["addProjectV2ItemById"]["item"]["id"]
    after = client.graphql(MEMBERSHIP, ids)["issue"]["projectItems"]["nodes"]
    if not any(n["id"] == added and not n["isArchived"] and n["project"]["id"] == project_id for n in after):
        raise Problem("project_pending", "등록 여부가 확인되지 않았습니다. 같은 이슈 번호로 먼저 조회하세요.", 3)
    return info | {"status": "added", "message": "지정한 Project에 이슈 등록을 확인했습니다."}, 0
