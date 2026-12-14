"""원본에서 조회한 PR과 필수 실행 결과를 대조한다. 네트워크에 쓰지 않는다."""

import json
import re
import sys

CODE = "https://github.com/OnePLoom/oneploom"
WORKFLOWS = {
    "Code": (CODE, "Windows verification"),
    "Wiki": (CODE + "-wiki", "Document verification"),
}


def _evidence(role, target, issue):
    repo, workflow = WORKFLOWS[role]
    pr = target["pr"]
    if pr["state"] != "MERGED" or pr["baseRefName"] != "main":
        raise ValueError("필요한 PR의 main 병합을 먼저 확인하세요.")
    if not any(ref["url"] == issue for ref in pr["closingIssuesReferences"]):
        raise ValueError("공통 이슈의 Development 연결을 확인하세요.")
    sha = pr["mergeCommit"]["oid"]
    if not re.fullmatch("[a-f0-9]{40}", sha):
        raise ValueError("병합 결과의 전체 SHA가 필요합니다.")
    sources = {f"{repo}/blob/{sha}/"}
    run = target["run"]
    if run is None:
        # 코드의 main 경로 필터가 적용된 경우에만 PR 검사와 같은 트리를 대조한다.
        if role != "Code" or target.get("excluded") is not True or target.get("sameTree") is not True:
            raise ValueError("main 검사 제외 조건과 병합 결과를 확인하세요.")
        checks = target["checks"]
        if (not any(check["name"] == "Windows tests" for check in checks)
                or any(check["state"] != "SUCCESS" for check in checks)):
            raise ValueError("제외된 변경의 필수 PR 검사를 확인하세요.")
        return sources
    if (not re.fullmatch(re.escape(repo) + r"/actions/runs/[1-9]\d*", run["url"])
            or run["workflowName"] != workflow or run["headSha"] != sha
            or run["headBranch"] != "main" or run["event"] != "push"
            or run["status"] != "completed" or run["conclusion"] != "success"):
        raise ValueError("최종 병합 SHA의 필수 main 검사 성공을 확인하세요.")
    sources.add(run["url"])
    return sources


def _check_comment(body, sources):
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if (len(lines) not in (4, 5) or lines[0] != "<!-- oneploom:work -->"
            or not lines[1].startswith("### ")):
        raise ValueError("표식, 결과 제목, 필수 두 항목과 필요한 경우 주의 한 항목만 씁니다.")
    for label, line in zip(("반영 결과", "확인 근거", "사용 시 주의"), lines[2:]):
        if not line.startswith(f"- **{label}** "):
            raise ValueError(f"항목 순서와 본문을 확인하세요. {label}")
    if not re.search(r"\[[^\]]+\]\([^)]+\)", lines[3]):
        raise ValueError("확인 근거에서 검증 위치로 직접 연결하세요.")
    for link in re.findall(r"\]\(([^)]+)\)", body):
        if link in sources and not link.endswith("/"):
            continue
        if not any(s.endswith("/") and link.startswith(s) and link != s for s in sources):
            raise ValueError("최종 반영 파일이나 실제 main 검사 링크만 사용하세요.")


def check(data):
    issue = data["issue"]
    if not re.fullmatch(re.escape(CODE) + r"(?:-wiki)?/issues/[1-9]\d*", issue):
        raise ValueError("작업 이슈의 전체 URL을 확인하세요.")
    pulls = data["pulls"]
    if not pulls or not isinstance(pulls, dict) or not pulls.keys() <= WORKFLOWS.keys():
        raise ValueError("작업에 필요한 Code 또는 Wiki PR을 지정하세요.")
    targets = {item["pr"]["url"]: item for item in data["targets"]}
    if len(targets) != len(data["targets"]) or targets.keys() != set(pulls.values()):
        raise ValueError("필요한 PR마다 한 번씩 결과를 대조하세요.")
    sources = set()
    for role, url in pulls.items():
        if not re.fullmatch(re.escape(WORKFLOWS[role][0]) + r"/pull/[1-9]\d*", url):
            raise ValueError("제출 저장소와 PR 주소를 확인하세요.")
        sources.update(_evidence(role, targets[url], issue))
    body = data.get("body", "").strip()
    if body:
        _check_comment(body, sources)
    return "필요한 병합과 검사 근거 일치. " + ("댓글 내용은 직접 확인하세요." if body else "댓글 생략.")


if __name__ == "__main__":
    try:
        print(check(json.load(sys.stdin.buffer)))
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        sys.exit(f"마감 보류 — {error}")
