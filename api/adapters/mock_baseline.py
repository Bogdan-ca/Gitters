"""Mock baseline adapter — pre-populates every slot with plausible per-region values.

Runs first in ``all_adapters()`` so every live adapter that *does* have data
overwrites the mock value as part of its normal hydration. When a live
adapter is unavailable (no creds, network failure, hour out of window), the
mock value sticks and the dashboard sees a realistic number instead of
zeros across the board.

Intent:
    Each region has a small, hand-tuned snapshot tuned to spring-weekday
    medians for the zone (intensity, fossil share, day-ahead price, mix,
    weather, cloud pricing). Hourly modulation gives solar a midday peak
    and wind a small overnight tilt, so the optimizer can still distinguish
    mock-only slots within the same region.

Provenance:
    ``intensity_source`` is set to ``"mock"`` for every slot. Live carbon
    adapters overwrite this string when they win. The dashboard treats
    ``"mock"`` and ``"fallback"`` the same way (both render as the dim
    "FB" pill) so users can tell synthetic baselines apart from live data.
"""
from __future__ import annotations

import math

from api.adapters.base import regions
from api.contracts import CandidateSlot


# Per-region baseline mix snapshot — tuned to typical spring weekday medians
# for each zone. Values are deliberately blunt; the goal is "plausible" not
# "accurate". Live adapters overwrite when present.
#
#   int      : grid intensity gCO2/kWh
#   fos      : fossil share %
#   price    : day-ahead price €/MWh
#   wind/solar/nuke/fos_mw : generation mix (MW)
#   tot      : total generation (MW)
#   wind_ms  : surface wind speed (m/s)
#   cloud    : cloud cover %
#   ghi      : global horizontal irradiance W/m² at solar peak
_REGION_BASELINES: dict[str, dict[str, float]] = {
    "DE":      {"int": 350.0, "fos": 42, "price": 65.0,  "wind": 14000, "solar": 8000,  "nuke": 0,     "fos_mw": 22000, "tot": 50000, "wind_ms": 6.0, "cloud": 55, "ghi": 350},
    "DK1":     {"int": 110.0, "fos": 12, "price": 38.0,  "wind": 2400,  "solar": 400,   "nuke": 0,     "fos_mw": 250,   "tot": 3200,  "wind_ms": 8.0, "cloud": 60, "ghi": 280},
    "ES":      {"int": 150.0, "fos": 22, "price": 52.0,  "wind": 6500,  "solar": 5000,  "nuke": 6000,  "fos_mw": 5500,  "tot": 28000, "wind_ms": 5.5, "cloud": 35, "ghi": 520},
    "RO":      {"int": 280.0, "fos": 38, "price": 80.0,  "wind": 1200,  "solar": 700,   "nuke": 1400,  "fos_mw": 2600,  "tot": 7500,  "wind_ms": 5.0, "cloud": 50, "ghi": 380},
    "FR":      {"int": 50.0,  "fos": 8,  "price": 55.0,  "wind": 6000,  "solar": 3000,  "nuke": 38000, "fos_mw": 3500,  "tot": 56000, "wind_ms": 5.0, "cloud": 50, "ghi": 360},
    "GB":      {"int": 200.0, "fos": 32, "price": 72.0,  "wind": 8500,  "solar": 1200,  "nuke": 5000,  "fos_mw": 9000,  "tot": 28000, "wind_ms": 7.5, "cloud": 70, "ghi": 220},
    "NL":      {"int": 280.0, "fos": 45, "price": 67.0,  "wind": 3500,  "solar": 2200,  "nuke": 480,   "fos_mw": 6500,  "tot": 14000, "wind_ms": 7.0, "cloud": 65, "ghi": 280},
    "BE":      {"int": 150.0, "fos": 24, "price": 60.0,  "wind": 1800,  "solar": 800,   "nuke": 4200,  "fos_mw": 1800,  "tot": 9500,  "wind_ms": 6.0, "cloud": 60, "ghi": 280},
    "AT":      {"int": 150.0, "fos": 22, "price": 70.0,  "wind": 1100,  "solar": 600,   "nuke": 0,     "fos_mw": 1700,  "tot": 8000,  "wind_ms": 4.5, "cloud": 55, "ghi": 320},
    "PT":      {"int": 150.0, "fos": 22, "price": 50.0,  "wind": 1800,  "solar": 1300,  "nuke": 0,     "fos_mw": 1300,  "tot": 6500,  "wind_ms": 6.0, "cloud": 40, "ghi": 480},
    "IT-NORD": {"int": 330.0, "fos": 50, "price": 110.0, "wind": 600,   "solar": 2000,  "nuke": 0,     "fos_mw": 9000,  "tot": 18000, "wind_ms": 4.0, "cloud": 50, "ghi": 420},
    "PL":      {"int": 700.0, "fos": 78, "price": 95.0,  "wind": 2200,  "solar": 1100,  "nuke": 0,     "fos_mw": 14000, "tot": 19000, "wind_ms": 5.5, "cloud": 60, "ghi": 300},
    "SE3":     {"int": 30.0,  "fos": 4,  "price": 32.0,  "wind": 2200,  "solar": 200,   "nuke": 6500,  "fos_mw": 100,   "tot": 12000, "wind_ms": 6.5, "cloud": 60, "ghi": 240},
    "FI":      {"int": 80.0,  "fos": 12, "price": 36.0,  "wind": 2000,  "solar": 100,   "nuke": 4400,  "fos_mw": 700,   "tot": 9500,  "wind_ms": 6.0, "cloud": 70, "ghi": 200},
    "NO2":     {"int": 25.0,  "fos": 3,  "price": 30.0,  "wind": 1200,  "solar": 50,    "nuke": 0,     "fos_mw": 50,    "tot": 9500,  "wind_ms": 7.0, "cloud": 65, "ghi": 240},
    "US-CAL":  {"int": 250.0, "fos": 38, "price": 55.0,  "wind": 2500,  "solar": 11000, "nuke": 2200,  "fos_mw": 8000,  "tot": 30000, "wind_ms": 4.5, "cloud": 30, "ghi": 600},
    "US-TEX":  {"int": 430.0, "fos": 62, "price": 45.0,  "wind": 14000, "solar": 7000,  "nuke": 4800,  "fos_mw": 28000, "tot": 60000, "wind_ms": 6.5, "cloud": 40, "ghi": 540},
    "US-NY":   {"int": 280.0, "fos": 44, "price": 60.0,  "wind": 1700,  "solar": 1200,  "nuke": 3300,  "fos_mw": 7500,  "tot": 17000, "wind_ms": 5.0, "cloud": 55, "ghi": 320},
    "US-MIDA": {"int": 380.0, "fos": 56, "price": 50.0,  "wind": 4500,  "solar": 2500,  "nuke": 14000, "fos_mw": 32000, "tot": 60000, "wind_ms": 5.0, "cloud": 55, "ghi": 320},
    "US-NW":   {"int": 130.0, "fos": 20, "price": 42.0,  "wind": 2500,  "solar": 600,   "nuke": 1100,  "fos_mw": 2500,  "tot": 16000, "wind_ms": 5.0, "cloud": 65, "ghi": 280},
}

