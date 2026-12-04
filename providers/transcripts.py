"""Tolerant JSONL transcript reading shared by the agent providers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Iterator


def iter_jsonl(path: Path) -> Iterator[dict]:
    """Yield dict objects from a JSONL file, skipping malformed and non-object lines."""
    return iter_jsonl_lines(path.read_text(encoding="utf-8", errors="replace").splitlines())


def iter_jsonl_lines(lines: Iterable[str]) -> Iterator[dict]:
    """Yield dict objects from JSONL lines, skipping malformed and non-object lines."""
    for line in lines:
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            yield value


def format_tool_call(name: str, detail: str, is_error: bool = False) -> str:
    """Format one tool call the way `agy`/`claude` audit dossiers render it."""
    flag = " [ERROR/DENIED]" if is_error else ""
    return f"- {name}{flag}: {detail}"
