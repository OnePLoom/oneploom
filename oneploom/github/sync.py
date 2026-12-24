"""검토한 원격 버전만 게시하고 중단 뒤에는 실제 PR을 먼저 다시 찾는다."""

import hashlib
import json

from ..errors import Problem
from ..platforms.windows.ownership import directory_ownership
from ..projects.exclusion import protected_state_exclusion
from ..projects.loading import load_connection
from ..projects.sharing import check_publication
from . import branches, client, drafts, issues, records


def _issue(root, reference, *, content):
    role = reference["role"]
    directory = root if role == "code" else load_connection(root).wiki_root
    _, name = branches.checkout(directory)
    if name.casefold() != reference["repo"].casefold():
        raise Problem("pr_issue_origin", "이슈를 소유한 저장소와 현재 origin이 다릅니다.", 3)
    repo = issues.lookup(name, reference["number"], content=content)
    item = repo["issue"]
    identity = {"role": role, "repo": name, "repo_id": repo["id"], "visibility": repo["visibility"],
                "number": item["number"], "url": item["url"], "id": item["id"]}
    return identity, item


def _observe(root, role, target, number):
    directory = root if role == "code" else load_connection(root).wiki_root
    _, repo = branches.checkout(directory)
    if repo.casefold() != target["repo"].casefold():
        raise Problem("pr_remote_changed", "원격 저장소가 변경됐습니다. 작업 사본과 WIKI 연결을 확인하세요.", 3)
    return branches.observe(target, number)


def _resume(root, base, work, targets, existing):
    """재개할 한쪽의 버전과, 이미 게시한 반대쪽의 현재 결과를 같은 작업에 연결한다."""
    previous, numbers, issue = records.read(base, work)
    pending = next(iter(targets))
    other = "wiki" if pending == "code" else "code"
    if (set(previous) != {"code", "wiki"} or previous[pending] != targets[pending]
            or (numbers[pending] and existing.get(pending, {}).get("number") != numbers[pending])):
        raise Problem("pr_resume_changed", "기존 작업과 남은 PR의 대상 또는 버전이 다릅니다. "
                      "저장한 작업과 현재 브랜치를 다시 대조하세요.", 3)
    observed = _observe(root, other, previous[other], numbers[other])
    if observed.get("conflict"):
        raise branches.conflict([other])
    if observed["state"] not in ("open", "merged"):
        raise Problem("pr_resume_unconfirmed", "먼저 제출한 PR을 확인할 수 없습니다. 기존 PR의 버전과 상태를 확인하세요.", 3)
    targets[other] = previous[other]
    existing[other] = observed
    return issue


def _with_related(body, targets, pulls):
    if pulls and all(target["visibility"] == "PUBLIC" for target in targets.values()):
        url = next(iter(pulls.values()))["url"]
        if url not in body:
            return body + "\n\n관련 PR " + url
    return body


