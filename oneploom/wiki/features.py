"""기능 이름을 Windows 경로 한 구간으로 안전하게 쓸 수 있는지 확인한다."""

import re

from .requirements import valid_statement


# 짧은 이름은 위치표의 조회 키이기도 하다. 경로와 Windows 장치명은 받지 않는다.
_RESERVED = re.compile(r"common|readme|architecture|agents|skill|templates|con|prn|aux|nul|(?:com|lpt)[0-9]")


def valid_name(name):
    return (isinstance(name, str) and len(name) <= 48
            and re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", name) is not None
            and not _RESERVED.fullmatch(name) and valid_statement(name))
