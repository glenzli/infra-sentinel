from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
import re
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from infra_sentinel.resources.ai.antigravity_pricing import estimate_antigravity_text_api_cost  # noqa: E402
from infra_sentinel.resources.ai.codex_pricing import estimate_standard_api_cost  # noqa: E402
from infra_sentinel.resources.ai.pricing_catalog import (  # noqa: E402
    LATEST_CATALOG_URL,
    LATEST_MANIFEST_URL,
    PricingCatalog,
    PricingCatalogManager,
    _fetch,
    bundled_pricing_catalog,
)


def manifest(raw: bytes, version: str) -> bytes:
    return json.dumps({
        "schema": "api-price-manifest/v1",
        "catalog_schema": "api-price/v1",
        "catalog_version": version,
        "asset": "api-price.toml",
        "size": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }).encode()


class PricingCatalogTests(unittest.TestCase):
    def test_gpt62_requires_request_context_and_preserves_service_tariffs(self) -> None:
        catalog = bundled_pricing_catalog()
        day = "2026-11-19"
        for scope in ("openai",):
            for model, input_rate, cache_rate, output_rate in (
                ("gpt-6.2-astra", 8, .4, 40), ("gpt-6.2-sol", 2, .1, 10),
            ):
                with self.subTest(scope=scope, model=model):
                    self.assertIsNone(catalog.price_for(scope, model, day))
                    self.assertIsNone(catalog.price_for(scope, model, "2026-11-18", request_input_tokens=1))
                    short = catalog.price_for(scope, model, day, request_input_tokens=272000)
                    long = catalog.price_for(scope, model, day, request_input_tokens=272001)
                    self.assertEqual((short.input_per_million, short.cached_input_per_million, short.output_per_million),
                                     (input_rate, cache_rate, output_rate))
                    self.assertEqual((long.input_per_million, long.cached_input_per_million, long.output_per_million),
                                     (input_rate * 2, cache_rate * 2, output_rate * 1.5))
                    for tier, multiplier in (("batch", .5), ("fast", 2), ("ultrafast", 3)):
                        price = catalog.price_for(scope, model, day, request_input_tokens=272001, rate_tier=tier)
                        self.assertEqual(price.input_per_million, input_rate * 2 * multiplier)
                        self.assertEqual(price.output_per_million, output_rate * 1.5 * multiplier)
                    self.assertIsNone(catalog.price_for(scope, model, "2027-03-01", request_input_tokens=1, rate_tier="ultrafast"))
                    self.assertEqual(catalog.price_for(scope, model, "2027-03-02", request_input_tokens=1, rate_tier="ultrafast").input_per_million,
                                     input_rate * 6)
        estimate = estimate_standard_api_cost({"gpt-6.2-sol": {
            "input_tokens": 900000, "cached_input_tokens": 800000,
            "output_tokens": 100000, "total_tokens": 1000000,
        }}, usage_date=day)
        self.assertEqual((estimate.priced_tokens, estimate.unpriced_tokens), (1000000, 0))
        self.assertAlmostEqual(estimate.total_cost_usd, 1.28)
        self.assertIsNone(catalog.price_for("codex", "gpt-6.2-sol", "2026-11-16"))
        self.assertEqual(catalog.price_for("codex", "gpt-6.2-sol", "2026-11-17").input_per_million, 2)
        # A large day/session sum is valued at the ordinary-context reference;
        # the complete request-qualified provider tariff remains separate.
        self.assertEqual(catalog.price_for("codex", "gpt-6.2-sol", day, request_input_tokens=900000).input_per_million, 2)
        self.assertEqual(catalog.price_for("codex", "gpt-6.2-sol", day, request_input_tokens=272001, rate_tier="standard-long-context").input_per_million, 4)

    def test_neon_effort_and_new_exact_provider_models(self) -> None:
        catalog = bundled_pricing_catalog()
        estimate = estimate_antigravity_text_api_cost({"gemini-4-neon-xhigh": {
            "input_tokens": 100, "cache_read_tokens": 900, "output_tokens": 50,
        }}, catalog=catalog, usage_date="2026-11-19")
        self.assertEqual((estimate.priced_tokens, estimate.unpriced_tokens), (1050, 0))
        self.assertAlmostEqual(estimate.total_cost_usd, 1185 / 1000000)
        self.assertIsNone(catalog.price_for("google", "gemini-4-neon", "2026-11-17"))
        self.assertEqual(catalog.price_for("google", "gemini-4-neon", "2026-11-18").input_per_million, 3)
        self.assertIsNone(catalog.price_for("google", "gemini-4-neon", "2026-11-18", rate_tier="batch"))
        self.assertEqual(catalog.price_for("google", "gemini-4-neon", "2026-11-19", rate_tier="priority").output_per_million, 27)
        qwen = catalog.price_for("qwen", "qwen4-max", "2026-11-19")
        self.assertEqual((qwen.input_per_million, qwen.cached_input_per_million, qwen.output_per_million), (1.5, .075, 4.5))
        self.assertIsNone(qwen.cache_write_per_million)
        self.assertIsNone(catalog.price_for("qwen", "qwen4-max-preview", "2026-11-19"))
        self.assertIsNone(catalog.price_for("deepseek", "deepseek-flash", "2026-11-19"))
        self.assertEqual(catalog.price_for("deepseek", "deepseek-flash", "2026-11-19", rate_tier="peak").cached_input_per_million, .006)
        self.assertEqual(catalog.price_for("mistral", "deepseek-v4-1-flash-1017", "2026-11-19").cached_input_per_million, .007)
        self.assertEqual(catalog.price_for("mistral", "zai-glm-5-3", "2026-11-19").cached_input_per_million, .14)
        self.assertEqual(catalog.price_for("zai", "glm-5.3", "2026-11-19").cached_input_per_million, .26)

    def test_pro_redirect_notice_changes_only_new_estimate_dates(self) -> None:
        catalog = bundled_pricing_catalog()
        for scope in ("google", "antigravity"):
            self.assertEqual(catalog.price_for(scope, "gemini-2.5-pro", "2026-11-18").input_per_million, .75)
            self.assertIsNone(catalog.price_for(scope, "gemini-2.5-pro", "2026-11-19"))
            self.assertEqual(catalog.price_for(scope, "gemini-2.5-pro", "2026-11-30", request_input_tokens=200000).input_per_million, 1.25)
            self.assertEqual(catalog.price_for(scope, "gemini-2.5-pro", "2026-11-30", request_input_tokens=200001).input_per_million, 2.5)
            self.assertEqual(catalog.price_for(scope, "gemini-2.5-pro", "2026-12-01").input_per_million, .75)
            self.assertEqual(catalog.price_for(scope, "gemini-2.5-pro", "2027-01-01").input_per_million, 1.5)

    def test_deepseek_flash_1214_provider_dates_and_tiers(self) -> None:
        catalog = bundled_pricing_catalog()
        model = "deepseek-v4.1-flash-1214"
        for scope, prior, start in (
            ("deepseek", "2026-12-13", "2026-12-14"),
            ("qwen", "2026-12-14", "2026-12-15"),
        ):
            with self.subTest(scope=scope):
                self.assertIsNone(catalog.price_for(scope, model, prior, rate_tier="peak"))
                self.assertIsNone(catalog.price_for(scope, model, start))
                for tier, expected in (
                    ("peak", (0.30, 0.006, 1.20)),
                    ("off-peak", (0.15, 0.003, 0.60)),
                ):
                    price = catalog.price_for(scope, model, start, rate_tier=tier)
                    self.assertIsNotNone(price)
                    self.assertEqual(
                        (price.input_per_million, price.cached_input_per_million, price.output_per_million),
                        expected,
                    )

    def test_mainstream_provider_coverage_and_real_tariff_boundaries(self) -> None:
        catalog = bundled_pricing_catalog()
        scopes = {p.scope for p in catalog.periods}
        self.assertTrue({"openai", "google", "anthropic", "deepseek", "qwen", "zai", "kimi", "minimax", "xai", "mistral", "cohere"} <= scopes)
        day = "2026-11-15"
        self.assertEqual(catalog.price_for("openai", "gpt-6.1-terra", day).input_per_million, 1)
        self.assertEqual(catalog.price_for("mistral", "mistral-large-4", day).cached_input_per_million, .07)
        self.assertIsNone(catalog.price_for("anthropic", "claude-haiku-5-5", day))
        self.assertEqual(catalog.price_for("anthropic", "claude-haiku-5-5", day, request_input_tokens=100000).input_per_million, .1)
        self.assertEqual(catalog.price_for("anthropic", "claude-haiku-5-5", day, request_input_tokens=100001).input_per_million, .5)
        self.assertEqual(catalog.price_for("xai", "grok-4.7", day, request_input_tokens=199999).input_per_million, 2)
        self.assertEqual(catalog.price_for("xai", "grok-4.7", day, request_input_tokens=200000).input_per_million, 4)
        self.assertEqual(catalog.price_for("qwen", "qwen3.7-flash", day, request_input_tokens=32000).input_per_million, .03)
        self.assertEqual(catalog.price_for("qwen", "qwen3.7-flash", day, request_input_tokens=32001).input_per_million, .1)
        self.assertIsNone(catalog.price_for("qwen", "qwen3.7-flash", day, request_input_tokens=10).cached_input_per_million)
        self.assertIsNone(catalog.price_for("qwen", "qwen3.7-plus", "2026-11-16", request_input_tokens=10))
        self.assertIsNone(catalog.price_for("deepseek", "deepseek-v4-pro", day))
        self.assertEqual(catalog.price_for("deepseek", "deepseek-v4-pro", day, rate_tier="peak").input_per_million, 1.32)
        self.assertEqual(catalog.price_for("deepseek", "deepseek-v4-pro", day, rate_tier="off-peak").input_per_million, .66)
        self.assertIsNone(catalog.price_for("minimax", "MiniMax-M3", day))
        self.assertEqual(catalog.price_for("minimax", "MiniMax-M3", day, rate_tier="standard-short-context").input_per_million, .3)
        self.assertEqual(catalog.price_for("minimax", "MiniMax-M3", day, rate_tier="priority-long-context").input_per_million, .9)
        self.assertIsNone(catalog.price_for("cohere", "command-r-08-2024", day).cached_input_per_million)
        self.assertIsNone(catalog.price_for("cohere", "command-a-plus-05-2026", day))
        self.assertEqual(catalog.price_for("antigravity", "gemini-2.5-pro", "2026-11-14").input_per_million, 1.25)
        self.assertEqual(catalog.price_for("antigravity", "gemini-2.5-pro", day).input_per_million, .75)

    def test_codex_effort_prices_use_only_the_exact_dated_base_and_keep_raw_identity(self) -> None:
        from infra_sentinel.resources.ai.codex_pricing import resolve_standard_api_reference
        from dataclasses import replace
        raw = {"input_tokens": 60, "cached_input_tokens": 30, "cache_write_input_tokens": 20,
               "output_tokens": 40, "total_tokens": 100}
        for effort in ("none", "minimal", "low", "medium", "high", "xhigh", "max"):
            model = "gpt-6.1-terra-" + effort
            result = estimate_standard_api_cost({model: raw}, usage_date="2026-11-15")
            self.assertEqual(result.priced_tokens, 100)
            self.assertEqual(result.models[0].model, model)
            self.assertAlmostEqual(result.total_cost_usd, 236.5 / 1_000_000)
        base = bundled_pricing_catalog().price_for("codex", "gpt-6.1-terra", "2026-11-15")
        class ExactCatalog:
            def price_for(self, scope, model, _date):
                return replace(base, input_per_million=9) if model == "gpt-6.1-terra-xhigh" else base
        model, price = resolve_standard_api_reference("gpt-6.1-terra-xhigh", catalog=ExactCatalog(), usage_date="2026-11-15")
        self.assertEqual((model, price.input_per_million), ("gpt-6.1-terra-xhigh", 9))
        self.assertIsNone(resolve_standard_api_reference("gpt-6.1-terra-fast", usage_date="2026-11-15")[1])
        self.assertIsNone(resolve_standard_api_reference("unknown-family-xhigh", usage_date="2026-11-15")[1])

    def test_request_context_and_rate_tiers_require_explicit_conditions(self) -> None:
        header = '''schema = "api-price/v1"
catalog_version = "2026.11.15.2"
updated_at = "2026-11-15T00:00:00+00:00"
currency = "USD"
unit = "per_million_tokens"
[[references]]
id = "fixture"
url = "https://example.org/pricing"
checked_at = "2026-11-15"
'''
        row = '''
[[prices]]
scope = "xai"
model = "fixture-model"
reference = "fixture"
valid_from = "2026-11-15"
input_per_million = 1
output_per_million = 2
'''
        low = row + 'request_input_max = 199999\n'
        high = row.replace('input_per_million = 1', 'input_per_million = 2') + 'request_input_min = 200000\n'
        catalog = PricingCatalog.from_bytes((header + low + high).encode())
        self.assertIsNone(catalog.price_for("xai", "fixture-model", "2026-11-15"))
        self.assertEqual(catalog.price_for("xai", "fixture-model", "2026-11-15", request_input_tokens=199999).input_per_million, 1)
        self.assertEqual(catalog.price_for("xai", "fixture-model", "2026-11-15", request_input_tokens=200000).input_per_million, 2)
        self.assertIsNone(catalog.price_for("xai", "fixture-model", "2026-11-15", request_input_tokens=True))
        self.assertIsNone(catalog.price_for("xai", "fixture-model", "2026-11-14", request_input_tokens=10))
        self.assertIsNone(catalog.price_for("xai", "fixture-model", "2026-11-15", request_input_tokens=10).cached_input_per_million)
        peaks = PricingCatalog.from_bytes((header + row + 'rate_tier = "peak"\n' + high + 'rate_tier = "off-peak"\n').encode())
        self.assertIsNone(peaks.price_for("xai", "fixture-model", "2026-11-15"))
        self.assertEqual(peaks.price_for("xai", "fixture-model", "2026-11-15", rate_tier="peak").input_per_million, 1)
        self.assertIsNone(peaks.price_for("xai", "fixture-model", "2026-11-15", rate_tier="off-peak"))
        self.assertEqual(peaks.price_for("xai", "fixture-model", "2026-11-15", rate_tier="off-peak", request_input_tokens=200000).input_per_million, 2)
        for invalid in [high.replace('200000', '199999'), low + 'request_input_min = 200000\n',
                        row + 'request_input_max = true\n', row + 'rate_tier = "unknown"\n',
                        row.replace('scope = "xai"', 'scope = "unverified-provider"'),
                        row.replace('scope = "xai"', 'scope = "codex"')]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                PricingCatalog.from_bytes((header + low + invalid).encode())

    def test_fetch_survives_packaged_ca_file_disappearing_after_startup(self) -> None:
        class Response(BytesIO):
            headers = {"Content-Length": "3"}

        with (
            patch("infra_sentinel.resources.ai.pricing_catalog.certifi.where", side_effect=FileNotFoundError),
            patch("infra_sentinel.resources.ai.pricing_catalog.urlopen", return_value=Response(b"abc")) as opener,
        ):
            self.assertEqual(_fetch(LATEST_MANIFEST_URL, 10), b"abc")

        self.assertIsNotNone(opener.call_args.kwargs["context"])

    def test_bundled_catalog_prices_new_exact_models_and_future_period(self) -> None:
        catalog = bundled_pricing_catalog()
        astra = estimate_standard_api_cost({
            "gpt-6-astra": {
                "input_tokens": 1_000_000,
                "cached_input_tokens": 0,
                "cache_write_input_tokens": 0,
                "output_tokens": 1_000_000,
                "total_tokens": 2_000_000,
            },
        }, catalog=catalog, usage_date="2026-09-06")
        current_flash = estimate_antigravity_text_api_cost({
            "gemini-3.8-flash": {"input_tokens": 1_000_000},
        }, catalog=catalog, usage_date="2026-12-31")
        future_flash = estimate_antigravity_text_api_cost({
            "gemini-3.8-flash": {"input_tokens": 1_000_000},
        }, catalog=catalog, usage_date="2027-01-01")

        self.assertEqual(astra.total_cost_usd, 60.0)
        self.assertEqual(astra.unpriced_tokens, 0)
        self.assertEqual(current_flash.total_cost_usd, 0.75)
        self.assertEqual(future_flash.total_cost_usd, 1.5)

    def test_effective_dates_do_not_reprice_usage_before_a_model_was_checked(self) -> None:
        estimate = estimate_standard_api_cost({
            "gpt-6-astra": {"input_tokens": 100, "total_tokens": 100},
        }, usage_date="2026-09-05")
        self.assertEqual(estimate.priced_tokens, 0)
        self.assertEqual(estimate.unpriced_tokens, 100)

    def test_terra_launch_date_and_cache_legs(self) -> None:
        usage = {
            "gpt-6.1-terra": {
                "input_tokens": 3_000_000,
                "cached_input_tokens": 1_000_000,
                "cache_write_input_tokens": 1_000_000,
                "output_tokens": 1_000_000,
                "reasoning_output_tokens": 200_000,
                "total_tokens": 4_000_000,
            },
        }
        before_launch = estimate_standard_api_cost(usage, usage_date="2026-10-25")
        at_launch = estimate_standard_api_cost(usage, usage_date="2026-10-26")

        self.assertEqual(before_launch.priced_tokens, 0)
        self.assertEqual(before_launch.unpriced_tokens, 4_000_000)
        self.assertAlmostEqual(at_launch.total_cost_usd, 7.30)
        self.assertEqual(at_launch.priced_tokens, 4_000_000)
        self.assertEqual(at_launch.unpriced_tokens, 0)

    def test_terra_price_does_not_invent_family_aliases(self) -> None:
        estimate = estimate_standard_api_cost({
            "gpt-6-terra": {"input_tokens": 100, "total_tokens": 100},
            "gpt-6.1-terra-preview": {"input_tokens": 100, "total_tokens": 100},
        }, usage_date="2026-10-28")

        self.assertEqual(estimate.priced_tokens, 0)
        self.assertEqual(estimate.unpriced_tokens, 200)

    def test_catalog_rejects_overlapping_periods(self) -> None:
        raw = bundled_pricing_catalog().raw.replace(
            b'valid_from = "2027-01-01"',
            b'valid_from = "2026-12-31"',
            1,
        )
        with self.assertRaisesRegex(ValueError, "overlapping date ranges"):
            PricingCatalog.from_bytes(raw)

    def test_manager_installs_only_manifest_matching_catalog(self) -> None:
        base = bundled_pricing_catalog().raw
        updated = re.sub(rb'catalog_version = "[^"]+"', b'catalog_version = "2099.01.01.1"', base, count=1)
        updated = updated.replace(b'input_per_million = 10.00', b'input_per_million = 11.00', 1)
        payloads = {
            LATEST_MANIFEST_URL: manifest(updated, "2099.01.01.1"),
            LATEST_CATALOG_URL: updated,
        }
        calls: list[str] = []

        def fetch(url: str, _maximum: int) -> bytes:
            calls.append(url)
            return payloads[url]

        with tempfile.TemporaryDirectory() as temporary:
            manager = PricingCatalogManager(
                Path(temporary),
                fetcher=fetch,
                clock=lambda: datetime(2026, 9, 7, tzinfo=timezone.utc).timestamp(),
            )
            result = manager.refresh(force=True)
            installed = (Path(temporary) / "api-price.toml").read_bytes()

        self.assertEqual(result["status"], "updated")
        self.assertEqual(result["catalog_version"], "2099.01.01.1")
        self.assertEqual(installed, updated)
        self.assertEqual(calls, [LATEST_MANIFEST_URL, LATEST_CATALOG_URL])
        self.assertEqual(manager.price_for("codex", "gpt-6-astra", "2026-09-07").input_per_million, 11.0)

    def test_bad_download_preserves_bundled_catalog(self) -> None:
        base = bundled_pricing_catalog().raw
        bad_manifest = json.loads(manifest(base, bundled_pricing_catalog().catalog_version))
        bad_manifest["sha256"] = "0" * 64

        def fetch(url: str, _maximum: int) -> bytes:
            return json.dumps(bad_manifest).encode() if url == LATEST_MANIFEST_URL else base

        with tempfile.TemporaryDirectory() as temporary:
            manager = PricingCatalogManager(Path(temporary), fetcher=fetch)
            result = manager.refresh(force=True)

        self.assertEqual(result["status"], "error")
        self.assertEqual(manager.catalog_version, bundled_pricing_catalog().catalog_version)

    def test_missing_model_check_sends_no_model_or_usage_data(self) -> None:
        current = bundled_pricing_catalog().raw
        checked = threading.Event()
        calls: list[str] = []

        def fetch(url: str, _maximum: int) -> bytes:
            calls.append(url)
            checked.set()
            return manifest(current, bundled_pricing_catalog().catalog_version)

        with tempfile.TemporaryDirectory() as temporary:
            manager = PricingCatalogManager(Path(temporary), fetcher=fetch)
            self.assertIsNone(manager.price_for("codex", "gpt-secret-local", "2026-09-06"))
            self.assertTrue(checked.wait(2))
            deadline = time.monotonic() + 2
            while manager.status()["last_remote_check_at"] is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIsNotNone(manager.status()["last_remote_check_at"])

        self.assertEqual(calls, [LATEST_MANIFEST_URL])
        self.assertNotIn("gpt-secret-local", calls[0])


if __name__ == "__main__":
    unittest.main()
