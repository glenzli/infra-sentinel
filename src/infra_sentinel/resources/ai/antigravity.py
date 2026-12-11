"""Privacy-bounded Antigravity token usage collector.

Antigravity, Antigravity IDE, and Antigravity CLI keep local conversation
databases below ~/.gemini/<store>/conversations. Their generation metadata is an
opaque protobuf blob. This adapter decodes only bounded token counters, model
identifiers, response de-duplication identifiers, and generation timestamps. It
reads only bounded step metadata for execution-linked timestamps, never
reads text-bearing conversation payloads, and never persists a
copied database row or protobuf blob.

This is an internal client format, not an account-quota API. The normalized
values are local generation metadata, useful for trends but not a provider bill
or remaining subscription quota.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
import os
from pathlib import Path
import sqlite3
import time
from typing import Any

from infra_sentinel.core.collectors import Collection, CollectorCapability, CollectorContext
from infra_sentinel.core.model import MetricPoint
from infra_sentinel.resources.ai.performance import PerformanceSample, model_performance_details
from infra_sentinel.resources.ai.contract import (
    ai_usage_snapshot,
    daily_usage,
    hourly_usage,
    pricing_day,
    detail_group,
    localized,
    model_usage,
    token_metric,
    usage_window,
)
from infra_sentinel.resources.ai.antigravity_pricing import (
    AntigravityApiEstimate,
    estimate_antigravity_text_api_cost,
    resolve_antigravity_reference,
)
from infra_sentinel.resources.ai.pricing_catalog import PriceCatalogLookup, bundled_pricing_catalog


ANTIGRAVITY_POLL_SECONDS = 300
# Compatibility alias for callers that used the early CLI-only collector.
ANTIGRAVITY_CLI_POLL_SECONDS = ANTIGRAVITY_POLL_SECONDS
MAX_DATABASE_FILES = 512
MAX_GENERATIONS_PER_DATABASE = 20_000
MAX_STEPS_PER_DATABASE = 100_000
MAX_METADATA_BYTES = 256 * 1024
MAX_ISOLATED_METADATA_BYTES = 2 * 1024 * 1024
MAX_ISOLATED_SCAN_BYTES = 128 * 1024 * 1024


@dataclass
class _TokenTotals:
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cache_read_tokens: int = 0
    generations: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.reasoning_tokens + self.cache_read_tokens

    def add(self, other: "_TokenTotals") -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.reasoning_tokens += other.reasoning_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.generations += other.generations


@dataclass(frozen=True)
class AntigravityHistory:
    days: dict[str, dict[str, _TokenTotals]]
    hours: dict[int, dict[str, _TokenTotals]]
    sessions: int
    stores: int = 0
    skipped_metadata_rows: int = 0
    undated_generations: int = 0
    model_performance: tuple[PerformanceSample, ...] = ()

    @property
    def cumulative(self) -> _TokenTotals:
        total = _TokenTotals()
        for models in self.days.values():
            for values in models.values():
                total.add(values)
        return total

    def models(self) -> dict[str, _TokenTotals]:
        totals: dict[str, _TokenTotals] = {}
        for models in self.days.values():
            for identifier, values in models.items():
                totals.setdefault(identifier, _TokenTotals()).add(values)
        return totals



class _ProtoReader:
    """Small protobuf wire reader for Antigravity generation metadata only."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self._position = 0

    def _varint(self) -> int | None:
        value = 0
        shift = 0
        while self._position < len(self._payload) and shift < 64:
            byte = self._payload[self._position]
            self._position += 1
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return value
            shift += 7
        return None

    def fields(self) -> Iterator[tuple[int, int, int | bytes | None]]:
        while self._position < len(self._payload):
            tag = self._varint()
            if tag is None or tag >> 3 == 0:
                return
            field, wire = tag >> 3, tag & 0x7
            if wire == 0:
                yield field, wire, self._varint()
                continue
            if wire == 1:
                end = self._position + 8
                if end > len(self._payload):
                    return
                self._position = end
                yield field, wire, None
                continue
            if wire == 2:
                size = self._varint()
                if size is None:
                    return
                end = self._position + size
                if end > len(self._payload):
                    return
                value = self._payload[self._position:end]
                self._position = end
                yield field, wire, value
                continue
            if wire == 5:
                end = self._position + 4
                if end > len(self._payload):
                    return
                self._position = end
                yield field, wire, None
                continue
            return


