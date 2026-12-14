"""검토한 원격 버전만 게시하고 중단 뒤에는 실제 PR을 먼저 다시 찾는다."""

import hashlib
import json

from ..errors import Problem
from ..platforms.windows.ownership import directory_ownership
from ..projects.exclusion import protected_state_exclusion
from ..projects.loading import load_connection
from . import branches, client, drafts, issues, records


def _directories(root, roles):
    paths = {"code": root}
    if "wiki" in roles:
        paths["wiki"] = load_connection(root).wiki_root
    return paths


def _issue(root, reference):
    role = reference["role"]
    directory = root if role == "code" else load_connection(root).wiki_root
    _, name = branches.checkout(directory)
    if name.casefold() != reference["repo"].casefold():
        raise Problem("pr_issue_origin", "이슈를 소유한 저장소와 현재 origin이 다릅니다.", 3)
    repo = issues.lookup(name, reference["number"])
    item = repo["issue"]
    identity = {"role": role, "repo": name, "repo_id": repo["id"], "visibility": repo["visibility"],
                "number": item["number"], "url": item["url"], "id": item["id"]}
    return identity, item


def _prepare(root, request):
    items = {role: data for role, data in request.items() if role != "issue" and isinstance(data, dict)}
    paths = _directories(root, items)
    if request["wiki"] == "same":
        wiki = load_connection(root).wiki_root
        if not branches.shares_root(root, wiki):
            raise Problem("pr_wiki_scope", "같은 저장소의 WIKI인지 확인하고 별도 저장소이면 게시 범위를 지정하세요.", 3)
    targets, existing, contents, templates = {}, {}, {}, {}
    for role in ("code", "wiki"):
        if role not in items:
            continue
        target, repo = branches.prepare(paths[role], items[role])
        if any(other["id"] == target["id"] for other in targets.values()):
            raise Problem("pr_same_repository", "같은 저장소를 두 번 지정했습니다. 제출 범위와 WIKI 연결을 확인하세요.", 3)
        targets[role] = target
        pull = branches.find_pull(repo, target)
        if pull:
            existing[role] = branches.review(target, pull)
            if existing[role]["state"] != "open":
                raise Problem("pr_changed", "기존 PR과 요청한 버전이 다릅니다. 최신 변경을 먼저 확인하세요.", 3)
        else:
            contents[role] = drafts.draft(items[role], repo)
            templates[role] = repo["pullRequestTemplates"]
    issue = item = None
    if "issue" in request:
        issue, item = _issue(root, request["issue"])
        if item["state"] != "OPEN":
            raise Problem("pr_issue_closed", "닫힌 이슈를 새 작업에 연결하지 않습니다. 대상 번호를 확인하세요.", 3)
        drafts.link_issue(targets, contents, issue)
    drafts.check_content(targets, contents)
    if len(targets) == 1 and contents and request["wiki"] != "same":
        role, draft = next(iter(contents.items()))
        drafts.check_companion(root, role, targets[role]["repo"], draft)
    # 조회 중에 바뀔 수 있는 CI 결과는 게시 승인 범위와 구분한다.
    snapshot = [targets, contents, templates, issue, item, {k: pr["number"] for k, pr in existing.items()}]
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    return targets, contents, existing, issue, digest


def _report(work, results, issue, *, interrupted=None):
    states = {item["state"] for item in results.values()}
    next_step = f"oneploom git pr --check {work} --json"
    if interrupted or states.intersection({"changed", "unconfirmed", "closed"}):
        status = "incomplete"
        message = "미확인 또는 변경된 PR이 있습니다. 실제 변경과 접근 권한을 확인하고 필요한 범위만 다시 준비하세요."
    elif states == {"merged"}:
        status = "merged"
        message = "필요한 PR의 실제 병합 커밋을 확인했습니다. 검증 결과는 별도로 확인하세요."
    elif "merged" in states:
        status = "partial"
        message = "일부 PR만 병합됐습니다. 남은 PR을 직접 확인하세요."
    else:
        status = "review"
        message = "PR을 연결했습니다. 각 PR의 변경과 필수 검사를 확인하고 직접 병합하세요."
    lines = [message]
    if issue:
        lines.append("연결한 이슈  " + issue["url"])
    for role, pr in results.items():
        label = "코드" if role == "code" else "WIKI"
        lines.append(f"{label} {pr['state']} {pr.get('url', '')}  검사 {pr.get('checks') or '미확인'}  "
                     f"검토 {pr.get('review') or '미확인'}")
    if interrupted:
        lines.append(str(interrupted))
    lines.append("상태 확인  " + next_step)
    result = {"operation": "git.pr", "status": status, "work": work, "pulls": results, "issue": issue,
              "message": "\n".join(lines)}
    if interrupted:
        result["reason"] = interrupted.reason
    return result, 3 if status in ("partial", "incomplete") else 0


