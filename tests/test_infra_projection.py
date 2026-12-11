from __future__ import annotations

from pathlib import Path
import sys
import unittest


PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from infra_sentinel.core.projection import build_infra_projection  # noqa: E402
from infra_sentinel.core.collectors import CollectorCapability, CollectorRun  # noqa: E402
from infra_sentinel.resources.ai.contract import ai_usage_snapshot, localized, usage_window  # noqa: E402


def sample() -> dict[str, object]:
    return {"timestamp": "2026-08-08T10:00:00+08:00"}


class InfraProjectionTests(unittest.TestCase):
    @staticmethod
    def ai_snapshot(source_id: str, label: str, *, today: int | None, cumulative: int | None) -> dict[str, object]:
        return ai_usage_snapshot(
            source_id=source_id,
            label=label,
            status="ok",
            observed_at="2026-08-08T10:00:00+08:00",
            collection_method="fixture",
            today=usage_window(today, method="fixture-day", detail=localized("fixture", "测试")),
            cumulative=usage_window(cumulative, method="fixture-history", detail=localized("fixture", "测试")),
            models=[],
            details=[],
            confidence="high",
            privacy="aggregate-only",
        )

    def test_unsupported_local_network_is_disabled_without_a_health_fault_or_fake_metric(self) -> None:
        projection = build_infra_projection(
            {**sample(), "mihomo_status": "unsupported"},
            {"kernel": {"total_bytes": 100}, "vps": {}},
            {"enabled": False, "status": "disabled", "servers": []}, "none",
        )
        source = next(item for item in projection["sources"] if item["id"] == "local-mihomo")
        network = next(item for item in projection["resources"] if item["id"] == "network")
        self.assertFalse(source["enabled"])
        self.assertEqual(source["status"], "disabled")
        self.assertFalse(network["enabled"])
        self.assertEqual(network["status"], "disabled")
        self.assertEqual(projection["metrics"], [])
        self.assertEqual(projection["overall"]["status"], "healthy")

    def test_unsupported_local_network_keeps_remote_billing_available(self) -> None:
        projection = build_infra_projection(
            {**sample(), "mihomo_status": "unsupported"},
            {"kernel": {}, "vps": {"total_bytes": 250}},
            {"enabled": True, "status": "ok", "servers": [{
                "id": "primary", "label": "VPS", "vps": {"enabled": True, "status": "ok"},
                "xray_stats": {"enabled": False, "status": "disabled"},
            }]}, "none",
        )
        network = next(item for item in projection["resources"] if item["id"] == "network")
        self.assertTrue(network["enabled"])
        self.assertEqual(network["primary_value"], 250)
        self.assertEqual(network["online_source_count"], 1)
        self.assertEqual(projection["overall"]["status"], "healthy")
        self.assertNotIn("local-mihomo", {item["source_id"] for item in projection["metrics"]})

    def test_absent_optional_mihomo_preserves_healthy_remote_coverage(self) -> None:
        local = {**sample(), "mihomo_status": "unavailable", "mihomo_reason": "controller_missing"}
        remote = {"enabled": True, "status": "ok", "servers": [{
            "id": "primary", "vps": {"enabled": True, "status": "ok"},
        }]}
        session = {"kernel": {"total_bytes": 100}, "vps": {"total_bytes": 250}}
        value = build_infra_projection(local, session, remote, "none")
        self.assertEqual(value["network_diagnostics"]["local_controller"]["reason"], "controller_missing")
        self.assertEqual(value["sources"][0]["status"], "unavailable")
        self.assertEqual(value["resources"][0]["status"], "healthy")
        self.assertEqual(value["resources"][0]["primary_value"], 250)
        self.assertNotIn("local-mihomo", {point["source_id"] for point in value["metrics"]})
        outage = build_infra_projection({**local, "mihomo_last_success_at": "2026-08-08T09:55:00+08:00"}, session, remote, "none")
        self.assertEqual(outage["resources"][0]["status"], "degraded")

    def test_local_network_projection_preserves_exact_counter(self) -> None:
        projection = build_infra_projection(
            sample(),
            {"kernel": {"total_bytes": 1234}, "vps": {"total_bytes": 0}},
            {"enabled": False, "status": "disabled", "servers": []},
            "none",
        )

        self.assertEqual(projection["schema"], "20260812.1")
        self.assertEqual(projection["overall"]["status"], "healthy")
        self.assertEqual(projection["resources"][0]["primary_metric"], "network.local_bytes")
        self.assertEqual(projection["resources"][0]["category"], "usage")
        self.assertEqual(projection["resources"][0]["primary_value"], 1234)
        self.assertEqual(projection["metrics"][0]["value"], 1234)
        self.assertFalse(projection["metrics"][0]["estimated"])

    def test_missing_mihomo_keeps_facility_visible_without_new_local_measurement(self) -> None:
        unavailable = {
            "timestamp": "2026-09-24T15:00:00+08:00",
            "mihomo_status": "error",
            "mihomo_last_success_at": "2026-09-24T14:00:00+08:00",
        }
        facilities = {
            "schema": "infra.discovery.registration@20260812.1",
            "status": "healthy", "total": 1, "healthy": 1, "attention": 0,
            "items": [{"kind": "infer-runtime", "status": "healthy"}],
        }
        projection = build_infra_projection(
            unavailable,
            {"kernel": {"total_bytes": 1234}, "vps": {"total_bytes": 0}},
            {"enabled": False, "status": "disabled", "servers": []},
            "none", facilities=facilities,
        )

        self.assertEqual(projection["facilities"]["items"][0]["kind"], "infer-runtime")
        self.assertEqual(projection["overall"]["status"], "degraded")
        self.assertEqual(projection["resources"][0]["online_source_count"], 0)
        local = next(source for source in projection["sources"] if source["id"] == "local-mihomo")
        self.assertEqual(local["status"], "error")
        self.assertEqual(local["updated_at"], "2026-09-24T14:00:00+08:00")
        self.assertFalse(any(point["metric"] == "network.local_bytes" for point in projection["metrics"]))

    def test_remote_network_projection_exposes_separate_sources_and_billing(self) -> None:
        projection = build_infra_projection(
            sample(),
            {"kernel": {"total_bytes": 100}, "vps": {"total_bytes": 300}},
            {
                "enabled": True,
                "status": "ok",
                "servers": [{
                    "id": "primary",
                    "label": "Primary VPS",
                    "vps": {"enabled": True, "status": "ok", "updated_at": "now"},
                    "xray_stats": {"enabled": True, "status": "ok", "updated_at": "now"},
                }],
            },
            "warning",
        )

        self.assertEqual(projection["overall"]["status"], "warning")
        self.assertEqual(projection["resources"][0]["primary_metric"], "network.billable_bytes")
        self.assertEqual(projection["resources"][0]["primary_value"], 300)
        self.assertEqual(projection["resources"][0]["source_count"], 3)
        self.assertEqual(projection["resources"][0]["online_source_count"], 3)
        self.assertEqual({item["id"] for item in projection["sources"]}, {"local-mihomo", "vps:primary", "xray:primary"})

    def test_remote_collector_error_degrades_health_without_an_alert(self) -> None:
        projection = build_infra_projection(
            sample(),
            {"kernel": {}, "vps": {}},
            {"enabled": True, "status": "error", "servers": []},
            "none",
        )
        self.assertEqual(projection["overall"]["status"], "degraded")

    def test_nested_remote_source_error_degrades_network_and_overall_health(self) -> None:
        projection = build_infra_projection(
            sample(),
            {"kernel": {"total_bytes": 100}, "vps": {"total_bytes": 300}},
            {
                "enabled": True,
                "status": "ok",
                "servers": [{
                    "id": "primary",
                    "label": "Primary VPS",
                    "vps": {"enabled": True, "status": "ok", "updated_at": "now"},
                    "xray_stats": {"enabled": True, "status": "error", "updated_at": "now"},
                }],
            },
            "none",
        )

        network = next(resource for resource in projection["resources"] if resource["id"] == "network")
        self.assertEqual(network["status"], "degraded")
        self.assertEqual(network["online_source_count"], 2)
        self.assertEqual(projection["overall"]["status"], "degraded")
        self.assertEqual(projection["overall"]["active_alerts"], 0)

    def test_waiting_remote_source_is_startup_coverage_not_network_failure(self) -> None:
        projection = build_infra_projection(
            sample(),
            {"kernel": {"total_bytes": 100}, "vps": {"total_bytes": 300}},
            {
                "enabled": True,
                "status": "waiting",
                "servers": [{
                    "id": "primary", "label": "Primary VPS",
                    "vps": {"enabled": True, "status": "ok", "updated_at": "now"},
                    "xray_stats": {"enabled": True, "status": "waiting"},
                }],
            },
            "none",
        )

        network = next(resource for resource in projection["resources"] if resource["id"] == "network")
        self.assertEqual(network["status"], "healthy")
        self.assertEqual(network["online_source_count"], 2)
        self.assertEqual(projection["overall"]["status"], "healthy")

    def test_network_diagnostics_expose_confirmed_window_and_daily_guards(self) -> None:
        guard = {"source_id": "primary", "level": "warning", "usage_bytes": 20, "warning_bytes": 10, "critical_bytes": 30}
        session = {
            "kernel": {"total_bytes": 100}, "vps": {"total_bytes": 300},
            "alert_windows": {"warning": {"up_bytes": 12, "down_bytes": 4}, "critical": {"up_bytes": 8, "down_bytes": 3}},
            "traffic_alert_level": "warning",
            "alert_window_seconds": {"warning": 300, "critical": 600},
            "alert_threshold_bytes": {"warning": 10, "critical": 30},
        }
        projection = build_infra_projection(
            sample(), session,
            {"enabled": True, "status": "ok", "servers": [], "daily_usage_guards": [guard]},
            "warning",
        )

        diagnostics = projection["network_diagnostics"]
        self.assertEqual(diagnostics["traffic_alert"]["level"], "warning")
        self.assertEqual(diagnostics["traffic_alert"]["windows"]["warning"]["up_bytes"], 12)
        self.assertEqual(diagnostics["traffic_alert"]["window_seconds"]["warning"], 300)
        self.assertEqual(diagnostics["daily_usage_guards"], [guard])

    def test_metric_adapter_failure_is_exposed_as_source_health(self) -> None:
        run = CollectorRun(
            capability=CollectorCapability(
                id="network.mihomo", source_id="local-mihomo", source_kind="network.mihomo",
                resource_id="network", metrics=("network.bytes",),
            ),
            status="error",
            error_kind="ValueError",
        )

        projection = build_infra_projection(
            sample(),
            {"kernel": {"total_bytes": 1}, "vps": {"total_bytes": 0}},
            {"enabled": False, "status": "disabled", "servers": []},
            "none",
            (run,),
        )

        self.assertEqual(projection["overall"]["status"], "degraded")
        self.assertEqual(projection["sources"][0]["status"], "error")
        self.assertEqual(projection["collectors"][0]["error_kind"], "ValueError")

    def test_available_opencode_is_a_separate_ai_resource_with_no_network_source_changes(self) -> None:
        run = CollectorRun(
            capability=CollectorCapability(
                id="ai.opencode.session-usage", source_id="opencode", source_kind="ai.opencode",
                resource_id="ai_usage", metrics=("ai.tokens.input",),
            ),
            status="ok",
            snapshot=self.ai_snapshot("opencode", "OpenCode", today=12_345, cumulative=None),
        )

        projection = build_infra_projection(
            sample(),
            {"kernel": {"total_bytes": 100}, "vps": {"total_bytes": 0}},
            {"enabled": False, "status": "disabled", "servers": []},
            "none",
            (run,),
        )

        ai_resource = next(item for item in projection["resources"] if item["id"] == "ai_usage")
        self.assertEqual(ai_resource["primary_value"], 12_345)
        self.assertEqual(ai_resource["primary_unit"], "tokens")
        self.assertEqual(ai_resource["category"], "usage")
        self.assertEqual(projection["ai_usage"]["sources"][0]["label"], "OpenCode")
        self.assertEqual({item["id"] for item in projection["sources"]}, {"local-mihomo", "opencode"})

    def test_codex_and_opencode_share_ai_resource_without_mixing_windows(self) -> None:
        open_code = CollectorRun(
            capability=CollectorCapability("ai.opencode.session-usage", "opencode", "ai.opencode", "ai_usage", ("ai.tokens.input",)),
            status="ok",
            snapshot=self.ai_snapshot("opencode", "OpenCode", today=100, cumulative=300),
        )
        codex = CollectorRun(
            capability=CollectorCapability("ai.codex.local-workload", "codex", "ai.codex", "ai_usage", ("ai.tokens.total",)),
            status="ok",
            snapshot=self.ai_snapshot("codex", "Codex", today=25, cumulative=200),
        )
        projection = build_infra_projection(
            sample(), {"kernel": {}, "vps": {}}, {"enabled": False, "status": "disabled", "servers": []}, "none", (open_code, codex),
        )

        ai_resource = next(item for item in projection["resources"] if item["id"] == "ai_usage")
        self.assertEqual(ai_resource["primary_source_id"], "ai_usage.aggregate")
        self.assertEqual(ai_resource["source_count"], 2)
        self.assertEqual(set(projection["ai_usage"]), {"schema", "sources", "aggregate"})
        self.assertEqual(projection["ai_usage"]["aggregate"]["today"]["tokens"], 125)
        self.assertEqual(projection["ai_usage"]["aggregate"]["cumulative"]["tokens"], 500)
        self.assertEqual({item["id"] for item in projection["sources"]}, {"local-mihomo", "opencode", "codex"})

    def test_infer_runtime_uses_the_existing_generic_ai_resource(self) -> None:
        infer = CollectorRun(
            capability=CollectorCapability(
                "ai.infer-runtime.daily-settlement", "infer-runtime", "ai.infer-runtime", "ai_usage", (),
            ),
            status="ok",
            snapshot=self.ai_snapshot("infer-runtime", "Infer Runtime", today=42, cumulative=84),
        )
        projection = build_infra_projection(
            sample(), {"kernel": {}, "vps": {}},
            {"enabled": False, "status": "disabled", "servers": []}, "none", (infer,),
        )
        self.assertEqual(projection["ai_usage"]["aggregate"]["today"]["tokens"], 42)
        self.assertEqual(projection["ai_usage"]["aggregate"]["cumulative"]["tokens"], 84)
        self.assertEqual(projection["sources"][-1]["id"], "infer-runtime")

    def test_dsh_joins_ai_usage_without_mixing_today_and_history(self) -> None:
        dsh = CollectorRun(
            capability=CollectorCapability("ai.dsh.local-sessions", "dsh", "ai.dsh", "ai_usage", ("ai.tokens.total",)),
            status="ok", snapshot=self.ai_snapshot("dsh", "DSH", today=0, cumulative=8455853),
        )
        projection = build_infra_projection(
            sample(), {"kernel": {}, "vps": {}},
            {"enabled": False, "status": "disabled", "servers": []}, "none", (dsh,),
        )
        self.assertEqual(projection["ai_usage"]["aggregate"]["today"]["tokens"], 0)
        self.assertEqual(projection["ai_usage"]["aggregate"]["cumulative"]["tokens"], 8455853)
        self.assertEqual(projection["ai_usage"]["sources"][0]["label"], "DSH")
        self.assertEqual(projection["sources"][-1]["kind"], "ai.dsh")

    def test_turn_performance_preserves_units_without_entering_token_aggregates(self) -> None:
        snapshot = self.ai_snapshot("codex", "Codex", today=100, cumulative=200)
        snapshot["details"] = [{
            "id": "turn-performance",
            "sample": {"model": "astra", "recorded_at": "2026-10-18T21:00:00+08:00"},
            "metrics": [{"id": "turn-output-rate", "unit": "tokens/s", "value": 37.73}],
        }, {
            "id": "turn-performance",
            "sample": {"model": "sol", "recorded_at": "2026-10-18T21:01:00+08:00"},
            "metrics": [{"id": "turn-output-rate", "unit": "tokens/s", "value": 42}],
        }, {
            "id": "request-performance",
            "metrics": [{"id": "request-output-rate", "unit": "tokens/s", "value": 24}],
        }, {
            "id": "client-stream-performance",
            "metrics": [{"id": "client-stream-output-rate", "unit": "tokens/s", "value": 40}],
        }]
        codex = CollectorRun(
            capability=CollectorCapability("ai.codex.local-workload", "codex", "ai.codex", "ai_usage", ("ai.tokens.total",)),
            status="ok", snapshot=snapshot,
        )
        projection = build_infra_projection(
            sample(), {"kernel": {}, "vps": {}},
            {"enabled": False, "status": "disabled", "servers": []}, "none", (codex,),
        )
        self.assertEqual(projection["ai_usage"]["sources"][0]["details"], snapshot["details"])
        self.assertEqual(projection["ai_usage"]["aggregate"]["today"]["tokens"], 100)
        self.assertEqual(projection["ai_usage"]["aggregate"]["cumulative"]["tokens"], 200)

    def test_codex_stream_estimate_crosses_projection_without_changing_token_usage(self) -> None:
        from infra_sentinel.resources.ai.performance import PerformanceSample, performance_details
        snapshot = self.ai_snapshot("codex", "Codex", today=100, cumulative=200)
        snapshot["details"] = performance_details(
            PerformanceSample(1793244658.928, "gpt-6.1-sol", 83, 10287, 8940), scope="codex-request",
        )
        codex = CollectorRun(
            capability=CollectorCapability("ai.codex.local-workload", "codex", "ai.codex", "ai_usage", ("ai.tokens.total",)),
            status="ok", snapshot=snapshot,
        )
        projection = build_infra_projection(
            sample(), {"kernel": {}, "vps": {}},
            {"enabled": False, "status": "disabled", "servers": []}, "none", (codex,),
        )
        groups = projection["ai_usage"]["sources"][0]["details"]
        self.assertEqual(groups, snapshot["details"])
        self.assertEqual(groups[0]["sample"], groups[1]["sample"])
        self.assertTrue(groups[1]["estimated"])
        self.assertAlmostEqual(groups[1]["metrics"][0]["value"], 61.6184, places=3)
        self.assertEqual(projection["ai_usage"]["aggregate"]["today"]["tokens"], 100)
        self.assertEqual(projection["ai_usage"]["aggregate"]["cumulative"]["tokens"], 200)

    def test_future_ai_provider_is_projected_without_a_provider_specific_branch(self) -> None:
        reference = {"model": "gemini-4-argon", "match": "base-reference", "suspected_rollout": False, "available": True, "marker_kind": "trial", "marker": "-trial"}
        snapshot = self.ai_snapshot("future-agent", "Future Agent", today=42, cumulative=420)
        snapshot["models"] = [{"id": "gemini-4-argon-trial", "price_reference": reference}]
        future = CollectorRun(
            capability=CollectorCapability("ai.future.usage", "future-agent", "ai.future-agent", "ai_usage", ("ai.tokens.total",)),
            status="ok",
            snapshot=snapshot,
        )
        projection = build_infra_projection(
            sample(), {"kernel": {}, "vps": {}}, {"enabled": False, "status": "disabled", "servers": []}, "none", (future,),
        )

        resource = next(item for item in projection["resources"] if item["id"] == "ai_usage")
        self.assertEqual(resource["source_count"], 1)
        self.assertEqual(projection["ai_usage"]["aggregate"]["today"]["tokens"], 42)
        self.assertEqual(projection["ai_usage"]["sources"][0]["source_id"], "future-agent")
        self.assertIn("future-agent", {item["id"] for item in projection["sources"]})

        self.assertEqual(projection["ai_usage"]["sources"][0]["models"][0]["price_reference"], reference)

    def test_facility_health_is_separate_from_resources_and_contributes_to_overall_status(self) -> None:
        facilities = {
            "schema": "infra.discovery.registration@20260812.1",
            "status": "degraded",
            "total": 2,
            "healthy": 1,
            "attention": 1,
            "items": [
                {"id": "pcp:default", "status": "healthy"},
                {"id": "infer-runtime:default", "status": "stale"},
            ],
        }

        projection = build_infra_projection(
            sample(),
            {"kernel": {"total_bytes": 100}, "vps": {"total_bytes": 0}},
            {"enabled": False, "status": "disabled", "servers": []},
            "none",
            (),
            facilities,
        )

        self.assertEqual({resource["id"] for resource in projection["resources"]}, {"network"})
        self.assertEqual(projection["facilities"], facilities)
        self.assertEqual(projection["overall"]["status"], "degraded")
        self.assertEqual(projection["overall"]["active_alerts"], 1)

    def test_disabled_facilities_use_the_canonical_discovery_document_id(self) -> None:
        projection = build_infra_projection(
            sample(), {"kernel": {}, "vps": {}},
            {"enabled": False, "status": "disabled", "servers": []}, "none",
        )

        self.assertEqual(
            projection["facilities"]["schema"],
            "infra.discovery.registration@20260812.1",
        )

    def test_upstream_status_is_an_independent_resource_and_only_confirmed_incidents_affect_health(self) -> None:
        upstream = {
            "schema": "20260811.1",
            "status": "warning",
            "total": 3,
            "healthy": 2,
            "attention": 1,
            "unknown": 0,
            "items": [
                {"id": "openai", "label": "OpenAI", "status": "healthy", "available": True, "observed_at": "now"},
                {"id": "claude", "label": "Claude", "status": "warning", "available": True, "observed_at": "now"},
                {"id": "deepseek", "label": "DeepSeek", "status": "healthy", "available": True, "observed_at": "now"},
            ],
        }
        projection = build_infra_projection(
            sample(),
            {"kernel": {"total_bytes": 100}, "vps": {"total_bytes": 0}},
            {"enabled": False, "status": "disabled", "servers": []},
            "none",
            (),
            None,
            upstream,
        )

        resources = {resource["id"]: resource for resource in projection["resources"]}
        self.assertEqual(resources["network"]["source_count"], 1)
        self.assertEqual(resources["upstream_status"]["primary_value"], 2)
        self.assertEqual(resources["upstream_status"]["category"], "dependency")
        self.assertEqual(resources["upstream_status"]["online_source_count"], 3)
        self.assertEqual(projection["overall"]["status"], "warning")
        self.assertEqual(projection["overall"]["active_alerts"], 1)
        self.assertEqual(projection["upstream_status"], upstream)

    def test_unknown_upstream_reads_do_not_become_service_alerts(self) -> None:
        upstream = {
            "schema": "20260811.1", "status": "degraded", "total": 3, "healthy": 2,
            "attention": 0, "unknown": 1, "items": [
                {"id": "openai", "label": "OpenAI", "status": "unknown", "available": False},
                {"id": "claude", "label": "Claude", "status": "healthy", "available": True},
                {"id": "deepseek", "label": "DeepSeek", "status": "healthy", "available": True},
            ],
        }
        projection = build_infra_projection(
            sample(), {"kernel": {}, "vps": {}}, {"enabled": False, "status": "disabled", "servers": []},
            "none", (), None, upstream,
        )
        self.assertEqual(projection["overall"]["status"], "healthy")
        self.assertEqual(projection["overall"]["active_alerts"], 0)

    def test_system_snapshot_is_an_independent_resource_and_health_signal(self) -> None:
        run = CollectorRun(
            capability=CollectorCapability(
                "system.host", "local-system", "system.host", "system",
                ("system.cpu.percent", "system.disk.free_bytes"),
            ),
            status="ok",
            snapshot={
                "schema": "20260811.1", "available": True, "status": "warning",
                "platform": "macos", "capabilities": ["cpu.utilization", "disk.capacity"],
                "observed_at": "2026-08-11T12:00:00+08:00",
                "disk": {"free_bytes": 1234}, "cpu": {"percent": 42},
            },
        )

        projection = build_infra_projection(
            sample(), {"kernel": {}, "vps": {}},
            {"enabled": False, "status": "disabled", "servers": []}, "none", (run,),
        )

        resource = next(item for item in projection["resources"] if item["id"] == "system")
        self.assertEqual(resource["primary_value"], 1234)
        self.assertEqual(resource["status"], "warning")
        self.assertEqual(resource["category"], "runtime")
        self.assertEqual(projection["system"]["cpu"]["percent"], 42)
        self.assertEqual(projection["overall"]["status"], "warning")
        self.assertEqual(projection["overall"]["active_alerts"], 1)
        self.assertIn("local-system", {item["id"] for item in projection["sources"]})

    def test_optional_smart_metadata_survives_the_system_projection_boundary(self) -> None:
        smart = {
            "source": "smartctl", "observed_at": "2026-10-19T20:00:00+08:00",
            "interval_seconds": 600, "state": "critical",
            "devices": [{"index": 1, "state": "critical", "percentage_used": 3, "temperature_celsius": 35}],
        }
        for available in [True, False]:
            with self.subTest(available=available):
                run = CollectorRun(
                    capability=CollectorCapability("system.host", "local-system", "system.host", "system", ("system.disk.free_bytes",)),
                    status="ok", snapshot={
                        "available": True, "platform": "macos", "status": "critical" if available else "healthy",
                        "capabilities": ["disk.capacity"] + (["disk.smart"] if available else []),
                        "disk": {"free_bytes": 1234, **({"smart": smart} if available else {})},
                    },
                )
                projection = build_infra_projection(
                    sample(), {"kernel": {}, "vps": {}},
                    {"enabled": False, "status": "disabled", "servers": []}, "none", (run,),
                )
                system = projection["system"]
                self.assertEqual(system["disk"].get("smart"), smart if available else None)
                self.assertEqual("disk.smart" in system["capabilities"], available)
                resource = next(item for item in projection["resources"] if item["id"] == "system")
                self.assertEqual(resource["status"], "critical" if available else "healthy")


if __name__ == "__main__":
    unittest.main()
