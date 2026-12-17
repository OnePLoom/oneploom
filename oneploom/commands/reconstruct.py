"""상세 WIKI 복원 전에 실제 분석 대상과 Codex 선택지를 사용자에게 보여 준다."""

from collections import Counter
from copy import copy
from dataclasses import asdict
from pathlib import Path
import sys

from ..codex.discovery import discover_codex
from ..codex.models import read_model_catalog
from ..codex.options import parse_options
from ..errors import Problem
from ..installation.edit_records import pending_copies
from ..installation.editing import retry_copies
from ..installation.wiki_edits import InterruptedAmendment, document_history
from ..platforms.windows.files import directory_identity, protected_root
from ..platforms.windows.paths import profile_mismatch
from ..projects.loading import load_connection
from ..state.database import SCHEMA_VERSION, transaction
from ..wiki.analysis_store import AnalysisStore
from ..wiki.changes import collect_changes
from ..wiki.completion import assess
from ..wiki.inspection import inspect_inputs
from ..wiki.mapping import Role
from ..wiki.requirements import Materials, SourceRole
from ..wiki.registration import MAP_PATH
from ..wiki.resumption import ReviewScope, workspace_key
from ..wiki.screening import Finding, suspect_text
from ..wiki.selection import checked_roles, document_choices, select_documents
from ..wiki.sources import SourceStatus, collect_sources
from . import commit_notes, document_drafts, drafts, reconstruction_plan, requirements


_NOTICE = ("AI 복원은 토큰을 사용하며 한도에 도달하면 중단될 수 있습니다. "
           "전체를 복원할 수도 있고, 규모가 크면 --scope로 폴더를 나눠 진행하는 것을 권장합니다.")


def _preview(inventory, *, summary):
    result = {
        "operation": "wiki.reconstruct", "stage": "preview", "status": "ready",
        "message": "복원 자료의 목록만 확인했습니다. AI 분석과 WIKI 변경은 시작하지 않았습니다.",
        "notice": _NOTICE,
        "history": "not_selected", "tokens": "unknown",
    }
    counts = {root: dict.fromkeys(SourceStatus, 0) for root in ("code", "wiki")}
    total_bytes = 0
    for entry in inventory.entries:
        counts[entry.root][entry.status] += 1
        if entry.status == SourceStatus.AVAILABLE:
            total_bytes += entry.size
    result["files"] = sum(group[SourceStatus.AVAILABLE] for group in counts.values())
    result["bytes"] = total_bytes
    if summary:
        result["counts"] = counts
    else:
        result["inventory"] = asdict(inventory)
    return result


def _choices(choices, features):
    unknown = bool(choices.unknown_features)
    message = ("미등록 기능이 있습니다. 목록의 이름을 확인하거나 --scope로 코드 경로를 지정하세요."
               if unknown else "등록 문서와 경로 후보입니다. 코드 범위는 --scope로 지정하세요.")
    return {"operation": "wiki.reconstruct", "stage": "choices",
            "status": "needs_input" if unknown else "ready", "message": message,
            "notice": _NOTICE, "features": [_display_name(name) for name in choices.features],
            "unknown_features": [_display_name(name) for name in choices.unknown_features],
            "code_hints": [_display_path(path) for path in choices.code_hints], "unavailable": choices.unavailable,
            "documents": [_document_summary(doc, features) for doc in choices.documents]}, 3 if unknown else 0


def _display_path(value):
    return "(경로 생략)" if suspect_text(value) else value


def _display_name(value):
    return "(생략)" if suspect_text(value) else value


def _document_summary(doc, features):
    references = []
    for ref in doc.references:
        item = {"role": ref.role, "scope": _display_name(ref.scope), "section": _display_name(ref.section)}
        if features and ref.scope != "common" and ref.scope not in features:
            item["read_only"] = True
        references.append(item)
    return {"path": _display_path(doc.path), "references": references}


def _targets(args, choices, selected):
    targets = {"goal": "selected" if selected else "all_core", "max_documents": args.max_documents,
               "selected_count": len(selected), "feature_count": len(set(args.feature or ())),
               "unavailable": choices.unavailable if choices else None}
    if not args.summary and not args.inspect:
        features = sorted(set(args.feature or ()))
        targets.update(features=[_display_name(name) for name in features],
                       documents=[_document_summary(doc, features) for doc in selected])
    return targets