_DEFAULT_BASELINE = {
    "int": 350.0, "fos": 40, "price": 60.0,
    "wind": 1500, "solar": 1000, "nuke": 0, "fos_mw": 4000, "tot": 8000,
    "wind_ms": 5.0, "cloud": 55, "ghi": 300,
}

# Cloud pricing baselines per region — typical hourly rates for a 4-vCPU
# general-purpose instance and a single mid-tier GPU. ``None`` means the
# provider doesn't sell that region (Hetzner is EU-only).
_PRICE_BASELINES: dict[str, dict[str, float | None]] = {
    "DE":      {"spot": 0.034, "gpu": 1.45, "hetzner": 0.018, "gcp": 0.038},
    "DK1":     {"spot": 0.036, "gpu": 1.55, "hetzner": 0.022, "gcp": 0.041},
    "ES":      {"spot": 0.033, "gpu": 1.40, "hetzner": 0.020, "gcp": 0.039},
    "RO":      {"spot": 0.035, "gpu": 1.50, "hetzner": 0.018, "gcp": 0.040},
    "FR":      {"spot": 0.033, "gpu": 1.45, "hetzner": 0.019, "gcp": 0.039},
    "GB":      {"spot": 0.036, "gpu": 1.55, "hetzner": 0.024, "gcp": 0.042},
    "NL":      {"spot": 0.033, "gpu": 1.45, "hetzner": 0.019, "gcp": 0.038},
    "BE":      {"spot": 0.033, "gpu": 1.45, "hetzner": 0.019, "gcp": 0.038},
    "AT":      {"spot": 0.034, "gpu": 1.45, "hetzner": 0.018, "gcp": 0.038},
    "PT":      {"spot": 0.033, "gpu": 1.40, "hetzner": 0.020, "gcp": 0.039},
    "IT-NORD": {"spot": 0.035, "gpu": 1.50, "hetzner": 0.021, "gcp": 0.042},
    "PL":      {"spot": 0.034, "gpu": 1.45, "hetzner": 0.018, "gcp": 0.041},
    "SE3":     {"spot": 0.034, "gpu": 1.45, "hetzner": 0.022, "gcp": 0.040},
    "FI":      {"spot": 0.034, "gpu": 1.45, "hetzner": 0.022, "gcp": 0.040},
    "NO2":     {"spot": 0.034, "gpu": 1.40, "hetzner": 0.022, "gcp": 0.039},
    "US-CAL":  {"spot": 0.030, "gpu": 1.30, "hetzner": None,  "gcp": 0.034},
    "US-TEX":  {"spot": 0.028, "gpu": 1.25, "hetzner": None,  "gcp": 0.030},
    "US-NY":   {"spot": 0.031, "gpu": 1.30, "hetzner": None,  "gcp": 0.034},
    "US-MIDA": {"spot": 0.030, "gpu": 1.28, "hetzner": None,  "gcp": 0.033},
    "US-NW":   {"spot": 0.029, "gpu": 1.28, "hetzner": None,  "gcp": 0.030},
}

