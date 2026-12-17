"""빈 WIKI에서 서로 독립적인 흐름을 구분한다. 모델은 경로 대신 요구 번호만 묶는다."""

from collections import defaultdict
import re

from ..errors import Problem
from .requirements import valid_statement


# 짧은 이름은 위치표의 조회 키이기도 하다. 경로와 Windows 장치명은 받지 않는다.
_RESERVED = re.compile(r"common|readme|architecture|agents|skill|templates|con|prn|aux|nul|(?:com|lpt)[0-9]")
GUIDANCE = """features에는 따로 찾아볼 독립된 기능이나 흐름만 묶으세요. name은 프로젝트 용어로
짧은 영문 소문자 이름(단어 사이는 -), related는 직접 근거가 있는 요구 번호입니다.
모듈을 가로질러도 같은 동작이면 같은 이름을 쓰세요. 공통 조건과 경계가 불분명한 요구는 빼세요.
각 name은 전체에서 고유해야 합니다. parent는 같은 규칙을 공유하면서 각각 독립적으로 변경·검증할
흐름의 상위 기능명입니다. 최상위이거나 근거가 약하면 빈 문자열입니다. 한 단계만 묶으세요.
상위 기능에만 속하는 공통 요구가 있으면 그 이름으로 따로 배정하고 하위에 반복하지 마세요.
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
        if not isinstance(group, dict) or group.keys() - {"parent"} != {"name", "related"}:
            raise _invalid()
        name, related = group["name"], group["related"]
        if not valid_name(name) or not isinstance(related, list) or not related:
            raise _invalid()
        parent = group.get("parent", "")
        if parent != "" and (not valid_name(parent) or parent == name):
            raise _invalid()
        for n in related:
            if type(n) is not int or n not in visible or n in assigned:
                raise _invalid()
            assigned.add(n)


def combine(parts):
    """여러 묶음이 같은 요구를 다르게 분류했다면 특정 기능에 귀속하지 않는다."""
    names = defaultdict(set)
    parents = defaultdict(set)
    for part in parts:
        for group in part.get("features", ()):
            parents[group["name"]].add(group.get("parent", ""))
            for n in group["related"]:
                names[n].add(group["name"])
    grouped = defaultdict(list)
    for n, candidates in sorted(names.items()):
        if len(candidates) == 1:
            grouped[next(iter(candidates))].append(n)
    # 상위 관계가 충돌하거나 서로를 가리키면 임의로 트리를 만들지 않는다.
    result = []
    for name, numbers in sorted(grouped.items()):
        if len(parents[name] - {""}) > 1:
            # 다른 상위 기능에서 같은 이름을 쓴 경우 두 동작을 한 파일로 합치지 않는다.
            continue
        group = {"name": name, "related": numbers}
        if len(parents[name]) == 1:
            parent, = parents[name]
            if parent and (parent not in parents or parents[parent] == {""}):
                group["parent"] = parent
        result.append(group)
    return result


def layout(groups):
    """공통 조건이 있거나 독립된 흐름이 여럿일 때만 별도 상위 진입점을 둔다."""
    children = defaultdict(list)
    names = {group["name"] for group in groups}
    for group in groups:
        if group.get("parent"):
            children[group["parent"]].append(group["name"])
    return {child: parent for parent, members in children.items()
            if parent in names or len(members) > 1 for child in members}


def distribute(jobs, groups):
    """여러 기능에 걸친 문장은 복제하지 않고 공통 원본에 한 번만 둔다."""
    owners = {n: g["name"] for g in groups for n in g["related"]}
    parents = layout(groups)
    documents = defaultdict(list)
    for job in jobs:
        sections = defaultdict(list)
        for item in job["items"]:
            scopes = {owners.get(n, "common") for n in item["related"]}
            if len(scopes) > 1:
                scopes = {parents.get(scope, scope) for scope in scopes}
            scope = next(iter(scopes)) if len(scopes) == 1 else "common"
            sections[scope].append(item)
        for scope, items in sections.items():
            targets = [dict(goal, scope=scope) for goal in job["targets"]]
            documents[scope].append(dict(job, targets=targets, items=items))
    return documents
