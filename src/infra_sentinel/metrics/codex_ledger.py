"""Transactional checkpoints for the privacy-minimal Codex rollout ledger."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, tzinfo
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Iterable

from infra_sentinel.resources.ai.codex_sampling import (
    LEDGER_SCHEMA, MAX_LEDGER_SCAN_BYTES, CodexRolloutLedger, LedgerUpdate,
    RolloutAuditDay, update_codex_rollout_ledger,
)


CHECKPOINT_FILENAME = "codex-rollout-ledger.sqlite3"
_CHECKPOINT_VERSION = 1


class _Fingerprints:
    """Look up only fingerprints touched by the newly observed rollout tails."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def __contains__(self, fingerprint: str) -> bool:
        return self.connection.execute(
            "SELECT 1 FROM codex_fingerprints WHERE hash = ?", (bytes.fromhex(fingerprint),),
        ).fetchone() is not None


def _checkpoint_metadata(connection: sqlite3.Connection) -> sqlite3.Row | None:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version == 0:
        return None
    if version != _CHECKPOINT_VERSION:
        raise sqlite3.DatabaseError("unsupported Codex checkpoint version")
    row = connection.execute("SELECT * FROM codex_checkpoint WHERE id = 1").fetchone()
    if row is None or row["ledger_schema"] != LEDGER_SCHEMA:
        raise sqlite3.DatabaseError("invalid Codex checkpoint metadata")
    return row


def _write_records(connection: sqlite3.Connection, records: Iterable[tuple[str, str, dict[str, Any]]]) -> None:
    connection.executemany("""
        INSERT INTO codex_records (kind, key, payload) VALUES (?, ?, ?)
        ON CONFLICT (kind, key) DO UPDATE SET payload = excluded.payload
    """, ((kind, key, json.dumps(data, separators=(",", ":"))) for kind, key, data in records))