_GUIDANCE = {
    Finding.SENSITIVE: "민감한 값이 의심됩니다. 해당 파일이나 과거 변경을 검토하고 점검할 범위를 조정하세요.",
    Finding.BINARY: "바이너리는 텍스트로 읽지 않습니다. 필요한 설명 자료를 선택하거나 범위에서 제외하세요.",
    Finding.ENCODING: "UTF-8로 읽지 못했습니다. 인코딩과 필요한 원문을 확인하세요.",
    Finding.LARGE: "한 번에 점검할 크기를 넘었습니다. 해당 자료는 미처리 상태입니다. 더 작은 원문 범위를 선택하세요.",
    Finding.UNAVAILABLE: "누락 또는 접근 실패가 있습니다. 파일과 읽기 권한을 확인하세요.",
    Finding.CONFLICT: "Git 충돌 상태입니다. 해당 파일을 확인한 뒤 다시 점검하세요.",
    Finding.SPECIAL: "과거에 파일 종류나 범위가 달랐습니다. 해당 변경은 별도로 확인하세요.",
    Finding.SECTION_MISSING: "위치표의 절을 찾지 못했습니다. 해당 문서의 제목과 위치표의 section을 확인하세요.",
    Finding.SECTION_DUPLICATE: "같은 제목을 여러 곳에서 찾았습니다. 후보 줄을 확인하고 고유한 제목으로 연결하세요.",
    Finding.SECTION_FORMAT: "절의 범위를 확인할 수 없습니다. Markdown 제목 형식과 위치표의 연결을 확인하세요.",
    Finding.SECTION_EMPTY: "다른 기능의 절을 제외하면 남는 내용이 없습니다. 위치표의 범위와 원문을 확인하세요.",
}


def _file_summary(item):
    result = {"root": item.entry.root, "path": None if suspect_text(item.entry.path) else item.entry.path,
              "finding": item.finding}
    if item.sections:
        result["sections"] = {"count": item.sections.count, "ranges": item.sections.ranges,
                              "candidates": item.sections.candidates}
    return result


def _reference_summary(by_scope, *, summary):
    features = [roles for name, roles in by_scope.items() if name != "common"]
    result = {"features": len(features),
              "unresolved_requirements": sum(Role.REQUIREMENTS not in roles for roles in features),
              "unresolved_contracts": sum(Role.CONTRACT not in roles for roles in features)}
    if not summary:
        result["by_scope"] = [{"scope": _display_name(name), "roles": sorted(roles)}
                              for name, roles in sorted(by_scope.items()) if roles or name != "common"]
    return result


def _inspection(args, inventory, checks, unavailable, analysis):
    findings = Counter(item.finding for item in checks.files if item.finding)
    history = checks.history
    result = {"operation": "wiki.reconstruct", "stage": "inspect", "notice": _NOTICE,
              "checked": {name: sum(item.entry.root == name and item.observation is not None
                                    for item in checks.files) for name in ("code", "wiki")},
              "excluded": sum(entry.status == SourceStatus.EXCLUDED and entry.reason != "git_conflict"
                              for entry in inventory.entries),
              "history": "not_selected"}
    if history is not None:
        result["history"] = {"limit": args.history, "commits": len(history.commits), "blobs": history.blobs,
                             "more": history.more, "shallow": history.shallow, "has_head": inventory.head is not None,
                             "findings": dict(Counter(history.findings))}
        if not args.summary:
            result["history"]["revisions"] = history.commits
        findings.update(history.findings)
    if any(item.sections for item in checks.files):
        result["sections"] = sum(item.sections.count for item in checks.files if item.sections)
    if not args.summary:
        result["files"] = [_file_summary(item) for item in checks.files]
    result["findings"] = dict(findings)
    result["guidance"] = [_GUIDANCE[reason] for reason in findings]
    if unavailable:
        result["guidance"].append("위치표에서 확인할 수 없는 문서가 있습니다. 연결과 제외 범위를 확인하세요.")
    if history and (history.more or history.shallow):
        result["guidance"].append("조회 한도나 얕은 복제로 확인하지 못한 이력이 있습니다. 필요한 범위를 확인하세요.")
    if analysis is not None:
        result.update(stage="plan", analysis=analysis, tokens="unknown",
                      bytes=sum(item.entry.size for item in checks.files if item.observation is not None),
                      conditions="현재 Codex 설정과 권한을 유지합니다. 분석은 별도 동의가 필요합니다. "
                                 "요구사항 후보를 먼저 검토하고 후속 문서는 단계별로 확인합니다. "
                                 "문서 목표와 착수 한도는 AI 호출 수나 토큰 예산이 아닙니다.")
        if not args.summary:
            result.update(scope=[_display_path(value) for value in inventory.includes],
                          exclude=[_display_path(value) for value in inventory.excludes],
                          wiki_exclude=[_display_path(value) for value in inventory.wiki_excludes])
        if not any(item.entry.root == "code" and item.selected_bytes for item in checks.files):
            result["guidance"].append("확인한 코드 자료가 없습니다. --scope와 제외 조건을 확인하세요. 없는 근거를 생성하지 않습니다.")
        if not result["guidance"]:
            result["current_input"] = {"bytes": sum(item.selected_bytes for item in checks.files),
                                       "excerpts": sum(item.excerpts for item in checks.files)}
    pending = bool(result["guidance"])
    result["status"] = "needs_input" if pending else "checked"
    result["message"] = ("보류한 자료가 있습니다. " if pending else "") + "로컬 점검만 수행했습니다. AI 분석과 저장은 시작하지 않았습니다."
    return result, 3 if pending else 0