def _message_field(payload: bytes, wanted: int) -> bytes | None:
    for field, wire, value in _ProtoReader(payload).fields():
        if field == wanted and wire == 2 and isinstance(value, bytes):
            return value
    return None


def _varint_field(payload: bytes, wanted: int) -> int | None:
    for field, wire, value in _ProtoReader(payload).fields():
        if field == wanted and wire == 0 and isinstance(value, int):
            return value
    return None


def _string_field(payload: bytes, wanted: int) -> str | None:
    value = _message_field(payload, wanted)
    if value is None:
        return None
    try:
        decoded = value.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return decoded or None


def _timestamp_millis(payload: bytes) -> int | None:
    seconds = _varint_field(payload, 1)
    nanos = _varint_field(payload, 2) or 0
    if seconds is None or not 0 <= nanos <= 999_999_999:
        return None
    milliseconds = seconds * 1_000 + nanos // 1_000_000
    return milliseconds if 0 < milliseconds < 32_503_680_000_000 else None


@dataclass(frozen=True)
class _Generation:
    model: str | None
    display_model: str | None
    response_id: str | None
    timestamp_millis: int | None
    totals: _TokenTotals
    first_token_ms: float | None = None
    streaming_ms: float | None = None


def _duration_millis(payload: bytes | None) -> float | None:
    if payload is None:
        return None
    values = {}
    for field, wire, value in _ProtoReader(payload).fields():
        if field in (1, 2):
            if field in values or wire != 0 or type(value) is not int:
                return None
            values[field] = value
    seconds, nanos = values.get(1, 0), values.get(2, 0)
    if not 0 <= seconds <= 315576000000 or not 0 <= nanos < 1000000000:
        return None
    return seconds * 1000 + nanos / 1000000


def _parse_generation(blob: bytes, *, metadata_limit: int = MAX_METADATA_BYTES) -> _Generation | None:
    if len(blob) > metadata_limit:
        raise ValueError("AntigravityGenerationMetadataTooLarge")
    chat_model = _message_field(blob, 1)
    if chat_model is None:
        return None
    usage = _message_field(chat_model, 4)
    if usage is None:
        return None
    # Native terminal counters corroborate fresh input (#2), cache reads (#5),
    # reasoning (#9), and output (#9 + #10). Field #1 adds system input.
    totals = _TokenTotals(
        input_tokens=min(2**63 - 1, (_varint_field(usage, 1) or 0) + (_varint_field(usage, 2) or 0)),
        output_tokens=min(2**63 - 1, _varint_field(usage, 10) or 0),
        reasoning_tokens=min(2**63 - 1, _varint_field(usage, 9) or 0),
        cache_read_tokens=min(2**63 - 1, _varint_field(usage, 5) or 0),
        generations=1,
    )
    if totals.total_tokens == 0:
        return None
    generation_timestamp = _message_field(chat_model, 9)
    return _Generation(
        model=_string_field(chat_model, 19),
        display_model=_string_field(chat_model, 21),
        response_id=_string_field(usage, 11),
        timestamp_millis=_timestamp_millis(_message_field(generation_timestamp, 4) or b"") if generation_timestamp else None,
        totals=totals,
        first_token_ms=_duration_millis(_message_field(chat_model, 11)),
        streaming_ms=_duration_millis(_message_field(chat_model, 12)),
    )


def discover_antigravity_conversations(preferred: Path | None = None) -> tuple[Path, ...]:
    """Locate each local Antigravity conversation store, never auth/config."""
    gemini_home = Path.home() / ".gemini"
    candidates = [
        preferred,
        gemini_home / "antigravity" / "conversations",
        gemini_home / "antigravity-ide" / "conversations",
    ]
    if root := os.environ.get("GEMINI_CLI_HOME"):
        candidates.append(Path(root) / "antigravity-cli" / "conversations")
    candidates.append(gemini_home / "antigravity-cli" / "conversations")
    discovered: list[Path] = []
    seen: set[Path] = set()
    for path in candidates:
        if path is None or not path.is_dir():
            continue
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            discovered.append(resolved)
    return tuple(discovered)