def _prepare(root, base, request):
    items = {role: data for role, data in request.items() if role != "issue" and isinstance(data, dict)}
    same = request["wiki"] == "same"
    limited = check_publication(base, {"code", "wiki"} if same else items.keys())
    wiki = load_connection(root).wiki_root
    paths = {"code": root, "wiki": wiki}
    if same and not branches.shares_root(root, wiki):
        raise Problem("pr_wiki_scope", "같은 저장소의 WIKI인지 확인하고 별도 저장소이면 게시 범위를 지정하세요.", 3)
    targets, existing, contents, templates = {}, {}, {}, {}
    for role in ("code", "wiki"):
        if role not in items:
            continue
        target, repo = branches.prepare(paths[role], items[role], role=role)
        if role == "code" and not same:
            branches.check_wiki_history(root, wiki, target)
        if any(other["id"] == target["id"] for other in targets.values()):
            raise Problem("pr_same_repository", "같은 저장소를 두 번 지정했습니다. 제출 범위와 WIKI 연결을 확인하세요.", 3)
        targets[role] = target
        submitted = records.submission(base, target)
        pull = branches.find_pull(repo, target, recovering=submitted is not None and submitted.number is None)
        records.check_request(submitted, pull["number"] if pull else None)
        if pull:
            existing[role] = branches.review(target, pull)
            if existing[role].get("conflict"):
                raise branches.conflict([role])
            if existing[role]["state"] != "open":
                raise Problem("pr_changed", "기존 PR과 요청한 버전이 다릅니다. 최신 변경을 먼저 확인하세요.", 3)
        else:
            contents[role] = drafts.draft(items[role], repo)
            templates[role] = repo["pullRequestTemplates"]
    reference = request.get("issue")
    if "resume" in request:
        reference = _resume(root, base, request["resume"], targets, existing)
    issue = item = None
    if reference:
        issue, item = _issue(root, reference, content=True)
        if "resume" in request and issue != reference:
            raise Problem("pr_issue_changed", "기존 이슈의 연결과 공개 범위를 다시 확인하세요.", 3)
        if item["state"] != "OPEN":
            raise Problem("pr_issue_closed", "닫힌 이슈를 새 작업에 연결하지 않습니다. 대상 번호를 확인하세요.", 3)
        if reference["role"] not in limited and not (reference["role"] == "wiki" and request["wiki"] == "local"):
            drafts.link_issue(targets, contents, issue)
    if not limited:
        for draft in contents.values():
            draft["body"] = _with_related(draft["body"], targets, existing)
    drafts.check_pulls(root, targets, contents, limited=limited)
    companion = None
    if len(targets) == 1 and contents and request["wiki"] != "same":
        role, draft = next(iter(contents.items()))
        companion = drafts.check_companion(root, role, targets[role]["repo"], draft,
                                           local=bool(limited) or request["wiki"] == "local")
    # 조회 중에 바뀔 수 있는 CI 결과는 게시 승인 범위와 구분한다.
    snapshot = [targets, contents, templates, issue, item, request.get("resume"), companion,
                request["wiki"] if isinstance(request["wiki"], str) else "separate",
                {k: (pr["number"], pr["state"], pr["merge_sha"]) for k, pr in existing.items()}]
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    return targets, contents, existing, issue, digest


def _ci_guidance(checks):
    """GitHub가 PR의 제출 커밋에 대해 반환한 StatusCheckRollup을 설명한다."""
    match checks:
        case "FAILURE":
            return "CI 실패. PR의 Checks에서 실패한 검사와 로그를 확인하세요."
        case "ERROR":
            return "CI 오류. PR의 Checks에서 오류 원인과 실행 상태를 확인하세요."
        case "EXPECTED":
            return "CI 대기. 예정된 검사가 시작되는지 확인하세요."
        case "PENDING":
            return "CI 진행 중. 검사가 끝나면 결과를 다시 확인하세요."
        case "SUCCESS":
            return "CI 집계 성공. 팀의 필수 검사와 검토 조건도 확인하세요."
        case _:
            return "CI 미확인. 해당 PR에 필요한 검사가 있는지와 실행 결과를 확인하세요."


def _report(work, results, issue, *, interrupted=None, lookup_errors=None):
    lookup_errors = lookup_errors or {}
    issue_failure = lookup_errors.get("issue")
    states = {item["state"] for item in results.values()}
    next_step = f"oneploom git pr --check {work} --json"
    if interrupted or states.intersection({"changed", "unconfirmed", "closed"}):
        status = "incomplete"
        message = "미확인 또는 변경된 PR이 있습니다. 실제 변경과 접근 권한을 확인하고 필요한 범위만 다시 준비하세요."
    elif states == {"merged"}:
        status = "merged"
        message = "필요한 PR의 병합을 확인했습니다. 마감 전 기준 브랜치의 반영 결과와 필수 검사를 확인하세요."
    elif "merged" in states:
        status = "partial"
        message = "일부 PR만 병합됐습니다. 남은 PR을 직접 확인하세요."
    else:
        status = "review"
        message = "열린 PR을 확인했습니다. 변경 내용과 검사 결과를 검토하세요."
    conflicts = [role for role, pr in results.items() if pr.get("conflict")]
    if conflicts:
        status = "incomplete"
        message = str(branches.conflict(conflicts))
    lines = [message]
    if issue_failure:
        status = "incomplete"
        lines.append(f"연결한 이슈의 마감 여부를 확인하지 못했습니다. {issue_failure}")
        issue = None
    elif issue:
        lines.append("연결한 이슈  " + issue["url"])
    for role, pr in results.items():
        label = "코드" if role == "code" else "WIKI"
        lines.append(f"{label} {pr['state']} {pr.get('url', '')}  검토 {pr.get('review') or '미확인'}")
        if role in lookup_errors:
            lines.append(f"  {label} PR 조회 실패. {lookup_errors[role]}")
        elif pr["state"] in ("open", "merged"):
            if pr["state"] == "open" and not pr.get("conflict"):
                match pr.get("mergeability"):
                    case "BEHIND":
                        lines.append(f"  {label} 최신 기준 브랜치 반영이 필요합니다. 팀 절차로 반영한 뒤 다시 확인하세요.")
                    case "BLOCKED":
                        lines.append(f"  {label} 병합 조건이 충족되지 않았습니다. GitHub에서 보호 규칙을 확인하세요.")
                    case "UNKNOWN" | None:
                        lines.append(f"  {label} 병합 가능 여부가 아직 확인되지 않았습니다.")
            lines.append(f"  {label} {_ci_guidance(pr.get('checks'))}")
    if interrupted:
        lines.append(str(interrupted))
    elif not lookup_errors and "unconfirmed" in states and states.intersection({"merged", "open"}):
        lines.append(f"누락된 PR이 확인되면 기존 작업 {work}에서 해당 저장소만 이어서 요청하세요.")
    lines.append("상태 확인  " + next_step)
    result = {"operation": "git.pr", "status": status, "work": work, "pulls": results, "issue": issue,
              "message": "\n".join(lines)}
    if interrupted or lookup_errors:
        result["reason"] = (interrupted or next(iter(lookup_errors.values()))).reason
    elif conflicts:
        result["reason"] = "pr_conflict"
    if issue_failure:
        result["issue_reason"] = issue_failure.reason
    return result, 3 if status in ("partial", "incomplete") else 0