def _from_record(root, connection, args, *, session=None, analysis=None):
    store = session.store if session else AnalysisStore.open(root, connection)
    wiki = connection.wiki_root
    with protected_root(root), protected_root(wiki):
        key = workspace_key(store, directory_identity(root), directory_identity(wiki))
        tasks = store.reviews(key, args.review_id, pending_only=bool(args.resume and not args.commit_notes))
    if args.review_id is None:
        # 1건이어도 조회를 저장 동의나 사용자의 답변으로 취급하지 않는다.
        records = [{"id": task.record.id, "recheck_of": task.record.recheck_of,
                    "features": task.scope.features, "scope": task.scope.includes,
                    "documents": task.scope.documents, "remaining": task.remaining,
                    "write_pending": task.write_pending, "analysis_pending": task.analysis_pending,
                    **({"first_pending": True} if not task.record.received else {})}
                   for task in tasks]
        for row in records:
            if row["analysis_pending"] and (progress := store.progress(row["id"])):
                row["progress"] = progress.summary()
        return {"operation": "wiki.reconstruct", "stage": "resume", "status": "ready",
                "records": records, "message": (
                    "검토, 상세 후보 분석 또는 저장 확인이 남았습니다. 저장 중단은 --draft 번호로, "
                    "검토는 --resume 번호로 이어가세요." if records else
                    "현재 연결에 재개할 검토 항목이 없습니다. 범위를 저장하지 않은 기록은 원래 조건으로 "
                    "--review를 사용하세요. 상세 문서 완료 여부는 별도입니다.")}, 0
    if not tasks:
        if args.review:
            raise Problem("review_not_found", "현재 연결에서 번호로 열 수 있는 후보가 없습니다. "
                          "기록 번호를 확인하거나 원래 --scope와 제외·기능·문서 조건으로 --review를 실행하세요. "
                          "새 분석은 시작하지 않았습니다.", 3)
        if args.draft:
            raise Problem("draft_not_found", "현재 연결에서 이 검토 기록을 찾지 못했습니다. 원래 범위와 "
                          "--review로 분석 번호를 확인하세요.", 3)
        raise Problem("resume_not_found", "현재 연결에서 이 번호로 재개할 검토가 없습니다. "
                      "--resume으로 미검토·보류와 남은 세부 질문을 확인하세요. 새 분석은 시작하지 않았습니다.", 3)
    task, = tasks
    scope = task.scope
    if args.pause:
        store.pause(task.record.id)
        return {"operation": "wiki.reconstruct", "stage": "resume", "status": "pause_requested",
                "records": [], "message": "현재 묶음의 응답을 확인한 뒤 다음 묶음 전에 멈춥니다."}, 0
    selected = copy(args)
    selected.feature, selected.document = scope.features, scope.documents
    selected.scope = scope.includes
    selected.exclude = scope.excludes + tuple(str(wiki / name) for name in scope.wiki_excludes)
    selected.max_documents = scope.max_documents
    selected.change_limit = scope.change_limit
    if args.resume and not args.commit_notes and task.remaining and not args.json and sys.stdin.isatty():
        selected.edit = True
    pending = ()
    if args.draft and args.apply:
        # 수정 전 사본은 만든 계정만 다시 열 수 있다. 별도 실행 계정에 저장을 맡기지 않는다.
        if profile_mismatch():
            return reconstruction_plan.user_context_required(args, Problem(
                "wiki_save_profile_mismatch", "현재 Windows 실행 계정으로 저장하면 원래 계정에서 "
                "수정 전 사본을 열 수 없어 저장을 시작하지 않았습니다.", 3))
        path = root / ".oneploom/state/state.db"
        with protected_root(root), transaction(path, db_id=store.db_id, schema_version=SCHEMA_VERSION) as db:
            pending = pending_copies(db, "wiki")
    result, code = _collect(root, connection, selected, store=store, pending=task, analysis=analysis, session=session)
    if pending and code == 0:
        with protected_root(root):
            retained = retry_copies(root, store.db_id, pending)
        if retained:
            result["cleanup_reasons"] = retained
            if result.get("cleanup") != "pending":
                result.update(cleanup="pending", message=result["message"] + " 이전 작업 사본은 다음 문서 저장 때 다시 확인합니다.")
    return result, code


