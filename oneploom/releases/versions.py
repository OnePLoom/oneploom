"""계정 프로그램과 프로젝트 하네스가 같은 순서로 배포 버전을 비교한다."""

import re

from ..errors import Problem


def version_key(value):
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:(\.dev|a|b|rc)(\d+))?", value)
    if not match:
        raise Problem("update_version", "지원되는 배포 버전과 현재 설치의 호환 조건을 확인해 주세요.", 3)
    major, minor, patch, phase, number = match.groups()
    return int(major), int(minor), int(patch), (".dev", "a", "b", "rc", None).index(phase), int(number or 0)