def _check(root, base, work):
    targets, numbers, issue = records.read(base, work)
    results = {}
    failure = None
    for role, target in targets.items():
        try:
            directory = root if role == "code" else load_connection(root).wiki_root
            _, repo = branches.checkout(directory)
            if repo.casefold() != target["repo"].casefold():
                raise Problem("pr_remote_changed", "원격 저장소가 변경됐습니다. 작업 사본과 WIKI 연결을 확인하세요.", 3)
            results[role] = branches.observe(target, numbers[role])
        except Problem as error:
            results[role] = {"state": "unconfirmed", "reason": error.reason}
            failure = error
    if issue:
        try:
            current, _ = _issue(root, issue)
            if current != issue:
                raise Problem("pr_issue_changed", "원격 이슈 또는 공개 범위가 달라졌습니다. 현재 연결을 확인하세요.", 3)
        except Problem as error:
            failure = error
    return _report(work, results, issue, interrupted=failure)


def _publish(root, base, targets, contents, existing, issue):
    work = records.reserve(root, base, targets, issue)
    results = dict(existing)
    failure = None
    try:
        for role, pr in existing.items():
            records.connect(base, work, role, pr["number"])
        for role, data in contents.items():
            target = targets[role]
            body = data["body"]
            # 공개 PR을 새로 만들 때만 본문에 상대 링크를 추가한다. 기존 본문은 편집하지 않는다.
            if results and all(item["visibility"] == "PUBLIC" for item in targets.values()):
                related = next(iter(results.values()))["url"]
                if related not in body:
                    body += "\n\n관련 PR " + related
            number = client.create(target, data["title"], body)
            records.connect(base, work, role, number)
            results[role] = branches.observe(target, number)
            if results[role]["state"] != "open":
                break
        for role, pr in existing.items():
            results[role] = branches.observe(targets[role], pr["number"])
    except Problem as error:
        failure = error
    # 생성 도중 먼저 만든 PR이 변경되거나 병합돼도 아직 시도하지 않은 상대편은 남는다.
    for pending in targets.keys() - results.keys():
        results[pending] = {"state": "unconfirmed"}
    return _report(work, results, issue, interrupted=failure)


def synchronize(root, base, args, stream):
    if args.check:
        return _check(root, base, args.check)
    request = drafts.read_request(args.input, stream)
    if args.apply is None:
        targets, contents, existing, issue, digest = _prepare(root, request)
        lines = ["검토할 PR 범위입니다. 원격 변경은 없습니다."]
        if issue:
            lines.append("연결할 이슈  " + issue["url"])
        for role, target in targets.items():
            action = "재사용" if role in existing else "생성"
            lines.append(f"{action}  {target['repo']}  {target['head']} → {target['base']}  {target['sha']}")
            if role in contents:
                lines.extend([contents[role]["title"], contents[role]["body"]])
        lines.append("검토한 요청 그대로 --apply " + digest + " 옵션을 추가하면 반영합니다.")
        return {"operation": "git.pr", "status": "preview", "plan": digest, "targets": targets, "issue": issue,
                "create": contents,
                "reuse": existing, "message": "\n".join(lines)}, 0
    with directory_ownership(root), protected_state_exclusion(root):
        targets, contents, existing, issue, digest = _prepare(root, request)
        if args.apply != digest:
            raise Problem("pr_plan_changed", "요청, 양식 또는 원격 상태가 바뀌었습니다. --apply 없이 다시 대조하세요.", 3)
        return _publish(root, base, targets, contents, existing, issue)
