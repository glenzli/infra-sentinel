from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from infra_sentinel.resources.ai.codex_sampling import (  # noqa: E402
    CodexRolloutLedger,
    RolloutAuditDay,
    discover_codex_rollout_roots,
    audit_codex_rollouts,
    audit_codex_rollout_ledger,
    load_codex_rollout_ledger,
    rebuild_codex_rollout_ledger,
    save_codex_rollout_ledger,
    update_codex_rollout_ledger,
)
from infra_sentinel.resources.ai.codex_pricing import estimate_standard_api_cost  # noqa: E402
from infra_sentinel.resources.ai.codex_callers import MAX_CODEX_CALLERS, add_caller_tokens, caller_rows


NOW = datetime(2026, 8, 22, 12, tzinfo=timezone.utc)


def record(record_type: str, payload: dict[str, object], timestamp: str = "2026-08-21T12:00:00Z") -> str:
    return json.dumps({"type": record_type, "timestamp": timestamp, "payload": payload}, separators=(",", ":")) + "\n"


def context(model: str, timestamp: str = "2026-08-22T00:59:00Z", *, turn_id: str | None = None) -> str:
    payload: dict[str, object] = {"model": model}
    if turn_id is not None:
        payload["turn_id"] = turn_id
    return record("turn_context", payload, timestamp)


def task_started(turn_id: str, timestamp: str) -> str:
    return record("event_msg", {"type": "task_started", "turn_id": turn_id}, timestamp)


def cumulative_usage(last_total: int, cumulative_total: int, timestamp: str) -> str:
    def fields(total: int) -> dict[str, int]:
        return {
            "input_tokens": total,
            "cached_input_tokens": 0,
            "cache_write_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_output_tokens": 0,
            "total_tokens": total,
        }

    return record("event_msg", {
        "type": "token_count",
        "info": {
            "last_token_usage": fields(last_total),
            "total_token_usage": fields(cumulative_total),
        },
    }, timestamp)