def _check(root, base, work):
    targets, numbers, issue = records.read(base, work)
    results = {}
    errors = {}
    for role, target in targets.items():
        try:
            results[role] = _observe(root, role, target, numbers[role])
        except Problem as error:
            results[role] = {"state": "unconfirmed", "reason": error.reason}
            errors[role] = error
    if issue:
        try:
            current, _ = _issue(root, issue, content=False)
            if current != issue:
                raise Problem("pr_issue_changed", "원격 이슈 또는 공개 범위가 달라졌습니다. 현재 연결을 확인하세요.", 3)
        except Problem as error:
            errors["issue"] = error
    history_error = None
    if numbers.get("reason") and any(pr["state"] == "unconfirmed" and role not in errors
                                    for role, pr in results.items()):
        history_error = Problem(numbers["reason"], "이 사본의 PR 전송 기록이 불완전합니다. 같은 요청을 반복하지 말고 "
                                "GitHub에서 해당 브랜치의 열린 PR과 닫힌 PR을 확인하세요.", 3)
    return _report(work, results, issue, interrupted=history_error, lookup_errors=errors)


def _publish(root, base, targets, contents, existing, issue):
    work = records.reserve(root, base, targets, issue, existing)
    results = dict(existing)
    failure = None
    try:
        for role, data in contents.items():
            target = targets[role]
            # 두 곳을 새로 게시하는 경우 첫 PR 주소는 생성 응답을 받은 뒤에만 알 수 있다.
            body = _with_related(data["body"], targets, results) if len(contents) == 2 else data["body"]
            records.start_request(base, work, target)
            number = client.create(target, data["title"], body)
            records.connect(base, work, role, number)
            results[role] = branches.observe(target, number)
            if results[role]["state"] != "open" or results[role].get("conflict"):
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
        targets, contents, existing, issue, digest = _prepare(root, base, request)
        lines = ["검토할 PR 범위입니다. 원격 변경은 없습니다."]
        if contents:
            lines.append(drafts.REVIEW)
        if issue and not args.json:
            lines.append("연결할 이슈  " + issue["url"])
        if "resume" in request:
            lines.append(f"이어서 처리할 작업  {request['resume']}")
        if len(contents) == 2 and all(target["visibility"] == "PUBLIC" for target in targets.values()):
            lines.append("두 번째 PR 본문에는 먼저 생성한 공개 PR 링크를 추가합니다.")
        if not args.json:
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
        targets, contents, existing, issue, digest = _prepare(root, base, request)
        if args.apply != digest:
            raise Problem("pr_plan_changed", "요청, 양식 또는 원격 상태가 바뀌었습니다. --apply 없이 다시 대조하세요.", 3)
        return _publish(root, base, targets, contents, existing, issue)
