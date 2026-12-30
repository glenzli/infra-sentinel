from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import socket
import sys
import threading
import unittest
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from infra_sentinel.resources.facilities.protocols import (  # noqa: E402
    FacilityProtocolError,
    FacilityTransportError,
    INFER_RUNTIME_ADAPTER,
    PCP_ADAPTER,
    _read_response_frame,
    _request,
    select_adapter,
)
from infra_sentinel.resources.facilities.discovery import (  # noqa: E402
    DiscoveryOffer,
    DiscoveryPaths,
    Registration,
)


NOW = datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc)


def registration(
    protocol: str,
    kind: str,
    generation: str = "gen-1",
    *,
    protocol_version: str = "20260810.1",
    binding: str = "infra.local.unix-socket",
    endpoint_token: str = "test-gen-1",
) -> Registration:
    return Registration(
        path=Path(f"/tmp/{kind}--local.json"),
        kind=kind,
        instance_id="local",
        generation=generation,
        offers=(DiscoveryOffer(
            protocol,
            (protocol_version,),
            binding,
            f"sockets/{endpoint_token}.sock",
        ),),
    )


def snapshot(adapter, registration_value: Registration) -> dict[str, object]:
    if adapter is PCP_ADAPTER:
        redactions = ["page_content", "query_text", "scope_names", "raw_audit", "storage_paths"]
        extensions = {"pcp": {"ignored": True}}
    elif adapter is INFER_RUNTIME_ADAPTER:
        redactions = [
            "credentials", "filesystem_paths", "job_identifiers", "job_metadata",
            "payloads", "raw_errors", "usage_ledger",
        ]
        extensions = {"infer-runtime": {"ignored": True}}
    else:
        raise AssertionError("unsupported test adapter")
    return {
        "schema": adapter.snapshot_schema,
        "schema_version": adapter.protocol_version,
        "service": {
            "kind": registration_value.kind,
            "instance_id": registration_value.instance_id,
            "generation": registration_value.generation,
        },
        "sequence": 7,
        "captured_at": NOW.isoformat(),
        "status": {"state": "healthy", "reason_codes": []},
        "headline_metrics": ["workload.active"],
        "metrics": [{"id": "workload.active", "kind": "gauge", "value": 2, "unit": "count"}],
        "issues": [],
        "redaction": {"excluded": redactions},
        "links": {"console_url": "http://127.0.0.1:4318/"},
        "extensions": extensions,
    }


class FacilityProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        # The Unix transport contract is host independent; native Windows
        # selection and I/O are exercised by test_windows_facilities.
        binding = patch("infra_sentinel.resources.facilities.protocols._local_bindings",
                        return_value=("infra.local.unix-socket",))
        binding.start()
        self.addCleanup(binding.stop)

    def test_endpoint_and_socket_failures_are_classified_as_transient_transport(self) -> None:
        root = Path("/tmp/infra-protocol")
        pcp = registration("pcp.runtime.observer", "pcp")
        selected = PCP_ADAPTER.select(pcp)
        self.assertIsNotNone(selected)
        with patch(
            "infra_sentinel.resources.facilities.protocols.validate_private_socket",
            side_effect=OSError("socket unavailable"),
        ):
            with self.assertRaises(FacilityTransportError):
                PCP_ADAPTER.observe(
                    DiscoveryPaths(root, root / "registrations", root / "sockets"),
                    pcp,
                    selected,  # type: ignore[arg-type]
                )

    def test_provider_requests_are_independent(self) -> None:
        self.assertEqual(json.loads(_request(PCP_ADAPTER.request_schema)), {
            "schema": "pcp.runtime.observer.request",
            "schema_version": "20260810.1",
            "operation": "snapshot",
        })
        self.assertEqual(json.loads(_request(INFER_RUNTIME_ADAPTER.request_schema)), {
            "schema": "infer-runtime.status.request",
            "schema_version": "20260810.1",
            "operation": "snapshot",
        })

    def test_selection_uses_exact_protocol_version_and_binding(self) -> None:
        pcp = registration("pcp.runtime.observer", "pcp")
        selected = select_adapter(pcp)
        self.assertIsNotNone(selected)
        self.assertEqual(selected.adapter, PCP_ADAPTER)  # type: ignore[union-attr]
        infer = registration("infer-runtime.status", "infer-runtime")
        selected = select_adapter(infer)
        self.assertIsNotNone(selected)
        self.assertEqual(selected.adapter, INFER_RUNTIME_ADAPTER)  # type: ignore[union-attr]
        wrong_version = registration(
            "infer-runtime.status", "infer-runtime", protocol_version="20260810.0",
        )
        self.assertIsNone(select_adapter(wrong_version))
        wrong_binding = registration(
            "infer-runtime.status", "infer-runtime", binding="infra.local.tcp",
        )
        self.assertIsNone(select_adapter(wrong_binding))
        unknown = registration("future.runtime.status", "future")
        self.assertIsNone(select_adapter(unknown))

    def test_provider_error_envelopes_remain_protocol_specific(self) -> None:
        self.assertEqual(PCP_ADAPTER._error_code({
            "schema": "pcp.runtime.observer.error",
            "schema_version": "20260810.1",
            "code": "invalid_request",
            "message": "bad request",
        }, "20260810.1"), "invalid_request")
        self.assertEqual(INFER_RUNTIME_ADAPTER._error_code({
            "schema": "infer-runtime.status.error",
            "schema_version": "20260810.1",
            "error": {"code": "snapshot_unavailable"},
        }, "20260810.1"), "snapshot_unavailable")

    def test_provider_error_requires_matching_version_and_complete_shape(self) -> None:
        with self.assertRaises(FacilityProtocolError):
            PCP_ADAPTER._error_code({
                "schema_version": "wrong", "code": "invalid_request", "message": "bad",
            }, "20260810.1")
        with self.assertRaises(FacilityProtocolError):
            INFER_RUNTIME_ADAPTER._error_code({
                "schema_version": "20260810.1", "error": {},
            }, "20260810.1")

    def test_pcp_snapshot_normalizes_without_leaking_extensions(self) -> None:
        pcp = registration("pcp.runtime.observer", "pcp")
        observed = PCP_ADAPTER._normalize(snapshot(PCP_ADAPTER, pcp), pcp, "20260810.1")
        self.assertEqual(observed.status, "healthy")
        self.assertEqual(observed.console_url, "http://127.0.0.1:4318/")
        self.assertNotIn("extensions", observed.snapshot)

    def test_infer_snapshot_requires_discovery_generation_identity(self) -> None:
        infer = registration("infer-runtime.status", "infer-runtime")
        value = snapshot(INFER_RUNTIME_ADAPTER, infer)
        value["service"]["generation"] = "wrong"  # type: ignore[index]
        with self.assertRaises(FacilityProtocolError):
            INFER_RUNTIME_ADAPTER._normalize(value, infer, "20260810.1")

    def test_infer_daily_usage_projects_only_the_frozen_origin_contract(self) -> None:
        infer = registration("infer-runtime.status", "infer-runtime")
        value = snapshot(INFER_RUNTIME_ADAPTER, infer)
        value["extensions"]["infer-runtime"] = {  # type: ignore[index]
            "usage_daily": {
                "schema": "infer-runtime.usage.daily",
                "schema_version": "20260813.3",
                "calendar": "host_local",
                "days": [{
                    "date": "2026-08-13",
                    "models": [
                        {
                            "id": "gpt-5.6-sol", "execution_origin": "codex",
                            "input_tokens": 10, "output_tokens": 2, "total_tokens": 12, "cost_usd": 0.1,
                        },
                        {
                            "id": "deepseek-v4-flash", "execution_origin": "other",
                            "input_tokens": 4, "output_tokens": 1, "total_tokens": 5, "cost_usd": 0.01,
                        },
                        {
                            "id": "originless", "input_tokens": 2, "output_tokens": 1,
                            "total_tokens": 3, "cost_usd": 0.01,
                        },
                    ],
                }],
            },
        }
        observed = INFER_RUNTIME_ADAPTER._normalize(value, infer, "20260810.1")
        models = observed.snapshot["extensions"]["infer-runtime"]["usage_daily"]["days"][0]["models"]
        self.assertEqual([(row["id"], row["execution_origin"]) for row in models], [
            ("gpt-5.6-sol", "codex"), ("deepseek-v4-flash", "other"),
        ])

        for version in ("20260813.1", "20260813.2"):
            value["extensions"]["infer-runtime"]["usage_daily"]["schema_version"] = version  # type: ignore[index]
            unsupported = INFER_RUNTIME_ADAPTER._normalize(value, infer, "20260810.1")
            self.assertNotIn("extensions", unsupported.snapshot)

    def test_headline_must_reference_a_published_metric(self) -> None:
        pcp = registration("pcp.runtime.observer", "pcp")
        value = snapshot(PCP_ADAPTER, pcp)
        value["headline_metrics"] = ["missing"]
        with self.assertRaises(FacilityProtocolError):
            PCP_ADAPTER._normalize(value, pcp, "20260810.1")

    def test_provider_owned_metric_shapes_are_safely_projected(self) -> None:
        pcp = registration("pcp.runtime.observer", "pcp")
        value = snapshot(PCP_ADAPTER, pcp)
        value["metrics"][0]["dimensions"] = {"path": "x" * 200}  # type: ignore[index]
        value["metrics"].append({  # type: ignore[union-attr]
            "id": "provider.structured",
            "kind": "state",
            "value": {"provider": "owned"},
            "window_seconds": 0,
        })
        observed = PCP_ADAPTER._normalize(value, pcp, "20260810.1")
        self.assertNotIn("dimensions", observed.snapshot["metrics"][0])
        self.assertNotIn(
            "provider.structured",
            [metric["id"] for metric in observed.snapshot["metrics"]],
        )

    def test_required_provider_extension_and_redactions_are_enforced(self) -> None:
        infer = registration("infer-runtime.status", "infer-runtime")
        value = snapshot(INFER_RUNTIME_ADAPTER, infer)
        value["extensions"] = {}
        with self.assertRaises(FacilityProtocolError):
            INFER_RUNTIME_ADAPTER._normalize(value, infer, "20260810.1")
        value = snapshot(INFER_RUNTIME_ADAPTER, infer)
        value["redaction"]["excluded"].remove("usage_ledger")  # type: ignore[index,union-attr]
        with self.assertRaises(FacilityProtocolError):
            INFER_RUNTIME_ADAPTER._normalize(value, infer, "20260810.1")

    def test_facility_issue_projection_keeps_first_64_issues(self) -> None:
        infer = registration("infer-runtime.status", "infer-runtime")
        value = snapshot(INFER_RUNTIME_ADAPTER, infer)
        value["issues"] = [
            {"code": f"infer.issue.{index}", "severity": "warning", "observed_at": NOW.isoformat()}
            for index in range(65)
        ]
        observed = INFER_RUNTIME_ADAPTER._normalize(value, infer, "20260810.1")
        self.assertEqual(
            [item["code"] for item in observed.snapshot["issues"]],
            [f"infer.issue.{index}" for index in range(64)],
        )

    def test_infer_adapter_exchanges_one_exact_request_and_eof_completed_snapshot(self) -> None:
        root = Path("/tmp/infra-protocol")
        infer = registration("infer-runtime.status", "infer-runtime")
        selected = INFER_RUNTIME_ADAPTER.select(infer)
        self.assertIsNotNone(selected)
        with patch(
            "infra_sentinel.resources.facilities.protocols._exchange_line",
            return_value=snapshot(INFER_RUNTIME_ADAPTER, infer),
        ) as exchange:
            observed = INFER_RUNTIME_ADAPTER.observe(
                DiscoveryPaths(root, root / "registrations", root / "sockets"),
                infer,
                selected,  # type: ignore[arg-type]
            )
        exchange.assert_called_once_with(
            root / "sockets" / "test-gen-1.sock",
            _request("infer-runtime.status.request", "20260810.1"),
            response_limit=256 * 1024,
            timeout=2.0,
            require_eof=True,
        )
        self.assertEqual(observed.label, "Infer Runtime")
        self.assertEqual(observed.sequence, 7)

    def test_pcp_frame_completes_at_lf_without_waiting_for_eof(self) -> None:
        reader, writer = socket.socketpair()
        try:
            writer.sendall(b'{"ok":true}\n')
            self.assertEqual(
                _read_response_frame(reader, response_limit=64, require_eof=False),
                b'{"ok":true}',
            )
        finally:
            reader.close()
            writer.close()

    def test_infer_frame_requires_eof_and_rejects_trailing_frame(self) -> None:
        reader, writer = socket.socketpair()
        sender = threading.Thread(target=lambda: (writer.sendall(b'{"ok":true}\n'), writer.close()))
        sender.start()
        try:
            self.assertEqual(
                _read_response_frame(reader, response_limit=64, require_eof=True),
                b'{"ok":true}',
            )
        finally:
            sender.join(timeout=1)
            reader.close()

        reader, writer = socket.socketpair()
        try:
            writer.sendall(b'{"ok":true}\n{}\n')
            with self.assertRaises(FacilityProtocolError):
                _read_response_frame(reader, response_limit=64, require_eof=True)
        finally:
            reader.close()
            writer.close()


if __name__ == "__main__":
    unittest.main()
