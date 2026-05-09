"""ENTSO-E generation-by-type adapter (spec §4.3).

Populates the generation-mix fields (wind / solar / nuclear / fossil / total
in MW). Used by the optimizer's renewable-share heuristic and by the agent's
narrative ("wind is at 80% of capacity"). Optional adapter — silent skip on
failure leaves the mix at zero, which the optimizer treats as
mix-data-unavailable (no discount applied).
"""
from __future__ import annotations

import logging
import os
from typing import Any

import pandas as pd

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.entsoe_generation")

_TTL = 3600

# Column names ENTSO-E returns for each PSR-type alias we care about.
_WIND_COLS = ("Wind Onshore", "Wind Offshore")
_SOLAR_COLS = ("Solar",)
_NUCLEAR_COLS = ("Nuclear",)
_FOSSIL_COLS = (
    "Fossil Gas",
    "Fossil Hard coal",
    "Fossil Brown coal/Lignite",
    "Fossil Oil",
    "Fossil Oil shale",
    "Fossil Peat",
)


def _token() -> str | None:
    return os.getenv("ENTSOE_TOKEN")


def _client():
    from entsoe import EntsoePandasClient
    token = _token()
    if not token:
        raise RuntimeError("ENTSOE_TOKEN not set")
    return EntsoePandasClient(api_key=token)


def _df_to_records(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Serialize the (datetime-indexed) generation DataFrame for the cache.

    ENTSO-E generation often has multi-index columns (level 0 = PSR type,
    level 1 = direction). We flatten to a single column per type by summing
    across direction so the cached payload is plain JSON.
    """
    if df is None or df.empty:
        return []
    if isinstance(df.columns, pd.MultiIndex):
        df = df.groupby(level=0, axis=1).sum()
    if not isinstance(df.index, pd.DatetimeIndex):
        return []
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")
    out: list[dict[str, Any]] = []
    for ts, row in df.iterrows():
        rec: dict[str, Any] = {"datetime": ts.isoformat()}
        for col, val in row.items():
            if pd.notna(val):
                rec[str(col)] = float(val)
        out.append(rec)
    return out


def _records_to_df(records: list[dict[str, Any]]) -> pd.DataFrame:
    if not records:
        return pd.DataFrame()
    rows = []
    idx = []
    for r in records:
        idx.append(pd.Timestamp(r["datetime"]).tz_convert("UTC"))
        rows.append({k: v for k, v in r.items() if k != "datetime"})
    df = pd.DataFrame(rows, index=pd.DatetimeIndex(idx, tz="UTC"))
    return df


async def _fetch(eic: str) -> list[dict[str, Any]]:
    client = _client()
    now = pd.Timestamp.utcnow().floor("h")
    df = client.query_generation(
        eic, start=now - pd.Timedelta(hours=2), end=now + pd.Timedelta(hours=48)
    )
    return _df_to_records(df)


async def _get_generation(eic: str) -> pd.DataFrame:
    records = await cache.cached_fetch(
        f"entsoe:gen:{eic}", _TTL, lambda: _fetch(eic)
    )
    return _records_to_df(records)


def _sum_cols(row: pd.Series, cols: tuple[str, ...]) -> float:
    return float(sum(float(row.get(c, 0) or 0) for c in cols))


class ENTSOEGenerationAdapter:
    name = "entsoe_generation"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        zones_needed = {s.region for s in slots if s.region in self.regions}
        windows: dict[str, pd.DataFrame] = {}
        for region in zones_needed:
            eic = self.regions[region]["entsoe_eic"]
            try:
                windows[region] = await _get_generation(eic)
            except Exception as exc:
                log.warning("entsoe generation fetch failed for %s (%s): %s", region, eic, exc)
                windows[region] = pd.DataFrame()

        for s in slots:
            df = windows.get(s.region)
            if df is None or df.empty:
                continue
            ts = pd.Timestamp(s.start_time)
            ts = ts.tz_convert("UTC") if ts.tzinfo else ts.tz_localize("UTC")
            try:
                row = df.asof(ts)
            except (KeyError, ValueError):
                continue
            if row is None or (isinstance(row, pd.Series) and row.isna().all()):
                continue
            s.wind_mw = _sum_cols(row, _WIND_COLS)
            s.solar_mw = _sum_cols(row, _SOLAR_COLS)
            s.nuclear_mw = _sum_cols(row, _NUCLEAR_COLS)
            s.fossil_mw = _sum_cols(row, _FOSSIL_COLS)
            s.total_generation_mw = float(sum(float(v) for v in row.values if pd.notna(v)))
        return slots
