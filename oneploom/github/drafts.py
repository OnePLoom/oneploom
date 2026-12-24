"""요청 범위와 저장소의 실제 양식을 확인하고 공개할 본문만 준비한다."""

from itertools import batched
import re
from urllib.parse import unquote

from ..commands.inputs import read_json
from ..errors import Problem
from ..projects.git import GitQuery
from ..projects.loading import load_connection
from . import branches, client


def read_request(source, stream):
    try:
        request = read_json(source, stream)
        if not isinstance(request, dict) or set(request) - {"issue", "resume"} != {"code", "wiki"}:
            raise ValueError
        for role, item in request.items():
            if role == "resume":
                if (type(item) is not int or not 0 < item < 2**63 or "issue" in request
                        or (request["code"] == "unchanged") == (request["wiki"] == "unchanged")):
                    raise Problem("pr_resume_input", "기존 작업 번호와 남은 한쪽만 지정하세요. 다른 쪽은 unchanged로 "
                                  "두고 이슈는 기존 연결을 사용하세요.", 2)
                continue
            if role == "issue":
                if (not isinstance(item, dict) or set(item) != {"role", "number", "repo"}
                        or item["role"] not in ("code", "wiki") or not isinstance(item["repo"], str)
                        or type(item["number"]) is not int or not 0 < item["number"] < 2**31):
                    raise ValueError
                continue
            if role == "wiki" and item in ("same", "local", "unchanged"):
                continue
            if role == "code" and item == "unchanged" and isinstance(request["wiki"], dict):
                continue
            if (not isinstance(item, dict) or not {"repo", "base", "title"} <= item.keys()
                    or item.keys() - {"repo", "base", "title", "body", "template"}
                    or any(not isinstance(v, str) or "\0" in v for v in item.values())
                    or not item["repo"].strip() or not item["base"].strip()
                    or not item["title"].strip() or len(item["title"]) > 256
                    or len(item.get("body", "")) > 65000 or len(item["title"].splitlines()) != 1):
                raise ValueError
        return request
    except (OSError, ValueError, UnicodeError, RecursionError) as error:
        raise Problem("pr_input", "코드와 WIKI의 범위 및 각 repo, base, title을 확인하세요. "
                      "별도 WIKI를 제출하지 않으면 same, local 또는 unchanged를 지정하세요.", 2) from error


def draft(item, repo):
    templates = [t for t in repo["pullRequestTemplates"] or [] if (t["body"] or "").strip()]
    if "template" in item:
        templates = [t for t in templates if t["filename"] == item["template"]]
        if len(templates) != 1:
            raise Problem("pr_template_unknown", "선택한 양식을 찾지 못했습니다. 대상의 기본 브랜치를 확인하세요.", 3)
    body = item.get("body", "")
    if len(templates) > 1 or (templates and (not body.strip() or body.strip() == templates[0]["body"].strip())):
        raise Problem("pr_template_required", "적용할 PR 양식과 항목을 확인해 본문을 채우세요. "
                      "여러 양식이 있으면 template으로 파일 이름을 지정하세요.", 3)
    if not body.strip():
        body = f"## 변경 목적\n\n{item['title']}\n\n## 검증 결과\n\n미확인"
    return {"title": item["title"], "body": body}


_SENSITIVE = re.compile(r"(?i)(?:file:/{2}|(?<!\w)[a-z]:[\\/]|/(?:home|users|mnt)/|\.oneploom[\\/]|"
                        r"\b(?:github_pat_|gh[pousr]_)[a-z0-9_]{12,}|-----BEGIN [\w ]*PRIVATE KEY-----|"
                        r"https?://[^\s/]+@|\b(?:password|access_token|api_key)\s*[:=]\s*\S+)")


_COMMIT = re.compile(r"\b[a-f0-9]{7,40}\b", re.ASCII)
REVIEW = "제목과 본문만으로 비공개 작업을 알아볼 수 있거나 공개 여부가 불확실하면 게시하지 마세요."


def checked_text(draft):
    text = unquote(draft["title"] + "\n" + draft["body"]).casefold().replace("\\", "/")
    if _SENSITIVE.search(text):
        raise Problem("pr_sensitive", "제출할 내용에 로컬 경로나 비밀값 의심 항목이 있습니다. 제거한 뒤 다시 확인하세요.", 3)
    return text


def _matches_history(git, revisions):
    # 후보는 원격에 보내지 않는다. Windows 명령행 길이 안에서 전체·축약 ID를 함께 대조한다.
    return any(git.run("rev-parse", *("--disambiguate=" + rev for rev in group)).stdout
               for group in batched(revisions, 128))


