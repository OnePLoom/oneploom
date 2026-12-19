"""Codex 대화에서 받은 원고의 보관 형식과 허용한 인용 위치를 확인한다."""

from dataclasses import dataclass
from hashlib import sha256
import json

from ..errors import Problem
from . import citations
from .mapping import Role
from .registration import REQUIREMENTS_PATH
from .requirements import object_schema
from .screening import Finding, check_content, suspect_text


def array(item):
    return {"type": "array", "items": item}


TEXT = {"type": "string"}
NUMBER = {"type": "integer"}
LOCATION = object_schema({"source": NUMBER, "line": NUMBER})
ROLES = (Role.REQUIREMENTS, Role.CONTRACT, Role.ARCHITECTURE, Role.DEVELOPMENT, Role.EVIDENCE,
         Role.DECISION, Role.DISCUSSION, Role.RUNBOOK)
COMMON_FILES = {Role.REQUIREMENTS: REQUIREMENTS_PATH, Role.ARCHITECTURE: "design/architecture.md",
                Role.CONTRACT: "contracts/README.md", Role.DEVELOPMENT: "development/README.md",
                Role.EVIDENCE: "verification/README.md", Role.DECISION: "decisions/README.md",
                Role.DISCUSSION: "discussions/README.md", Role.RUNBOOK: "runbooks/README.md"}
DETAIL_ROLES = (Role.ARCHITECTURE, Role.CONTRACT, Role.DEVELOPMENT, Role.EVIDENCE)
PAGE = object_schema({"source": NUMBER, "role": {"type": "string", "enum": list(ROLES)},
                      "detail_roles": array({"type": "string", "enum": list(DETAIL_ROLES)}),
                      "scope": TEXT, "parent": TEXT, "markdown": TEXT, "evidence": array(LOCATION)})
MANUSCRIPT = object_schema({"pages": array(PAGE), "questions": array(TEXT), "review": TEXT,
                            "review_evidence": array(LOCATION), "limitations": array(TEXT),
                            "outside": array(TEXT), "remaining": array(TEXT)})


def invalid():
    return Problem("invalid_manuscript", "Codex가 반환한 문서 형식, 인용 또는 허용 범위를 확인하지 못했습니다. "
                   "원문은 그대로입니다. 기록과 분석 범위를 확인하세요.", 3)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def fingerprint(value):
    return sha256(encode(value)).hexdigest()


def destinations(sources, scope, full):
    """기능이나 문서를 직접 고른 경우에만 그 선택으로 새 문서의 위치를 제한한다."""
    registered = {(r["scope"], r["role"]) for s in sources for r in s["references"]}
    locations = {}
    if not scope["documents"]:
        for name in scope["features"] or ["common"]:
            for role, path in COMMON_FILES.items():
                if (name, role) in registered or (role != Role.REQUIREMENTS and not full):
                    continue
                if name != "common":
                    if role == Role.REQUIREMENTS:
                        continue
                    path = path.rsplit("/", 1)[0] + "/" + name + ".md"
                locations.setdefault(name, {})[role] = path
    return locations


@dataclass(frozen=True)
class Edition:
    """검토를 마친 문서와 사용자가 대화에서 고친 판본. 별도 분석의 입력으로 쓰지 않는다."""

    candidate_hash: str
    revision: int
    manuscript: dict

    @property
    def reference(self):
        return fingerprint([self.candidate_hash, self.revision, self.manuscript])

    @property
    def remaining(self):
        return list(range(1, len(self.manuscript["questions"]) + 1))

    def values(self):
        return self.manuscript


def validate(value, sources=None):
    """전송과 저장의 형식, 실제로 전달한 좌표만 확인한다. 문장의 의미를 비교하지 않는다."""
    cited = {}

    def visit(item, spec, field=""):
        match spec["type"]:
            case "string":
                if not isinstance(item, str) or "enum" in spec and item not in spec["enum"]:
                    raise invalid()
                finding = check_content(item.encode())
                if finding == Finding.SENSITIVE:
                    # 여러 줄에 걸친 표처럼 한 줄로 특정할 수 없으면 항목만 알려 준다.
                    line = next((n for n, part in enumerate(item.splitlines(), 1) if suspect_text(part)), None)
                    where = f"{field} {line}줄" if line else field
                    raise Problem("sensitive_manuscript", f"원고의 {where}에 민감 정보가 의심돼 저장하지 않았습니다. "
                                  "항목 번호는 1부터 시작합니다. 값을 빼고 공개할 수 있는 내용만 적으세요.", 3)
                if finding or any(ord(c) < 32 and c not in "\r\n\t" for c in item):
                    raise invalid()
            case "integer":
                if type(item) is not int:
                    raise invalid()
            case "array":
                if not isinstance(item, list):
                    raise invalid()
                for n, child in enumerate(item, 1):
                    visit(child, spec["items"], f"{field}[{n}]")
            case "object":
                fields = spec["properties"]
                if not isinstance(item, dict) or item.keys() != fields.keys():
                    raise invalid()
                for key, child in fields.items():
                    visit(item[key], child, f"{field}.{key}" if field else key)
                if spec is LOCATION and sources is not None:
                    cited.setdefault(item["source"], {})[item["line"]] = field
                if spec is PAGE and (not item["markdown"].strip() or not item["evidence"]):
                    raise invalid()

    try:
        visit(value, MANUSCRIPT)
        # 인용한 줄만 대조한다. 비어 있어 번호를 표시하지 않은 줄과 발췌 사이의 공백은 근거가 아니다.
        for part in sources or ():
            if wanted := cited.get(part["source"]):
                for n, (label, _) in enumerate(citations.numbered_lines(part), part["first"]):
                    if label:
                        wanted.pop(n, None)
                    if not wanted:
                        break
        for missing in cited.values():
            if missing:
                location = next(iter(missing.values()))
                raise Problem("invalid_manuscript", f"원고의 {location}에서 지정한 줄을 찾을 수 없습니다. "
                              "항목 번호는 1부터 시작합니다. 같은 기록에서 근거가 있는 줄을 다시 확인하세요.", 3)
        if not value["review"].strip() or any(
                not text.strip() for key in ("questions", "remaining", "outside", "limitations") for text in value[key]):
            raise invalid()
    except (UnicodeError, RecursionError) as error:
        raise invalid() from error
