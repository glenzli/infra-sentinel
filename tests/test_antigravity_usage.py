from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from io import StringIO
import json
from pathlib import Path
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from infra_sentinel.core.collectors import CollectorContext  # noqa: E402
from infra_sentinel.cli.usage_receipts import main as usage_main  # noqa: E402
from infra_sentinel.resources.ai.antigravity import (  # noqa: E402
    AntigravityUsageCollector,
    MAX_METADATA_BYTES,
    _local_day,
    discover_antigravity_cli_conversations,
    discover_antigravity_conversations,
    read_antigravity_cli_history,
    read_antigravity_history,
)
from infra_sentinel.resources.ai.antigravity_pricing import estimate_antigravity_text_api_cost  # noqa: E402


def _varint(value: int) -> bytes:
    output = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        output.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(output)


def _field_varint(field: int, value: int) -> bytes:
    return _varint(field << 3) + _varint(value)


def _field_bytes(field: int, value: bytes) -> bytes:
    return _varint((field << 3) | 2) + _varint(len(value)) + value


def _generation(
    *,
    timestamp_seconds: int | None,
    model: str | None,
    display: str | None,
    response_id: str,
    system: int,
    input_tokens: int,
    cache_read: int,
    output_tokens: int,
    reasoning: int,
) -> bytes:
    usage = b"".join((
        _field_varint(1, system),
        _field_varint(2, input_tokens),
        _field_varint(5, cache_read),
        _field_varint(9, reasoning),
        _field_varint(10, output_tokens),
        _field_bytes(11, response_id.encode("utf-8")),
    ))
    chat = _field_bytes(4, usage)
    if timestamp_seconds is not None:
        timestamp = _field_varint(1, timestamp_seconds) + _field_varint(2, 0)
        generation_timestamp = _field_bytes(4, timestamp)
        chat += _field_bytes(9, generation_timestamp)
    if model is not None:
        chat += _field_bytes(19, model.encode("utf-8"))
    if display is not None:
        chat += _field_bytes(21, display.encode("utf-8"))
    return _field_bytes(1, chat)


def _conversation(path: Path, rows: list[bytes]) -> None:
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB, size INTEGER NOT NULL DEFAULT 0)")
        connection.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, task_details BLOB)")
        connection.execute("INSERT INTO steps VALUES (1, ?)", (b"private prompt must remain unread",))
        connection.executemany(
            "INSERT INTO gen_metadata (idx, data) VALUES (?, ?)",
            list(enumerate(rows)),
        )
        connection.commit()