def run(root, args):
    if args.commit_notes and not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise Problem("terminal_required", "커밋 설명은 직접 연 로컬 터미널에서만 선택하세요. 출력 리디렉션은 지원하지 않습니다.", 3)
    if not args.commit_notes and (args.resume or args.draft or args.review):
        connection = load_connection(root)
        try:
            if args.review and args.scope:
                return _collect(root, connection, args, store=None)
            return _from_record(root, connection, args)
        except Problem as error:
            if error.reason != "wiki_backup_access_denied" or not profile_mismatch():
                raise
            return reconstruction_plan.user_context_required(args, error)
    selecting = args.plan or args.analyze or args.commit_notes
    if not (args.models or args.preview or args.choices or args.inspect or args.set_chat_model or selecting):
        return {"operation": "wiki.reconstruct", "stage": "guide", "status": "ready",
                "message": "WIKI 복원 준비 · 조회만 하며 AI 분석이나 저장을 시작하지 않습니다.",
                "examples": ["--preview --summary", "--preview --scope src --exclude src/private",
                             "--choices", "--choices --feature 이름", "--inspect --scope src", "--models",
                             "--plan --scope src --max-documents 1", "--scope src", "--requirements --scope src",
                             "--review --scope src",
                             "--resume", "--draft 1"],
                "notice": _NOTICE}, 0
    connection = load_connection(root)
    analysis = None
    store = None
    chat = None
    if args.models or args.set_chat_model or selecting:
        options = parse_options(args.forwarded, root=root, wiki_root=connection.wiki_root, cwd=Path.cwd())
        if selecting or args.chat:
            reconstruction_plan.check_lookup_options(args.forwarded, options)
        installation = discover_codex(explicit_path=args.codex, saved_path=connection.codex_path)
        try:
            catalog = read_model_catalog(installation, root, options, defaults=selecting, chat=args.chat)
        except Problem as error:
            if error.reason == "codex_user_context_required":
                return reconstruction_plan.user_context_required(args, error)
            if error.reason == "codex_query_failed":
                return reconstruction_plan.lookup_failed(options)
            raise
        if args.chat:
            store = AnalysisStore.open(root, connection)
            chat = store.chat(catalog.context.thread_key)
        if args.models and not chat:
            return {"operation": "wiki.reconstruct", "stage": "models", "status": "ready",
                    "message": "현재 Codex 모델 목록을 조회했습니다. AI 분석은 시작하지 않았습니다.",
                    "catalog": catalog.public(), "quality": "not_verified"}, 0
        if args.models:
            return reconstruction_plan.chat_models(catalog, args, chat)
        analysis, needed = reconstruction_plan.choose_analysis(catalog, args, chat)
        if needed:
            return {"operation": "wiki.reconstruct", "stage": "plan", "status": "needs_input",
                    "notice": _NOTICE, **needed}, 3
        if load_connection(root) != connection:
            raise Problem("connection_changed", "모델 선택 중 WIKI 또는 Codex 연결이 바뀌었습니다. 현재 연결을 확인하고 다시 선택하세요.", 3)
        if args.set_chat_model:
            store.set_chat_model(chat, analysis)
            return {"operation": "wiki.reconstruct", "stage": "chat_model", "status": "ready",
                    "analysis": analysis, "message": "이 대화의 복원 기본값만 변경했습니다. "
                    "일반 Codex 설정은 그대로이며 분석은 시작하지 않았습니다."}, 0
    if args.preview and args.feature and not args.scope:
        raise Problem("feature_scope_required", "기능 이름만으로 코드 범위를 넓히지 않습니다. "
                      "--choices --feature 이름으로 후보를 확인하고 --scope에 경로를 지정하세요.", 3)
    session = None
    if args.analyze or args.commit_notes:
        store = store or AnalysisStore.open(root, connection)
        session = requirements.AnalysisSession(installation, options, catalog.context, store, chat)
    if args.commit_notes:
        return _from_record(root, connection, args, session=session, analysis=analysis)
    return _collect(root, connection, args, store=store, analysis=analysis, session=session)


