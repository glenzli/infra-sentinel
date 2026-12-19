from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from infra_sentinel.cli.codex_app_server import _relay  # noqa: E402
from infra_sentinel.app.agent import main as agent_main  # noqa: E402
from infra_sentinel.metrics.usage_receipts import UsageReceiptStore, prepare_receipt  # noqa: E402
from infra_sentinel.resources.ai.isolated_cli_usage import CodexAppServerObserver  # noqa: E402


def counts(input_tokens: int, output_tokens: int) -> dict:
    return {"inputTokens": input_tokens, "outputTokens": output_tokens, "cachedInputTokens": 0,
            "reasoningOutputTokens": 0, "totalTokens": input_tokens + output_tokens}


def request(method: str, identifier: int, params: dict) -> dict:
    return {"method": method, "id": identifier, "params": params}


def notification(method: str, thread: str, **params: object) -> dict:
    return {"method": method, "params": {"threadId": thread, **params}}


def fresh(observer: CodexAppServerObserver, thread: str, identifier: int = 2) -> None:
    observer.client(request("thread/start", identifier, {}))
    observer.server({"id": identifier, "result": {"model": "gpt-6.2-sol", "thread": {"id": thread}}})


def begin(observer: CodexAppServerObserver, thread: str, turn: str, identifier: int, **settings: object) -> None:
    observer.client(request("turn/start", identifier, {"threadId": thread, **settings}))
    observer.server(notification("turn/started", thread, turn={"id": turn}))
    observer.server({"id": identifier, "result": {"turn": {"id": turn}}})


def update(observer: CodexAppServerObserver, thread: str, turn: str, total: dict, last: dict) -> None:
    observer.server(notification("thread/tokenUsage/updated", thread, turnId=turn, tokenUsage={"total": total, "last": last}))


def complete(observer: CodexAppServerObserver, thread: str, turn: str, status: str = "completed") -> dict | None:
    return observer.server(notification("turn/completed", thread, turn={"id": turn, "status": status}))


