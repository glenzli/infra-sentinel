"""Verify Codex app-server counts from a fresh, isolated turn capture."""

from __future__ import annotations

import json
from typing import Any, BinaryIO

from infra_sentinel.metrics.usage_receipts import MAX_TOKENS


_TOKEN_KEYS = {
    "input_tokens": "inputTokens",
    "cached_input_tokens": "cachedInputTokens",
    "output_tokens": "outputTokens",
    "reasoning_output_tokens": "reasoningOutputTokens",
    "total_tokens": "totalTokens",
}
_MAX_LINE_BYTES = 16 * 1024 * 1024
_MAX_CAPTURE_BYTES = 128 * 1024 * 1024


def _codex_counts(value: Any) -> dict[str, int]:
    if not isinstance(value, dict):
        raise ValueError("missing app-server token breakdown")
    counts = {key: value.get(native) for key, native in _TOKEN_KEYS.items()}
    # The native app-server schema defines zero for this optional field.
    counts["cache_write_input_tokens"] = value.get("cacheWriteInputTokens", 0)
    if any(type(count) is not int or not 0 <= count <= MAX_TOKENS for count in counts.values()):
        raise ValueError("invalid app-server token breakdown")
    if counts["input_tokens"] + counts["output_tokens"] != counts["total_tokens"]:
        raise ValueError("app-server input and output do not match total")
    if (
        counts["cached_input_tokens"] + counts["cache_write_input_tokens"] > counts["input_tokens"]
        or counts["reasoning_output_tokens"] > counts["output_tokens"]
    ):
        raise ValueError("app-server token subsets exceed their enclosing count")
    return counts


def codex_app_server_usage(stream: BinaryIO, *, thread_id: str, turn_id: str) -> dict[str, int]:
    """Read a fresh turn through its native terminal and reconcile every positive delta."""
    if not thread_id or not turn_id:
        raise ValueError("an exact app-server thread and turn are required")
    total: dict[str, int] = {}
    bytes_read = 0
    while line := stream.readline(_MAX_LINE_BYTES + 1):
        bytes_read += len(line)
        if len(line) > _MAX_LINE_BYTES or bytes_read > _MAX_CAPTURE_BYTES:
            raise ValueError("app-server capture exceeds the supported bounds")
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, dict):
            raise ValueError("invalid app-server notification")
        params = event.get("params")
        if not isinstance(params, dict) or params.get("threadId") != thread_id:
            continue
        method = event.get("method")
        if method in ("turn/started", "turn/completed"):
            turn = params.get("turn")
            if not isinstance(turn, dict) or turn.get("id") != turn_id:
                raise ValueError("app-server capture contains another turn on the same thread")
            if method == "turn/completed":
                status = turn.get("status")
                terminal = status in ("failed", "interrupted") or (status == "completed" and turn.get("error") is None)
                if terminal and total.get("total_tokens", 0) > 0:
                    return total
                break
        elif method in ("thread/tokenUsage/updated", "model/rerouted"):
            if params.get("turnId") != turn_id or method == "model/rerouted":
                raise ValueError("app-server usage cannot be attributed to one requested model and turn")
            usage = params.get("tokenUsage")
            if not isinstance(usage, dict):
                raise ValueError("missing app-server usage")
            updated = _codex_counts(usage.get("total"))
            if total == updated:
                continue
            delta = {key: count - total.get(key, 0) for key, count in updated.items()}
            if any(delta.values()) and delta != _codex_counts(usage.get("last")):
                raise ValueError("app-server cumulative and last counts disagree")
            total = updated
    raise ValueError("app-server capture has no native terminal with verified usage")