def discover_antigravity_cli_conversations(preferred: Path | None = None) -> Path | None:
    """Compatibility lookup for the standalone CLI store only."""
    if preferred is not None and preferred.is_dir():
        return preferred
    roots = []
    if root := os.environ.get("GEMINI_CLI_HOME"):
        roots.append(Path(root) / "antigravity-cli" / "conversations")
    roots.append(Path.home() / ".gemini" / "antigravity-cli" / "conversations")
    return next((path for path in roots if path.is_dir()), None)


def _local_day(epoch_millis: int) -> str:
    return datetime.fromtimestamp(epoch_millis / 1_000).astimezone().date().isoformat()


def _session_rows(
    path: Path, *, metadata_limit: int = MAX_METADATA_BYTES, scan_limit: int | None = None,
) -> tuple[list[_Generation], int]:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    parsed: list[_Generation] = []
    skipped = 0
    scanned = 0
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.execute("PRAGMA query_only = ON")
        # Current clients may omit ChatStartMetadata.created_at. Their schema
        # links generator.execution_id (#4) to step.metadata.execution_id (#12).
        # Step metadata.created_at (#1) dates that execution, unlike file mtime.
        execution_times: dict[str, int] = {}
        columns = {row[1] for row in connection.execute("PRAGMA table_info(steps)")}
        if "metadata" in columns:
            for index, (metadata, size) in enumerate(connection.execute(
                "SELECT CASE WHEN length(metadata) <= ? THEN metadata ELSE NULL END, length(metadata) "
                "FROM steps ORDER BY idx LIMIT ?",
                (metadata_limit, MAX_STEPS_PER_DATABASE + 1),
            )):
                if index >= MAX_STEPS_PER_DATABASE:
                    raise ValueError("AntigravityStepLimitExceeded")
                scanned += size if isinstance(size, int) else 0
                if scan_limit is not None and scanned > scan_limit:
                    raise ValueError("AntigravityMetadataScanLimitExceeded")
                if not isinstance(metadata, bytes):
                    continue
                execution_id = _string_field(metadata, 12)
                created = _timestamp_millis(_message_field(metadata, 1) or b"")
                if execution_id and created is not None:
                    execution_times[execution_id] = min(execution_times.get(execution_id, created), created)
        cursor = connection.execute(
            "SELECT CASE WHEN length(data) <= ? THEN data ELSE NULL END, length(data) "
            "FROM gen_metadata ORDER BY idx LIMIT ?",
            (metadata_limit, MAX_GENERATIONS_PER_DATABASE + 1),
        )
        for index, (value, size) in enumerate(cursor, start=1):
            if index > MAX_GENERATIONS_PER_DATABASE:
                raise ValueError("AntigravityGenerationLimitExceeded")
            if not isinstance(size, int) or size < 0:
                raise ValueError("AntigravityGenerationMetadataInvalid")
            scanned += size
            if scan_limit is not None and scanned > scan_limit:
                raise ValueError("AntigravityMetadataScanLimitExceeded")
            if size > metadata_limit:
                skipped += 1
                continue
            if not isinstance(value, bytes):
                raise ValueError("AntigravityGenerationMetadataInvalid")
            generation = _parse_generation(value, metadata_limit=metadata_limit)
            if generation is not None:
                if generation.timestamp_millis is None:
                    generation = replace(generation, timestamp_millis=execution_times.get(_string_field(value, 4) or ""))
                parsed.append(generation)
    return parsed, skipped


def _conversation_databases(directory: Path) -> tuple[Path, ...]:
    if not directory.is_dir():
        return ()
    databases = tuple(sorted(path for path in directory.glob("*.db") if path.is_file()))
    if len(databases) > MAX_DATABASE_FILES:
        raise ValueError("AntigravityConversationLimitExceeded")
    return databases