_DEFAULT_PRICE: dict[str, float | None] = {
    "spot": 0.035, "gpu": 1.50, "hetzner": None, "gcp": 0.040,
}

# Per-region GPU provider tag — gives the dashboard pill some variety even
# when no live GPU adapter has run.
_GPU_PROVIDER_BY_REGION: dict[str, tuple[str, str]] = {
    "DE": ("vast.ai", "RTX 4090"),
    "DK1": ("runpod", "RTX 4090"),
    "ES": ("vast.ai", "A100 40GB"),
    "FR": ("lambda", "A100 40GB"),
    "GB": ("runpod", "A100 80GB"),
    "NL": ("vast.ai", "RTX 4090"),
    "BE": ("vast.ai", "RTX 4090"),
    "AT": ("runpod", "RTX 4090"),
    "PT": ("vast.ai", "A100 40GB"),
    "IT-NORD": ("runpod", "RTX 4090"),
    "PL": ("vast.ai", "RTX 4090"),
    "RO": ("vast.ai", "RTX 3090"),
    "SE3": ("lambda", "A100 40GB"),
    "FI": ("lambda", "A100 40GB"),
    "NO2": ("vast.ai", "RTX 4090"),
    "US-CAL": ("lambda", "A100 80GB"),
    "US-TEX": ("vast.ai", "RTX 4090"),
    "US-NY": ("runpod", "A100 40GB"),
    "US-MIDA": ("vast.ai", "RTX 4090"),
    "US-NW": ("lambda", "A100 80GB"),
}


