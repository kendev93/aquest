"""Keep `.env.example` in sync with environment variables read by the backend."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_every_backend_env_var_is_documented() -> None:
    used: set[str] = set()
    pattern = re.compile(
        r"""(?:os\.getenv|os\.environ\.get|os\.environ\[)\s*\(?\s*['"]([A-Z][A-Z0-9_]+)['"]"""
    )
    for path in (ROOT / "aquest").rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        used.update(pattern.findall(path.read_text(encoding="utf-8")))

    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    documented = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", example, re.M))

    assert not used - documented, (
        f"这些变量代码会读但没有写进 .env.example：{sorted(used - documented)}"
    )