def _previous_documents(store, inventory, args, pending):
    if pending:
        if not pending.record.received:
            return {}, None
        return document_history(store, pending.record, draft=args.draft)
    scope = ReviewScope.capture(store, inventory, args)
    if scope:
        for task in store.reviews(scope["workspace"], args.review_id, pending_only=False):
            if task.scope.features == scope["features"] and task.scope.documents == scope["documents"]:
                task.scope.check(inventory)
                args.change_limit = task.scope.change_limit
                return document_history(store, task.record)
    return {}, None


def _review_history_limit(store, inventory, args):
    """번호 없는 조회에서도 저장한 이력 선택을 복원한다. 다른 선택을 임의로 합치지 않는다."""
    scope = ReviewScope.capture(store, inventory, args)
    if not scope:
        return None
    options = store.history_options(ReviewScope(**scope))
    if len(options) > 1:
        numbers = ", ".join(str(number) for group in options.values() for number in group)
        raise Problem("review_history_choice", f"이력 범위가 서로 다른 기록이 있습니다({numbers}). "
                      "oneploom reconstruct --review 뒤에 기록 번호 하나를 지정하세요.", 3)
    return next(iter(options), None)


def _change_summary(changes, *, compact=False):
    result = changes.summary()
    result["scope"] = "현재 경로의 Git 이력만 확인합니다. 파일을 옮기거나 이름을 바꾸기 전의 경로는 따라가지 않습니다."
    if compact:
        result["commits"] = len(result["commits"])
    guidance = []
    if changes.more:
        guidance.append(f"최근 {changes.limit}개 밖의 변경은 제외했습니다. 이전 이력도 필요하면 --history 제한을 늘리거나 빼세요.")
    if changes.shallow:
        guidance.append("얕은 복제입니다. 더 오래된 변경이 필요하면 로컬 Git 이력을 확인하세요.")
    guidance.extend(_GUIDANCE[reason] for reason in result["findings"])
    if guidance:
        result["action"] = " ".join(guidance)
    return result


