"""Bounded application identities and additive Codex caller totals."""

from __future__ import annotations

import re
from typing import Any


MAX_CODEX_CALLERS = 32
OTHER_CALLERS = "__other__"
UNATTRIBUTED_CALLER = "__unattributed__"


def caller_name(value: object) -> str | None:
    """Accept a short application name from Codex metadata or its caller."""
    if not isinstance(value, str) or value != value.strip():
        return None
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}", value):
        return None
    return value


def add_caller_tokens(totals: dict[str, int], caller: str | None, tokens: int) -> None:
    """Accumulate known caller counts; unlabelled usage is a residual."""
    if not caller or tokens <= 0:
        return
    if caller == OTHER_CALLERS or caller_name(caller) is not None:
        named_count = len(totals) - int(OTHER_CALLERS in totals)
        if caller not in totals and named_count >= MAX_CODEX_CALLERS:
            caller = OTHER_CALLERS
        totals[caller] = totals.get(caller, 0) + tokens


def caller_rows(total: int, totals: dict[str, int]) -> list[dict[str, Any]]:
    """Account for the entire Codex subtotal, including older unlabelled data."""
    attributed = sum(totals.values())
    if attributed > total:
        # Unverifiable attribution must not change the authoritative total.
        totals = {}
        attributed = 0
    rows = [{"id": caller, "tokens": tokens} for caller, tokens in sorted(totals.items()) if tokens > 0]
    if total > attributed:
        rows.append({"id": UNATTRIBUTED_CALLER, "tokens": total - attributed})
    return rows