class CodexLedgerStore:
    """Move complete legacy state once, then commit only changed records and keys."""

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / CHECKPOINT_FILENAME
        self.legacy_path = self.path.with_suffix(".json")

    def _connect(self, *, write: bool = False) -> sqlite3.Connection:
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(descriptor)
        connection = sqlite3.connect(self.path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True)
        connection.row_factory = sqlite3.Row
        return connection

    def ready(self) -> bool:
        if not self.path.is_file():
            return False
        with closing(self._connect()) as connection:
            return _checkpoint_metadata(connection) is not None

    def load(self, *, include_fingerprints: bool = False) -> CodexRolloutLedger:
        """Read one checkpoint snapshot, optionally including the full exact index."""
        if not self.path.is_file():
            return CodexRolloutLedger()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            metadata = _checkpoint_metadata(connection)
            if metadata is None:
                return CodexRolloutLedger()
            ledger = CodexRolloutLedger(
                updated_at=metadata["updated_at"], rebuilt_at=metadata["rebuilt_at"],
                partial=bool(metadata["partial"]), checkpoint_revision=metadata["revision"],
            )
            for kind, key, raw in connection.execute("SELECT kind, key, payload FROM codex_records"):
                data = json.loads(raw)
                if kind == "file" and isinstance(data, dict):
                    ledger.files[key] = data
                elif kind == "day":
                    ledger.days[key] = RolloutAuditDay.from_payload(data)
                elif kind == "hour":
                    ledger.hours[key] = RolloutAuditDay.from_payload(data)
                else:
                    raise sqlite3.DatabaseError("invalid Codex checkpoint record")
            if include_fingerprints:
                ledger.dedup_keys = {value.hex() for (value,) in connection.execute("SELECT hash FROM codex_fingerprints")}
            return ledger

    def open_or_import(self) -> CodexRolloutLedger:
        """Import the existing JSON checkpoint without replaying source files."""
        ledger = self.load()
        if ledger.rebuilt_at or not self.legacy_path.is_file():
            return ledger
        legacy = CodexRolloutLedger.from_payload(json.loads(self.legacy_path.read_bytes()))
        if not legacy.rebuilt_at:
            raise sqlite3.DatabaseError("existing Codex JSON checkpoint could not be imported")
        self.seed(legacy)
        return self.load()

    def seed(self, ledger: CodexRolloutLedger) -> bool:
        """Publish a full checkpoint atomically. An established checkpoint wins."""
        if not ledger.rebuilt_at:
            raise ValueError("Codex checkpoint requires a completed initial scan")
        with closing(self._connect(write=True)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if _checkpoint_metadata(connection) is not None:
                return False
            connection.execute("""
                CREATE TABLE codex_checkpoint (
                    id INTEGER PRIMARY KEY CHECK (id = 1), ledger_schema TEXT NOT NULL,
                    rebuilt_at TEXT NOT NULL, updated_at TEXT, partial INTEGER NOT NULL,
                    revision INTEGER NOT NULL
                )
            """)
            connection.execute("""
                CREATE TABLE codex_records (
                    kind TEXT NOT NULL, key TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY (kind, key)
                ) WITHOUT ROWID
            """)
            connection.execute("CREATE TABLE codex_fingerprints (hash BLOB PRIMARY KEY) WITHOUT ROWID")
            _write_records(connection, (("file", key, value) for key, value in ledger.files.items()))
            _write_records(connection, (("day", key, day.as_payload()) for key, day in ledger.days.items()))
            _write_records(connection, (("hour", key, hour.as_payload()) for key, hour in ledger.hours.items()))
            connection.executemany("INSERT INTO codex_fingerprints VALUES (?)", (
                (bytes.fromhex(key),) for key in sorted(ledger.dedup_keys)
            ))
            connection.execute("INSERT INTO codex_checkpoint VALUES (1, ?, ?, ?, ?, 1)", (
                LEDGER_SCHEMA, ledger.rebuilt_at, ledger.updated_at, int(ledger.partial),
            ))
            connection.execute(f"PRAGMA user_version = {_CHECKPOINT_VERSION}")
        ledger.checkpoint_revision = 1
        return True

    def scan(
        self, ledger: CodexRolloutLedger, roots: Iterable[Path], *, timezone: tzinfo, now: datetime,
        max_scan_bytes: int = MAX_LEDGER_SCAN_BYTES,
    ) -> LedgerUpdate:
        """Advance offsets, time buckets and fingerprints in a single transaction.

        The caller reloads the in-memory ledger if the scan or commit fails.
        """
        with closing(self._connect(write=True)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            metadata = _checkpoint_metadata(connection)
            if metadata is None or ledger.checkpoint_revision != metadata["revision"]:
                raise sqlite3.OperationalError("Codex checkpoint changed and must be reloaded")
            revision = metadata["revision"]
            result = update_codex_rollout_ledger(
                roots, ledger, timezone=timezone, now=now,
                max_scan_bytes=max_scan_bytes, dedup_lookup=_Fingerprints(connection),
            )
            _write_records(connection, (("file", key, ledger.files[key]) for key in result.changed_files))
            _write_records(connection, (("day", key, ledger.days[key].as_payload()) for key in result.changed_days))
            _write_records(connection, (("hour", key, ledger.hours[key].as_payload()) for key in result.changed_hours))
            connection.executemany("DELETE FROM codex_records WHERE kind = 'hour' AND key = ?", (
                (key,) for key in result.removed_hours
            ))
            connection.executemany("INSERT INTO codex_fingerprints VALUES (?)", (
                (bytes.fromhex(key),) for key in result.added_fingerprints
            ))
            if (result.changed_files or result.changed_days or result.changed_hours or result.removed_hours
                    or result.added_fingerprints or ledger.partial != bool(metadata["partial"])):
                revision += 1
                connection.execute("UPDATE codex_checkpoint SET updated_at = ?, partial = ?, revision = ? WHERE id = 1", (
                    ledger.updated_at, int(ledger.partial), revision,
                ))
        ledger.checkpoint_revision = revision
        return result
