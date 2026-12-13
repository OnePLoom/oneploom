"""허용한 현재 원문 안에서 설정과 사용처의 대조 후보만 찾는다. 설정을 해석하거나 실행하지 않는다."""

from collections import defaultdict
from pathlib import PurePosixPath
import re


GUIDANCE = """입력에 설정이 있으면 실제 사용처, 바인딩, 코드 기본값, 재정의와 활성 조건을 함께 대조하세요.
배포 대상이 명시되면 그 환경을 우선하고, 아니면 운영 후보를 먼저 살피되 파일명만으로 운영 적용을 단정하지 마세요.
개발·테스트 조건을 분리하세요. 외부 주입이나 프로필 선택이 불명확하면 적용값은 unknown으로 남기세요.
기본값과 운영 후보가 다른 것만으로 모순이 아닙니다. 같은 조건의 확정 요구와 다른 동작은 양쪽을 인용하세요.
설정값 전체를 옮기지 말고 동작을 바꾸는 공개 조건만 쓰세요. 원문에서 읽을 수 없는 환경값을 추측하지 마세요.
"""

# 일반적인 점 표기와 들여쓰기 형태만 연결한다. 복합 구문은 원문 대조에 맡긴다.
_ENTRY = re.compile(r"""^( *)(?:["']?)([\w.-]+)["']?\s*[:=]\s*(.*)$""")
_REFERENCE = re.compile(
    r"""\$\{([\w.-]+)(?=[:}])|(?:getProperty|getRequiredProperty|getenv)\s*\(\s*["']([\w.-]+)["']"""
)
_BINDING = re.compile(r"""@ConfigurationProperties\s*\(\s*(?:(?:prefix|value)\s*=\s*)?["']([\w.-]+)["']""")


def _keys(path, text):
    parents = []
    for line in text.splitlines():
        if line.strip() == "---":
            parents.clear()
        match = _ENTRY.match(line)
        if not match:
            continue
        indent, key, value = match.groups()
        while parents and parents[-1][0] >= len(indent):
            parents.pop()
        name = ".".join([p[1] for p in parents] + [key])
        if path.suffix.lower() != ".properties" and (not value or value.startswith("#")):
            parents.append((len(indent), key))
        else:
            yield name.casefold()


def connections(sources):
    """자료 번호끼리만 연결한다. 같은 키의 환경별 후보도 원래 전송 범위 안에서만 대조한다."""
    entries = defaultdict(set)
    consumers = defaultdict(set)
    prefixes = defaultdict(set)
    for part in sources:
        if part["root"] != "code":
            continue
        path = PurePosixPath(part["path"])
        number, text = part["source"], part["text"]
        if path.suffix.lower() in {".properties", ".yaml", ".yml"}:
            for key in _keys(path, text):
                entries[key].add(number)
        for match in _REFERENCE.finditer(text):
            consumers[(match[1] or match[2]).casefold()].add(number)
        for prefix in _BINDING.findall(text):
            prefixes[prefix.casefold()].add(number)
    links = defaultdict(set)
    for key, providers in entries.items():
        related = providers | consumers.get(key, set())
        prefix = key
        while "." in prefix:
            prefix = prefix.rpartition(".")[0]
            related.update(prefixes.get(prefix, ()))
        # 한 파일의 무관한 다른 키로 재귀 확장하지 않는다.
        for number in related:
            links[number].update(related - {number})
    return links