def _collect(root, connection, args, *, store, analysis=None, session=None, pending=None):
    selecting = args.plan or args.analyze
    collecting = args.analyze or args.review is not None or pending is not None
    wiki = connection.wiki_root
    originals, interrupted = {}, None
    with protected_root(root), protected_root(wiki):
        inventory = collect_sources(root, wiki, cwd=root if pending else Path.cwd(),
                                    includes=args.scope or (), excludes=args.exclude or ())
        if pending:
            pending.scope.check(inventory)
        choices = None
        # 전체 복원도 기존 문서의 역할과 하위 위치표를 확인한다. 미등록 원문은 선택 범위에서 빼지 않는다.
        whole_wiki = not (args.feature or args.document)
        if args.choices or not whole_wiki or (selecting or collecting) and any(
                e.root == "wiki" and e.path.casefold() == MAP_PATH and e.status == SourceStatus.AVAILABLE
                for e in inventory.entries):
            choices = document_choices(wiki, inventory, args.feature or ())
        if args.choices:
            return _choices(choices, args.feature)
        selected = select_documents(choices, args.document or ()) if choices else ()
        if args.inspect or selecting or collecting:
            documents = (selected or choices.documents) if choices else None
            materials = Materials(maps=choices.maps if choices else frozenset()) if collecting else None
            if args.review and args.review_id is None and inventory.head:
                store = store or AnalysisStore.open(root, connection)
                args.change_limit = _review_history_limit(store, inventory, args)
            if args.recheck:
                # 상세 복원의 요구사항을 재검토할 때 원래 기록의 범위만 로컬에서 대조한다.
                key = workspace_key(store, inventory.project_identity, inventory.wiki_identity)
                tasks = store.reviews(key, args.recheck, pending_only=False)
                if tasks:
                    args.change_limit = tasks[0].scope.change_limit
            if pending or args.review is not None and args.review_id is not None:
                store = store or AnalysisStore.open(root, connection)
                originals, interrupted = _previous_documents(store, inventory, args, pending)
                if isinstance(interrupted, InterruptedAmendment):
                    completion = drafts.check_interruption(args, store, pending, interrupted,
                                                          choices or document_choices(wiki, inventory, ()))
                    if completion:
                        return completion
            checks = inspect_inputs(root, wiki, inventory, documents=documents,
                                    history_limit=args.history if args.inspect else None,
                                    prepare=selecting or collecting, collect=materials.add if materials else None,
                                    originals=originals, include_unregistered=whole_wiki)
            if choices and document_choices(wiki, inventory, args.feature or ()) != choices:
                raise Problem("source_changed", "점검 도중 문서 선택지가 바뀌었습니다. --choices로 다시 확인하세요.", 3)
            result, code = _inspection(args, inventory, checks, choices.unavailable if choices else 0, analysis)
            changes = None
            if not code and args.change_limit and (not selected or any(
                    ref.role != Role.REQUIREMENTS for doc in selected for ref in doc.references)):
                changes = collect_changes(root, inventory, checks, args.change_limit,
                                          materials.size if materials else sum(f.selected_bytes for f in checks.files))
                if changes and not args.recheck:
                    result["changes"] = _change_summary(changes, compact=args.summary)
                if args.plan and args.history:
                    commits = result.get("changes", {}).get("commits", [])
                    result["history"] = {"limit": args.history, "commits": len(commits) if isinstance(commits, list) else commits}
            if choices:
                roles = checked_roles(documents, checks, args.feature or ())
                result["wiki_references"] = _reference_summary(roles, summary=args.summary)
        else:
            result, code = _preview(inventory, summary=args.summary), 0
    if selecting or collecting or args.feature or args.document or args.max_documents:
        result["targets"] = _targets(args, choices, selected)
    if collecting and code == 0:
        inputs = requirements.Inputs(inventory, checks, choices, materials, len(originals), changes)
        store = store or AnalysisStore.open(root, connection)
        if args.review is not None or pending:
            response, code = requirements.reopen(connection, args, result, inputs, store, pending=pending)
            if args.commit_notes and code == 0:
                added = commit_notes.run(args, connection, session, analysis, inputs, pending, response)
                message = added["message"]
                response, code = requirements.reopen(connection, args, result, inputs, store, pending=pending)
                response["message"] = message
            if args.draft and code == 0:
                handler = document_drafts if "details" in response else drafts
                draft, code = handler.run(connection, args, store, inputs, pending, response, originals, interrupted)
                # 범위 밖의 연결은 로컬 검토 기록에서만 보여 주고 저장할 본문과 분리한다.
                outside = sum(check["role"] == SourceRole.OUTSIDE_SCOPE for check in response["review"]["source_checks"])
                if outside:
                    draft["outside_scope"] = {"count": outside, "review": f"oneploom reconstruct --review {pending.record.id}"}
                draft["completion"] = assess(response, change=draft, history=result.get("changes"))
                return draft, code
        else:
            response, code = requirements.run(connection, args, result, inputs, session)
        if response["stage"] == "requirements":
            response["targets"] = result["targets"]
            response["completion"] = assess(response, history=result.get("changes"))
            if changes and not args.recheck:
                response["changes"] = result["changes"]
        return response, code
    if not args.summary and not (args.inspect or selecting or collecting):
        result.update(project_root=str(root), wiki_root=str(connection.wiki_root))
    return result, code


