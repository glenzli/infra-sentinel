"""Submit one minimal receipt to the Agent, without opening its durable ledger."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any, Sequence
import uuid

from infra_sentinel.app.configuration import desktop_state_directory
from infra_sentinel.app.protocol import COMMAND_ID_RE, COMMAND_SCHEMA, COMMANDS_DIRECTORY, iso_now
from infra_sentinel.metrics.usage_receipts import (
    MAX_RECEIPT_BYTES, RECEIPT_CLIENTS, RECEIPT_SCHEMA, UsageReceiptStore, prepare_receipt,
)
from infra_sentinel.platform.private_files import private_write
from infra_sentinel.resources.ai.antigravity import isolated_antigravity_usage
from infra_sentinel.resources.ai.claude_code_usage import claude_code_receipts
from infra_sentinel.resources.ai.isolated_cli_usage import codex_app_server_caller, codex_app_server_usage


_RECEIPT_COMMAND = "ai.usage.receipt.record"


def submit_claude_code_result(
    state_dir: Path, result: Any, *, completed_at: str, fresh_session: bool, wait_seconds: float = 15,
) -> list[dict[str, Any]]:
    """Submit validated per-model counts; raw native output never enters IPC."""
    receipts = claude_code_receipts(result, completed_at=completed_at, fresh_session=fresh_session)
    return [submit_receipt(state_dir, receipt, wait_seconds=wait_seconds) for receipt in receipts]


def submit_receipt(state_dir: Path, raw: Any, *, wait_seconds: float = 15) -> dict[str, Any]:
    receipt = prepare_receipt(raw)
    command_id = str(uuid.uuid4())
    commands = state_dir / COMMANDS_DIRECTORY
    commands.mkdir(parents=True, exist_ok=True, mode=0o700)
    document = {"schema": COMMAND_SCHEMA, "id": command_id, "type": _RECEIPT_COMMAND, "requested_at": iso_now(), "payload": receipt}
    private_write(commands / f"{command_id}.request.json", json.dumps(document, separators=(",", ":")).encode("utf-8"))
    deadline = time.monotonic() + wait_seconds
    result_path = commands / f"{command_id}.result.json"
    while True:
        result = _receipt_acknowledgement(result_path, command_id)
        if result is not None:
            result_path.unlink(missing_ok=True)
            return result
        if time.monotonic() >= deadline:
            return {"status": "queued", "command_id": command_id}
        time.sleep(0.1)


def _receipt_acknowledgement(path: Path, command_id: str) -> dict[str, Any] | None:
    try:
        result = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    if (
        not isinstance(result, dict) or result.get("schema") != COMMAND_SCHEMA
        or result.get("id") != command_id or result.get("type") != _RECEIPT_COMMAND
        or result.get("status") not in {"ok", "rejected", "error"}
    ):
        raise ValueError("receipt acknowledgement does not match this request")
    return {key: value for key, value in result.items() if key in {"status", "message", "payload"}}


def receipt_status(state_dir: Path, command_id: str) -> dict[str, Any]:
    """Read a queued receipt's latest transport status without modifying state."""
    if COMMAND_ID_RE.fullmatch(command_id) is None:
        raise ValueError("invalid receipt command identity")
    commands = state_dir / COMMANDS_DIRECTORY
    result_path = commands / f"{command_id}.result.json"
    result = _receipt_acknowledgement(result_path, command_id)
    if result is not None:
        return {**result, "command_id": command_id}
    pending = False
    for suffix in ("request", "processing"):
        try:
            request = json.loads((commands / f"{command_id}.{suffix}.json").read_bytes())
        except FileNotFoundError:
            continue
        if isinstance(request, dict) and request.get("id") == command_id and request.get("type") == _RECEIPT_COMMAND:
            pending = True
            break
    # The Agent can complete the command while it is being checked.
    result = _receipt_acknowledgement(result_path, command_id)
    if result is None:
        result = {"status": "queued" if pending else "unknown"}
    return {**result, "command_id": command_id}


def _epoch_ms(value: str) -> int:
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if timestamp.tzinfo is None:
        raise ValueError("use a timestamp with a timezone")
    return int(timestamp.timestamp() * 1_000)


