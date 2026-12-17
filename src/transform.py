"""Pandas feature engineering for OSRS GE flipping analytics.

Core formulas
-------------
ge_tax       = 0 if item is tax-exempt
               else min(floor(sell_price * tax_rate), tax_cap)
net_margin   = high_price - low_price - ge_tax
roi_pct      = net_margin / low_price * 100           (NULL if low_price <= 0)
max_4h_profit = net_margin * buy_limit
liquidity_score = ln(1 + high_vol_1h + low_vol_1h)
is_price_spike  = 1 when the current high price is more than 2.5 population
                  standard deviations above the mean of the prior 24 hours
                  (at least 12 prior snapshots required), else 0.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

import numpy as np
import pandas as pd

from . import config


def _is_missing(value: Any) -> bool:
    if value is None or value is pd.NA or value is pd.NaT:
        return True
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def calculate_ge_tax(
    sell_price: Any,
    *,
    tax_rate: Decimal | float | str = config.GE_TAX_RATE,
    tax_cap: int = config.GE_TAX_CAP,
    is_exempt: bool = False,
) -> int:
    """Calculate exact Grand Exchange sell tax for one item in gp.

    Parameters
    ----------
    sell_price:
        Expected high/sell price in gp. Missing, non-finite or non-positive
        values return 0 tax.
    tax_rate:
        Decimal-like fraction (0.02 = 2%). Decimal arithmetic avoids binary
        floating point surprises at floor boundaries.
    tax_cap:
        Maximum tax per item (5,000,000 gp live).
    is_exempt:
        True for items on the OSRS Wiki tax-exempt list.

    Notes
    -----
    At the live 2% rate, flooring makes prices below 50 gp tax-free naturally.
    The pre-May-2025 1% rate can be reproduced with ``tax_rate=Decimal("0.01")``.
    """
    if is_exempt or _is_missing(sell_price):
        return 0

    try:
        numeric = float(sell_price)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(numeric) or numeric <= 0:
        return 0

    try:
        price_decimal = Decimal(str(sell_price))
        rate_decimal = Decimal(str(tax_rate))
        cap = max(0, int(tax_cap))
    except (InvalidOperation, ValueError, TypeError):
        return 0

    if rate_decimal <= 0 or cap == 0:
        return 0

    raw_tax = int((price_decimal * rate_decimal).to_integral_value(rounding=ROUND_FLOOR))
    return max(0, min(raw_tax, cap))


def compute_liquidity_score(total_volume_1h: Any) -> float:
    """Log-scaled 1-hour volume score: ln(1 + total volume), rounded to 6 dp."""
    if _is_missing(total_volume_1h):
        return 0.0
    try:
        volume = max(0.0, float(total_volume_1h))
    except (TypeError, ValueError):
        return 0.0
    return round(math.log1p(volume), 6)


def is_liquid_volume(
    total_volume_1h: Any,
    *,
    min_volume: int = config.MIN_1H_VOLUME,
) -> bool:
    """True when combined 1-hour high+low volume reaches the liquidity floor."""
    if _is_missing(total_volume_1h):
        return False
    try:
        return float(total_volume_1h) >= float(min_volume)
    except (TypeError, ValueError):
        return False


def _int_or_none(value: Any) -> int | None:
    if _is_missing(value):
        return None
    if isinstance(value, (int, np.integer)) and not isinstance(value, bool):
        return int(value)
    try:
        # Decimal avoids losing exact 64-bit integers above 2**53 if a
        # value arrives as a string or float-like object.
        return int(Decimal(str(value)).to_integral_value(rounding=ROUND_HALF_UP))
    except (TypeError, ValueError, OverflowError, InvalidOperation):
        return None


def _float_or_none(value: Any) -> float | None:
    if _is_missing(value):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


MARKET_COLUMNS = (
    "item_id",
    "polled_at_utc",
    "high_price",
    "low_price",
    "avg_1h_high",
    "avg_1h_low",
    "high_vol_1h",
    "low_vol_1h",
    "buy_limit",
)

FEATURE_COLUMNS = (
    "item_id",
    "polled_at_utc",
    "high_price",
    "low_price",
    "high_time",
    "low_time",
    "avg_1h_high",
    "avg_1h_low",
    "high_vol_1h",
    "low_vol_1h",
    "buy_limit",
    "ge_tax",
    "net_margin",
    "roi_pct",
    "max_4h_profit",
    "liquidity_score",
    "is_liquid",
    "is_price_spike",
    "z_score_24h",
    "is_stale_quote",
)


def compute_features(
    market_df: pd.DataFrame,
    *,
    tax_rate: Decimal | float | str = config.GE_TAX_RATE,
    tax_cap: int = config.GE_TAX_CAP,
    exempt_item_ids: Iterable[int] | None = None,
    min_volume: int = config.MIN_1H_VOLUME,
    max_quote_age_seconds: int = config.MAX_QUOTE_AGE_SECONDS,
) -> pd.DataFrame:
    """Compute tax, margin, ROI, profit, liquidity, staleness and spikes.

    ``market_df`` is the merged price/volume/buy-limit frame from
    :func:`src.ingest.combine_market_data`. If quote timestamp columns are
    present, a quote is stale when its timestamp is missing or older than
    ``max_quote_age_seconds``. Spike flags start at 0 and are filled by
    :func:`flag_price_spikes` once prior history is available.
    """
    missing = [column for column in MARKET_COLUMNS if column not in market_df.columns]
    if missing:
        raise ValueError(f"market frame is missing columns: {missing}")

    exempt_set = (
        set(config.TAX_EXEMPT_ITEM_IDS) if exempt_item_ids is None else set(exempt_item_ids)
    )
    time_columns_present = {"high_time", "low_time"} <= set(market_df.columns)

    rows: list[dict[str, Any]] = []
    for record in market_df.to_dict("records"):
        item_id = _int_or_none(record.get("item_id"))
        if item_id is None:
            continue
        high = _int_or_none(record.get("high_price"))
        low = _int_or_none(record.get("low_price"))
        high_time = _int_or_none(record.get("high_time"))
        low_time = _int_or_none(record.get("low_time"))
        buy_limit = max(0, _int_or_none(record.get("buy_limit")) or 0)
        high_vol = max(0, _int_or_none(record.get("high_vol_1h")) or 0)
        low_vol = max(0, _int_or_none(record.get("low_vol_1h")) or 0)
        total_volume = high_vol + low_vol

        ge_tax: int | None = None
        net_margin: int | None = None
        roi_pct: float | None = None
        max_4h_profit: int | None = None
        is_stale_quote = 0
        if time_columns_present and (high is not None or low is not None):
            polled_ts = pd.to_datetime(record.get("polled_at_utc"), utc=True, errors="coerce")
            required_times: list[int | None] = []
            if high is not None:
                required_times.append(high_time)
            if low is not None:
                required_times.append(low_time)
            if pd.isna(polled_ts) or any(value is None for value in required_times):
                is_stale_quote = 1
            else:
                oldest_quote = min(value for value in required_times if value is not None)
                polled_epoch = int(polled_ts.timestamp())
                quote_age = polled_epoch - oldest_quote
                if quote_age > max(0, int(max_quote_age_seconds)) or quote_age < -300:
                    is_stale_quote = 1

        if high is not None:
            ge_tax = calculate_ge_tax(
                high,
                tax_rate=tax_rate,
                tax_cap=tax_cap,
                is_exempt=item_id in exempt_set,
            )
            if low is not None:
                net_margin = high - low - ge_tax
                # ROI is undefined for a zero buy price.
                roi_pct = (net_margin / low * 100.0) if low > 0 else None
                max_4h_profit = net_margin * buy_limit

        rows.append(
            {
                "item_id": item_id,
                "polled_at_utc": str(record.get("polled_at_utc")),
                "high_price": high,
                "low_price": low,
                "high_time": high_time,
                "low_time": low_time,
                "avg_1h_high": _float_or_none(record.get("avg_1h_high")),
                "avg_1h_low": _float_or_none(record.get("avg_1h_low")),
                "high_vol_1h": high_vol,
                "low_vol_1h": low_vol,
                "buy_limit": buy_limit,
                "ge_tax": ge_tax,
                "net_margin": net_margin,
                "roi_pct": roi_pct,
                "max_4h_profit": max_4h_profit,
                "liquidity_score": compute_liquidity_score(total_volume),
                "is_liquid": is_liquid_volume(total_volume, min_volume=min_volume),
                "is_price_spike": 0,
                "z_score_24h": np.nan,
                "is_stale_quote": is_stale_quote,
            }
        )

    frame = pd.DataFrame(rows, columns=FEATURE_COLUMNS)
    if frame.empty:
        return frame

    frame["item_id"] = frame["item_id"].astype("int64")
    for column in (
        "high_price",
        "low_price",
        "high_time",
        "low_time",
        "high_vol_1h",
        "low_vol_1h",
        "buy_limit",
        "ge_tax",
        "net_margin",
        "max_4h_profit",
    ):
        frame[column] = pd.array(frame[column], dtype="Int64")
    for column in ("avg_1h_high", "avg_1h_low", "roi_pct", "liquidity_score", "z_score_24h"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce").astype("float64")
    frame["is_liquid"] = frame["is_liquid"].astype(bool)
    frame["is_price_spike"] = frame["is_price_spike"].astype("int64")
    frame["is_stale_quote"] = frame["is_stale_quote"].astype("int64")
    return frame


def flag_price_spikes(
    current_df: pd.DataFrame,
    history_df: pd.DataFrame | None = None,
    *,
    z_threshold: float = config.SPIKE_Z_THRESHOLD,
    lookback_hours: float = config.SPIKE_LOOKBACK_HOURS,
    min_observations: int = config.SPIKE_MIN_OBSERVATIONS,
) -> pd.DataFrame:
    """Set ``z_score_24h`` and ``is_price_spike`` using PRIOR history only.

    For each row in ``current_df``, history rows for the same item with
    ``polled_at - lookback <= polled_at_history < polled_at`` are used. The
    current snapshot is never part of its own baseline, so rerunning the same
    timestamp produces the same flags.

    A zero-variance history followed by an upward jump is flagged, but its
    z-score is left NULL because the standardized score is undefined.
    """
    required = ("item_id", "polled_at_utc", "high_price")
    missing = [column for column in required if column not in current_df.columns]
    if missing:
        raise ValueError(f"current frame is missing columns: {missing}")

    result = current_df.copy()
    z_values = np.full(len(result), np.nan, dtype="float64")
    spike_flags = np.zeros(len(result), dtype="int64")

    if history_df is not None and not history_df.empty and len(result) > 0:
        hist_missing = [column for column in required if column not in history_df.columns]
        if hist_missing:
            raise ValueError(f"history frame is missing columns: {hist_missing}")

        history = history_df[list(required)].copy()
        history["item_id"] = pd.to_numeric(history["item_id"], errors="coerce")
        history["high_price"] = pd.to_numeric(history["high_price"], errors="coerce")
        parsed_history_ts = pd.to_datetime(
            history["polled_at_utc"], utc=True, errors="coerce"
        )
        # Canonical poll timestamps have one-second resolution. Normalizing to
        # UTC epoch seconds also avoids pandas 3's non-nanosecond datetime
        # defaults and keeps the window arithmetic independent of resolution.
        history_valid = (
            history["item_id"].notna()
            & history["high_price"].notna()
            & parsed_history_ts.notna()
        )
        history = history.loc[history_valid].copy()
        history["_ts_s"] = (
            parsed_history_ts.loc[history_valid].dt.as_unit("s").astype("int64")
        )

        # Group once; each item keeps a sorted array of (timestamp_s, price).
        grouped: dict[int, tuple[np.ndarray, np.ndarray]] = {}
        for item_id, group in history.groupby("item_id", sort=False):
            group = group.sort_values("_ts_s")
            grouped[int(item_id)] = (
                group["_ts_s"].to_numpy(dtype="int64"),
                group["high_price"].to_numpy(dtype="float64"),
            )

        current_ts = pd.to_datetime(result["polled_at_utc"], utc=True, errors="coerce")
        current_s = current_ts.dt.as_unit("s").astype("int64").to_numpy()
        window_s = round(float(lookback_hours) * 3600.0)
        required_observations = max(1, int(min_observations))
        item_ids = result["item_id"].tolist()
        highs = pd.to_numeric(result["high_price"], errors="coerce").tolist()

        for position, (item_id, high, timestamp) in enumerate(zip(item_ids, highs, current_s)):
            if _is_missing(item_id) or _is_missing(high) or pd.isna(current_ts.iloc[position]):
                continue
            arrays = grouped.get(int(item_id))
            if arrays is None:
                continue

            timestamps, prices = arrays
            mask = (timestamps >= timestamp - window_s) & (timestamps < timestamp)
            observations = prices[mask]
            if observations.size < required_observations:
                continue

            mean = float(np.mean(observations))
            std = float(np.std(observations, ddof=0))  # population standard deviation
            current_high = float(high)

            if std > 0.0:
                z_score = (current_high - mean) / std
                z_values[position] = z_score
                spike_flags[position] = int(z_score > z_threshold)
            elif current_high > mean:
                # Prices were flat in the window, then jumped: anomalous.
                spike_flags[position] = 1

    result["z_score_24h"] = z_values
    result["is_price_spike"] = spike_flags
    return result
