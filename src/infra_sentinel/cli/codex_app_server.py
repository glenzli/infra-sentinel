"""Opt-in stdio launch integration for external Codex app-server clients."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
from typing import Any, BinaryIO

from infra_sentinel.app.configuration import desktop_state_directory
from infra_sentinel.cli.usage_receipts import submit_receipt
from infra_sentinel.resources.ai.codex_callers import caller_name
from infra_sentinel.resources.ai.isolated_cli_usage import CodexAppServerObserver, MAX_APP_SERVER_FRAME_BYTES as _FRAME_LIMIT


_ORIGINATOR_OVERRIDE = "CODEX_INTERNAL_ORIGINATOR_OVERRIDE"


def _relay(
    source: BinaryIO, destination: BinaryIO,
    observe: Callable[[dict[str, Any]], None] | None,
    gap: Callable[[], None],
) -> None:
    """Forward every byte, including frames too large or malformed to observe."""
    skipping = False
    while chunk := source.readline(_FRAME_LIMIT + 1):
        if observe is not None:
            if skipping or len(chunk) > _FRAME_LIMIT:
                if not skipping:
                    gap()
                skipping = not chunk.endswith(b"\n")
            elif chunk.strip():
                try:
                    event = json.loads(chunk)
                except (ValueError, RecursionError):
                    gap()
                else:
                    if isinstance(event, dict):
                        observe(event)
                    else:
                        gap()
        destination.write(chunk)
        destination.flush()


def run_app_server(
    command: Sequence[str], *, caller: str | None = None, isolated_state: Path | None = None,
) -> int:
    """Launch a native stdio server; isolated mode queues verified usage only."""
    observer = CodexAppServerObserver(caller) if isolated_state is not None else None
    lock = threading.Lock()
    env = dict(os.environ)
    # Ordinary rollout attribution depends on Codex's recorded thread origin.
    # Isolated receipts already read the handshake, so preserve that child's
    # environment, including its original execution identity.
    if isolated_state is None:
        env.pop(_ORIGINATOR_OVERRIDE, None)
        if caller is not None:
            env[_ORIGINATOR_OVERRIDE] = caller
    process = subprocess.Popen(
        command, stdin=subprocess.PIPE if observer is not None else None,
        stdout=subprocess.PIPE if observer is not None else None, env=env,
    )

    def gap() -> None:
        if observer is not None:
            with lock:
                observer.gap()

    def on_client(event: dict[str, Any]) -> None:
        if observer is not None:
            with lock:
                observer.client(event)

    def on_server(event: dict[str, Any]) -> None:
        if observer is None or isolated_state is None:
            return
        with lock:
            receipt = observer.server(event)
        if receipt is not None:
            try:
                result = submit_receipt(isolated_state, receipt, wait_seconds=0)
                if result["status"] not in ("ok", "queued"):
                    print("Infra Sentinel rejected a Codex usage receipt.", file=sys.stderr, flush=True)
            except (OSError, ValueError, TypeError, OverflowError):
                print("Infra Sentinel could not queue a verified Codex receipt.", file=sys.stderr, flush=True)

    def forward_requests() -> None:
        assert process.stdin is not None
        try:
            # The caller may leave its input open after the child exits. A
            # private stream avoids holding the interpreter's stdin lock then.
            with os.fdopen(os.dup(sys.stdin.fileno()), "rb") as source, process.stdin as destination:
                _relay(source, destination, on_client, gap)
        except OSError:
            pass  # Child can close its input before the outer client does.

    def terminate_child(_signum: int, _frame: Any) -> None:
        if process.poll() is None:
            process.terminate()

    previous_handler = signal.signal(signal.SIGTERM, terminate_child)
    try:
        if observer is not None:
            assert process.stdout is not None
            threading.Thread(target=forward_requests, daemon=True).start()
            with process.stdout as source:
                _relay(source, sys.stdout.buffer, on_server, gap)
        code = process.wait()
        return code if code >= 0 else 128 - code
    except KeyboardInterrupt:
        return 130
    except OSError:
        return 1
    finally:
        signal.signal(signal.SIGTERM, previous_handler)
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Launch Codex app-server over stdio with caller attribution")
    location = parser.add_mutually_exclusive_group()
    location.add_argument("--config", type=Path)
    location.add_argument("--state-dir", type=Path)
    parser.add_argument("--codex", default="codex", help="native Codex executable")
    parser.add_argument("--caller", help="application name override; defaults to initialize.clientInfo.name")
    parser.add_argument("--isolated", action="store_true", help="queue usage for threads absent from all other usage sources")
    parser.add_argument("--command", action="store_true", help="pass an entire stdio app-server launch command after --")
    parser.add_argument("server_args", nargs=argparse.REMAINDER, help="native app-server options or full command after --")
    args = parser.parse_args(argv)
    if args.caller is not None and caller_name(args.caller) is None:
        parser.error("--caller requires a short application name")
    native_args = args.server_args
    if native_args and native_args[0] == "--":
        native_args = native_args[1:]
    if args.command:
        if not native_args:
            parser.error("--command requires a stdio app-server launch command")
        command = native_args
    else:
        for index, arg in enumerate(native_args):
            if arg == "--listen" and (index + 1 >= len(native_args) or native_args[index + 1] != "stdio://"):
                parser.error("this integration requires the stdio transport")
            if arg.startswith("--listen=") and arg != "--listen=stdio://":
                parser.error("this integration requires the stdio transport")
        command = [args.codex, "app-server", *native_args]
    state = None
    if args.isolated:
        state = args.state_dir.expanduser() if args.state_dir else desktop_state_directory(args.config)
    try:
        return run_app_server(command, caller=args.caller, isolated_state=state)
    except OSError:
        print("Infra Sentinel could not launch Codex app-server.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