def _references_private_target(text, target):
    # 짧은 이름만으로 문장의 의미를 정하지 않는다. 소유자나 대상이 붙은 참조를 대조한다.
    repo = target["repo"].casefold()
    name = re.escape(repo.split("/")[1])
    end = r"(?![a-z0-9_-]|\.[a-z0-9_-])"
    if re.search(r"(?<![a-z0-9_.-])" + re.escape(repo) + r"(?:\.git)?" + end, text):
        return True
    if re.search(r"(?<![a-z0-9_./-])" + name + r"(?:\.git|#\d+|@[a-f0-9]{7,40})" + end, text):
        return True
    commits = (target.get("sha", ""), target.get("base_sha", ""))
    return any(sha.startswith(short) for short in _COMMIT.findall(text) for sha in commits)


def _require_public(name, repo):
    if (not isinstance(repo, dict) or (repo.get("nameWithOwner") or "").casefold() != name.casefold()
            or repo.get("visibility") != "PUBLIC"):
        raise Problem("pr_private", "비공개 또는 로컬 전용 저장소의 참조를 제목과 본문에서 제거하세요. "
                      "저장소 사이의 연결은 로컬에 보관합니다.", 3)


def check_companion(root, role, name, draft, *, queries, local=False):
    """한 곳만 게시해도 연결된 다른 저장소의 참조를 그대로 내보내지 않는다."""
    text = checked_text(draft)
    revisions = set(_COMMIT.findall(text))
    try:
        directory = root if role == "wiki" else load_connection(root).wiki_root
        if role == "code" and branches.shares_root(root, directory):
            return
        git, peer = branches.checkout(directory)
    except Problem as error:
        rest = re.sub(re.escape(name.casefold()) + r"(?![\w.-])", "", text)
        if error.reason == "git_folder":
            revisions.clear()
        elif error.reason == "git_no_origin" and revisions:
            if _matches_history(GitQuery(directory), revisions):
                raise Problem("pr_private", "로컬 저장소의 커밋 참조를 제목과 본문에서 제거하세요.", 3) from error
            revisions.clear()
        if revisions or re.search(r"github\.com[/:][\w.-]+/[\w.-]+|[\w.-]+/[\w.-]+#\d+", rest):
            raise Problem("pr_peer_unknown", "연결된 저장소를 확인할 수 없습니다. 외부 참조를 제외하거나 "
                          "연결과 공개 범위를 먼저 확인하세요.", 3) from error
        return
    if peer.casefold() == name.casefold():
        return
    referenced = _references_private_target(text, {"repo": peer}) or _matches_history(git, revisions)
    if referenced:
        if local:
            _require_public(peer, None)
        queries["companion"] = client.RepositoryQuery(peer, "id nameWithOwner visibility", {}, _require_public)
    return peer.casefold()


def link_issue(targets, contents, issue):
    for role, content in contents.items():
        target = targets[role]
        if target["id"] == issue["repo_id"] or target["visibility"] == issue["visibility"] == "PUBLIC":
            if issue["url"] not in content["body"]:
                content["body"] += "\n\n관련 이슈 " + issue["url"]
        elif issue["visibility"] != "PUBLIC":
            text = checked_text(content)
            if _references_private_target(text, issue):
                raise Problem("pr_private", "다른 비공개 저장소의 이슈는 로컬에서만 연결하세요.", 3)


def check_pulls(root, targets, drafts, *, limited=()):
    for role, draft in drafts.items():
        text = checked_text(draft)
        if len(targets) > 1 and re.search(r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s*:?\s*(?:\S*#\d+|https?://)", text):
            raise Problem("pr_closing", "두 PR의 검토가 끝나기 전에 이슈가 닫힐 수 있습니다. 일반 참조를 사용하세요.", 3)
        for other, value in targets.items():
            if other == role or (other not in limited and value["visibility"] == "PUBLIC"):
                continue
            referenced = _references_private_target(text, value)
            if not referenced and (revisions := set(_COMMIT.findall(text))):
                directory = root if other == "code" else load_connection(root).wiki_root
                referenced = _matches_history(GitQuery(directory), revisions)
            if referenced:
                raise Problem("pr_private", "다른 저장소의 비공개 또는 로컬 전용 참조를 제목과 본문에서 제거하세요. "
                              "연결은 로컬에 보관합니다.", 3)
