"""Layer 5 input validation shared by the web API and the CLI (single source of truth)."""

from __future__ import annotations

import re

MAX_DIRECTIVE_CHARS = 8000
MAX_NAME_CHARS = 120
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def validate_directive(name: str | None, directive: str | None) -> tuple[str, str]:
    """Return the stripped (name, directive) or raise ValueError with an actionable message.

    The directive must contain 1..8000 characters after stripping; the name (optional) at most 120. Control characters
    other than tab / newline / carriage return are rejected in both.
    """
    if not isinstance(directive, str):
        raise ValueError("directive must be a string")
    d = directive.strip()
    if not d:
        raise ValueError("directive is required (1-8000 characters after stripping)")
    if len(d) > MAX_DIRECTIVE_CHARS:
        raise ValueError(f"directive is too long ({len(d)} > {MAX_DIRECTIVE_CHARS} characters)")
    if _CONTROL.search(d):
        raise ValueError("directive contains control characters")
    n = (name if isinstance(name, str) else ("" if name is None else str(name))).strip()
    if len(n) > MAX_NAME_CHARS:
        raise ValueError(f"project name is too long ({len(n)} > {MAX_NAME_CHARS} characters)")
    if _CONTROL.search(n):
        raise ValueError("project name contains control characters")
    return n, d