def _print_documents(documents):
    for number, item in enumerate(documents, 1):
        labels = [f"{ref['scope']} / {ref['role']}" + (f" / {ref['section']}" if ref["section"] else "")
                  + (" (참고용)" if ref.get("read_only") else "")
                  for ref in item["references"]]
        print(f"  {number}. {item['path']} ({', '.join(labels)})")


def _print_targets(result):
    targets = result["targets"]
    goal = f"선택 문서 {targets['selected_count']}개" if targets["selected_count"] else "범위 내 핵심 문서 전체"
    print(f"요구사항 검토 후 목표: {goal}")
    _print_documents(targets.get("documents", []))
    if targets["max_documents"]:
        print(f"이번 착수 한도: {targets['max_documents']}개 문서 (AI 호출 수나 토큰 상한과 다름)")
    elif result["stage"] == "plan":
        print("이번 착수 한도: 별도 문서 수 제한 없음")
    if targets["unavailable"]:
        print(f"확인하지 못한 문서: {targets['unavailable']}개")


def _print_completion(outcome):
    label = {"incomplete": "미처리 있음", "needs_review": "확인 필요", "limited": "복원 근거 부족",
             "draft": "변경안 확인", "candidate": "후보 준비", "complete": "요청 범위 완료"}
    scope = "요구사항만" if outcome["scope"] == "requirements" else f"상세 문서 {outcome['analyzed_documents']}개 분석"
    print(f"복원 범위 · {scope} · {label[outcome['status']]}")
    if outcome["insufficient_targets"]:
        print("현재 분석 자료로 복원할 수 없는 대상 번호:", *outcome["insufficient_targets"])
    if outcome["status"] not in ("draft", "candidate"):
        print(outcome["action"])


