"""빈 WIKI에서 서로 독립적인 흐름을 구분한다. 모델은 경로 대신 요구 번호만 묶는다."""

from collections import defaultdict
import re

from ..errors import Problem
from .requirements import valid_statement


# 짧은 이름은 위치표의 조회 키이기도 하다. 경로와 Windows 장치명은 받지 않는다.
_RESERVED = re.compile(r"common|readme|architecture|con|prn|aux|nul|(?:com|lpt)[0-9]")
GUIDANCE = """features에는 따로 찾아볼 독립된 기능이나 흐름만 묶으세요. name은 프로젝트 용어로
짧은 영문 소문자 이름(단어 사이는 -), related는 직접 근거가 있는 요구 번호입니다.
모듈을 가로질러도 같은 동작이면 같은 이름을 쓰세요. 공통 조건과 경계가 불분명한 요구는 빼세요.
작은 단일 흐름이면 빈 배열입니다. 경로, 클래스, 입력 묶음별로 나누지 마세요.
"""


def _invalid():
    return Problem("invalid_document_candidate", "기능 이름과 해당 기능에 속하는 요구 번호를 확인하지 못했습니다.", 3)


def valid_name(name):
    return (isinstance(name, str) and len(name) <= 48
            and re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", name) is not None
            and not _RESERVED.fullmatch(name) and valid_statement(name))


def check(groups, visible):
    if not isinstance(groups, list):
        raise _invalid()
    assigned = set()
    for group in groups:
        if not isinstance(group, dict) or group.keys() != {"name", "related"}:
            raise _invalid()
        name, related = group["name"], group["related"]
        if not valid_name(name) or not isinstance(related, list) or not related:
            raise _invalid()
        for n in related:
            if type(n) is not int or n not in visible or n in assigned:
                raise _invalid()
            assigned.add(n)


def combine(parts):
    """여러 묶음이 같은 요구를 다르게 분류했다면 특정 기능에 귀속하지 않는다."""
    names = defaultdict(set)
    for part in parts:
        for group in part.get("features", ()):
            for n in group["related"]:
                names[n].add(group["name"])
    grouped = defaultdict(list)
    for n, candidates in sorted(names.items()):
        if len(candidates) == 1:
            grouped[next(iter(candidates))].append(n)
    return [{"name": name, "related": numbers} for name, numbers in sorted(grouped.items())]


def distribute(jobs, groups):
    """여러 기능에 걸친 문장은 복제하지 않고 공통 원본에 한 번만 둔다."""
    owners = {n: g["name"] for g in groups for n in g["related"]}
    documents = defaultdict(list)
    for job in jobs:
        sections = defaultdict(list)
        for item in job["items"]:
            scopes = {owners.get(n, "common") for n in item["related"]}
            scope = next(iter(scopes)) if len(scopes) == 1 else "common"
            sections[scope].append(item)
        for scope, items in sections.items():
            targets = [dict(goal, scope=scope) for goal in job["targets"]]
            documents[scope].append(dict(job, targets=targets, items=items))
    return documents