def _solar_factor(hour_utc: int) -> float:
    """Bell-shaped daylight envelope, peak at 12 UTC, zero outside 5-19 UTC.

    Modulates solar generation and GHI between hours so the optimizer sees
    midday slots as cleaner than midnight slots even when only mock data is
    available.
    """
    if hour_utc < 5 or hour_utc > 19:
        return 0.0
    return math.sin(math.pi * (hour_utc - 5) / 14.0)


def _wind_factor(hour_utc: int) -> float:
    """Mild diurnal wind variation — slightly stronger overnight."""
    return 0.85 + 0.15 * math.cos(2 * math.pi * (hour_utc - 3) / 24.0)


class MockBaselineAdapter:
    """First-pass baseline. Live adapters overwrite when they have data."""

    name = "mock_baseline"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        for s in slots:
            base = _REGION_BASELINES.get(s.region, _DEFAULT_BASELINE)
            price_base = _PRICE_BASELINES.get(s.region, _DEFAULT_PRICE)
            hour = s.start_time.hour
            sf = _solar_factor(hour)
            wf = _wind_factor(hour)

            solar_mw = float(base["solar"]) * sf
            wind_mw = float(base["wind"]) * wf
            nuke_mw = float(base["nuke"])
            fossil_mw = float(base["fos_mw"])
            total_mw = solar_mw + wind_mw + nuke_mw + fossil_mw

            # Renewable share modulates intensity downward at midday.
            renew_share = (solar_mw + wind_mw) / total_mw if total_mw else 0.0
            intensity_mod = 1.0 - 0.30 * renew_share
            s.intensity_g_per_kwh = float(base["int"]) * intensity_mod
            s.fossil_pct = float(base["fos"]) * intensity_mod
            s.intensity_source = "mock"

            s.wind_mw = wind_mw
            s.solar_mw = solar_mw
            s.nuclear_mw = nuke_mw
            s.fossil_mw = fossil_mw
            s.total_generation_mw = total_mw

            # Day-ahead price: evening peak (17-21 UTC), midday solar dip.
            if 17 <= hour <= 21:
                price_mod = 1.20
            elif 11 <= hour <= 14:
                price_mod = max(0.7, 1.0 - 0.4 * renew_share)
            else:
                price_mod = 1.0
            s.day_ahead_price_eur_per_mwh = float(base["price"]) * price_mod
            s.is_negative_price = s.day_ahead_price_eur_per_mwh < 0
            s.is_low_price = s.day_ahead_price_eur_per_mwh < 10

            s.wind_speed_ms = float(base["wind_ms"]) * wf
            s.cloud_cover_pct = float(base["cloud"])
            s.solar_ghi_w_m2 = float(base["ghi"]) * sf
            if not s.weather_narrative:
                s.weather_narrative = (
                    f"baseline: ~{base['wind_ms']:.0f} m/s wind, "
                    f"{base['cloud']:.0f}% cloud"
                )
                s.weather_source = "mock"

            if s.spot_price_usd_per_hour is None:
                s.spot_price_usd_per_hour = price_base["spot"]
            if s.gpu_spot_price_usd_per_hour is None:
                s.gpu_spot_price_usd_per_hour = price_base["gpu"]
                provider, model = _GPU_PROVIDER_BY_REGION.get(
                    s.region, ("vast.ai", "RTX 4090")
                )
                s.gpu_provider = provider
                s.gpu_model = model
            hetz = price_base["hetzner"]
            if s.hetzner_price_eur_per_hour is None and hetz is not None:
                s.hetzner_price_eur_per_hour = hetz
            if s.gcp_price_usd_per_hour is None:
                s.gcp_price_usd_per_hour = price_base["gcp"]

        return slots
