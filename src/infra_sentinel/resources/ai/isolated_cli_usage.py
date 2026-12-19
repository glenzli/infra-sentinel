"""Verify native counts from isolated Codex app-server turns."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from typing import Any, BinaryIO

from infra_sentinel.metrics.usage_receipts import MAX_TOKENS, RECEIPT_SCHEMA
from infra_sentinel.resources.ai.codex_callers import caller_name


_TOKEN_KEYS = {
    "input_tokens": "inputTokens",
    "cached_input_tokens": "cachedInputTokens",
    "output_tokens": "outputTokens",
    "reasoning_output_tokens": "reasoningOutputTokens",
    "total_tokens": "totalTokens",
}
MAX_APP_SERVER_FRAME_BYTES = 16 * 1024 * 1024
_MAX_CAPTURE_BYTES = 128 * 1024 * 1024
_MAX_INITIALIZE_BYTES = 256 * 1024
_MAX_TRACKED_THREADS = 128
_MAX_PENDING_REQUESTS = 256


def initialize_caller(event: Any) -> str | None:
    """Read the application identity declared by the JSON-RPC client."""
    if not isinstance(event, dict) or event.get("method") != "initialize":
        return None
    params = event.get("params")
    info = params.get("clientInfo") if isinstance(params, dict) else None
    return caller_name(info.get("name")) if isinstance(info, dict) else None


def codex_app_server_caller(stream: BinaryIO) -> str | None:
    """Find the initial handshake in a bounded client or duplex capture."""
    remaining = _MAX_INITIALIZE_BYTES
    while remaining > 0 and (line := stream.readline(remaining + 1)):
        remaining -= len(line)
        if remaining < 0:
            break
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(event, dict) and event.get("method") == "initialize":
            return initialize_caller(event)
    return None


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


def reconcile_codex_usage(previous: dict[str, int], value: Any) -> dict[str, int]:
    """Require every changed cumulative counter to agree with native last usage."""
    if not isinstance(value, dict):
        raise ValueError("missing app-server usage")
    updated = _codex_counts(value.get("total"))
    if previous != updated:
        delta = {key: count - previous.get(key, 0) for key, count in updated.items()}
        if any(delta.values()) and delta != _codex_counts(value.get("last")):
            raise ValueError("app-server cumulative and last counts disagree")
    return updated


def _terminal(turn: dict[str, Any]) -> bool:
    status = turn.get("status")
    return status in ("failed", "interrupted") or (status == "completed" and turn.get("error") is None)


def codex_app_server_usage(stream: BinaryIO, *, thread_id: str, turn_id: str) -> dict[str, int]:
    """Read a fresh turn through its native terminal and reconcile every positive delta."""
    if not thread_id or not turn_id:
        raise ValueError("an exact app-server thread and turn are required")
    total: dict[str, int] = {}
    bytes_read = 0
    while line := stream.readline(MAX_APP_SERVER_FRAME_BYTES + 1):
        bytes_read += len(line)
        if len(line) > MAX_APP_SERVER_FRAME_BYTES or bytes_read > _MAX_CAPTURE_BYTES:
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
                if _terminal(turn) and total.get("total_tokens", 0) > 0:
                    return total
                break
        elif method in ("thread/tokenUsage/updated", "model/rerouted"):
            if params.get("turnId") != turn_id or method == "model/rerouted":
                raise ValueError("app-server usage cannot be attributed to one requested model and turn")
            total = reconcile_codex_usage(total, params.get("tokenUsage"))
    raise ValueError("app-server capture has no native terminal with verified usage")


def _identity(value: Any) -> str | None:
    return value if isinstance(value, str) and 0 < len(value) <= 128 else None


def _request_id(value: Any) -> int | str | None:
    return value if type(value) is int or _identity(value) is not None else None


@dataclass
class _ObservedTurn:
    model: str
    baseline: dict[str, int]
    identifier: str | None = None
    confirmed: bool = False
    rerouted: bool = False

    def bind(self, identifier: str) -> bool:
        if self.identifier is not None and self.identifier != identifier:
            return False
        self.identifier = identifier
        return True


@dataclass
class _ObservedThread:
    model: str
    total: dict[str, int] = field(default_factory=dict)
    turn: _ObservedTurn | None = None
    last_turn: str | None = None


class CodexAppServerObserver:
    """Volatile observer for fresh threads on one caller-attested isolated connection.

    Only reconciled counts, the declared caller/model and a hashed turn identity
    leave this object. A gap, resumed thread or ambiguous turn invalidates its
    baseline; it can never be counted against an invented zero baseline.
    """

    def __init__(self, caller: str | None = None) -> None:
        self._explicit_caller = caller_name(caller)
        self._caller = self._explicit_caller
        self._threads: dict[str, _ObservedThread] = {}
        self._starts: set[int | str] = set()
        self._turn_requests: dict[int | str, tuple[str, _ObservedTurn]] = {}

    def gap(self) -> None:
        self._threads.clear()
        self._starts.clear()
        self._turn_requests.clear()

    def _forget(self, thread_id: str) -> None:
        self._threads.pop(thread_id, None)
        for key, (tracked, _) in list(self._turn_requests.items()):
            if tracked == thread_id:
                del self._turn_requests[key]

    def client(self, event: dict[str, Any]) -> None:
        method = event.get("method")
        if method == "initialize":
            self.gap()
            self._caller = self._explicit_caller or initialize_caller(event)
            return
        params = event.get("params")
        if not isinstance(params, dict):
            params = {}
        thread_id = _identity(params.get("threadId"))
        request = _request_id(event.get("id"))
        if method in ("thread/start", "turn/start"):
            if request is None or request in self._starts or request in self._turn_requests:
                self.gap()
                return
            if len(self._starts) + len(self._turn_requests) >= _MAX_PENDING_REQUESTS:
                self.gap()
                return
        if method == "thread/start":
            self._starts.add(request)
        elif method == "turn/start" and thread_id in self._threads:
            thread = self._threads[thread_id]
            model = params.get("model")
            collaboration = params.get("collaborationMode")
            if collaboration is not None:
                settings = collaboration.get("settings") if isinstance(collaboration, dict) else None
                model = settings.get("model") if isinstance(settings, dict) else ""
                model = _identity(model)
            else:
                model = thread.model if model is None else _identity(model)
            if thread.turn is not None or model is None:
                self._forget(thread_id)
                return
            turn = _ObservedTurn(model, thread.total)
            thread.turn = turn
            self._turn_requests[request] = (thread_id, turn)
        elif method in ("thread/resume", "thread/rollback", "thread/compact/start", "thread/unsubscribe", "thread/archive"):
            if thread_id is not None:
                self._forget(thread_id)
            elif method == "thread/resume":
                self.gap()

    def _response(self, event: dict[str, Any]) -> None:
        request = _request_id(event.get("id"))
        result = event.get("result")
        if request in self._starts:
            self._starts.remove(request)
            if not isinstance(result, dict):
                return
            thread = result.get("thread")
            if not isinstance(thread, dict) or thread.get("forkedFromId") or thread.get("turns"):
                return
            thread_id = _identity(thread.get("id"))
            model = _identity(result.get("model")) or _identity(thread.get("model"))
            if thread_id is None or model is None:
                return
            if thread_id in self._threads:
                self._forget(thread_id)
                return
            if len(self._threads) >= _MAX_TRACKED_THREADS:
                idle = next((identifier for identifier, tracked in self._threads.items() if tracked.turn is None), None)
                if idle is None:
                    return
                self._forget(idle)
            self._threads[thread_id] = _ObservedThread(model)
        elif request in self._turn_requests:
            thread_id, turn = self._turn_requests.pop(request)
            thread = self._threads.get(thread_id)
            if thread is None or thread.turn is not turn:
                return
            if not isinstance(result, dict):
                if turn.identifier is None:
                    thread.turn = None
                else:
                    self._forget(thread_id)
                return
            native_turn = result.get("turn")
            identifier = _identity(native_turn.get("id")) if isinstance(native_turn, dict) else None
            if identifier is None or not turn.bind(identifier):
                self._forget(thread_id)
            else:
                turn.confirmed = True

    def server(self, event: dict[str, Any]) -> dict[str, Any] | None:
        if "method" not in event:
            self._response(event)
            return None
        method = event.get("method")
        if method not in ("turn/started", "thread/tokenUsage/updated", "model/rerouted", "turn/completed"):
            return None
        params = event.get("params")
        if not isinstance(params, dict):
            return None
        thread_id = _identity(params.get("threadId"))
        if thread_id is None or thread_id not in self._threads:
            return None
        thread = self._threads[thread_id]
        turn = thread.turn
        native_turn = params.get("turn")
        identifier = _identity(
            native_turn.get("id") if isinstance(native_turn, dict) else params.get("turnId")
        )
        if identifier is not None and identifier == thread.last_turn and method == "turn/completed":
            return None  # repeated terminal notification
        if turn is None or identifier is None or identifier == thread.last_turn or not turn.bind(identifier):
            self._forget(thread_id)
            return None
        if method == "turn/started":
            turn.confirmed = True
        elif method == "thread/tokenUsage/updated":
            try:
                thread.total = reconcile_codex_usage(thread.total, params.get("tokenUsage"))
            except ValueError:
                self._forget(thread_id)
        elif method == "model/rerouted":
            turn.rerouted = True
        elif isinstance(native_turn, dict) and turn.confirmed and _terminal(native_turn):
            thread.model = turn.model
            thread.turn = None
            thread.last_turn = identifier
            usage = {key: count - turn.baseline.get(key, 0) for key, count in thread.total.items()}
            if not turn.rerouted and usage.get("total_tokens", 0) > 0:
                completed = datetime.now(timezone.utc)
                native_epoch = native_turn.get("completedAt")
                if native_epoch is not None:
                    if type(native_epoch) is not int or not 946684800 <= native_epoch <= completed.timestamp() + 300:
                        return None
                    completed = datetime.fromtimestamp(native_epoch, timezone.utc)
                attempt = hashlib.sha256(json.dumps(
                    [thread_id, identifier], separators=(",", ":"),
                ).encode()).hexdigest()
                return {
                    "schema": RECEIPT_SCHEMA, "client": "codex", "event_id": attempt,
                    "coverage": "isolated", "completed_at": completed.isoformat(),
                    "usage": usage, "model": turn.model, "model_basis": "requested",
                    **({"caller": self._caller} if self._caller is not None else {}),
                }
        else:
            self._forget(thread_id)
        return None
