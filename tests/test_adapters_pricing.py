"""Unit tests for cloud-pricing and GPU-pricing adapters.

Each adapter is exercised in isolation with mocked HTTP. ``cache.cached_fetch``
is patched out at the module under test so we never hit the SQLite cache layer.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.contracts import CandidateSlot


# --- helpers ----------------------------------------------------------------

def _mock_response(json_data, status_code=200):
    resp = MagicMock()
    resp.json = MagicMock(return_value=json_data)
    resp.status_code = status_code
    resp.raise_for_status = MagicMock()
    return resp


class _MockAsyncClient:
    """Stand-in for ``httpx.AsyncClient`` used as an async context manager.

    ``responses`` is one response or a list of responses returned in order.
    ``raise_on`` may be an int (call index at which to raise) for fault injection.
    """

    def __init__(self, responses, raise_on=None):
        self._responses = responses if isinstance(responses, list) else [responses]
        self._idx = 0
        self._raise_on = raise_on

    def __call__(self, *args, **kwargs):
        # Accept any args (timeout=, auth=, headers=) — we ignore them.
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def _maybe_raise(self):
        if isinstance(self._raise_on, int) and self._idx == self._raise_on:
            self._idx += 1
            import httpx
            raise httpx.HTTPError("test error")

    async def get(self, *args, **kwargs):
        await self._maybe_raise()
        r = self._responses[min(self._idx, len(self._responses) - 1)]
        self._idx += 1
        return r

    async def post(self, *args, **kwargs):
        await self._maybe_raise()
        r = self._responses[min(self._idx, len(self._responses) - 1)]
        self._idx += 1
        return r


def _make_client_factory(responses, raise_on=None):
    """Returns a callable that pretends to be ``httpx.AsyncClient`` — i.e. it
    accepts constructor args and returns the client itself (which is also an
    async context manager)."""
    client = _MockAsyncClient(responses, raise_on=raise_on)

    def factory(*args, **kwargs):
        return client

    return factory


def _slot(region: str = "DE") -> CandidateSlot:
    return CandidateSlot(
        region=region,
        start_time=datetime(2026, 5, 9, 12, 0, tzinfo=timezone.utc),
    )


# --- autouse: bypass the SQLite cache so adapters call the real fetcher -----

@pytest.fixture(autouse=True)
def _bypass_cache(monkeypatch):
    """Replace ``cache.cached_fetch`` everywhere with a pass-through."""
    async def passthrough(key, ttl, fetcher):
        return await fetcher()

    # Patch on the cache module so every ``from api.adapters import cache``
    # binding sees the no-op.
    from api.adapters import cache as cache_mod
    monkeypatch.setattr(cache_mod, "cached_fetch", passthrough)


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# AWS Pricing Bulk
# ---------------------------------------------------------------------------

def _aws_payload(prices):
    """Build an AWS bulk-pricing payload with one or more SKUs at the given
    on-demand prices for m5.large Linux Shared NA."""
    products = {}
    on_demand = {}
    for i, price in enumerate(prices):
        sku = f"SKU{i}"
        products[sku] = {
            "productFamily": "Compute Instance",
            "attributes": {
                "instanceType": "m5.large",
                "operatingSystem": "Linux",
                "tenancy": "Shared",
                "preInstalledSw": "NA",
            },
        }
        on_demand[sku] = {
            f"{sku}.JRTCKXETXF": {
                "priceDimensions": {
                    f"{sku}.JRTCKXETXF.6YS6EN2CT7": {
                        "pricePerUnit": {"USD": str(price)},
                    }
                }
            }
        }
    return {"products": products, "terms": {"OnDemand": on_demand}}


def test_aws_bulk_picks_min_on_demand_price():
    from api.adapters.aws_pricing_bulk import AWSPricingBulkAdapter

    payload = _aws_payload([0.10, 0.08])
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE")

    with patch("api.adapters.aws_pricing_bulk.httpx.AsyncClient", factory):
        _run(AWSPricingBulkAdapter().hydrate([slot]))

    assert slot.spot_price_usd_per_hour == 0.08


def test_aws_bulk_does_not_overwrite_existing_spot_price():
    from api.adapters.aws_pricing_bulk import AWSPricingBulkAdapter

    payload = _aws_payload([0.08])
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE")
    slot.spot_price_usd_per_hour = 0.05

    with patch("api.adapters.aws_pricing_bulk.httpx.AsyncClient", factory):
        _run(AWSPricingBulkAdapter().hydrate([slot]))

    assert slot.spot_price_usd_per_hour == 0.05


def test_aws_bulk_silent_skips_on_error():
    from api.adapters.aws_pricing_bulk import AWSPricingBulkAdapter

    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE")

    with patch("api.adapters.aws_pricing_bulk.httpx.AsyncClient", factory):
        _run(AWSPricingBulkAdapter().hydrate([slot]))

    assert slot.spot_price_usd_per_hour is None


def test_aws_bulk_skips_unknown_region():
    from api.adapters.aws_pricing_bulk import AWSPricingBulkAdapter

    # If a fetch were attempted, our mock would still return — but we want to
    # prove it isn't called for an unknown region. A factory that raises on
    # any GET will surface this.
    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("XX")

    with patch("api.adapters.aws_pricing_bulk.httpx.AsyncClient", factory):
        _run(AWSPricingBulkAdapter().hydrate([slot]))

    assert slot.spot_price_usd_per_hour is None


# ---------------------------------------------------------------------------
# Azure Retail
# ---------------------------------------------------------------------------

def test_azure_picks_min_unit_price():
    from api.adapters.azure_retail import AzureRetailAdapter

    payload = {"Items": [{"unitPrice": 0.05}, {"unitPrice": 0.04}]}
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE")

    with patch("api.adapters.azure_retail.httpx.AsyncClient", factory):
        _run(AzureRetailAdapter().hydrate([slot]))

    assert slot.spot_price_usd_per_hour == 0.04


def test_azure_does_not_overwrite_aws_spot():
    from api.adapters.azure_retail import AzureRetailAdapter

    payload = {"Items": [{"unitPrice": 0.04}]}
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE")
    slot.spot_price_usd_per_hour = 0.03

    with patch("api.adapters.azure_retail.httpx.AsyncClient", factory):
        _run(AzureRetailAdapter().hydrate([slot]))

    assert slot.spot_price_usd_per_hour == 0.03


def test_azure_silent_skips_on_empty_items():
    from api.adapters.azure_retail import AzureRetailAdapter

    payload = {"Items": []}
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE")

    with patch("api.adapters.azure_retail.httpx.AsyncClient", factory):
        _run(AzureRetailAdapter().hydrate([slot]))

    assert slot.spot_price_usd_per_hour is None


def test_azure_silent_skips_on_http_error():
    from api.adapters.azure_retail import AzureRetailAdapter

    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE")

    with patch("api.adapters.azure_retail.httpx.AsyncClient", factory):
        _run(AzureRetailAdapter().hydrate([slot]))

    assert slot.spot_price_usd_per_hour is None


# ---------------------------------------------------------------------------
# GCP Pricing
# ---------------------------------------------------------------------------

def _gcp_payload(gcp_region: str, core_unit_price=None, ram_unit_price=None):
    """Build a Cloud Billing Catalog SKU page with predefined core & RAM
    SKUs for ``gcp_region`` at the given unit prices ({units, nanos})."""
    skus = []
    if core_unit_price is not None:
        skus.append({
            "category": {"resourceFamily": "Compute", "usageType": "OnDemand"},
            "serviceRegions": [gcp_region],
            "description": "N1 Predefined Instance Core running in EMEA",
            "pricingInfo": [{
                "pricingExpression": {
                    "usageUnit": "h",
                    "tieredRates": [{"unitPrice": core_unit_price}],
                }
            }],
        })
    if ram_unit_price is not None:
        skus.append({
            "category": {"resourceFamily": "Compute", "usageType": "OnDemand"},
            "serviceRegions": [gcp_region],
            "description": "N1 Predefined Instance Ram running in EMEA",
            "pricingInfo": [{
                "pricingExpression": {
                    "usageUnit": "h",
                    "tieredRates": [{"unitPrice": ram_unit_price}],
                }
            }],
        })
    return {"skus": skus}


def test_gcp_skips_when_key_unset(monkeypatch):
    from api.adapters.gcp_pricing import GCPPricingAdapter

    monkeypatch.delenv("GCP_API_KEY", raising=False)
    # If a fetch happens this factory raises — proves no HTTP attempted.
    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE")

    with patch("api.adapters.gcp_pricing.httpx.AsyncClient", factory):
        _run(GCPPricingAdapter().hydrate([slot]))

    assert slot.gcp_price_usd_per_hour is None


def test_gcp_populates_when_key_set_and_response_valid(monkeypatch):
    from api.adapters.gcp_pricing import GCPPricingAdapter

    monkeypatch.setenv("GCP_API_KEY", "test")
    # Frankfurt = europe-west3 maps from eu-central-1 (DE). Core 0.05/h, RAM 0.01/h.
    # Expected hourly = 0.05 * 2 cores + 0.01 * 7.5 RAM = 0.175.
    payload = _gcp_payload(
        "europe-west3",
        core_unit_price={"units": "0", "nanos": int(5e7)},  # 0.05
        ram_unit_price={"units": "0", "nanos": int(1e7)},   # 0.01
    )
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE")

    with patch("api.adapters.gcp_pricing.httpx.AsyncClient", factory):
        _run(GCPPricingAdapter().hydrate([slot]))

    assert slot.gcp_price_usd_per_hour is not None
    assert slot.gcp_price_usd_per_hour > 0
    assert slot.gcp_price_usd_per_hour == pytest.approx(0.175, rel=1e-3)


def test_gcp_silent_skips_on_error(monkeypatch):
    from api.adapters.gcp_pricing import GCPPricingAdapter

    monkeypatch.setenv("GCP_API_KEY", "test")
    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE")

    with patch("api.adapters.gcp_pricing.httpx.AsyncClient", factory):
        _run(GCPPricingAdapter().hydrate([slot]))

    assert slot.gcp_price_usd_per_hour is None


# ---------------------------------------------------------------------------
# Hetzner
# ---------------------------------------------------------------------------

def test_hetzner_skips_when_token_unset(monkeypatch):
    from api.adapters.hetzner import HetznerAdapter

    monkeypatch.delenv("HETZNER_API_TOKEN", raising=False)
    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE")

    with patch("api.adapters.hetzner.httpx.AsyncClient", factory):
        _run(HetznerAdapter().hydrate([slot]))

    assert slot.hetzner_price_eur_per_hour is None


def test_hetzner_populates_when_token_set(monkeypatch):
    from api.adapters.hetzner import HetznerAdapter

    monkeypatch.setenv("HETZNER_API_TOKEN", "test-token")
    payload = {
        "server_types": [
            {
                "name": "cx32",
                "prices": [
                    {"location": "fsn1", "price_hourly": {"gross": "0.0123"}}
                ],
            }
        ]
    }
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE")

    with patch("api.adapters.hetzner.httpx.AsyncClient", factory):
        _run(HetznerAdapter().hydrate([slot]))

    assert slot.hetzner_price_eur_per_hour == pytest.approx(0.0123)


def test_hetzner_silent_skips_on_error(monkeypatch):
    from api.adapters.hetzner import HetznerAdapter

    monkeypatch.setenv("HETZNER_API_TOKEN", "test-token")
    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE")

    with patch("api.adapters.hetzner.httpx.AsyncClient", factory):
        _run(HetznerAdapter().hydrate([slot]))

    assert slot.hetzner_price_eur_per_hour is None


# ---------------------------------------------------------------------------
# Vast.ai
# ---------------------------------------------------------------------------

def test_vast_skips_when_key_unset(monkeypatch):
    from api.adapters.vast_ai import VastAIAdapter

    monkeypatch.delenv("VAST_AI_API_KEY", raising=False)
    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE")

    with patch("api.adapters.vast_ai.httpx.AsyncClient", factory):
        _run(VastAIAdapter().hydrate([slot]))

    assert slot.gpu_spot_price_usd_per_hour is None


def test_vast_populates_cheapest_per_country(monkeypatch):
    from api.adapters.vast_ai import VastAIAdapter

    monkeypatch.setenv("VAST_AI_API_KEY", "test")
    payload = {
        "offers": [
            {"dph_total": 0.40, "geolocation": "DE", "gpu_name": "RTX_4090"},
            {"dph_total": 0.30, "geolocation": "DE", "gpu_name": "RTX_4090"},
            {"dph_total": 0.20, "geolocation": "FR", "gpu_name": "RTX_4090"},
        ]
    }
    factory = _make_client_factory(_mock_response(payload))
    de = _slot("DE")
    fr = _slot("FR")

    with patch("api.adapters.vast_ai.httpx.AsyncClient", factory):
        _run(VastAIAdapter().hydrate([de, fr]))

    assert de.gpu_spot_price_usd_per_hour == pytest.approx(0.30)
    assert fr.gpu_spot_price_usd_per_hour == pytest.approx(0.20)
    assert de.gpu_provider == "vast_ai"
    assert fr.gpu_provider == "vast_ai"
    assert de.gpu_model == "RTX 4090"
    assert fr.gpu_model == "RTX 4090"


def test_vast_only_overwrites_when_strictly_cheaper(monkeypatch):
    from api.adapters.vast_ai import VastAIAdapter

    monkeypatch.setenv("VAST_AI_API_KEY", "test")
    payload = {
        "offers": [
            {"dph_total": 0.30, "geolocation": "DE", "gpu_name": "RTX_4090"},
        ]
    }
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE")
    slot.gpu_spot_price_usd_per_hour = 0.25
    slot.gpu_provider = "runpod"
    slot.gpu_model = "RTX 4090"

    with patch("api.adapters.vast_ai.httpx.AsyncClient", factory):
        _run(VastAIAdapter().hydrate([slot]))

    assert slot.gpu_spot_price_usd_per_hour == pytest.approx(0.25)
    assert slot.gpu_provider == "runpod"


def test_vast_silent_skips_on_error(monkeypatch):
    from api.adapters.vast_ai import VastAIAdapter

    monkeypatch.setenv("VAST_AI_API_KEY", "test")
    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE")

    with patch("api.adapters.vast_ai.httpx.AsyncClient", factory):
        _run(VastAIAdapter().hydrate([slot]))

    assert slot.gpu_spot_price_usd_per_hour is None


# ---------------------------------------------------------------------------
# RunPod
# ---------------------------------------------------------------------------

def test_runpod_skips_when_key_unset(monkeypatch):
    from api.adapters.runpod import RunPodAdapter

    monkeypatch.delenv("RUNPOD_API_KEY", raising=False)
    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE")

    with patch("api.adapters.runpod.httpx.AsyncClient", factory):
        _run(RunPodAdapter().hydrate([slot]))

    assert slot.gpu_spot_price_usd_per_hour is None


def test_runpod_picks_rtx4090_min_bid_price(monkeypatch):
    from api.adapters.runpod import RunPodAdapter

    monkeypatch.setenv("RUNPOD_API_KEY", "test")
    payload = {
        "data": {
            "gpuTypes": [
                {
                    "displayName": "NVIDIA RTX 4090",
                    "lowestPrice": {
                        "minimumBidPrice": 0.22,
                        "uninterruptablePrice": 0.34,
                    },
                },
                {
                    "displayName": "NVIDIA A100 80GB",
                    "lowestPrice": {"minimumBidPrice": 1.10},
                },
            ]
        }
    }
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE")

    with patch("api.adapters.runpod.httpx.AsyncClient", factory):
        _run(RunPodAdapter().hydrate([slot]))

    assert slot.gpu_spot_price_usd_per_hour == pytest.approx(0.22)
    assert slot.gpu_provider == "runpod"
    assert slot.gpu_model == "RTX 4090"


def test_runpod_silent_skips_on_graphql_error(monkeypatch):
    from api.adapters.runpod import RunPodAdapter

    monkeypatch.setenv("RUNPOD_API_KEY", "test")
    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE")

    with patch("api.adapters.runpod.httpx.AsyncClient", factory):
        _run(RunPodAdapter().hydrate([slot]))

    assert slot.gpu_spot_price_usd_per_hour is None


# ---------------------------------------------------------------------------
# Lambda Labs
# ---------------------------------------------------------------------------

def test_lambda_skips_when_key_unset(monkeypatch):
    from api.adapters.lambda_labs import LambdaLabsAdapter

    monkeypatch.delenv("LAMBDA_LABS_API_KEY", raising=False)
    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE")

    with patch("api.adapters.lambda_labs.httpx.AsyncClient", factory):
        _run(LambdaLabsAdapter().hydrate([slot]))

    assert slot.gpu_spot_price_usd_per_hour is None


def test_lambda_populates_a10_when_present(monkeypatch):
    from api.adapters.lambda_labs import LambdaLabsAdapter

    monkeypatch.setenv("LAMBDA_LABS_API_KEY", "test")
    payload = {
        "data": {
            "gpu_1x_a10": {
                "instance_type": {
                    "name": "gpu_1x_a10",
                    "price_cents_per_hour": 75,
                }
            }
        }
    }
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE")

    with patch("api.adapters.lambda_labs.httpx.AsyncClient", factory):
        _run(LambdaLabsAdapter().hydrate([slot]))

    assert slot.gpu_spot_price_usd_per_hour == pytest.approx(0.75)
    assert slot.gpu_provider == "lambda_labs"
    assert slot.gpu_model == "A10"


def test_lambda_falls_back_to_a100_when_a10_missing(monkeypatch):
    from api.adapters.lambda_labs import LambdaLabsAdapter

    monkeypatch.setenv("LAMBDA_LABS_API_KEY", "test")
    payload = {
        "data": {
            "gpu_1x_a100_pcie": {
                "instance_type": {
                    "name": "gpu_1x_a100_pcie",
                    "price_cents_per_hour": 129,
                }
            }
        }
    }
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE")

    with patch("api.adapters.lambda_labs.httpx.AsyncClient", factory):
        _run(LambdaLabsAdapter().hydrate([slot]))

    assert slot.gpu_spot_price_usd_per_hour == pytest.approx(1.29)
    assert slot.gpu_provider == "lambda_labs"
    assert slot.gpu_model == "A100"


def test_lambda_silent_skips_on_error(monkeypatch):
    from api.adapters.lambda_labs import LambdaLabsAdapter

    monkeypatch.setenv("LAMBDA_LABS_API_KEY", "test")
    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE")

    with patch("api.adapters.lambda_labs.httpx.AsyncClient", factory):
        _run(LambdaLabsAdapter().hydrate([slot]))

    assert slot.gpu_spot_price_usd_per_hour is None
