"""파일 적용 검사의 의미 분석 대역. 실제 모델의 판단 정확도 검증과 구분한다."""

from importlib.resources import files

from oneploom.harness import bundle, installation, integration


INSTRUCTIONS = (files("oneploom.harness") / "templates/instructions.md").read_bytes()


def reviewed(root, **_):
    sources = {name: integration.read_source(root, name)[0] for name in ("AGENTS.override.md", "AGENTS.md")}
    selected = next((name for name, observed in sources.items() if observed is not None), "AGENTS.md")
    original = integration.read_source(root, selected)[1]
    newline = b"\r\n" if original and b"\r\n" in original else b"\n"
    candidate = (original or b"") + (newline if original else b"") + INSTRUCTIONS.replace(b"\n", newline)
    if original and bundle.BEGIN.encode() in original:
        candidate = original
    return integration.Integration(selected, sources, {} if candidate == original else {selected: candidate},
                                   {"instructions_path": selected, "findings": [], "edits": []})


def prepare(root):
    return installation.prepare(root, reviewed=reviewed(root))