def print_result(result):
    if result.get("required") == "user_context":
        return
    if result["stage"] in ("document_draft", "requirement_draft"):
        handler = document_drafts if result["stage"] == "document_draft" else drafts
        handler.display(result)
        if "completion" in result:
            _print_completion(result["completion"])
        if outside := result.get("outside_scope"):
            print(f"이번 복원 범위 밖의 연결 {outside['count']}건 · 확인하려면 {outside['review']}")
        return
    if result["stage"] == "resume":
        for record in result["records"]:
            label = ", ".join(record["features"] or record["scope"])
            print(f"  기록 {record['id']} · {label} · 답변 대기 {len(record['remaining'])}개 항목")
            if progress := record.get("progress"):
                state = "응답 미확인" if progress["pending"] else "나머지 진행 가능"
                print(f"    묶음 {progress['received']}/{progress['total']} · {state} · "
                      f"oneploom reconstruct --resume {record['id']}")
            elif record.get("first_pending"):
                print(f"    최초 응답 미확인 · oneploom reconstruct --resume {record['id']}")
            elif record["analysis_pending"]:
                print(f"    상세 분석이 남았습니다. 상태 확인 · oneploom reconstruct --review {record['id']}")
            if record["write_pending"]:
                print(f"    먼저 저장 상태 확인 · oneploom reconstruct --draft {record['id']}")
            elif record["remaining"]:
                print(f"    질문 보기와 답변 · oneploom reconstruct --resume {record['id']}")
        return
    if result["stage"] == "analysis_rejected":
        return  # CLI가 이미 사유와 사용량, 재개 방법을 출력했다.
    if result["stage"] == "reviews":
        for field, title in (("scope", "코드"), ("features", "기능"), ("documents", "문서"),
                             ("excludes", "제외"), ("wiki_excludes", "WIKI 제외")):
            if result.get(field):
                print(f"  {title} · {', '.join(result[field])}")
        if result.get("max_documents"):
            print(f"  문서 착수 한도 · {result['max_documents']}")
        if "history" in result:
            print(f"  이력 · {result['history'] or '사용하지 않음'}")
        for entry in result["records"]:
            effort = entry["effort"] or "강도 선택 없음"
            status = "후보 있음" if entry["received"] else "응답 미확인"
            label = f" · 기록 {entry['recheck_of']}의 추가 검토" if entry["recheck_of"] else ""
            print(f"  {entry['id']}. {entry['name']} ({entry['model_id']}, {effort}) · {status} · 시도 {entry['attempts']}회{label}")
        return
    if result["stage"] == "analysis_consent":
        requirements.display_consent(result)
        if result.get("chat_hooks"):
            print(result["hook_review"])
            for label in result["chat_hooks"]:
                print(f"  {label}")
        return
    if result["stage"] == "requirements":
        _print_targets(result)
        requirements.print_review(result)
        _print_completion(result["completion"])
        return
    if result["stage"] == "guide":
        for example in result["examples"]:
            print(f"  oneploom reconstruct {example}")
        print(result["notice"])
        return
    if result["stage"] == "choices":
        print("등록 기능: " + (", ".join(result["features"]) or "없음"))
        if result["code_hints"]:
            print("이름이 일치하는 경로 후보 (프로젝트 기준): " + ", ".join(result["code_hints"]))
        _print_documents(result["documents"])
        print(f"확인하지 못한 문서: {result['unavailable']}개")
        print(result["notice"])
        return
    if result["stage"] == "models":
        if "catalog" in result:
            reconstruction_plan.print_catalog(result["catalog"])
        return
    if result["stage"] == "plan":
        reconstruction_plan.print_plan(result)
        if "required" in result:
            return
    if result["stage"] in ("inspect", "plan"):
        print(f"본문 점검 통과: 코드 {result['checked']['code']}개, WIKI {result['checked']['wiki']}개. 목록 제외 {result['excluded']}건")
        if result.get("sections"):
            print(f"위치표와 대조한 선택 절: {result['sections']}개")
        if "wiki_references" in result:
            refs = result["wiki_references"]
            for item in refs.get("by_scope", ()):
                print(f"  {item['scope']} / {', '.join(item['roles']) or '직접 연결 미확인'}")
            if refs["unresolved_requirements"] or refs["unresolved_contracts"]:
                print(f"이번 범위에서 직접 연결이 확인되지 않은 기능: 요구사항 {refs['unresolved_requirements']}개, "
                      f"계약 {refs['unresolved_contracts']}개. 필요한 경우 공통 원문과 코드를 대조하세요.")
        for item in result.get("files", ()):
            if item["finding"]:
                print(f"  {item['root']} / {item['path'] or '(경로 생략)'} ({item['finding']})")
            sections = item.get("sections")
            if sections and sections["candidates"]:
                print("    중복 제목 후보 줄: " + ", ".join(map(str, sections["candidates"])))
            if sections and sections["ranges"]:
                spans = ", ".join(f"{start}~{end}" for start, end in sections["ranges"])
                print(f"  WIKI / {item['path']} (선택 구간: {spans}줄)")
        history = result["history"]
        if isinstance(history, dict):
            print(f"현재 코드 경로의 로컬 이력: 커밋 {history['commits']}개, 변경 전후 파일 버전 {history['blobs']}개")
            if not history["has_head"]:
                print("현재 브랜치에 첫 커밋이 없습니다.")
        for tip in result["guidance"]:
            print(tip)
    elif "counts" in result:
        for root, title in (("code", "코드"), ("wiki", "WIKI")):
            counts = result["counts"][root]
            print(f"{title}: 후보 {counts[SourceStatus.AVAILABLE]}개, 제외 {counts[SourceStatus.EXCLUDED]}건, "
                  f"누락 {counts[SourceStatus.MISSING]}건, 접근 실패 {counts[SourceStatus.UNREADABLE]}건")
    else:
        inventory = result["inventory"]
        print(f"프로젝트: {result['project_root']}\nWIKI: {result['wiki_root']}")
        print("코드 범위: " + ", ".join(inventory["includes"]))
        for item in inventory["entries"]:
            reason = f" ({item['reason']})" if item["reason"] else ""
            print(f"  [{item['status']}] {item['root']}/{item['path']}{reason}")
    if result["stage"] == "preview":
        print(f"자료 후보: {result['files']}개, {result['bytes']:,} bytes. 예상 토큰 수는 아직 알 수 없습니다.")
    if "targets" in result:
        _print_targets(result)
    print(result["notice"])
