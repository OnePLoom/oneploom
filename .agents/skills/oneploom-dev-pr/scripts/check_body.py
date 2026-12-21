"""공개 PR 양식과 Git의 전체 변경을 읽기 전용으로 대조한다."""
import argparse
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

CODE_TABLE = "| 검토 순서 | 바로 가기 |"
WIKI_TABLE = "| 확인할 결정 | 요구·결정과 대안 | 적용 기준과 검증 위치 |"
REQUIREMENTS = "| 순서 | 요구사항 | 상세 번호 | 구현과 검사 |"
COMMITS = "| 순서 | 커밋 | 변경 내용 |"
FILES = "| 역할 | 변경 파일 |"


def _git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.PIPE).decode("utf-8")


def _files(root, start, head):
    # A deletion links to its last snapshot in the comparison base.
    changes = _git(root, "diff", "--no-ext-diff", "--no-textconv", "--find-renames", "--name-status", "-z", start, head)
    fields = iter(changes.split("\0")[:-1])
    for status in fields:
        path = next(fields)
        if status.startswith("R"):
            path = next(fields)
        yield (start if status == "D" else head), path


def _sections(text):
    return re.findall(r"^#{2,3} .+$", text.replace("\r\n", "\n"), re.M)


def _links(text):
    return re.findall(r"\]\(([^)\s]+)\)", text)


def _file_link(repo, url):
    prefix = repo + "/blob/"
    if not url.startswith(prefix):
        raise ValueError("실제 대상 저장소의 파일 링크를 사용하세요.")
    rev, _, path = url.removeprefix(prefix).partition("/")
    return rev, unquote(path.split("#", 1)[0])


def _compare(label, expected, actual):
    missing = expected - set(actual)
    extra = set(actual) - expected
    if missing or extra or len(set(actual)) != len(actual):
        counts = f"누락 {len(missing)}, 추가 {len(extra)}, 중복 {len(actual) - len(set(actual))}"
        raise ValueError(f"{label} 대조 실패 ({counts}).")


def check(root, base, head, body):
    if not all(re.fullmatch("[0-9a-f]{40}", ref) for ref in (base, head)):
        raise ValueError("확인한 base와 head 전체 SHA를 지정하세요.")
    template = _git(root, "show", f"{base}:.github/pull_request_template.md").replace("\r\n", "\n")
    role = re.findall(r"^- \[x\] (Code|Wiki)$", template, re.M)
    if role not in (["Code"], ["Wiki"]) or _sections(body) != _sections(template):
        raise ValueError("대상 저장소의 공개 양식과 제목 순서를 확인하세요.")
    if re.findall(r"^- \[[ x]\] (?:Code|Wiki)$", body, re.M) != re.findall(
        r"^- \[[ x]\] (?:Code|Wiki)$", template, re.M
    ):
        raise ValueError("Part가 저장소 역할과 다릅니다.")
    for marker in ("<!-- oneploom:links:start -->", "<!-- oneploom:links:end -->"):
        if body.count(marker) != 1:
            raise ValueError("이슈와 상대 PR의 연결 표식을 확인하세요.")
    links = body.split("<!-- oneploom:links:start -->")[1]
    if "<!-- oneploom:links:end -->" not in links or not links.split("<!-- oneploom:links:end -->")[0].strip():
        raise ValueError("연결 표식의 순서와 내용을 확인하세요.")
    details, refs = body.split("### 3. ", 1)
    if not re.search(r"^\*\*1\. .+\*\*$", details, re.M):
        raise ValueError("작업별 상세 설명이 없습니다.")
    wiki = role == ["Wiki"]
    repo = "https://github.com/OnePLoom/" + ("oneploom-wiki" if wiki else "oneploom")
    refs = refs.split("\n## ", 1)[0]
    primary = refs.split("<details>", 1)[0]
    header = WIKI_TABLE if wiki else CODE_TABLE
    if header not in primary or not _links(primary):
        raise ValueError("참조 항목에 검토 순서와 직접 링크 표가 필요합니다.")
    rows = [row for row in primary.split(header, 1)[1].splitlines() if row.strip().startswith("|")]
    if len(rows) < 2 or any(not _links(row) for row in rows[1:]):
        raise ValueError("펼친 표의 각 행에서 검토할 파일로 직접 연결하세요.")
    folds = re.findall(r"<details>\s*<summary>[^<]+</summary>\s*(.*?)</details>", refs, re.S)
    tables = [next((line for line in table.splitlines() if line.startswith("|")), "") for table in folds]
    expected = [COMMITS, FILES] if wiki else [REQUIREMENTS, COMMITS, FILES]
    if tables != expected and (wiki or tables != expected + [FILES]):
        raise ValueError("요구사항·커밋·역할별 파일 표의 구성과 순서를 확인하세요.")
    if any(not _links(table) for table in folds):
        raise ValueError("접이식 표에서 실제 검토 경로를 연결하세요.")
    start = _git(root, "merge-base", base, head).strip()
    commits = set(_git(root, "rev-list", f"{base}..{head}").splitlines())
    files = set(_files(root, start, head))
    if not commits or not files:
        raise ValueError("제출할 커밋과 최종 변경이 필요합니다.")
    direct = _links(primary if wiki else primary + folds[0])
    if any(not url.startswith(repo + "/blob/") for url in direct):
        raise ValueError("검토 표에서 해당 저장소의 코드 또는 문서로 연결하세요.")
    for url in set(_links(body)):
        if not url.startswith(repo + "/blob/"):
            continue
        rev, path = _file_link(repo, url)
        if (rev, path) in files:
            continue
        if rev != head or any(part in ("", ".", "..") for part in path.split("/")) or "\0" in path:
            raise ValueError("파일 경로나 참조 SHA를 확인하세요.")
        # 변경 밖의 근거 파일은 링크에 적힌 경로만 조회한다.
        entry = _git(root, "--literal-pathspecs", "ls-tree", "--full-tree", "-z", head, "--", path)
        metadata, _, name = entry.partition("\t")
        if " tree " in metadata or name != path + "\0":
            raise ValueError("파일 경로나 참조 SHA를 확인하세요.")
    prefix = repo + "/commit/"
    urls = _links(folds[tables.index(COMMITS)])
    if any(not url.startswith(prefix) for url in urls):
        raise ValueError("대상 저장소의 커밋 링크를 사용하세요.")
    commit_links = [url.removeprefix(prefix) for url in urls]
    file_links = [_file_link(repo, url) for table in folds[tables.index(FILES):] for url in _links(table)]
    _compare("커밋", commits, commit_links)
    _compare("변경 파일", files, file_links)
    return f"{role[0]} 커밋 {len(commits)}개, 변경 파일 {len(files)}개 일치"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("base")
    parser.add_argument("head")
    parser.add_argument("body", help="UTF-8 Markdown file or - for stdin")
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read() if args.body == "-" else Path(args.body).read_bytes()
        print(check(args.root, args.base, args.head, raw.decode("utf-8-sig").replace("\r\n", "\n")))
    except (OSError, UnicodeError, subprocess.CalledProcessError):
        parser.exit(1, "지정한 양식, 비교 기준과 본문을 읽을 수 있는지 확인하세요.\n")
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