class CodexAppServerObserverTests(unittest.TestCase):
    def test_agent_forwards_the_native_argv_separator(self) -> None:
        for nested in (
            ["--", "--stdio"],
            ["--isolated", "--command", "--", "sandbox-exec", "-f", "profile", "codex", "app-server", "--stdio"],
        ):
            with patch.object(sys, "argv", ["infra-agent", "--track-codex-app-server", *nested]), \
                 patch("infra_sentinel.cli.codex_app_server.main", return_value=0) as launch:
                self.assertEqual(agent_main(), 0)
                launch.assert_called_once_with(nested)

    def test_concurrent_threads_and_continuations_use_only_each_terminal_delta(self) -> None:
        observer = CodexAppServerObserver()
        observer.client(request("initialize", 1, {"clientInfo": {"name": "math-gauge"}}))
        fresh(observer, "private-thread-a")
        fresh(observer, "private-thread-b", 3)
        begin(observer, "private-thread-a", "private-turn-one", 4)
        begin(observer, "private-thread-b", "private-turn-two", 5)
        update(observer, "private-thread-a", "private-turn-one", counts(100, 20), counts(100, 20))
        update(observer, "private-thread-a", "private-turn-one", counts(100, 20), counts(100, 20))
        update(observer, "private-thread-b", "private-turn-two", counts(30, 5), counts(30, 5))
        first = prepare_receipt(complete(observer, "private-thread-a", "private-turn-one"))
        other = prepare_receipt(complete(observer, "private-thread-b", "private-turn-two", "failed"))
        self.assertIsNone(complete(observer, "private-thread-a", "private-turn-one"))
        begin(observer, "private-thread-a", "private-turn-three", 6, model="gpt-6.2-astra")
        update(observer, "private-thread-a", "private-turn-three", counts(130, 30), counts(30, 10))
        observed_at = int(datetime.now(timezone.utc).timestamp())
        second = prepare_receipt(observer.server(notification(
            "turn/completed", "private-thread-a",
            turn={"id": "private-turn-three", "status": "completed", "completedAt": observed_at},
        )))
        self.assertEqual([row["usage"]["total_tokens"] for row in (first, other, second)], [120, 35, 40])
        self.assertEqual({row["caller"] for row in (first, other, second)}, {"math-gauge"})
        self.assertEqual(second["model"], "gpt-6.2-astra")
        self.assertEqual(datetime.fromisoformat(second["completed_at"]).timestamp(), observed_at)
        self.assertEqual(len({row["event_hash"] for row in (first, other, second)}), 3)
        self.assertNotIn("private-thread", json.dumps([first, other, second]))

    def test_ambiguous_baselines_are_not_counted_and_new_threads_recover(self) -> None:
        observer = CodexAppServerObserver("caller-override")
        observer.client(request("initialize", 1, {"clientInfo": {"name": "unused"}}))
        fresh(observer, "bad")
        begin(observer, "bad", "bad-turn", 3)
        update(observer, "bad", "bad-turn", counts(100, 10), counts(90, 10))
        self.assertIsNone(complete(observer, "bad", "bad-turn"))
        begin(observer, "bad", "continuation", 4)
        update(observer, "bad", "continuation", counts(110, 15), counts(10, 5))
        self.assertIsNone(complete(observer, "bad", "continuation"))
        fresh(observer, "good", 5)
        begin(observer, "good", "fresh", 6)
        update(observer, "good", "fresh", counts(20, 5), counts(20, 5))
        observer.server(notification("model/rerouted", "good", turnId="fresh"))
        self.assertIsNone(complete(observer, "good", "fresh"))
        begin(observer, "good", "next", 7, collaborationMode={"settings": {"model": "gpt-6.2-astra"}})
        update(observer, "good", "next", counts(30, 10), counts(10, 5))
        receipt = prepare_receipt(complete(observer, "good", "next"))
        self.assertEqual(receipt["usage"]["total_tokens"], 15)
        self.assertEqual(receipt["caller"], "caller-override")
        self.assertEqual(receipt["model"], "gpt-6.2-astra")
        observer.client(request("thread/resume", 8, {"threadId": "good"}))
        begin(observer, "good", "resumed", 9)
        update(observer, "good", "resumed", counts(40, 15), counts(10, 5))
        self.assertIsNone(complete(observer, "good", "resumed"))
        fresh(observer, "gap", 10)
        begin(observer, "gap", "gap-turn", 11)
        observer.gap()
        update(observer, "gap", "gap-turn", counts(50, 5), counts(50, 5))
        self.assertIsNone(complete(observer, "gap", "gap-turn"))

    def test_relay_does_not_rewrite_or_drop_unobservable_frames(self) -> None:
        events = []
        gaps = []
        data = b'{"id":1}\n' + b"x" * 40 + b'\n{"id":2}\nmalformed\n'
        destination = BytesIO()
        with patch("infra_sentinel.cli.codex_app_server._FRAME_LIMIT", 16):
            _relay(BytesIO(data), destination, events.append, lambda: gaps.append(True))
        self.assertEqual(destination.getvalue(), data)
        self.assertEqual(events, [{"id": 1}, {"id": 2}])
        self.assertEqual(len(gaps), 2)

    def test_stdio_launcher_queues_only_allowlisted_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake = root / "server.py"
            fake.write_text(
                "import json, os, sys\n"
                "def emit(event): print(json.dumps(event), flush=True)\n"
                "for line in sys.stdin:\n"
                "    message = json.loads(line)\n"
                "    method = message.get('method')\n"
                "    if method == 'initialize':\n"
                "        emit({'id': message['id'], 'result': {'override': os.environ.get('CODEX_INTERNAL_ORIGINATOR_OVERRIDE')}})\n"
                "    elif method == 'thread/start':\n"
                "        emit({'id': message['id'], 'result': {'model': 'gpt-6.2-sol', 'thread': {'id': 'private-thread'}}})\n"
                "    elif method == 'turn/start':\n"
                "        emit({'id': message['id'], 'result': {'turn': {'id': 'private-turn'}}})\n"
                "        emit({'method': 'turn/started', 'params': {'threadId': 'private-thread', 'turn': {'id': 'private-turn'}}})\n"
                "        emit({'method': 'item/completed', 'params': {'text': 'private-output'}})\n"
                "        counts = {'inputTokens': 100, 'outputTokens': 20, 'cachedInputTokens': 0, 'reasoningOutputTokens': 0, 'totalTokens': 120}\n"
                "        emit({'method': 'thread/tokenUsage/updated', 'params': {'threadId': 'private-thread', 'turnId': 'private-turn', 'tokenUsage': {'total': counts, 'last': counts}}})\n"
                "        emit({'method': 'turn/completed', 'params': {'threadId': 'private-thread', 'turn': {'id': 'private-turn', 'status': 'completed'}}})\n"
                "    elif method == 'exit':\n"
                "        break\n",
            )
            env = {**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src"), "CODEX_INTERNAL_ORIGINATOR_OVERRIDE": "Codex Desktop"}
            process = subprocess.Popen([sys.executable, "-m", "infra_sentinel.cli.codex_app_server",
                                        "--isolated", "--state-dir", str(root / "state"), "--command", "--",
                                        sys.executable, "-u", str(fake)],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            try:
                replies = queue.Queue()

                def read_replies() -> None:
                    for line in process.stdout:
                        replies.put(json.loads(line))

                threading.Thread(target=read_replies, daemon=True).start()

                def send(message: dict) -> dict:
                    process.stdin.write((json.dumps(message) + "\n").encode())
                    process.stdin.flush()
                    return replies.get(timeout=10)

                self.assertEqual(send(request("initialize", 1, {"clientInfo": {"name": "math-gauge"}}))["result"]["override"],
                                 "Codex Desktop")
                self.assertEqual(send(request("thread/start", 2, {}))["result"]["thread"]["id"], "private-thread")
                self.assertEqual(send(request("turn/start", 3, {"threadId": "private-thread", "input": "private-prompt"}))["id"], 3)
                response = [replies.get(timeout=10) for _ in range(4)]
                self.assertEqual(response[-1]["method"], "turn/completed")
                self.assertEqual(response[1]["params"]["text"], "private-output")
                process.stdin.write(b'{"method":"exit"}\n')
                process.stdin.flush()
                # The child exits while the outer client still has its input open.
                self.assertEqual(process.wait(timeout=10), 0)
                self.assertEqual(process.stderr.read(), b"")
                commands = list((root / "state" / "commands").glob("*.request.json"))
                self.assertEqual(len(commands), 1)
                queued = commands[0].read_text()
                self.assertNotIn("private-", queued)
                payload = json.loads(queued)["payload"]
                self.assertEqual(payload["caller"], "math-gauge")
                self.assertEqual(payload["usage"]["total_tokens"], 120)
                self.assertTrue(UsageReceiptStore(root / "state").record(payload)["recorded"])
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                for stream in (process.stdin, process.stdout, process.stderr):
                    stream.close()


if __name__ == "__main__":
    unittest.main()