def read_antigravity_history(directories: tuple[Path, ...]) -> AntigravityHistory:
    """Read bounded generation metadata from all discovered local stores.

    A response ID is de-duplicated across stores in memory. Oversized metadata
    rows are deliberately skipped before their blob is returned to Python.
    """
    directories = tuple(path for path in directories if path.is_dir())
    if not directories:
        raise OSError("AntigravityConversationsMissing")
    days: dict[str, dict[str, _TokenTotals]] = defaultdict(dict)
    hours: dict[int, dict[str, _TokenTotals]] = defaultdict(dict)
    sessions = 0
    skipped_metadata_rows = 0
    seen_response_ids: set[str] = set()
    undated_generations = 0
    model_performance: dict[str, PerformanceSample] = {}
    for directory in directories:
        for database in _conversation_databases(directory):
            rows, skipped = _session_rows(database)
            skipped_metadata_rows += skipped
            if not rows:
                continue
            sessions += 1
            # Continuation rows sometimes omit the machine ID. Recover only
            # where this single database has one unambiguous ID for the same
            # display label; never infer a model from a display name.
            display_models: dict[str, set[str]] = defaultdict(set)
            for row in rows:
                if row.model and row.display_model:
                    display_models[row.display_model].add(row.model)
            recovered = {
                label: next(iter(models))
                for label, models in display_models.items()
                if len(models) == 1
            }
            for row in rows:
                if row.timestamp_millis is None:
                    undated_generations += 1
                    continue
                if row.response_id:
                    if row.response_id in seen_response_ids:
                        continue
                    seen_response_ids.add(row.response_id)
                model = row.model or (recovered.get(row.display_model) if row.display_model else None) or "unknown"
                if row.streaming_ms is not None and row.streaming_ms > 0:
                    sample = PerformanceSample(
                        row.timestamp_millis / 1000, model,
                        row.totals.output_tokens + row.totals.reasoning_tokens,
                        row.first_token_ms + row.streaming_ms if row.first_token_ms is not None else None,
                        row.first_token_ms, row.streaming_ms,
                    )
                    previous = model_performance.get(model)
                    if previous is None or sample.recorded_epoch >= previous.recorded_epoch:
                        model_performance[model] = sample
                day = _local_day(row.timestamp_millis)
                days[day].setdefault(model, _TokenTotals()).add(row.totals)
                if row.timestamp_millis is not None:
                    hour = int(row.timestamp_millis / 1_000 // 3_600) * 3_600
                    hours[hour].setdefault(model, _TokenTotals()).add(row.totals)
    return AntigravityHistory(
        dict(days),
        dict(hours),
        sessions,
        stores=len(directories),
        skipped_metadata_rows=skipped_metadata_rows,
        undated_generations=undated_generations,
        model_performance=tuple(model_performance.values()),
    )


def read_antigravity_cli_history(directory: Path) -> AntigravityHistory:
    """Compatibility entrypoint for the former one-store collector."""
    return read_antigravity_history((directory,))


def isolated_antigravity_usage(
    database: Path, *, started_ms: int, completed_ms: int,
) -> tuple[str | None, dict[str, int]]:
    """Read one caller-verified fresh, completed conversation for a receipt."""
    if not database.is_file() or started_ms >= completed_ms:
        raise ValueError("an existing AGY conversation and a valid execution window are required")
    rows, skipped = _session_rows(database, metadata_limit=MAX_ISOLATED_METADATA_BYTES, scan_limit=MAX_ISOLATED_SCAN_BYTES)
    if skipped or not rows:
        raise ValueError("AGY conversation has no complete usage evidence")
    seen: dict[str, _Generation] = {}
    models: set[str | None] = set()
    totals = _TokenTotals()
    for row in rows:
        if not row.response_id or row.timestamp_millis is None or not started_ms <= row.timestamp_millis <= completed_ms:
            raise ValueError("AGY generation lacks a response identity or falls outside this run")
        previous = seen.get(row.response_id)
        if previous is not None:
            if (row.model, row.timestamp_millis, row.totals) != (previous.model, previous.timestamp_millis, previous.totals):
                raise ValueError("AGY response identity has conflicting native usage")
            continue
        seen[row.response_id] = row
        models.add(row.model or None)
        totals.add(row.totals)
    if len(models) != 1:
        raise ValueError("AGY usage cannot be attributed to one model")
    return models.pop(), {
        "input_tokens": totals.input_tokens + totals.cache_read_tokens,
        "cached_input_tokens": totals.cache_read_tokens,
        "output_tokens": totals.output_tokens + totals.reasoning_tokens,
        "reasoning_output_tokens": totals.reasoning_tokens,
        "total_tokens": totals.total_tokens,
    }


def _iso_now(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def _metric_point(*, timestamp: str, epoch: float, metric: str, value: int, model: str) -> MetricPoint:
    return MetricPoint(
        observed_at=timestamp,
        observed_epoch=epoch,
        metric=metric,
        instrument="counter",
        value=value,
        unit="tokens",
        source_id="antigravity",
        resource_id="ai_usage",
        dimensions={"model": model},
        attribution_method="sampled-delta",
        confidence="medium",
        estimated=True,
    )


class AntigravityUsageCollector:
    """Read local Antigravity generation counters through the common AI contract."""

    capability = CollectorCapability(
        id="ai.antigravity.generation-usage",
        source_id="antigravity",
        source_kind="ai.antigravity",
        resource_id="ai_usage",
        metrics=("ai.tokens.total", "ai.tokens.input", "ai.tokens.output", "ai.tokens.reasoning", "ai.tokens.cache_read"),
    )

    def __init__(
        self,
        *,
        conversations_finder: Callable[[], Path | tuple[Path, ...] | None] = discover_antigravity_conversations,
        pricing_catalog: PriceCatalogLookup | None = None,
        clock: Callable[[], float] = time.time,
        poll_seconds: int = ANTIGRAVITY_POLL_SECONDS,
    ) -> None:
        self._conversations_finder = conversations_finder
        self._pricing_catalog = pricing_catalog or bundled_pricing_catalog()
        self._clock = clock
        self._poll_seconds = poll_seconds
        self._next_poll_epoch = 0.0
        self._checked_at: str | None = None
        self._snapshot: dict[str, Any] = {"available": False, "status": "unavailable"}
        self._previous: dict[str, _TokenTotals] = {}
        self._started_day: str | None = None
        self._started_at_epoch: float | None = None

    def _snapshot_for(
        self,
        history: AntigravityHistory,
        timestamp: str,
        epoch: float,
        started_at_epoch: float | None = None,
    ) -> dict[str, Any]:
        day = _local_day(int(epoch * 1_000))
        today_models = history.days.get(day, {})
        cumulative_models = history.models()
        today = _TokenTotals()
        for values in today_models.values():
            today.add(values)
        cumulative = history.cumulative
        hourly_rows: list[dict[str, Any]] = []
        hourly_tokens = 0
        for hour, model_values in sorted(history.hours.items()):
            if _local_day(hour * 1_000) != day:
                continue
            total = sum(values.total_tokens for values in model_values.values())
            hourly_tokens += total
            hourly_rows.append(hourly_usage(
                hour,
                total,
                [
                    {"id": identifier, "tokens": values.total_tokens}
                    for identifier, values in sorted(model_values.items())
                ],
            ))
        identifiers = sorted(cumulative_models, key=lambda identifier: (-cumulative_models[identifier].total_tokens, identifier))
        models = [
            model_usage(
                identifier,
                today_tokens=today_models.get(identifier, _TokenTotals()).total_tokens,
                cumulative_tokens=cumulative_models[identifier].total_tokens,
                today_method="local-calendar-day",
                today_detail=localized("locally recorded generation metadata", "本地记录的生成元数据"),
                cumulative_method="local-conversation-history",
                cumulative_detail=localized("all readable local generation metadata", "全部可读取的本地生成元数据"),
                price_reference=resolve_antigravity_reference(identifier, catalog=self._pricing_catalog, usage_date=day).projection(),
            )
            for identifier in identifiers
        ]
        daily = []
        pricing = []
        daily_estimates = []
        for date, model_values in sorted(history.days.items()):
            estimate = estimate_antigravity_text_api_cost(
                model_values, catalog=self._pricing_catalog, usage_date=date,
            )
            daily_estimates.append(estimate)
            matches = dict(estimate.model_matches)
            daily.append(daily_usage(
                date,
                sum(values.total_tokens for values in model_values.values()),
                [{"id": identifier, "tokens": values.total_tokens} for identifier, values in sorted(model_values.items())],
            ))
            pricing.append(pricing_day(
                date,
                kind="catalog-text-api-reference",
                cost_usd=estimate.total_cost_usd,
                priced_tokens=estimate.priced_tokens,
                unpriced_tokens=estimate.unpriced_tokens,
                models=[{"id": identifier, "cost_usd": cost, "priced_tokens": tokens,
                         "price_reference": matches[identifier].projection()}
                        for identifier, cost, tokens in estimate.model_costs],
            ))
        today_estimate = estimate_antigravity_text_api_cost(
            today_models, catalog=self._pricing_catalog, usage_date=day,
        )
        cumulative_estimate = AntigravityApiEstimate(
            total_cost_usd=sum(item.total_cost_usd for item in daily_estimates),
            priced_tokens=sum(item.priced_tokens for item in daily_estimates),
            unpriced_tokens=sum(item.unpriced_tokens for item in daily_estimates),
            model_costs=(),
            base_reference_tokens=sum(item.base_reference_tokens for item in daily_estimates),
        )
        price_metrics = [
            token_metric(
                "antigravity-api-today", localized("Today reference value", "今日参考价"), today_estimate.total_cost_usd,
                localized("dated exact matches or labeled base-reference estimates", "按使用日期精确匹配，或标明本体参考估算"), unit="usd",
            ),
            token_metric(
                "antigravity-api-cumulative", localized("Local-history reference value", "本地历史参考价"), cumulative_estimate.total_cost_usd,
                localized("dated exact matches or labeled base-reference estimates", "按使用日期精确匹配，或标明本体参考估算"), unit="usd",
            ),
            token_metric(
                "antigravity-api-priced-tokens", localized("Price-matched local Tokens", "可计价本地 Token"), cumulative_estimate.priced_tokens,
                localized("exact matches plus labeled base-reference estimates", "精确匹配与已标明的本体参考估算"),
            ),
        ]
        if cumulative_estimate.base_reference_tokens:
            price_metrics.append(token_metric(
                "antigravity-api-base-reference-tokens", localized("Base-reference estimated Tokens", "按本体参考估算的 Token"), cumulative_estimate.base_reference_tokens,
                localized("subset of priced Tokens; observed IDs are preserved", "可计价 Token 的子集；保留原始模型名"),
            ))
        if cumulative_estimate.unpriced_tokens:
            price_metrics.append(token_metric(
                "antigravity-api-unpriced-tokens", localized("Unpriced local Tokens", "未计价本地 Token"), cumulative_estimate.unpriced_tokens,
                localized("no dated exact price or supported base reference", "没有适用日期的精确价格或受支持的本体参考价"),
            ))
        return ai_usage_snapshot(
            source_id="antigravity",
            label="Antigravity",
            status="ok",
            observed_at=timestamp,
            collection_method="local-generation-metadata",
            today=usage_window(
                today.total_tokens,
                method="local-calendar-day",
                detail=localized("local generation metadata; not remaining account quota", "本地生成元数据；不是账户剩余额度"),
                started_at=_iso_now(started_at_epoch or epoch),
            ),
            cumulative=usage_window(
                cumulative.total_tokens,
                method="local-conversation-history",
                detail=localized("all readable local generation metadata", "全部可读取的本地生成元数据"),
            ),
            models=models,
            details=model_performance_details(history.model_performance) + [
                detail_group("token-breakdown", localized("Token breakdown", "Token 分类明细"), [
                    token_metric("input", localized("Input", "输入"), today.input_tokens, localized("locally recorded", "本地记录")),
                    token_metric("output", localized("Output", "输出"), today.output_tokens, localized("locally recorded", "本地记录")),
                    token_metric("reasoning", localized("Reasoning", "推理"), today.reasoning_tokens, localized("locally recorded", "本地记录")),
                    token_metric("cache", localized("Cache read", "缓存读取"), today.cache_read_tokens, localized("locally recorded", "本地记录")),
                ], badge=localized("today", "今日")),
                detail_group("activity", localized("Activity", "活动"), [
                    token_metric("stores", localized("Stores", "数据目录"), history.stores, localized("discovered Antigravity conversation stores", "已发现的 Antigravity 会话目录"), unit="count"),
                    token_metric("sessions", localized("Sessions", "会话"), history.sessions, localized("readable local conversation databases", "可读取的本地会话数据库"), unit="count"),
                    token_metric("generations", localized("Generations", "生成"), today.generations, localized("generation metadata rows", "生成元数据行"), unit="count"),
                    token_metric("undated_generations", localized("Excluded undated generations", "因时间缺失排除的生成记录"), history.undated_generations, localized("excluded from all usage totals", "不计入任何用量统计"), unit="count"),
                    token_metric("skipped_metadata", localized("Skipped oversized metadata", "跳过超大元数据"), history.skipped_metadata_rows, localized("metadata rows larger than the bounded reader limit", "超过受限读取器大小上限的元数据行"), unit="count"),
                ]),
                detail_group(
                    "antigravity-api-reference", localized("Antigravity API references", "Antigravity API 参考"), price_metrics,
                    note=localized(
                        "Uses usage-date prices from the api-price catalog checked on " + self._pricing_catalog.checked_at + ". Exact model prices win. Only bounded access/rollout/effort suffixes may use a labeled base-model reference. Trial/free name markers are separate from suspected rollouts and do not imply zero API reference value; suffixes do not prove identical backend identity or billing. Observed IDs stay unchanged; unknown bases and unsupported suffixes remain unpriced. Text input, cache-read, output and reasoning only; storage, grounding, tools, multimodal legs, context uplifts and Antigravity plan terms are excluded. Not a bill or quota balance.",
                        "按使用日期选取 " + self._pricing_catalog.checked_at + " 核对的 api-price 价格，精确模型价优先。仅有限后缀可采用标明的本体参考估算；试用（-trial/-trail）、免费版（-free）与疑似灰度分开，名称标记不代表 API 参考价值为零，也不能证明后端身份或实际计费相同。原始模型名不变；未知本体与未支持后缀保持未计价。仅含文本输入、缓存读取、输出和推理；存储、检索、工具、多模态、上下文加价及 Antigravity 套餐条款不计入；不是账单或额度余额。",
                    ),
                    badge=localized("reference · not billing", "估算 · 非账单"),
                ),
            ],
            confidence="medium",
            privacy="decoded-generation-token-metadata-only",
            daily_history=daily,
            hourly_history=hourly_rows,
            hourly_unattributed_tokens=max(0, today.total_tokens - hourly_tokens),
            hourly_method="generation-or-execution-created-hour",
            pricing_history=pricing,
        )

    def _interval_points(self, history: AntigravityHistory, timestamp: str, epoch: float) -> tuple[MetricPoint, ...]:
        day = _local_day(int(epoch * 1_000))
        current = history.days.get(day, {})
        if not self._previous:
            self._previous = {identifier: _TokenTotals(**values.__dict__) for identifier, values in current.items()}
            return ()
        points: list[MetricPoint] = []
        fields = {
            "ai.tokens.total": "total_tokens",
            "ai.tokens.input": "input_tokens",
            "ai.tokens.output": "output_tokens",
            "ai.tokens.reasoning": "reasoning_tokens",
            "ai.tokens.cache_read": "cache_read_tokens",
        }
        for identifier, totals in current.items():
            previous = self._previous.get(identifier, _TokenTotals())
            for metric, field in fields.items():
                value = getattr(totals, field)
                delta = value if identifier not in self._previous or value < getattr(previous, field) else value - getattr(previous, field)
                if delta:
                    points.append(_metric_point(timestamp=timestamp, epoch=epoch, metric=metric, value=delta, model=identifier))
        self._previous = {identifier: _TokenTotals(**values.__dict__) for identifier, values in current.items()}
        return tuple(points)

    def collect(self, context: CollectorContext) -> Collection:
        epoch = float(context.local_sample.get("epoch") or self._clock())
        day = _local_day(int(epoch * 1_000))
        if self._started_day != day:
            self._started_day = day
            self._started_at_epoch = epoch
        if epoch < self._next_poll_epoch:
            return Collection(status=str(self._snapshot.get("status", "ok")), snapshot=self._snapshot, checked_at=self._checked_at)
        self._next_poll_epoch = epoch + self._poll_seconds
        self._checked_at = _iso_now(epoch)
        discovered = self._conversations_finder()
        if discovered is None:
            self._snapshot = {"available": False, "status": "unavailable"}
            return Collection(status="unavailable", snapshot=self._snapshot, checked_at=self._checked_at)
        directories = (discovered,) if isinstance(discovered, Path) else tuple(discovered)
        if not directories:
            self._snapshot = {"available": False, "status": "unavailable"}
            return Collection(status="unavailable", snapshot=self._snapshot, checked_at=self._checked_at)
        try:
            timestamp = _iso_now(epoch)
            history = read_antigravity_history(directories)
            snapshot = self._snapshot_for(history, timestamp, epoch, self._started_at_epoch or epoch)
            points = self._interval_points(history, timestamp, epoch)
        except (OSError, sqlite3.DatabaseError, ValueError):
            self._snapshot = {**self._snapshot, "available": True, "status": "error", "label": "Antigravity"}
            return Collection(status="error", snapshot=self._snapshot, checked_at=self._checked_at)
        self._snapshot = snapshot
        return Collection(points=points, status="ok", snapshot=snapshot, checked_at=self._checked_at)
