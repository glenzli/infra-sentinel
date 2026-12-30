#!/usr/bin/env python3
"""Infra Agent runtime: sample, store, project, and serve local commands."""

from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any
import uuid

from infra_sentinel.resources.network.billing_policy import BillingBudgetEngine, BillingBudgetTransition
from infra_sentinel.app.protocol import (
    PROJECTION_SCHEMA,
    cleanup_command_results,
    complete_command,
    consume_commands,
)
from infra_sentinel.app.projection_publisher import (
    PROJECTION_STREAM_ENV,
    PROJECTION_STREAM_STDIO,
    ProjectionPublisher,
)
from infra_sentinel.app.codex_migration import prepare_codex_jsonl_migration
from infra_sentinel.app.configuration import (
    Config,
    StateConfig,
    default_config_path,
    read_config,
    read_user_settings,
    settings_payload,
    state_directory_for_config,
    write_user_settings,
)
from infra_sentinel.core.collectors import CollectorContext, CollectorRegistry, CollectorRun, collected_points
from infra_sentinel.core.status_stability import StatusStabilizer
from infra_sentinel.platform.process_lock import acquire_process_lock
from infra_sentinel.platform.host_process import process_is_running
from infra_sentinel.resources.facilities.observer import FacilityMonitor
from infra_sentinel.core.projection import build_infra_projection
from infra_sentinel.metrics.codex_ledger import CodexLedgerStore
from infra_sentinel.metrics.pipeline import MetricPipeline
from infra_sentinel.metrics.query import (
    BUCKET_SECONDS,
    MAX_RANGE_SECONDS,
    QUERY_SCHEMA,
    MetricQuery,
    MetricQuerySource,
    execute_metric_query,
)
from infra_sentinel.metrics.store import MetricStore
from infra_sentinel.metrics.usage_receipts import UsageReceiptConflict, UsageReceiptStore
from infra_sentinel.metrics.diagnostics import DiagnosticStore
from infra_sentinel.resources.network.mihomo import (
    MIHOMO_SAMPLE_SCHEMA,
    MihomoApiClient,
    MihomoControllerUnavailable,
    MihomoTrafficTracker,
    classify_host,
    classify_route,
    collect_interval,
    load_tracker,
    save_tracker,
)
from infra_sentinel.resources.network.metrics import network_collector_registry
from infra_sentinel.resources.ai.codex import CodexUsageCollector
from infra_sentinel.resources.ai.dsh import DshUsageCollector
from infra_sentinel.resources.ai.antigravity import AntigravityUsageCollector
from infra_sentinel.resources.ai.usage_receipts import CliUsageReceiptCollector
from infra_sentinel.resources.ai.infer_runtime import InferRuntimeUsageCollector
from infra_sentinel.resources.ai.opencode import OpenCodeUsageCollector, discover_opencode, discover_opencode_desktop_database
from infra_sentinel.resources.ai.pricing_catalog import PricingCatalogManager
from infra_sentinel.resources.ai.codex_telemetry import CodexTelemetryService
from infra_sentinel.core.timing import annotate_sample_timing, sample_is_realtime
from infra_sentinel.resources.network.remote import RemoteFleetMonitor
from infra_sentinel.resources.network.session import SessionMeter
from infra_sentinel.resources.upstream.status import UpstreamStatusMonitor
from infra_sentinel.resources.system.collector import SystemResourceCollector


PARENT_PROCESS_ENV = "INFRA_SENTINEL_PARENT_PID"
APP_NOTIFICATIONS_ENV = "INFRA_SENTINEL_APP_NOTIFICATIONS"
READ_ONLY_COMMAND_INTERVAL_SECONDS = 0.1
METRIC_MAINTENANCE_CHECK_SECONDS = 60 * 60
SAMPLE_SCHEMA = 5
AGENT_RUNTIME_SCHEMA = PROJECTION_SCHEMA
ALERT_WINDOW_FILENAME = "alert-window.json"


@dataclass(frozen=True)
class AgentCommandEffects:
    """Command results that alter Agent lifecycle after a sample completes."""

    remote_state: dict[str, Any] | None = None
    restart_requested: bool = False


def iso_now(epoch: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if epoch is None else epoch).astimezone().isoformat(timespec="seconds")


def format_bytes(value: int) -> str:
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    amount = float(max(0, value))
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return f"{amount:.1f} {unit}" if unit != "B" else f"{int(amount)} B"
        amount /= 1024
    return f"{int(value)} B"


def ensure_state_dir(config: Config) -> None:
    (config.state_dir / "snapshots").mkdir(parents=True, exist_ok=True)
    cleanup_command_results(config.state_dir)


def acquire_watch_lock(config: Config) -> Any | None:
    return acquire_process_lock(config.state_dir / "infra-agent.lock")


def parent_process_exited() -> bool:
    raw_parent = os.environ.get(PARENT_PROCESS_ENV)
    if not raw_parent:
        return False
    try:
        parent_pid = int(raw_parent)
    except ValueError:
        return False
    if parent_pid <= 1:
        return False
    return not process_is_running(parent_pid)