class AntigravityUsageTests(unittest.TestCase):
    def test_isolated_cli_callback_deduplicates_and_rejects_out_of_run_generations(self) -> None:
        timestamp = int(datetime(2026, 8, 22, 12, tzinfo=timezone.utc).timestamp())
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / "isolated.db"
            row = _generation(timestamp_seconds=timestamp, model="gemini-3.7-flash", display=None,
                              response_id="private-response-id", system=100, input_tokens=200,
                              cache_read=500, output_tokens=30, reasoning=10)
            row += _field_bytes(40, b"x" * MAX_METADATA_BYTES)
            _conversation(database, [row, row])
            regular = read_antigravity_cli_history(root)
            self.assertEqual(regular.skipped_metadata_rows, 2)
            args = ["--state-dir", str(root), "--agy-conversation-db", str(database), "--isolated",
                    "--attempt-id", "fresh-agy-run-123", "--started-at", "2026-08-22T11:57:00Z",
                    "--completed-at", "2026-08-22T12:05:00Z", "--wait-seconds", "0"]
            with patch("sys.stdout", StringIO()) as output:
                self.assertEqual(usage_main(args), 0)
            reply = json.loads(output.getvalue())
            self.assertEqual(reply["status"], "queued")
            request = next((root / "commands").glob("*.request.json")).read_text()
            self.assertNotIn("private-response-id", request)
            self.assertNotIn("fresh-agy-run-123", request)
            payload = json.loads(request)["payload"]
            self.assertEqual(payload["model"], "gemini-3.7-flash")
            self.assertEqual(payload["model_basis"], "reported")
            self.assertEqual(payload["usage"], {"input_tokens": 800, "cached_input_tokens": 500, "output_tokens": 40,
                                               "reasoning_output_tokens": 10, "total_tokens": 840})
            with patch("sys.stdout", StringIO()):
                self.assertEqual(usage_main([*args, "--started-at", "2026-08-22T12:00:01Z"]), 1)
            self.assertEqual(len(list((root / "commands").glob("*.request.json"))), 1)

    def test_readonly_cli_metadata_recovers_model_and_deduplicates_response(self) -> None:
        timestamp = int(datetime(2026, 8, 22, 12).timestamp())
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / "conversation.db"
            _conversation(database, [
                _generation(
                    timestamp_seconds=timestamp, model="gemini-3.7-flash", display="Gemini 3.7 Flash",
                    response_id="response-a", system=100, input_tokens=200, cache_read=500,
                    output_tokens=30, reasoning=10,
                ),
                _generation(
                    timestamp_seconds=timestamp, model=None, display="Gemini 3.7 Flash",
                    response_id="response-b", system=100, input_tokens=10, cache_read=0,
                    output_tokens=20, reasoning=0,
                ),
                _generation(
                    timestamp_seconds=timestamp, model="gemini-3.7-flash", display="Gemini 3.7 Flash",
                    response_id="response-a", system=999, input_tokens=999, cache_read=999,
                    output_tokens=999, reasoning=999,
                ),
            ])

            history = read_antigravity_cli_history(root)

        day = _local_day(timestamp * 1_000)
        usage = history.days[day]["gemini-3.7-flash"]
        self.assertEqual(history.sessions, 1)
        self.assertEqual((usage.input_tokens, usage.cache_read_tokens, usage.output_tokens, usage.reasoning_tokens), (410, 500, 50, 10))
        self.assertEqual(usage.total_tokens, 970)
        self.assertEqual(usage.generations, 2)
        self.assertEqual(sum(values.total_tokens for values in history.hours[timestamp // 3_600 * 3_600].values()), 970)

    def test_multiple_stores_deduplicate_response_ids_and_skip_oversized_metadata(self) -> None:
        timestamp = int(datetime(2026, 8, 22, 12).timestamp())
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "antigravity"
            second = root / "antigravity-ide"
            first.mkdir()
            second.mkdir()
            shared = _generation(
                timestamp_seconds=timestamp, model="gemini-3.7-flash", display="Gemini 3.7 Flash",
                response_id="shared", system=100, input_tokens=200, cache_read=500,
                output_tokens=30, reasoning=10,
            )
            unique = _generation(
                timestamp_seconds=timestamp, model="gemini-3.7-flash", display="Gemini 3.7 Flash",
                response_id="unique", system=10, input_tokens=20, cache_read=0,
                output_tokens=30, reasoning=0,
            )
            _conversation(first / "one.db", [shared])
            _conversation(second / "two.db", [shared, unique, b"x" * (MAX_METADATA_BYTES + 1)])
            history = read_antigravity_history((first, second))

        day = _local_day(timestamp * 1_000)
        self.assertEqual(history.days[day]["gemini-3.7-flash"].total_tokens, 900)
        self.assertEqual(history.stores, 2)
        self.assertEqual(history.sessions, 2)
        self.assertEqual(history.skipped_metadata_rows, 1)

    def test_collector_projects_daily_history_without_retaining_steps_payload(self) -> None:
        epoch = datetime(2026, 8, 22, 12).timestamp()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _conversation(root / "conversation.db", [
                _generation(
                    timestamp_seconds=int(epoch), model="gemini-3.7-flash", display="Gemini 3.7 Flash",
                    response_id="response-a", system=100, input_tokens=200, cache_read=500,
                    output_tokens=30, reasoning=10,
                ),
            ])
            collector = AntigravityUsageCollector(conversations_finder=lambda: root, poll_seconds=1)
            result = collector.collect(CollectorContext({"epoch": epoch}, {}))

        self.assertEqual(result.status, "ok")
        self.assertEqual(result.snapshot["label"], "Antigravity")
        self.assertEqual(result.snapshot["usage"]["today"]["tokens"], 840)
        self.assertEqual(result.snapshot["usage"]["cumulative"]["tokens"], 840)
        self.assertEqual(result.snapshot["models"][0]["id"], "gemini-3.7-flash")
        self.assertEqual(result.snapshot["history"]["daily"][0]["tokens"], 840)
        self.assertEqual(result.snapshot["history"]["hourly"][0]["tokens"], 840)
        self.assertEqual(result.snapshot["history"]["hourly_unattributed_tokens"], 0)
        daily_reference = result.snapshot["pricing"]["daily"][0]["reference"]
        self.assertEqual(daily_reference["kind"], "catalog-text-api-reference")
        self.assertAlmostEqual(daily_reference["cost_usd"], 0.0004125)
        pricing = next(item for item in result.snapshot["details"] if item["id"] == "antigravity-api-reference")
        self.assertEqual(pricing["badge"]["en"], "reference · not billing")
        self.assertAlmostEqual(next(item for item in pricing["metrics"] if item["id"] == "antigravity-api-today")["value"], 0.0004125)
        self.assertNotIn("private prompt", repr(result.snapshot))
        self.assertEqual(result.points, ())

    def test_missing_generation_time_is_excluded_from_all_totals(self) -> None:
        epoch = datetime(2026, 8, 22, 12).timestamp()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / "conversation.db"
            _conversation(database, [
                _generation(
                    timestamp_seconds=int(epoch), model="gemini-3.7-flash", display=None,
                    response_id="timed", system=10, input_tokens=20, cache_read=0,
                    output_tokens=5, reasoning=0,
                ),
                _generation(
                    timestamp_seconds=None, model="gemini-3.7-flash", display=None,
                    response_id="undated", system=4, input_tokens=6, cache_read=0,
                    output_tokens=3, reasoning=0,
                ),
            ])
            os.utime(database, (epoch, epoch))
            result = AntigravityUsageCollector(
                conversations_finder=lambda: root,
                poll_seconds=1,
            ).collect(CollectorContext({"epoch": epoch}, {}))

        self.assertEqual(result.snapshot["usage"]["today"]["tokens"], 35)
        self.assertEqual(result.snapshot["usage"]["cumulative"]["tokens"], 35)
        self.assertEqual(result.snapshot["history"]["daily"][0]["tokens"], 35)
        self.assertEqual(result.snapshot["history"]["hourly"][0]["tokens"], 35)
        self.assertEqual(result.snapshot["history"]["hourly_unattributed_tokens"], 0)
        self.assertEqual(result.snapshot["usage"]["today"]["started_at"], datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds"))

    def test_execution_metadata_recovers_time_without_using_file_date(self) -> None:
        epoch = int(datetime(2026, 9, 6, 12).timestamp())
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / "conversation.db"
            generation = _generation(
                timestamp_seconds=None, model="gemini-3.8-flash", display=None,
                response_id="linked", system=1, input_tokens=2, cache_read=3,
                output_tokens=4, reasoning=5,
            ) + _field_bytes(4, b"execution-a")
            _conversation(database, [generation])
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute("ALTER TABLE steps ADD COLUMN metadata BLOB")
                for idx, seconds in [(1, epoch + 20), (2, epoch)]:
                    metadata = _field_bytes(12, b"execution-a") + _field_bytes(1, _field_varint(1, seconds))
                    connection.execute("INSERT OR REPLACE INTO steps (idx, metadata) VALUES (?, ?)", (idx, metadata))
            os.utime(database, (epoch + 172800, epoch + 172800))
            history = read_antigravity_cli_history(root)
        self.assertEqual(list(history.days), [_local_day(epoch * 1000)])
        self.assertEqual(history.hours[epoch // 3600 * 3600]["gemini-3.8-flash"].total_tokens, 15)
        self.assertEqual(history.undated_generations, 0)

    def test_unmatched_execution_is_excluded_but_timed_unknown_model_is_counted(self) -> None:
        epoch = int(datetime(2026, 9, 6, 12).timestamp())
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            def row(timestamp, model, response):
                return _generation(timestamp_seconds=timestamp, model=model, display=None,
                    response_id=response, system=1, input_tokens=2, cache_read=0,
                    output_tokens=3, reasoning=0) + _field_bytes(4, b"unmatched")
            _conversation(root / "conversation.db", [row(None, "gemini-3.8-flash", "missing"), row(epoch, None, "timed")])
            history = read_antigravity_cli_history(root)
        self.assertEqual(history.undated_generations, 1)
        self.assertEqual(history.cumulative.total_tokens, 6)
        self.assertEqual(history.days[_local_day(epoch * 1000)]["unknown"].total_tokens, 6)

    def test_exact_gemini_price_reference_rejects_unknown_model_ids(self) -> None:
        estimate = estimate_antigravity_text_api_cost({
            "gemini-3.7-flash": {
                "input_tokens": 100,
                "cache_read_tokens": 500,
                "output_tokens": 30,
                "reasoning_tokens": 10,
            },
            "display-name-is-not-an-id": {
                "input_tokens": 1,
                "cache_read_tokens": 2,
                "output_tokens": 3,
                "reasoning_tokens": 4,
            },
        }, usage_date="2026-12-19")
        self.assertAlmostEqual(estimate.total_cost_usd, 0.0002625)
        self.assertEqual(estimate.priced_tokens, 640)
        self.assertEqual(estimate.unpriced_tokens, 10)

    def test_explicit_claude_and_gemini_aliases_and_experimental_flash_reference_are_priced_without_guessing_other_aliases(self) -> None:
        estimate = estimate_antigravity_text_api_cost({
            "claude-opus-4-6-thinking": {"input_tokens": 1_000_000},
            "gemini-3.1-pro-low": {"input_tokens": 1_000_000},
            "gemini-3.7-flash-exp-b": {"input_tokens": 1_000_000},
            "gemini-pro-default": {"input_tokens": 1_000_000},
        }, usage_date="2026-12-19")
        self.assertAlmostEqual(estimate.total_cost_usd, 9.75)
        self.assertEqual(estimate.priced_tokens, 4_000_000)
        self.assertEqual(estimate.unpriced_tokens, 0)

    def test_variant_projection_retains_observed_id_and_uses_each_usage_dates_price(self) -> None:
        dates = (datetime(2026, 10, 12, 12), datetime(2026, 11, 30, 12), datetime(2026, 12, 1, 12))
        model = "gemini-4-argon-trial"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _conversation(root / "conversation.db", [
                _generation(timestamp_seconds=int(day.timestamp()), model=model, display=None,
                            response_id=f"price-{index}", system=0, input_tokens=1_000_000,
                            cache_read=0, output_tokens=0, reasoning=0)
                for index, day in enumerate(dates)
            ])
            result = AntigravityUsageCollector(conversations_finder=lambda: root).collect(
                CollectorContext({"epoch": datetime(2026, 12, 2, 12).timestamp()}, {}))
        self.assertEqual(result.snapshot["usage"]["cumulative"]["tokens"], 3_000_000)
        self.assertEqual([row["id"] for row in result.snapshot["models"]], [model])
        reference = result.snapshot["models"][0]["price_reference"]
        self.assertEqual(reference["model"], "gemini-4-argon")
        self.assertEqual(reference["match"], "base-reference")
        self.assertFalse(reference["suspected_rollout"])
        self.assertEqual(reference["marker_kind"], "trial")
        daily = result.snapshot["pricing"]["daily"]
        self.assertEqual([row["reference"]["cost_usd"] for row in daily], [0, 2, 4])
        self.assertEqual(daily[0]["reference"]["unpriced_tokens"], 1_000_000)
        self.assertEqual(daily[1]["reference"]["models"][0]["id"], model)
        self.assertEqual(daily[1]["reference"]["models"][0]["price_reference"]["model"], "gemini-4-argon")
        self.assertEqual(daily[1]["reference"]["models"][0]["price_reference"]["marker_kind"], "trial")
        metrics = {metric["id"]: metric["value"] for group in result.snapshot["details"] for metric in group["metrics"]}
        self.assertEqual(metrics["antigravity-api-cumulative"], 6)
        self.assertEqual(metrics["antigravity-api-base-reference-tokens"], 2_000_000)
        self.assertEqual(metrics["antigravity-api-unpriced-tokens"], 1_000_000)

    def test_collector_deltas_only_new_local_generation_metadata(self) -> None:
        epoch = datetime(2026, 8, 22, 12).timestamp()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / "conversation.db"
            _conversation(database, [
                _generation(
                    timestamp_seconds=int(epoch), model="gemini-3.7-flash", display="Gemini 3.7 Flash",
                    response_id="response-a", system=100, input_tokens=200, cache_read=0,
                    output_tokens=30, reasoning=10,
                ),
            ])
            collector = AntigravityUsageCollector(conversations_finder=lambda: root, poll_seconds=1)
            collector.collect(CollectorContext({"epoch": epoch}, {}))
            with closing(sqlite3.connect(database)) as connection:
                connection.execute(
                    "INSERT INTO gen_metadata (idx, data) VALUES (?, ?)",
                    (1, _generation(
                        timestamp_seconds=int(epoch), model="gemini-3.7-flash", display="Gemini 3.7 Flash",
                        response_id="response-b", system=100, input_tokens=10, cache_read=20,
                        output_tokens=40, reasoning=0,
                    )),
                )
                connection.commit()
            next_result = collector.collect(CollectorContext({"epoch": epoch + 2}, {}))

        self.assertEqual(sum(point.value for point in next_result.points if point.metric == "ai.tokens.total"), 170)
        self.assertEqual(sum(point.value for point in next_result.points if point.metric == "ai.tokens.input"), 110)
        self.assertEqual(sum(point.value for point in next_result.points if point.metric == "ai.tokens.cache_read"), 20)

    def test_discovery_uses_explicit_directory_and_retains_cli_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.assertEqual(discover_antigravity_conversations(directory)[0], directory.resolve())
            self.assertEqual(discover_antigravity_cli_conversations(directory), directory)

    def test_missing_generation_table_fails_closed(self) -> None:
        epoch = datetime(2026, 8, 22, 12).timestamp()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with closing(sqlite3.connect(root / "invalid.db")):
                pass
            result = AntigravityUsageCollector(conversations_finder=lambda: root).collect(
                CollectorContext({"epoch": epoch}, {}),
            )

        self.assertEqual(result.status, "error")
        self.assertTrue(result.snapshot["available"])


if __name__ == "__main__":
    unittest.main()
