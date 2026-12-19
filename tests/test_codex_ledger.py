from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest


PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from infra_sentinel.metrics.codex_ledger import CodexLedgerStore
from infra_sentinel.resources.ai.codex_callers import caller_rows
from infra_sentinel.resources.ai.codex_sampling import rebuild_codex_rollout_ledger, save_codex_rollout_ledger


NOW = datetime(2026, 8, 24, 12, tzinfo=timezone.utc)


def usage_event(last: int, total: int, offset: int = 0) -> str:
    def counts(value: int) -> dict[str, int]:
        return {"input_tokens": value, "output_tokens": 0, "cached_input_tokens": 0,
                "reasoning_output_tokens": 0, "total_tokens": value}

    return json.dumps({
        "type": "event_msg", "timestamp": (NOW + timedelta(seconds=offset)).isoformat(),
        "payload": {"type": "token_count", "info": {"last_token_usage": counts(last), "total_token_usage": counts(total)}},
    }) + "\n"


class CodexLedgerStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.rollouts = root / "sessions"
        self.rollouts.mkdir()
        self.source = self.rollouts / "rollout-2026-08-24T11-00-00.jsonl"
        self.other = self.rollouts / "rollout-2026-08-24T10-00-00.jsonl"
        self.source.write_text(usage_event(100, 100))
        self.other.write_text(usage_event(200, 200))
        self.store = CodexLedgerStore(root / "state")

    def seed_legacy(self):
        ledger = rebuild_codex_rollout_ledger((self.rollouts,), timezone=timezone.utc, now=NOW)
        save_codex_rollout_ledger(self.store.legacy_path, ledger)
        return ledger

    def append(self, last: int, total: int) -> None:
        with self.source.open("a") as stream:
            stream.write(usage_event(last, total, offset=1))

    def test_import_and_restart_preserve_history_at_exact_offsets(self) -> None:
        original = self.seed_legacy()
        legacy_bytes = self.store.legacy_path.read_bytes()
        ledger = self.store.open_or_import()
        self.assertEqual(self.store.load(include_fingerprints=True).as_payload(), original.as_payload())
        self.assertFalse(ledger.dedup_keys)
        self.append(35, 135)
        result = self.store.scan(ledger, (self.rollouts,), timezone=timezone.utc, now=NOW)
        self.assertEqual(len(result.changed_files), 1)
        self.assertEqual(len(result.added_fingerprints), 1)
        self.assertTrue(set(ledger.files) - result.changed_files)
        self.assertEqual([increment.usage["total_tokens"] for increment in result.increments], [35])
        restarted = self.store.open_or_import()
        replay = self.store.scan(restarted, (self.rollouts,), timezone=timezone.utc, now=NOW)
        self.assertEqual(replay.increments, ())
        self.assertEqual(restarted.checkpoint_revision, ledger.checkpoint_revision)
        self.assertEqual(restarted.cumulative().total_tokens, 335)
        self.assertEqual(self.store.legacy_path.read_bytes(), legacy_bytes)
        with closing(sqlite3.connect(self.store.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*), MIN(length(hash)) FROM codex_fingerprints").fetchone(), (3, 32))
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_old_checkpoint_attributes_new_tails_without_reclassifying_history(self) -> None:
        header = json.dumps({
            "type": "session_meta",
            "payload": {"id": "private-session", "originator": "math-gauge", "thread_source": "user"},
        }) + "\n"
        self.source.write_text(header + usage_event(100, 100))
        old = self.seed_legacy().as_payload()
        for item in [*old["days"].values(), *old["hours"].values()]:
            item.pop("caller_tokens")
        for item in old["files"].values():
            item.pop("caller")
        self.store.legacy_path.write_text(json.dumps(old))
        ledger = self.store.open_or_import()
        self.append(35, 135)
        result = self.store.scan(ledger, (self.rollouts,), timezone=timezone.utc, now=NOW)
        self.assertEqual([increment.caller for increment in result.increments], ["math-gauge"])
        restarted = self.store.open_or_import()
        self.assertEqual(restarted.cumulative().total_tokens, 335)
        day = restarted.days["2026-08-24"]
        self.assertEqual(caller_rows(day.composition.total_tokens, day.caller_tokens), [
            {"id": "math-gauge", "tokens": 35}, {"id": "__unattributed__", "tokens": 300},
        ])
        self.assertEqual(self.store.scan(restarted, (self.rollouts,), timezone=timezone.utc, now=NOW).increments, ())
        self.assertEqual(self.store.load().days["2026-08-24"].caller_tokens, {"math-gauge": 35})

    def test_failed_transaction_leaves_offsets_totals_and_dedup_unchanged(self) -> None:
        original = self.seed_legacy()
        ledger = self.store.open_or_import()
        self.append(35, 135)
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            connection.execute("""
                CREATE TRIGGER fixture_reject BEFORE INSERT ON codex_fingerprints
                BEGIN SELECT RAISE(ABORT, 'fixture transaction failure'); END
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.scan(ledger, (self.rollouts,), timezone=timezone.utc, now=NOW)
        self.assertEqual(self.store.load(include_fingerprints=True).as_payload(), original.as_payload())
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            connection.execute("DROP TRIGGER fixture_reject")
        new = self.store.load()
        self.store.scan(new, (self.rollouts,), timezone=timezone.utc, now=NOW)
        self.assertEqual(self.store.load().cumulative().total_tokens, 335)

    def test_stale_writer_is_rejected_and_rollover_persists_without_new_bytes(self) -> None:
        self.seed_legacy()
        stale = self.store.open_or_import()
        current = self.store.load()
        self.assertTrue(current.hours)
        result = self.store.scan(current, (self.rollouts,), timezone=timezone.utc, now=NOW + timedelta(days=1))
        self.assertEqual(result.scanned_bytes, 0)
        self.assertTrue(result.removed_hours)
        self.assertEqual(self.store.load().hours, {})
        self.assertEqual(self.store.load().cumulative().total_tokens, 300)
        with self.assertRaises(sqlite3.OperationalError):
            self.store.scan(stale, (self.rollouts,), timezone=timezone.utc, now=NOW)

    def test_missing_source_files_remain_in_history_after_import(self) -> None:
        original = self.seed_legacy()
        self.source.unlink()
        self.other.unlink()
        self.store.open_or_import()
        self.assertEqual(self.store.load(include_fingerprints=True).as_payload(), original.as_payload())


if __name__ == "__main__":
    unittest.main()