def _native_receipt(args: argparse.Namespace) -> dict[str, Any]:
    caller = None
    if args.codex_app_server is not None:
        with args.codex_app_server.open("rb") as stream:
            caller = args.caller
            if caller is None:
                if args.app_server_requests is not None:
                    with args.app_server_requests.open("rb") as requests:
                        caller = codex_app_server_caller(requests)
                else:
                    caller = codex_app_server_caller(stream)
                    stream.seek(0)
            counts = codex_app_server_usage(stream, thread_id=args.thread_id, turn_id=args.turn_id)
        client, reported_model = "codex", None
    else:
        reported_model, counts = isolated_antigravity_usage(
            args.agy_conversation_db, started_ms=_epoch_ms(args.started_at), completed_ms=_epoch_ms(args.completed_at),
        )
        client = "agy"
    return {
        "schema": RECEIPT_SCHEMA, "client": client, "event_id": args.attempt_id,
        "coverage": "isolated", "completed_at": args.completed_at, "usage": counts,
        "model": reported_model or args.model, "model_basis": "reported" if reported_model else "requested",
        **({"caller": caller} if caller is not None else {}),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Record otherwise uncollected CLI token usage; no prompt, response, timing or credentials")
    location = parser.add_mutually_exclusive_group()
    location.add_argument("--config", type=Path)
    location.add_argument("--state-dir", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--receipt", type=Path, help="counts-only JSON file; default reads stdin")
    mode.add_argument("--codex-app-server", type=Path, metavar="NDJSON", help="fresh Codex app-server turn capture")
    mode.add_argument("--agy-conversation-db", type=Path, metavar="DB", help="one fresh, completed AGY conversation database")
    mode.add_argument("--check-command", metavar="ID", help="check the acknowledgement for a queued receipt")
    mode.add_argument("--check-attempt", metavar="ID", help="look up an accepted receipt by its original attempt ID")
    parser.add_argument("--client", choices=RECEIPT_CLIENTS, help="client for --check-attempt")
    parser.add_argument("--isolated", action="store_true", help="attest that the fresh native run is absent from other usage sources")
    parser.add_argument("--attempt-id", help="stable opaque identity saved by the outer runner")
    parser.add_argument("--completed-at", help="original run completion as ISO 8601 with timezone")
    parser.add_argument("--started-at", help="native AGY run start as ISO 8601 with timezone")
    parser.add_argument("--thread-id", help="exact Codex app-server thread identity")
    parser.add_argument("--turn-id", help="exact Codex app-server turn identity")
    parser.add_argument("--app-server-requests", type=Path, metavar="NDJSON", help="optional client RPC capture containing initialize")
    parser.add_argument("--caller", help="Codex application name if the handshake lacks a useful name")
    parser.add_argument("--model", help="requested model ID when no native model is reported")
    parser.add_argument("--wait-seconds", type=float, default=15, help="0 to 30 seconds for Agent acknowledgement; queued is not yet recorded")
    args = parser.parse_args(argv)
    if not 0 <= args.wait_seconds <= 30:
        parser.error("--wait-seconds must be between 0 and 30")
    if (args.check_attempt is not None) != (args.client is not None):
        parser.error("--check-attempt and --client must be provided together")
    native = args.codex_app_server is not None or args.agy_conversation_db is not None
    if native and not (args.isolated and args.attempt_id and args.completed_at):
        parser.error("native usage requires --isolated, --attempt-id, and --completed-at")
    if args.codex_app_server is not None and (not (args.thread_id and args.turn_id and args.model) or args.started_at is not None):
        parser.error("app-server usage requires --thread-id, --turn-id, and --model")
    if args.codex_app_server is None and (args.app_server_requests is not None or args.caller is not None):
        parser.error("--app-server-requests and --caller require --codex-app-server")
    if args.agy_conversation_db is not None and (not args.started_at or args.thread_id is not None or args.turn_id is not None):
        parser.error("AGY conversation usage requires --started-at")
    if not native and (args.isolated or any(value is not None for value in (
        args.attempt_id, args.started_at, args.completed_at, args.thread_id, args.turn_id, args.model,
    ))):
        parser.error("native usage options require --codex-app-server or --agy-conversation-db")
    try:
        state_dir = args.state_dir.expanduser() if args.state_dir else desktop_state_directory(args.config)
        if args.check_command is not None:
            result = receipt_status(state_dir, args.check_command)
        elif args.check_attempt is not None:
            recorded = UsageReceiptStore(state_dir).lookup(args.client, args.check_attempt)
            result = {"status": "unknown"} if recorded is None else {"status": "ok", "payload": recorded}
        else:
            if native:
                raw = _native_receipt(args)
            else:
                if args.receipt and str(args.receipt) != "-":
                    with args.receipt.open("rb") as stream:
                        data = stream.read(MAX_RECEIPT_BYTES + 1)
                else:
                    data = sys.stdin.buffer.read(MAX_RECEIPT_BYTES + 1)
                if len(data) > MAX_RECEIPT_BYTES:
                    raise ValueError("receipt exceeds 4096 bytes")
                raw = json.loads(data)
            result = submit_receipt(state_dir, raw, wait_seconds=args.wait_seconds)
        print(json.dumps(result, separators=(",", ":")))
        return 0 if result["status"] in {"ok", "queued"} else 1
    except (OSError, ValueError, TypeError, sqlite3.Error, OverflowError, RecursionError):
        # Never echo user input or arbitrary filesystem/provider diagnostics.
        print(json.dumps({"status": "error", "reason": "receipt rejected or local Agent unavailable; no raw input was retained"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