def rotate_before_append(path: Path, state: StateConfig) -> None:
    if not path.exists() or path.stat().st_size < state.max_log_bytes:
        return
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    archived = path.with_name(f"{path.stem}-{timestamp}{path.suffix}")
    path.rename(archived)
    archives = sorted(
        path.parent.glob(f"{path.stem}-*{path.suffix}"),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    for stale in archives[state.backups:]:
        stale.unlink(missing_ok=True)


def append_jsonl(path: Path, record: dict[str, Any], state: StateConfig) -> None:
    rotate_before_append(path, state)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")


def iter_jsonl(path: Path) -> Iterable[dict[str, Any]]:
    try:
        handle = path.open(encoding="utf-8")
    except OSError:
        return
    with handle:
        for line in handle:
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                yield payload


def latest_jsonl(path: Path) -> dict[str, Any] | None:
    latest = None
    for record in iter_jsonl(path):
        latest = record
    return latest


def latest_delta_event(path: Path) -> dict[str, Any] | None:
    latest = None
    for record in iter_jsonl(path):
        sample = record.get("sample", {})
        if (
            sample.get("schema") == SAMPLE_SCHEMA
            and sample_is_realtime(sample)
        ) or record.get("scope") in {"vps_daily_usage", "upstream_status", "system_resources"}:
            latest = record
    return latest


def load_recent_samples(config: Config, now: float) -> deque[dict[str, Any]]:
    cutoff = now - config.monitor.critical_window_seconds
    records: list[dict[str, Any]] = []
    try:
        checkpoint = json.loads((config.state_dir / ALERT_WINDOW_FILENAME).read_text(encoding="utf-8"))
        raw_records = checkpoint.get("samples", []) if isinstance(checkpoint, dict) else []
        records = [record for record in raw_records if isinstance(record, dict)]
    except (OSError, json.JSONDecodeError):
        records = list(iter_jsonl(config.state_dir / "samples.jsonl"))
    return deque(
        record for record in records
        if record.get("schema") == SAMPLE_SCHEMA
        and isinstance(record.get("epoch"), (int, float))
        and record["epoch"] >= cutoff
    )


def save_recent_samples(state_dir: Path, history: Iterable[dict[str, Any]]) -> None:
    """Checkpoint the bounded alert window without appending every sample."""
    payload = {"schema": 1, "updated_at": iso_now(), "samples": list(history)}
    target = state_dir / ALERT_WINDOW_FILENAME
    temporary = state_dir / f".{ALERT_WINDOW_FILENAME}.tmp"
    temporary.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    temporary.replace(target)


def totals_for_window(
    samples: Iterable[dict[str, Any]],
    now: float,
    seconds: int,
    expected_interval_seconds: float = 5.0,
) -> dict[str, int]:
    cutoff = now - seconds
    result = {"up_bytes": 0, "down_bytes": 0}
    for sample in samples:
        if float(sample.get("epoch", 0)) < cutoff:
            continue
        if not sample_is_realtime(sample, expected_interval_seconds):
            continue
        kernel = sample.get("kernel", {})
        result["up_bytes"] += int(kernel.get("up_bytes", 0))
        result["down_bytes"] += int(kernel.get("down_bytes", 0))
    return result


class AlertEngine:
    def __init__(self) -> None:
        self.level = "none"
        self.confirmation: dict[str, Any] | None = None
        self._stability = StatusStabilizer(
            "none",
            {"none": 0, "warning": 1, "critical": 2},
            worsen_after=2,
            recover_after=2,
        )

    def evaluate(
        self,
        warning: dict[str, int],
        critical: dict[str, int],
        config: Config,
    ) -> tuple[str, str] | None:
        if critical["up_bytes"] + critical["down_bytes"] > config.monitor.critical_bytes:
            next_level = "critical"
        elif max(warning["up_bytes"], warning["down_bytes"]) > config.monitor.warning_bytes:
            next_level = "warning"
        else:
            next_level = "none"
        decision = self._stability.observe(next_level)
        self.confirmation = {
            "candidate_status": decision.pending_status,
            "consecutive": decision.pending_count,
            "required": decision.required_count,
        } if decision.pending_status else None
        next_level = decision.status
        if not decision.changed:
            return None
        previous = self.level
        self.level = next_level
        if next_level == "none":
            return ("recovered", next_level)
        if previous == "critical" and next_level == "warning":
            return ("deescalated", next_level)
        return ("alert", next_level)


def busiest_service(sample: dict[str, Any]) -> dict[str, Any]:
    candidates = [
        service
        for service in sample.get("services", [])
        if isinstance(service, dict) and service.get("id") != "unattributed"
    ]
    if not candidates:
        kernel = sample.get("kernel", {})
        return {
            "id": "mihomo",
            "label": "Mihomo",
            "up_bytes": int(kernel.get("up_bytes", 0)),
            "down_bytes": int(kernel.get("down_bytes", 0)),
            "total_bytes": int(kernel.get("total_bytes", 0)),
        }
    return max(candidates, key=lambda item: int(item.get("total_bytes", 0)))


def collect_mihomo_or_unavailable(
    client: MihomoApiClient,
    tracker: MihomoTrafficTracker,
    duration_seconds: float,
    last_success_at: str | None,
    logger: logging.Logger,
) -> tuple[dict[str, Any], bool]:
    try:
        return collect_interval(client, tracker, duration_seconds), True
    except Exception as error:
        unsupported = getattr(client, "local_controller_supported", True) is False
        missing_controller = isinstance(error, MihomoControllerUnavailable)
        if not unsupported and not missing_controller:
            logger.warning("Mihomo sample unavailable: %s", error)
        previous_epoch = getattr(tracker, "previous_epoch", None)
        if last_success_at is None and previous_epoch is not None:
            last_success_at = iso_now(previous_epoch)
        return {
            "timestamp": iso_now(),
            "epoch": time.time(),
            "observed_seconds": 0.0,
            "interval_kind": "unavailable",
            "mihomo_status": "unsupported" if unsupported else "unavailable" if missing_controller else "error",
            "mihomo_reason": "controller_missing" if missing_controller else "platform_unsupported" if unsupported else "sample_failed",
            "mihomo_last_success_at": last_success_at,
        }, False


def build_event(
    event_type: str,
    level: str,
    sample: dict[str, Any],
    warning: dict[str, int],
    critical: dict[str, int],
    config: Config,
) -> dict[str, Any]:
    return {
        "schema": 2,
        "id": uuid.uuid4().hex,
        "timestamp": iso_now(),
        "type": event_type,
        "level": level,
        "alert_group": "Mihomo",
        "sample": sample,
        "windows": {"warning": warning, "critical": critical},
        "window_seconds": {
            "warning": config.monitor.warning_window_seconds,
            "critical": config.monitor.critical_window_seconds,
        },
    }


def build_billing_event(transition: BillingBudgetTransition) -> dict[str, Any]:
    return {
        "schema": 3,
        "id": uuid.uuid4().hex,
        "timestamp": iso_now(),
        "type": transition.event_type,
        "level": transition.level,
        "scope": "vps_daily_usage",
        "alert_group": transition.policy.label,
        "source_id": transition.policy.source_id,
        "policy_id": transition.policy.id,
        "usage_bytes": transition.usage_bytes,
        "threshold_bytes": transition.threshold_bytes,
        "cycle": transition.cycle,
    }


def build_upstream_event(transition: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": 1,
        "id": uuid.uuid4().hex,
        "timestamp": transition["timestamp"],
        "type": transition["type"],
        "level": transition["level"],
        "scope": "upstream_status",
        "alert_group": transition["label"],
        "provider_id": transition["provider_id"],
        "previous": transition["previous"],
        "description": transition["description"],
    }


def build_system_event(transition: dict[str, Any]) -> dict[str, Any]:
    reason_labels = {
        "memory_pressure_warning": "内存压力升高",
        "memory_pressure_critical": "内存压力严重",
        "disk_space_low": "磁盘剩余空间低于 10%",
        "disk_space_critical": "磁盘剩余空间低于 5%",
        "thermal_pressure_serious": "系统温度压力较高",
        "thermal_pressure_critical": "系统温度压力严重",
    }
    event_type = str(transition.get("type") or "alert")
    reasons = transition.get("reasons") if isinstance(transition.get("reasons"), list) else []
    description = "本机系统压力已恢复正常" if event_type == "recovered" else "；".join(
        reason_labels.get(str(reason), str(reason)) for reason in reasons
    ) or "本机系统状态发生变化"
    return {
        "schema": 1,
        "id": uuid.uuid4().hex,
        "timestamp": str(transition.get("timestamp") or iso_now()),
        "type": event_type,
        "level": str(transition.get("level") or "warning"),
        "scope": "system_resources",
        "alert_group": "本机系统",
        "previous": str(transition.get("previous") or "unknown"),
        "reasons": reasons,
        "description": description,
        "disk_free_bytes": int(transition.get("disk_free_bytes") or 0),
        "memory_pressure": str(transition.get("memory_pressure") or "unavailable"),
        "thermal_state": str(transition.get("thermal_state") or "unavailable"),
    }


def notify(
    event_type: str,
    level: str,
    warning: dict[str, int],
    critical: dict[str, int],
    config: Config,
) -> None:
    if os.environ.get(APP_NOTIFICATIONS_ENV) == "1":
        return
    if event_type == "recovered":
        title, body = "Traffic Sentinel", "Mihomo 流量已回落到阈值以下"
    elif level == "critical":
        title = "Traffic Sentinel 严重告警"
        minutes = config.monitor.critical_window_seconds // 60
        body = f"{minutes} 分钟累计 {format_bytes(critical['up_bytes'] + critical['down_bytes'])}"
    else:
        title = "Traffic Sentinel 流量告警"
        minutes = config.monitor.warning_window_seconds // 60
        body = f"{minutes} 分钟 ↑{format_bytes(warning['up_bytes'])} ↓{format_bytes(warning['down_bytes'])}"
    send_native_notification(title, body)


def send_native_notification(title: str, body: str) -> None:
    """Deliver the CLI fallback notification on platforms with a safe adapter.

    `system attribute` has been observed to decode non-ASCII environment values
    inconsistently under launchd/PyInstaller. Positional arguments preserve the
    Python process' UTF-8 text all the way to AppleScript without interpolating
    untrusted values into script source.  The Tauri application owns native
    notifications on every supported desktop; non-macOS CLI runs therefore
    remain intentionally silent until a native fallback adapter is added.
    """
    if sys.platform != "darwin":
        return
    script = "on run argv\n display notification (item 2 of argv) with title (item 1 of argv)\nend run"
    try:
        subprocess.run(
            ["/usr/bin/osascript", "-e", script, title, body],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def notify_billing(transition: BillingBudgetTransition) -> None:
    """Deliver a compact CLI notification when the native app is not hosting it."""
    if os.environ.get(APP_NOTIFICATIONS_ENV) == "1":
        return
    label = transition.policy.label
    if transition.event_type == "recovered":
        title, body = f"{label} 每日用量恢复", "今日用量已回落到警告阈值以下"
    elif transition.event_type == "deescalated":
        title, body = f"{label} 每日用量降级", "严重阈值已回落，仍处于警告范围"
    else:
        title = f"{label} {'严重' if transition.level == 'critical' else ''}每日用量告警"
        body = f"今日 {format_bytes(transition.usage_bytes)}，阈值 {format_bytes(transition.threshold_bytes)}"
    send_native_notification(title, body)


def notify_upstream(event: dict[str, Any]) -> None:
    """Deliver standalone Agent notifications; the packaged app owns its own."""
    if os.environ.get(APP_NOTIFICATIONS_ENV) == "1":
        return
    label = str(event.get("alert_group") or "Upstream service")
    event_type = str(event.get("type") or "alert")
    level = str(event.get("level") or "warning")
    if event_type == "recovered":
        title = f"{label} 已恢复"
    elif event_type == "deescalated":
        title = f"{label} 状态改善"
    else:
        title = f"{label} {'严重' if level == 'critical' else ''}服务异常"
    send_native_notification(title, str(event.get("description") or "请查看官方状态页"))


def notify_system(event: dict[str, Any]) -> None:
    """Deliver standalone system notifications when the app is not hosting them."""
    if os.environ.get(APP_NOTIFICATIONS_ENV) == "1":
        return
    event_type = str(event.get("type") or "alert")
    level = str(event.get("level") or "warning")
    if event_type == "recovered":
        title = "本机系统已恢复"
    elif event_type == "deescalated":
        title = "本机系统状态改善"
    else:
        title = "本机系统严重压力" if level == "critical" else "本机系统需关注"
    send_native_notification(title, str(event.get("description") or "请查看系统资源详情"))


def build_projection_state(
    config: Config,
    sample: dict[str, Any],
    warning: dict[str, int],
    critical: dict[str, int],
    level: str,
    remote: dict[str, Any],
    session: dict[str, Any],
    collector_runs: tuple[CollectorRun, ...] = (),
    storage: dict[str, Any] | None = None,
    facilities: dict[str, Any] | None = None,
    upstream_status: dict[str, Any] | None = None,
    traffic_alert_level: str | None = None,
    traffic_alert_confirmation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    confirmed_traffic_level = traffic_alert_level if traffic_alert_level in {"none", "warning", "critical"} else "none"
    session = {
        **session,
        "traffic_alert_level": confirmed_traffic_level,
        "alert_windows": {"warning": warning, "critical": critical},
        "alert_window_seconds": {
            "warning": config.monitor.warning_window_seconds,
            "critical": config.monitor.critical_window_seconds,
        },
        "alert_threshold_bytes": {
            "warning": config.monitor.warning_bytes,
            "critical": config.monitor.critical_bytes,
        },
    }
    remote_servers = remote.get("servers", [])
    xray_servers = [server.get("xray_stats", {}) for server in remote_servers]
    active_xray = [server for server in xray_servers if server.get("enabled")]
    if not active_xray:
        xray_status = "disabled"
    elif any(server.get("status") == "error" for server in active_xray):
        xray_status = "error"
    elif any(server.get("status") in {"waiting", "baseline"} for server in active_xray):
        xray_status = "waiting"
    else:
        xray_status = "ok"
    state = {
        "agent_runtime_schema": AGENT_RUNTIME_SCHEMA,
        "updated_at": sample["timestamp"],
        "epoch": sample["epoch"],
        "observed_seconds": sample["observed_seconds"],
        "interval_kind": sample.get("interval_kind", "realtime"),
        "level": level,
        "busiest_service": busiest_service(sample) if sample.get("mihomo_status", "ok") == "ok" else None,
        "alert_group": {"id": "mihomo", "label": "Mihomo"},
        "windows": {"warning": warning, "critical": critical},
        "mihomo": {
            "status": sample.get("mihomo_status", "ok"),
            "kernel": sample.get("kernel", {}),
            "routes": sample.get("routes", {}),
            "attribution": sample.get("attribution", {}),
            "active_connections": sample.get("active_connections", 0),
        },
        "vps": {
            "enabled": remote.get("enabled", False),
            "status": remote.get("status", "disabled"),
            "updated_at": remote.get("updated_at"),
            "cycle": remote.get("cycle", {}),
            "servers": remote.get("servers", []),
            "daily_usage_guards": remote.get("daily_usage_guards", []),
        },
        "xray_stats": {
            "enabled": bool(active_xray),
            "status": xray_status,
            "servers": xray_servers,
            "users": [
                {
                    **user,
                    "id": f"{server.get('id', 'remote')}:{user.get('id', user.get('label', 'unknown'))}",
                    "label": f"{server.get('label', server.get('id', 'VPS'))} / {user.get('label', 'unknown')}",
                }
                for server in remote_servers
                for user in server.get("xray_stats", {}).get("users", [])
            ],
            "total_bytes": sum(int(server.get("total_bytes", 0)) for server in xray_servers),
        },
        "session": session,
        "storage": storage or {"schema": "20260808.2", "kind": "sqlite", "status": "waiting"},
        "query": {
            "schema": QUERY_SCHEMA,
            "command": "metrics.query",
            "instruments": ["counter", "gauge"],
            "bucket_seconds": sorted(BUCKET_SECONDS),
            "bucket_offset_seconds": True,
            "max_range_seconds": MAX_RANGE_SECONDS,
        },
        "collectors": [run.as_dict() for run in collector_runs],
        # This is a derived, generic resource projection.  The legacy-shaped
        # network fields above remain facts for the detailed network panel.
        "infra": build_infra_projection(
            sample, session, remote, level, collector_runs, facilities, upstream_status,
        ),
        "last_event": latest_delta_event(config.state_dir / "events.jsonl"),
    }
    if traffic_alert_confirmation:
        state["infra"]["network_diagnostics"]["traffic_alert"]["confirmation"] = dict(traffic_alert_confirmation)
    return state


def write_health_state(config: Config, status: str, message: str | None = None) -> None:
    target = config.state_dir / "health.json"
    try:
        current = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        current = {}
    if current.get("status") == status and current.get("message") == message:
        return
    payload = {"schema": 1, "status": status, "updated_at": iso_now()}
    if message:
        payload["message"] = message
    temporary = config.state_dir / ".health.json.tmp"
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    temporary.replace(target)


def configure_logger(config: Config) -> logging.Logger:
    logger = logging.getLogger("infra-agent")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    handler = RotatingFileHandler(
        config.state_dir / "infra-agent.log",
        maxBytes=config.state.max_log_bytes,
        backupCount=config.state.backups,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger


def process_read_only_commands(
    config_path: Path,
    state_dir: Path,
    metric_source: MetricQuerySource,
    logger: logging.Logger,
    diagnostic_store: DiagnosticStore | None = None,
) -> int:
    """Serve local reads independently from the five-second sampler.

    Settings and analysis queries do not mutate runtime state.  Keeping their
    lifecycle here prevents UI navigation from waiting for Mihomo collection
    or a remote poll, while mutations remain serialized by the sampling loop.
    """
    completed = 0
    for command in consume_commands(state_dir, accepted_types={"configuration.get", "metrics.query", "diagnostics.query"}):
        if command.type == "configuration.get":
            try:
                complete_command(command, status="ok", payload={
                    "settings": settings_payload(read_user_settings(config_path)),
                })
            except (OSError, ValueError) as exc:
                complete_command(command, status="error", message=str(exc))
                logger.warning("configuration read failed id=%s", command.id)
        elif command.type == "diagnostics.query":
            try:
                store = diagnostic_store if diagnostic_store is not None else DiagnosticStore(state_dir / "diagnostics.sqlite3")
                complete_command(command, status="ok", payload=store.query(command.payload))
            except (ValueError, TypeError) as exc:
                complete_command(command, status="rejected", message=str(exc))
        else:
            try:
                query = MetricQuery.from_payload(command.payload)
                complete_command(command, status="ok", payload=execute_metric_query(metric_source, query))
            except (ValueError, TypeError) as exc:
                complete_command(command, status="rejected", message=str(exc))
        completed += 1
    return completed


def run_read_only_command_service(
    config_path: Path,
    state_dir: Path,
    metric_source: MetricQuerySource,
    logger: logging.Logger,
    stop_event: threading.Event,
    diagnostic_store: DiagnosticStore | None = None,
) -> None:
    """Serve read-only desktop commands while the sampler is busy."""
    while not stop_event.is_set():
        process_read_only_commands(config_path, state_dir, metric_source, logger, diagnostic_store)
        stop_event.wait(READ_ONLY_COMMAND_INTERVAL_SECONDS)


def run_metric_maintenance_service(
    metric_store: MetricStore,
    logger: logging.Logger,
    stop_event: threading.Event,
) -> None:
    """Apply the age-based tiers daily while a long-running App stays open."""
    while not stop_event.is_set():
        try:
            logger.info("metric history maintenance=%s", metric_store.maintain_history())
        except Exception:
            logger.exception("metric history maintenance failed")
        stop_event.wait(METRIC_MAINTENANCE_CHECK_SECONDS)


def apply_agent_commands(
    config: Config,
    config_path: Path,
    sample_epoch: float,
    remote_monitor: RemoteFleetMonitor,
    session_meter: SessionMeter,
    logger: logging.Logger,
    pricing_catalog: PricingCatalogManager | None = None,
) -> AgentCommandEffects:
    """Apply idempotent local commands before recording the current interval."""
    reset_remote_state: dict[str, Any] | None = None
    restart_requested = False
    for command in consume_commands(
        config.state_dir,
        accepted_types={"configuration.update", "pricing.catalog.update", "session.reset", "ai.usage.receipt.record"},
    ):
        if command.type == "ai.usage.receipt.record":
            try:
                result = UsageReceiptStore(config.state_dir).record(command.payload)
            except UsageReceiptConflict as exc:
                complete_command(command, status="rejected", message=str(exc), payload={"reason": "identity_conflict"})
            except ValueError as exc:
                complete_command(command, status="rejected", message=str(exc))
            except Exception:
                complete_command(command, status="error", message="usage receipt state could not be confirmed; retry the same event identity")
            else:
                complete_command(command, status="ok", payload=result)
            continue
        if command.type == "configuration.update":
            try:
                settings = write_user_settings(config_path, command.payload)
                complete_command(command, status="ok", payload={
                    "settings": settings_payload(settings),
                    "restart_required": True,
                })
                restart_requested = True
            except (OSError, ValueError) as exc:
                complete_command(command, status="rejected", message=str(exc))
            continue
        if command.type == "pricing.catalog.update":
            if pricing_catalog is None:
                complete_command(command, status="error", message="API price catalog manager is unavailable")
                continue
            result = pricing_catalog.refresh(force=True)
            if result["status"] == "error":
                complete_command(
                    command,
                    status="error",
                    message="API price catalog update failed; the last known-good catalog remains active",
                    payload=result,
                )
            else:
                complete_command(command, status="ok", payload=result)
            logger.info(
                "agent command applied id=%s type=%s status=%s",
                command.id,
                command.type,
                result["status"],
            )
            continue
        if command.type != "session.reset":
            complete_command(command, status="rejected", message="unsupported command")
            continue
        try:
            session_meter.reset(sample_epoch, "manual")
            remote_state = remote_monitor.reset_session(sample_epoch)
            session_meter.set_vps_baseline(remote_state)
        except Exception as exc:
            complete_command(command, status="error", message=type(exc).__name__)
            logger.warning("agent command failed id=%s type=%s", command.id, command.type)
            continue
        complete_command(command, status="ok")
        logger.info("agent command applied id=%s type=%s", command.id, command.type)
        reset_remote_state = remote_state
    return AgentCommandEffects(reset_remote_state, restart_requested)


def handle_sample(
    config: Config,
    config_path: Path,
    history: deque[dict[str, Any]],
    client: MihomoApiClient,
    tracker: MihomoTrafficTracker,
    alerts: AlertEngine,
    billing_alerts: BillingBudgetEngine,
    remote_monitor: RemoteFleetMonitor,
    session_meter: SessionMeter,
    pricing_catalog: PricingCatalogManager,
    metric_store: MetricStore,
    metric_pipeline: MetricPipeline,
    collector_registry: CollectorRegistry,
    system_collector: SystemResourceCollector,
    facility_monitor: FacilityMonitor,
    upstream_monitor: UpstreamStatusMonitor,
    projection_publisher: ProjectionPublisher,
    logger: logging.Logger,
    diagnostic_store: DiagnosticStore | None = None,
) -> tuple[dict[str, Any], bool]:
    sample, mihomo_available = collect_mihomo_or_unavailable(
        client,
        tracker,
        config.monitor.sample_seconds,
        str(history[-1].get("timestamp")) if history else None,
        logger,
    )
    sample["schema"] = SAMPLE_SCHEMA
    if mihomo_available:
        annotate_sample_timing(sample, config.monitor.sample_seconds)
        history.append(sample)
    cutoff = sample["epoch"] - config.monitor.critical_window_seconds
    while history and float(history[0].get("epoch", 0)) < cutoff:
        history.popleft()
    warning = totals_for_window(
        history,
        float(sample["epoch"]),
        config.monitor.warning_window_seconds,
        config.monitor.sample_seconds,
    )
    critical = totals_for_window(
        history,
        float(sample["epoch"]),
        config.monitor.critical_window_seconds,
        config.monitor.sample_seconds,
    )
    transition = alerts.evaluate(warning, critical, config) if mihomo_available else None
    if transition is not None:
        event_type, level = transition
        event = build_event(event_type, level, sample, warning, critical, config)
        if event_type != "recovered":
            try:
                from infra_sentinel.cli.snapshot import create_snapshot

                event["snapshot_path"] = str(create_snapshot(config, event))
            except Exception as exc:
                event["snapshot_error"] = str(exc)
        append_jsonl(config.state_dir / "events.jsonl", event, config.state)
        notify(event_type, level, warning, critical, config)

    command_effects = apply_agent_commands(
        config,
        config_path,
        float(sample["epoch"]),
        remote_monitor,
        session_meter,
        logger,
        pricing_catalog,
    )
    if command_effects.remote_state is not None:
        remote_state = command_effects.remote_state
    elif session_meter.started_epoch is None:
        remote_state = remote_monitor.maybe_poll(sample["epoch"])
        session_meter.reset(float(sample["epoch"]), "automatic")
        session_meter.set_vps_baseline(remote_state)
    else:
        remote_state = remote_monitor.maybe_poll(sample["epoch"])
        session_meter.record(sample, remote_state, persist=False, local_sample_available=mihomo_available)

    session_snapshot = session_meter.snapshot(
        remote_state,
        now=float(sample["epoch"]),
    )
    for transition in billing_alerts.evaluate(remote_state, config.remote_billing_policies):
        event = build_billing_event(transition)
        append_jsonl(config.state_dir / "events.jsonl", event, config.state)
        notify_billing(transition)
    remote_state = {
        **remote_state,
        "daily_usage_guards": billing_alerts.snapshots(remote_state, config.remote_billing_policies),
    }
    facility_snapshot = facility_monitor.snapshot()
    collector_runs = collector_registry.collect(CollectorContext(sample, remote_state, facility_snapshot))
    for run in collector_runs:
        if run.status == "error":
            logger.warning("metric collector failed id=%s kind=%s", run.capability.id, run.error_kind)
    metric_result = metric_pipeline.ingest(collected_points(collector_runs), float(sample["epoch"]))
    if metric_result.flushed_buckets:
        session_meter.checkpoint()
        save_tracker(config.state_dir / "mihomo-baseline.json", tracker)
        save_recent_samples(config.state_dir, history)
    for system_transition in system_collector.drain_transitions():
        event = build_system_event(system_transition)
        append_jsonl(config.state_dir / "events.jsonl", event, config.state)
        notify_system(event)
    upstream_snapshot = upstream_monitor.snapshot()
    for upstream_transition in upstream_monitor.drain_transitions():
        event = build_upstream_event(upstream_transition)
        append_jsonl(config.state_dir / "events.jsonl", event, config.state)
        notify_upstream(event)
    projection = build_projection_state(
        config,
        sample,
        warning,
        critical,
        "critical" if "critical" in (alerts.level, billing_alerts.level) else (
            "warning" if "warning" in (alerts.level, billing_alerts.level) else "none"
        ),
        remote_state,
        session_snapshot,
        collector_runs,
        metric_store.summary(),
        facility_snapshot,
        upstream_snapshot,
        alerts.level,
        alerts.confirmation,
    )
    if diagnostic_store is not None:
        projection["infra"]["diagnostics"] = diagnostic_store.observe_projection(
            projection, now_epoch=float(sample["epoch"]),
        )
    projection_publisher.publish(projection, epoch=float(sample["epoch"]))
    write_health_state(config, "ok")
    return sample, command_effects.restart_requested


def print_current(client: MihomoApiClient) -> None:
    payload = client.connections()
    upload = max(0, int(payload.get("uploadTotal", 0)))
    download = max(0, int(payload.get("downloadTotal", 0)))
    services: dict[str, dict[str, Any]] = {}
    for connection in payload.get("connections", []):
        if not isinstance(connection, dict):
            continue
        metadata = connection.get("metadata", {})
        metadata = metadata if isinstance(metadata, dict) else {}
        service_id, label, _ = classify_host(metadata.get("host") or metadata.get("destinationIP"))
        service = services.setdefault(service_id, {"label": label, "bytes": 0})
        service["bytes"] += max(0, int(connection.get("upload", 0))) + max(0, int(connection.get("download", 0)))
        service["route"] = classify_route(connection.get("chains"))
    print(f"Mihomo 累计：↑ {format_bytes(upload)}  ↓ {format_bytes(download)}  合计 {format_bytes(upload + download)}")
    print(f"当前活跃连接：{len(payload.get('connections', []))}")
    for service in sorted(services.values(), key=lambda item: int(item["bytes"]), reverse=True)[:10]:
        print(f"{service['label']}（{service['route']}） {format_bytes(service['bytes'])}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Infra Sentinel local agent")
    parser.add_argument("--config", type=Path, help="TOML 配置；本机 Mihomo 无需配置")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="显示当前 Mihomo 累计与活跃域名")
    mode.add_argument("--watch", action="store_true", help="持续采样并发布本地 Projection")
    mode.add_argument("--maintain", action="store_true", help="离线整理历史指标与临时查询结果")
    mode.add_argument("--diagnostics", action="store_true", help="只读查询诊断历史并输出 JSON")
    mode.add_argument("--retire-facility-diagnostic", nargs=2, metavar=("ID", "STARTED_AT"),
                      help="将已确认退役设施的一项观测中断异常移出待确认列表，保留历史")
    mode.add_argument("--codex-telemetry", choices=("enable", "disable", "status"), help="配置本机 Codex 请求遥测")
    mode.add_argument("--record-cli-usage", type=Path, metavar="JSON_FILE", help="提交尚未由其他来源统计的 CLI 最小 Token 用量回执；- 表示标准输入")
    mode.add_argument("--cli-usage", nargs=argparse.REMAINDER, metavar="ARGS", help="提交或查询隔离运行的用量回执；--cli-usage --help 查看选项")
    mode.add_argument("--track-codex-app-server", nargs=argparse.REMAINDER, metavar="ARGS", help="启动 stdio Codex app-server 并追踪调用方")
    parser.add_argument("--diagnostics-query", metavar="JSON", help="诊断查询条件，仅与 --diagnostics 一起使用")
    args, remaining = parser.parse_known_args()
    if remaining:
        # argparse stops an optional REMAINDER at a literal --. Preserve the
        # nested launcher's native argv separator without loosening other modes.
        if args.track_codex_app_server is None or remaining[0] != "--":
            parser.error("unrecognized arguments: " + " ".join(remaining))
        args.track_codex_app_server.extend(remaining)
    if args.diagnostics_query is not None and not args.diagnostics:
        parser.error("--diagnostics-query requires --diagnostics")
    try:
        config_path = args.config or default_config_path()
        if args.track_codex_app_server is not None:
            from infra_sentinel.cli.codex_app_server import main as app_server_main
            server_args = []
            if args.config is not None:
                server_args.extend(["--config", str(args.config)])
            server_args.extend(args.track_codex_app_server)
            return app_server_main(server_args)
        if args.record_cli_usage is not None or args.cli_usage is not None:
            from infra_sentinel.cli.usage_receipts import main as receipt_main
            receipt_args = []
            if args.config is not None:
                receipt_args.extend(["--config", str(args.config)])
            if args.cli_usage is not None:
                receipt_args.extend(args.cli_usage)
            else:
                receipt_args.extend(["--receipt", str(args.record_cli_usage)])
            return receipt_main(receipt_args)
        if args.codex_telemetry is not None:
            from infra_sentinel.cli.codex_telemetry import run_action, telemetry_state_directory
            try:
                result = run_action(args.codex_telemetry, telemetry_state_directory(args.config))
            except (OSError, ValueError):
                print(json.dumps({"status": "error", "reason": "telemetry setup rejected; existing configuration preserved"}))
                return 1
            print(json.dumps({"status": "ok", **result}))
            return 0
        if args.diagnostics:
            query = json.loads(args.diagnostics_query) if args.diagnostics_query is not None else {}
            result = DiagnosticStore(state_directory_for_config(config_path) / "diagnostics.sqlite3").query(query)
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
            return 0 if result.get("available") else 1
        if args.retire_facility_diagnostic is not None:
            store = DiagnosticStore(state_directory_for_config(config_path) / "diagnostics.sqlite3")
            retired = store.retire_facility_condition(*args.retire_facility_diagnostic)
            print(json.dumps({"retired": retired}))
            return 0 if retired else 1
        config = read_config(config_path)
        ensure_state_dir(config)
        if args.maintain:
            metric_store = MetricStore(config.state_dir)
            imported = metric_store.import_legacy_network()
            remote_history = metric_store.rebuild_remote_history()
            maintenance = metric_store.maintain_history(force=True)
            vacuum = metric_store.vacuum()
            transient = cleanup_command_results(config.state_dir, older_than_seconds=0)
            print(json.dumps({
                "status": "ok",
                "legacy_imported": imported,
                "remote_history": remote_history,
                "maintenance": maintenance,
                "vacuum": vacuum,
                "transient_results": transient,
            }, ensure_ascii=False))
            return 0
        client = MihomoApiClient()
        if args.once:
            print_current(client)
            return 0
        logger = configure_logger(config)
        pricing_catalog = PricingCatalogManager(config.state_dir, logger=logger)
        pricing_catalog.schedule_periodic_refresh()
        history = load_recent_samples(config, time.time())
        tracker = load_tracker(config.state_dir / "mihomo-baseline.json")
        alerts = AlertEngine()
        billing_alerts = BillingBudgetEngine()
        remote_monitor = RemoteFleetMonitor(config.remote_servers, config.state_dir, config.state)
        session_meter = SessionMeter(
            config.state_dir,
            expected_interval_seconds=config.monitor.sample_seconds,
        )
        remote_monitor.align_session(session_meter.started_epoch)
        lock = acquire_watch_lock(config)
        if lock is None:
            raise RuntimeError("另一个监控实例已经在运行")
        metric_store = MetricStore(config.state_dir)
        diagnostic_store = DiagnosticStore(config.state_dir / "diagnostics.sqlite3")
        try:
            codex_migration = prepare_codex_jsonl_migration(
                config.state_dir, metric_store, now=datetime.now().astimezone(),
            )
        except (OSError, ValueError, sqlite3.Error) as error:
            logger.warning("Codex checkpoint migration unavailable (%s)", type(error).__name__)
        else:
            if codex_migration.get("status") == "blocked":
                logger.warning("Codex JSONL history migration=%s", codex_migration)
            elif codex_migration.get("status") != "current":
                logger.info("Codex JSONL history migration=%s", codex_migration)
        collector_registry = network_collector_registry(
            (server.id, server.estimation.billing_mode) for server in config.remote_servers
        )
        codex_telemetry = CodexTelemetryService(config.state_dir)
        codex_telemetry.start()
        collector_registry.register(OpenCodeUsageCollector(
            checkpoint_path=config.state_dir / "opencode-usage-counters.json",
            executable_finder=lambda: discover_opencode(config.integrations.opencode_executable),
            desktop_database_finder=lambda: discover_opencode_desktop_database(config.integrations.opencode_database),
        ))
        collector_registry.register(CodexUsageCollector(
            checkpoint=CodexLedgerStore(config.state_dir),
            pricing_catalog=pricing_catalog,
            telemetry_details=codex_telemetry.details,
        ))
        collector_registry.register(AntigravityUsageCollector(pricing_catalog=pricing_catalog))
        usage_receipts = UsageReceiptStore(config.state_dir)
        collector_registry.register(CliUsageReceiptCollector(usage_receipts.summary, pricing_catalog=pricing_catalog))
        collector_registry.register(DshUsageCollector(checkpoint_path=config.state_dir / "dsh-usage-seen.json"))
        collector_registry.register(InferRuntimeUsageCollector(
            checkpoint_path=config.state_dir / "infer-runtime-usage-daily.json",
            pricing_catalog=pricing_catalog,
        ))
        system_collector = SystemResourceCollector()
        collector_registry.register(system_collector)
        facility_monitor = FacilityMonitor(logger)
        facility_monitor.start()
        upstream_monitor = UpstreamStatusMonitor(logger)
        upstream_monitor.start()
        projection_publisher = ProjectionPublisher(
            config.state_dir,
            stream=(
                sys.stdout.buffer
                if os.environ.get(PROJECTION_STREAM_ENV) == PROJECTION_STREAM_STDIO
                else None
            ),
        )
        imported = metric_store.import_legacy_network()
        if imported:
            logger.info("imported legacy network metric points=%s", imported)
        remote_history = metric_store.rebuild_remote_history()
        if remote_history.get("status") != "current":
            logger.info("remote metric history migration=%s", remote_history)
        metric_pipeline = MetricPipeline(metric_store)
        maintenance_stop = threading.Event()
        maintenance_thread = threading.Thread(
            target=run_metric_maintenance_service,
            args=(metric_store, logger, maintenance_stop),
            name="infra-metric-history-maintenance",
            daemon=True,
        )
        maintenance_thread.start()
        logger.info(
            "agent started local=%ss remote_servers=%s",
            config.monitor.sample_seconds,
            len(config.remote_servers),
        )
        read_only_command_stop = threading.Event()
        read_only_command_thread = threading.Thread(
            target=run_read_only_command_service,
            args=(config_path, config.state_dir, metric_pipeline, logger, read_only_command_stop, diagnostic_store),
            name="infra-read-only-command-service",
            daemon=True,
        )
        read_only_command_thread.start()
        try:
            while not parent_process_exited():
                try:
                    _sample, restart_requested = handle_sample(
                        config,
                        config_path,
                        history,
                        client,
                        tracker,
                        alerts,
                        billing_alerts,
                        remote_monitor,
                        session_meter,
                        pricing_catalog,
                        metric_store,
                        metric_pipeline,
                        collector_registry,
                        system_collector,
                        facility_monitor,
                        upstream_monitor,
                        projection_publisher,
                        logger,
                        diagnostic_store,
                    )
                    if restart_requested:
                        logger.info("configuration updated; Agent restart requested")
                        return 0
                except BrokenPipeError:
                    logger.error("desktop projection stream closed; Agent restart requested")
                    return 0
                except Exception as exc:
                    logger.exception("sample failed")
                    write_health_state(config, "error", str(exc))
                    time.sleep(min(5, config.monitor.sample_seconds))
        finally:
            codex_telemetry.stop()
            read_only_command_stop.set()
            read_only_command_thread.join(timeout=1)
            maintenance_stop.set()
            maintenance_thread.join(timeout=1)
            metric_pipeline.flush_all()
            session_meter.checkpoint()
            save_tracker(config.state_dir / "mihomo-baseline.json", tracker)
            save_recent_samples(config.state_dir, history)
            projection_publisher.checkpoint()
            facility_monitor.stop()
            upstream_monitor.stop()
            lock.close()
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