class CodexJsonlSamplingTests(unittest.TestCase):
    def test_callers_are_bounded_additive_and_preserve_unlabelled_usage(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for index, (caller, tokens) in enumerate([
                ("Codex Desktop", 100), ("math-gauge", 45), ("/private/path", 15),
            ]):
                source = root / f"rollout-{index}.jsonl"
                usage = cumulative_usage(tokens, tokens, "2026-08-22T01:00:00Z")
                source.write_text(
                    record("session_meta", {"id": f"private-session-{index}", "originator": caller})
                    + context("gpt-5.6-sol") + usage + usage,
                )
            ledger = rebuild_codex_rollout_ledger([root], timezone=timezone.utc, now=NOW)
            audit = audit_codex_rollout_ledger([root], ledger, timezone=timezone.utc)
            for day in (ledger.days["2026-08-22"], audit.days["2026-08-22"], next(iter(ledger.hours.values()))):
                self.assertEqual(day.composition.total_tokens, 160)
                self.assertEqual(caller_rows(160, day.caller_tokens), [
                    {"id": "Codex Desktop", "tokens": 100}, {"id": "math-gauge", "tokens": 45},
                    {"id": "__unattributed__", "tokens": 15},
                ])
            self.assertNotIn("/private/path", json.dumps(ledger.as_payload()))
        bounded = RolloutAuditDay()
        for index in range(MAX_CODEX_CALLERS + 3):
            add_caller_tokens(bounded.caller_tokens, f"caller-{index}", 1)
        self.assertEqual(bounded.caller_tokens["__other__"], 3)
        self.assertEqual(RolloutAuditDay.from_payload(bounded.as_payload()).caller_tokens, bounded.caller_tokens)

    def test_checkpoint_audit_replays_source_prefix_without_trusting_stored_totals(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            rollout = root / "rollout-prefix.jsonl"
            rollout.write_text(context("gpt-5.6-sol") + cumulative_usage(100, 100, "2026-08-22T01:00:00Z"), encoding="utf-8")
            ledger = rebuild_codex_rollout_ledger([root], timezone=timezone.utc, now=NOW)
            captured_size = rollout.stat().st_size
            with rollout.open("a", encoding="utf-8") as stream:
                stream.write(cumulative_usage(50, 150, "2026-08-22T02:00:00Z") + '{"incomplete":')
            (root / "rollout-new.jsonl").write_text(cumulative_usage(25, 25, "2026-08-22T03:00:00Z"), encoding="utf-8")
            ledger.days.clear()  # Reference replay must ignore stored accounting.
            before = rollout.read_bytes()
            audit = audit_codex_rollout_ledger([root], ledger, timezone=timezone.utc)
            self.assertEqual(audit.read_errors, 0)
            self.assertEqual(audit.scanned_files, 1)
            self.assertEqual(audit.bytes_scanned, captured_size)
            self.assertEqual(audit.days["2026-08-22"].composition.total_tokens, 100)
            self.assertEqual(rollout.read_bytes(), before)

    def test_checkpoint_audit_follows_archive_move_and_reports_missing_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            live, archived = Path(temporary) / "sessions", Path(temporary) / "archived_sessions"
            live.mkdir()
            archived.mkdir()
            rollout = live / "rollout-move.jsonl"
            rollout.write_text(cumulative_usage(100, 100, "2026-08-22T01:00:00Z"), encoding="utf-8")
            ledger = rebuild_codex_rollout_ledger([live, archived], timezone=timezone.utc, now=NOW)
            moved = archived / rollout.name
            rollout.replace(moved)
            audit = audit_codex_rollout_ledger([live, archived], ledger, timezone=timezone.utc)
            self.assertEqual(audit.read_errors, 0)
            self.assertEqual(audit.days["2026-08-22"].composition.total_tokens, 100)
            moved.write_bytes(b"{}\n")
            self.assertEqual(audit_codex_rollout_ledger([live, archived], ledger, timezone=timezone.utc).read_errors, 1)
            moved.unlink()
            self.assertEqual(audit_codex_rollout_ledger([live, archived], ledger, timezone=timezone.utc).read_errors, 1)

    def test_checkpoint_audit_rejects_a_boundary_inside_a_record(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            rollout = root / "rollout-cut.jsonl"
            rollout.write_text(cumulative_usage(100, 100, "2026-08-22T01:00:00Z"), encoding="utf-8")
            ledger = rebuild_codex_rollout_ledger([root], timezone=timezone.utc, now=NOW)
            next(iter(ledger.files.values()))["offset"] -= 1
            audit = audit_codex_rollout_ledger([root], ledger, timezone=timezone.utc)
            self.assertEqual(audit.read_errors, 1)
            self.assertEqual(audit.scanned_files, 0)

    def test_codex_home_selects_only_live_and_archived_rollouts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "portable codex"
            live = home / "sessions"
            archived = home / "archived_sessions"
            live.mkdir(parents=True)
            archived.mkdir()
            with patch.dict("os.environ", {"CODEX_HOME": str(home)}):
                self.assertEqual(discover_codex_rollout_roots(), (live.resolve(), archived.resolve()))
                self.assertEqual(discover_codex_rollout_roots([archived]), (archived.resolve(),))

    def test_durable_ledger_rebuilds_once_then_ingests_only_appended_usage(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "sessions"
            root.mkdir()
            rollout = root / "rollout-2026-08-22-ledger.jsonl"
            rollout.write_text(
                record("session_meta", {"thread_source": "user"})
                + context("gpt-5.6-sol")
                + cumulative_usage(100, 100, "2026-08-22T01:00:00Z")
                + cumulative_usage(50, 150, "2026-08-22T01:01:00Z")
                + cumulative_usage(20, 20, "2026-08-22T01:02:00Z"),
                encoding="utf-8",
            )
            ledger = rebuild_codex_rollout_ledger([root], timezone=timezone.utc, now=NOW)
            checkpoint = Path(temporary) / "codex-rollout-ledger.json"
            save_codex_rollout_ledger(checkpoint, ledger)
            reloaded = load_codex_rollout_ledger(checkpoint)
            with rollout.open("a", encoding="utf-8") as handle:
                handle.write(cumulative_usage(30, 50, "2026-08-22T01:03:00Z"))
            update = update_codex_rollout_ledger(
                [root], reloaded, timezone=timezone.utc, now=NOW, max_scan_bytes=None,
            )
            repeated = update_codex_rollout_ledger(
                [root], reloaded, timezone=timezone.utc, now=NOW, max_scan_bytes=None,
            )
            rollout.unlink()
            retained = update_codex_rollout_ledger(
                [root], reloaded, timezone=timezone.utc, now=NOW, max_scan_bytes=None,
            )

        self.assertEqual(ledger.cumulative().total_tokens, 170)
        self.assertEqual(
            {int(hour): usage.composition.total_tokens for hour, usage in ledger.hours.items()},
            {
                int(datetime(2026, 8, 22, 0, tzinfo=timezone.utc).timestamp()): 100,
                int(datetime(2026, 8, 22, 1, tzinfo=timezone.utc).timestamp()): 70,
            },
        )
        self.assertEqual([increment.usage["total_tokens"] for increment in update.increments], [30])
        self.assertEqual(reloaded.cumulative().total_tokens, 200)
        self.assertEqual(reloaded.hours[str(int(datetime(2026, 8, 22, 1, tzinfo=timezone.utc).timestamp()))].composition.total_tokens, 100)
        self.assertEqual(repeated.increments, ())
        self.assertEqual(retained.increments, ())
        self.assertEqual(reloaded.days["2026-08-22"].counter_resets, 1)
        self.assertFalse(reloaded.partial)

    def test_ledger_marker_survives_move_from_live_to_archive_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            live = base / "sessions"
            archived = base / "archived_sessions"
            live.mkdir()
            archived.mkdir()
            rollout = live / "rollout-2026-08-22-moved.jsonl"
            rollout.write_text(
                cumulative_usage(40, 40, "2026-08-22T03:00:00Z"), encoding="utf-8",
            )
            ledger = rebuild_codex_rollout_ledger([live, archived], timezone=timezone.utc, now=NOW)
            moved = archived / rollout.name
            rollout.replace(moved)
            update = update_codex_rollout_ledger(
                [live, archived], ledger, timezone=timezone.utc, now=NOW, max_scan_bytes=None,
            )

        self.assertEqual(ledger.cumulative().total_tokens, 40)
        self.assertEqual(update.increments, ())
        self.assertEqual(len(ledger.files), 1)

    def test_invalid_ledger_schema_rebuilds_from_empty_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkpoint = Path(temporary) / "ledger.json"
            checkpoint.write_text('{"schema":"old","days":{"2026-08-22":{"total_tokens":99}}}', encoding="utf-8")
            ledger = load_codex_rollout_ledger(checkpoint)

        self.assertIsInstance(ledger, CodexRolloutLedger)
        self.assertEqual(ledger.days, {})
        self.assertEqual(ledger.files, {})

    def test_audit_uses_last_usage_suppresses_duplicates_and_counts_resets(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "sessions"
            rollout = root / "2026" / "08" / "20" / "rollout.jsonl"
            rollout.parent.mkdir(parents=True)
            rollout.write_text(
                record("session_meta", {"session_id": "session-1", "thread_source": "user"})
                + context("gpt-5.6-sol")
                + cumulative_usage(100, 100, "2026-08-22T01:00:00Z")
                + cumulative_usage(100, 100, "2026-08-22T01:01:00Z")
                + cumulative_usage(50, 150, "2026-08-22T01:02:00Z")
                + cumulative_usage(20, 20, "2026-08-22T01:03:00Z"),
                encoding="utf-8",
            )
            audit = audit_codex_rollouts(
                [root], start_day=NOW.date().replace(day=22), end_day=NOW.date().replace(day=22), timezone=timezone.utc,
            )

        day = audit.days["2026-08-22"]
        self.assertEqual(day.composition.total_tokens, 170)
        self.assertEqual(day.composition.events, 3)
        self.assertEqual(day.token_records, 4)
        self.assertEqual(day.duplicate_snapshots, 1)
        self.assertEqual(day.counter_resets, 1)
        self.assertEqual(day.delta_last_mismatches, 0)
        self.assertEqual(day.source_tokens, {"user": 170})
        self.assertEqual(day.composition.models, {"gpt-5.6-sol": 170})

    def test_audit_first_record_uses_last_usage_instead_of_inherited_cumulative_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "sessions"
            root.mkdir()
            (root / "rollout-2026-08-22-fork.jsonl").write_text(
                record("session_meta", {
                    "session_id": "fork-1", "thread_source": "subagent", "forked_from_id": "not-retained",
                })
                + context("gpt-5.6-terra")
                + cumulative_usage(25, 1_025, "2026-08-22T02:00:00Z")
                + cumulative_usage(30, 1_055, "2026-08-22T02:01:00Z"),
                encoding="utf-8",
            )
            audit = audit_codex_rollouts(
                [root], start_day=NOW.date().replace(day=22), end_day=NOW.date().replace(day=22), timezone=timezone.utc,
            )

        day = audit.days["2026-08-22"]
        self.assertEqual(day.composition.total_tokens, 55)
        self.assertEqual(day.source_tokens, {"subagent": 55})
        self.assertEqual(day.delta_last_mismatches, 0)

    def test_audit_suppresses_retimestamped_parent_history_in_nested_subagents(self) -> None:
        root_id = "019fa000-0000-7000-8000-000000000001"
        child_id = "019fa100-0000-7000-8000-000000000001"
        child_turn = "019fa101-0000-7000-8000-000000000001"
        grandchild_id = "019fa200-0000-7000-8000-000000000001"
        grandchild_turn = "019fa201-0000-7000-8000-000000000001"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "sessions"
            root.mkdir()
            (root / "rollout-root.jsonl").write_text(
                record("session_meta", {"id": root_id, "thread_source": "user", "originator": "Codex Desktop"})
                + context("gpt-5.6-sol")
                + cumulative_usage(100, 100, "2026-08-22T01:00:00Z")
                + cumulative_usage(50, 150, "2026-08-22T01:01:00Z"),
                encoding="utf-8",
            )
            (root / "rollout-child.jsonl").write_text(
                record("session_meta", {
                    "id": child_id, "parent_thread_id": root_id, "thread_source": "subagent", "originator": "math-gauge",
                })
                + record("session_meta", {"id": root_id, "thread_source": "user", "originator": "Codex Desktop"})
                + cumulative_usage(100, 100, "2026-08-22T02:00:00Z")
                + cumulative_usage(50, 150, "2026-08-22T02:00:01Z")
                + task_started(child_turn, "2026-08-22T02:00:01.500Z")
                + context("gpt-5.6-sol", "2026-08-22T02:00:01.600Z", turn_id=child_turn)
                + cumulative_usage(30, 180, "2026-08-22T02:00:02Z"),
                encoding="utf-8",
            )
            (root / "rollout-grandchild.jsonl").write_text(
                record("session_meta", {
                    "id": grandchild_id, "parent_thread_id": child_id, "thread_source": "subagent", "originator": "math-gauge",
                })
                + record("session_meta", {"id": child_id, "forked_from_id": root_id, "thread_source": "subagent", "originator": "Codex Desktop"})
                + cumulative_usage(100, 100, "2026-08-22T03:00:00Z")
                + cumulative_usage(50, 150, "2026-08-22T03:00:01Z")
                + cumulative_usage(30, 180, "2026-08-22T03:00:02Z")
                + task_started(grandchild_turn, "2026-08-22T03:00:02.500Z")
                + context("gpt-5.6-sol", "2026-08-22T03:00:02.600Z", turn_id=grandchild_turn)
                + cumulative_usage(20, 200, "2026-08-22T03:00:03Z"),
                encoding="utf-8",
            )
            audit = audit_codex_rollouts(
                [root], start_day=NOW.date().replace(day=22),
                end_day=NOW.date().replace(day=22), timezone=timezone.utc,
            )

        day = audit.days["2026-08-22"]
        self.assertEqual(day.composition.total_tokens, 200)
        self.assertEqual(day.source_tokens, {"subagent": 50, "user": 150})
        self.assertEqual(day.caller_tokens, {"Codex Desktop": 150, "math-gauge": 50})
        self.assertEqual(day.inherited_snapshots, 5)
        self.assertEqual(day.composition.events, 4)

    def test_durable_ledger_suppresses_inherited_prefix_when_child_arrives_later(self) -> None:
        root_id = "019fa000-0000-7000-8000-000000000001"
        child_id = "019fa100-0000-7000-8000-000000000001"
        child_turn = "019fa101-0000-7000-8000-000000000001"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "sessions"
            root.mkdir()
            (root / "rollout-root.jsonl").write_text(
                record("session_meta", {"id": root_id, "thread_source": "user"})
                + cumulative_usage(100, 100, "2026-08-22T01:00:00Z")
                + cumulative_usage(50, 150, "2026-08-22T01:01:00Z"),
                encoding="utf-8",
            )
            ledger = rebuild_codex_rollout_ledger([root], timezone=timezone.utc, now=NOW)
            (root / "rollout-child.jsonl").write_text(
                record("session_meta", {
                    "id": child_id, "parent_thread_id": root_id, "thread_source": "subagent",
                })
                + record("session_meta", {"id": root_id, "thread_source": "user"})
                + cumulative_usage(100, 100, "2026-08-22T02:00:00Z")
                + cumulative_usage(50, 150, "2026-08-22T02:00:01Z")
                + task_started(child_turn, "2026-08-22T02:00:01.500Z")
                + context("gpt-5.6-sol", "2026-08-22T02:00:01.600Z", turn_id=child_turn)
                + cumulative_usage(30, 180, "2026-08-22T02:00:02Z"),
                encoding="utf-8",
            )
            update = update_codex_rollout_ledger(
                [root], ledger, timezone=timezone.utc, now=NOW, max_scan_bytes=None,
            )

        self.assertEqual(ledger.cumulative().total_tokens, 180)
        self.assertEqual([increment.usage["total_tokens"] for increment in update.increments], [30])
        self.assertEqual(ledger.days["2026-08-22"].inherited_snapshots, 2)
        self.assertEqual(len(ledger.dedup_keys), 3)

    def test_audit_suppresses_retimestamped_middle_segment_without_merging_distinct_totals(self) -> None:
        root_id = "019fa000-0000-7000-8000-000000000001"
        child_id = "019fa100-0000-7000-8000-000000000001"
        child_turn = "019fa101-0000-7000-8000-000000000001"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "sessions"
            root.mkdir()
            (root / "rollout-root.jsonl").write_text(
                record("session_meta", {"id": root_id, "thread_source": "user"})
                + cumulative_usage(100, 100, "2026-08-22T01:00:00Z")
                + cumulative_usage(50, 150, "2026-08-22T01:01:00Z")
                + cumulative_usage(30, 180, "2026-08-22T01:02:00Z"),
                encoding="utf-8",
            )
            (root / "rollout-child.jsonl").write_text(
                record("session_meta", {
                    "id": child_id, "parent_thread_id": root_id, "thread_source": "subagent",
                })
                + record("session_meta", {"id": root_id, "thread_source": "user"})
                + cumulative_usage(50, 150, "2026-08-22T02:00:00Z")
                + cumulative_usage(30, 180, "2026-08-22T02:00:01Z")
                + task_started(child_turn, "2026-08-22T02:00:01.500Z")
                + context("gpt-5.6-sol", "2026-08-22T02:00:01.600Z", turn_id=child_turn)
                + cumulative_usage(20, 200, "2026-08-22T02:00:02Z"),
                encoding="utf-8",
            )
            (root / "rollout-independent.jsonl").write_text(
                record("session_meta", {"id": "independent", "thread_source": "user"})
                + cumulative_usage(20, 20, "2026-08-22T03:00:00Z"),
                encoding="utf-8",
            )
            audit = audit_codex_rollouts(
                [root], start_day=NOW.date().replace(day=22),
                end_day=NOW.date().replace(day=22), timezone=timezone.utc,
            )

        day = audit.days["2026-08-22"]
        self.assertEqual(day.composition.total_tokens, 220)
        self.assertEqual(day.inherited_snapshots, 2)

    def test_scoped_dedup_keeps_identical_totals_in_independent_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "sessions"
            root.mkdir()
            for index in (1, 2):
                (root / f"rollout-independent-{index}.jsonl").write_text(
                    record("session_meta", {"id": f"independent-{index}", "thread_source": "user"})
                    + context("gpt-5.6-sol", f"2026-08-22T0{index}:00:00Z")
                    + cumulative_usage(20, 20, f"2026-08-22T0{index}:00:01Z"),
                    encoding="utf-8",
                )
            audit = audit_codex_rollouts(
                [root], start_day=NOW.date().replace(day=22),
                end_day=NOW.date().replace(day=22), timezone=timezone.utc,
            )

        self.assertEqual(audit.days["2026-08-22"].composition.total_tokens, 40)
        self.assertEqual(audit.days["2026-08-22"].inherited_snapshots, 0)

    def test_incremental_fork_gate_survives_checkpoint_before_child_turn_context(self) -> None:
        root_id = "019fa000-0000-7000-8000-000000000001"
        child_id = "019fa100-0000-7000-8000-000000000001"
        child_turn = "019fa101-0000-7000-8000-000000000001"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "sessions"
            root.mkdir()
            rollout = root / "rollout-child.jsonl"
            rollout.write_text(
                record("session_meta", {
                    "id": child_id, "parent_thread_id": root_id, "thread_source": "subagent",
                })
                + record("session_meta", {"id": root_id, "thread_source": "user"})
                + cumulative_usage(100, 100, "2026-08-22T02:00:00Z")
                + task_started(child_turn, "2026-08-22T02:00:01Z"),
                encoding="utf-8",
            )
            ledger = rebuild_codex_rollout_ledger([root], timezone=timezone.utc, now=NOW)
            with rollout.open("a", encoding="utf-8") as handle:
                handle.write(
                    context("gpt-5.6-sol", "2026-08-22T02:00:02Z", turn_id=child_turn)
                    + cumulative_usage(30, 130, "2026-08-22T02:00:03Z")
                )
            update = update_codex_rollout_ledger(
                [root], ledger, timezone=timezone.utc, now=NOW, max_scan_bytes=None,
            )

        self.assertEqual(ledger.cumulative().total_tokens, 30)
        self.assertEqual([increment.usage["total_tokens"] for increment in update.increments], [30])

    def test_audit_includes_continuing_old_rollout_and_deduplicates_archived_copy(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            live = base / "sessions"
            archived = base / "archived_sessions"
            live_rollout = live / "2026" / "08" / "20" / "rollout.jsonl"
            related_rollout = live / "2026" / "08" / "20" / "related.jsonl"
            archived_rollout = archived / "rollout-2026-08-20-copy.jsonl"
            live_rollout.parent.mkdir(parents=True)
            archived.mkdir()
            payload = record("session_meta", {"thread_source": "user"}) + cumulative_usage(
                40, 40, "2026-08-22T03:00:00Z",
            )
            live_rollout.write_text(payload, encoding="utf-8")
            archived_rollout.write_text(payload, encoding="utf-8")
            related_rollout.write_text(
                record("session_meta", {"thread_source": "subagent"})
                + cumulative_usage(60, 60, "2026-08-22T03:01:00Z"),
                encoding="utf-8",
            )
            audit = audit_codex_rollouts(
                [live, archived], start_day=NOW.date().replace(day=22), end_day=NOW.date().replace(day=23), timezone=timezone.utc,
            )

        self.assertEqual(audit.candidate_files, 3)
        self.assertEqual(audit.scanned_files, 2)
        self.assertEqual(audit.duplicate_files, 1)
        self.assertEqual(audit.days["2026-08-22"].composition.total_tokens, 100)

    def test_standard_api_estimate_uses_observed_model_breakdowns_only(self) -> None:
        estimate = estimate_standard_api_cost({
            "gpt-5.6-terra": {
                "input_tokens": 100, "cached_input_tokens": 40,
                "cache_write_input_tokens": 0, "output_tokens": 20,
                "reasoning_output_tokens": 8, "total_tokens": 120,
            },
            "unknown-local-model": {
                "input_tokens": 30, "cached_input_tokens": 0,
                "cache_write_input_tokens": 0, "output_tokens": 10,
                "reasoning_output_tokens": 2, "total_tokens": 40,
            },
        })
        self.assertEqual(estimate.priced_tokens, 120)
        self.assertEqual(estimate.unpriced_tokens, 40)
        self.assertEqual(estimate.models[0].model, "gpt-5.6-terra")
        self.assertAlmostEqual(estimate.models[0].cost_usd, 0.000368)
        self.assertAlmostEqual(estimate.total_cost_usd, 0.000368)

    def test_gpt_5_5_uses_its_published_input_cached_input_and_output_reference(self) -> None:
        estimate = estimate_standard_api_cost({
            "gpt-5.5": {
                "input_tokens": 1_000_000,
                "cached_input_tokens": 400_000,
                "cache_write_input_tokens": 200_000,
                "output_tokens": 1_000_000,
                "total_tokens": 2_000_000,
            },
        })

        # GPT-5.5 had no separate cache-write price: such observed tokens stay
        # on the normal input leg instead of being treated as a zero-cost tier.
        self.assertEqual(estimate.priced_tokens, 2_000_000)
        self.assertAlmostEqual(estimate.total_cost_usd, 33.2)

if __name__ == "__main__":
    unittest.main()
