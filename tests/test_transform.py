"""Unit tests for GE tax, margin math, liquidity and price-spike logic."""

from __future__ import annotations

import math
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from src import config
from src.transform import (
    calculate_ge_tax,
    compute_features,
    compute_liquidity_score,
    flag_price_spikes,
    is_liquid_volume,
)

CURRENT_TIME = "2026-01-02T00:00:00Z"


def _market_row(**overrides: object) -> pd.DataFrame:
    record: dict[str, object] = {
        "item_id": 1,
        "polled_at_utc": "2026-01-01T12:00:00Z",
        "high_price": 1000,
        "low_price": 900,
        "avg_1h_high": 1005.0,
        "avg_1h_low": 895.0,
        "high_vol_1h": 6,
        "low_vol_1h": 4,
        "buy_limit": 50,
    }
    record.update(overrides)
    return pd.DataFrame([record])


def _current(high_price: object = 1000, *, item_id: int = 1) -> pd.DataFrame:
    return pd.DataFrame(
        [{"item_id": item_id, "polled_at_utc": CURRENT_TIME, "high_price": high_price}]
    )


def _history(
    prices: list[float],
    *,
    item_id: int = 1,
    minutes_before_current: int = 5,
    step_minutes: int = 5,
) -> pd.DataFrame:
    """Build history rows ending ``minutes_before_current`` before CURRENT_TIME."""
    count = len(prices)
    end = pd.Timestamp(CURRENT_TIME) - pd.Timedelta(minutes=minutes_before_current)
    start = end - pd.Timedelta(minutes=step_minutes * (count - 1))
    timestamps = [
        (start + pd.Timedelta(minutes=step_minutes * index)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        for index in range(count)
    ]
    return pd.DataFrame(
        {
            "item_id": [item_id] * count,
            "polled_at_utc": timestamps,
            "high_price": prices,
        }
    )


# ---------------------------------------------------------------------------
# GE tax
# ---------------------------------------------------------------------------
def test_default_tax_rate_is_live_two_percent() -> None:
    assert config.GE_TAX_RATE == Decimal("0.02")
    assert config.GE_TAX_CAP == 5_000_000
    assert len(config.TAX_EXEMPT_ITEMS) == 48


@pytest.mark.parametrize(
    ("sell_price", "expected"),
    [
        (None, 0),
        (pd.NA, 0),
        (np.nan, 0),
        (float("inf"), 0),
        ("not-a-number", 0),
        (0, 0),
        (-100, 0),
        (1, 0),
        (49, 0),          # floor(0.98) = 0
        (50, 1),          # first taxable price at 2%
        (99, 1),          # floor(1.98) = 1
        (100, 2),
        (1249, 24),       # floor(24.98) = 24
        (1250, 25),
        (1_000_000, 20_000),
        (249_999_999, 4_999_999),
        (250_000_000, 5_000_000),  # tax cap starts binding here
        (500_000_000, 5_000_000),
        (3_000_000_000, 5_000_000),  # beyond old max cash; cap still applies
    ],
)
def test_ge_tax_two_percent_floor_and_cap(sell_price: object, expected: int) -> None:
    assert calculate_ge_tax(sell_price) == expected


def test_ge_tax_legacy_one_percent_override() -> None:
    one_percent = Decimal("0.01")
    assert calculate_ge_tax(99, tax_rate=one_percent) == 0
    assert calculate_ge_tax(100, tax_rate=one_percent) == 1
    assert calculate_ge_tax(199, tax_rate=one_percent) == 1
    assert calculate_ge_tax(1_000, tax_rate=one_percent) == 10
    assert calculate_ge_tax(499_999_999, tax_rate=one_percent) == 4_999_999
    assert calculate_ge_tax(500_000_000, tax_rate=one_percent) == 5_000_000
    assert calculate_ge_tax(600_000_000, tax_rate=one_percent) == 5_000_000


def test_ge_tax_exempt_items_and_custom_cap() -> None:
    assert calculate_ge_tax(10_000, is_exempt=True) == 0
    assert calculate_ge_tax(10_000, is_exempt=False) == 200
    assert calculate_ge_tax(10_000, tax_cap=100) == 100
    assert calculate_ge_tax(1_000_000, tax_rate=0) == 0
    assert calculate_ge_tax(1_000_000, tax_cap=0) == 0


def test_exempt_item_ids_include_verified_live_items() -> None:
    for item_id in (13190, 558, 8011, 952, 3008):
        assert item_id in config.TAX_EXEMPT_ITEM_IDS


# ---------------------------------------------------------------------------
# Margin / ROI / profit / liquidity features
# ---------------------------------------------------------------------------
def test_margin_math_for_normal_liquid_flip() -> None:
    features = compute_features(_market_row())
    row = features.iloc[0]

    assert int(row["ge_tax"]) == 20
    assert int(row["net_margin"]) == 80
    assert float(row["roi_pct"]) == pytest.approx(80 / 900 * 100)
    assert int(row["max_4h_profit"]) == 4_000
    assert float(row["liquidity_score"]) == pytest.approx(round(math.log1p(10), 6))
    assert bool(row["is_liquid"]) is True
    assert int(row["is_price_spike"]) == 0
    assert pd.isna(row["z_score_24h"])


def test_exempt_item_flows_through_feature_engineering() -> None:
    features = compute_features(
        _market_row(item_id=558, high_price=1_000, low_price=900, buy_limit=100)
    )
    row = features.iloc[0]
    assert int(row["ge_tax"]) == 0
    assert int(row["net_margin"]) == 100
    assert float(row["roi_pct"]) == pytest.approx(100 / 900 * 100)
    assert int(row["max_4h_profit"]) == 10_000


def test_exempt_item_ids_can_be_overridden() -> None:
    market = _market_row(item_id=558, high_price=1_000, low_price=900)
    taxed = compute_features(market, exempt_item_ids=[]).iloc[0]
    assert int(taxed["ge_tax"]) == 20
    assert int(taxed["net_margin"]) == 80


def test_zero_low_price_keeps_margin_but_roi_is_null() -> None:
    features = compute_features(
        _market_row(high_price=100, low_price=0, buy_limit=5, high_vol_1h=10, low_vol_1h=0),
        exempt_item_ids=[],
    )
    row = features.iloc[0]
    assert int(row["ge_tax"]) == 2
    assert int(row["net_margin"]) == 98
    assert pd.isna(row["roi_pct"])
    assert int(row["max_4h_profit"]) == 490
    assert bool(row["is_liquid"]) is True


def test_missing_prices_produce_null_metrics_without_errors() -> None:
    features = compute_features(
        pd.concat(
            [
                _market_row(item_id=1, high_price=1_000, low_price=None),
                _market_row(item_id=2, high_price=None, low_price=500),
            ],
            ignore_index=True,
        ),
        exempt_item_ids=[],
    )
    first, second = features.iloc[0], features.iloc[1]
    assert int(first["ge_tax"]) == 20
    assert pd.isna(first["net_margin"])
    assert pd.isna(first["roi_pct"])
    assert pd.isna(first["max_4h_profit"])
    assert pd.isna(second["ge_tax"])
    assert pd.isna(second["net_margin"])
    assert pd.isna(second["roi_pct"])
    assert pd.isna(second["max_4h_profit"])


def test_missing_or_zero_buy_limit_makes_zero_max_profit() -> None:
    features = compute_features(
        pd.concat(
            [
                _market_row(item_id=1, buy_limit=0),
                _market_row(item_id=2, buy_limit=None),
            ],
            ignore_index=True,
        )
    )
    assert int(features.iloc[0]["max_4h_profit"]) == 0
    assert int(features.iloc[1]["max_4h_profit"]) == 0
    assert int(features.iloc[1]["net_margin"]) == 80


def test_negative_margin_is_preserved() -> None:
    features = compute_features(
        _market_row(high_price=100, low_price=200, buy_limit=5),
        exempt_item_ids=[],
    )
    row = features.iloc[0]
    assert int(row["ge_tax"]) == 2
    assert int(row["net_margin"]) == -102
    assert float(row["roi_pct"]) == pytest.approx(-51.0)
    assert int(row["max_4h_profit"]) == -510


def test_liquidity_threshold_is_inclusive_at_ten() -> None:
    below = compute_features(_market_row(high_vol_1h=5, low_vol_1h=4)).iloc[0]
    at_threshold = compute_features(_market_row(high_vol_1h=6, low_vol_1h=4)).iloc[0]

    assert bool(below["is_liquid"]) is False
    assert float(below["liquidity_score"]) == pytest.approx(round(math.log1p(9), 6))
    assert bool(at_threshold["is_liquid"]) is True

    assert is_liquid_volume(9) is False
    assert is_liquid_volume(10) is True
    assert is_liquid_volume(None) is False
    assert compute_liquidity_score(0) == 0.0
    assert compute_liquidity_score(None) == 0.0
    assert compute_liquidity_score(99) == pytest.approx(round(math.log1p(99), 6))


def test_compute_features_requires_market_columns() -> None:
    with pytest.raises(ValueError, match="missing columns"):
        compute_features(pd.DataFrame([{"item_id": 1}]))


def test_quote_staleness_marks_old_and_missing_timestamps_stale() -> None:
    polled_epoch = 1_767_268_800  # 2026-01-01T12:00:00Z
    fresh = compute_features(
        _market_row(
            high_time=polled_epoch - 60,
            low_time=polled_epoch - 120,
        )
    ).iloc[0]
    assert int(fresh["is_stale_quote"]) == 0

    old = compute_features(
        _market_row(
            high_time=polled_epoch - config.MAX_QUOTE_AGE_SECONDS - 1,
            low_time=polled_epoch,
        )
    ).iloc[0]
    assert int(old["is_stale_quote"]) == 1

    # When the timestamp columns are supplied by ingestion, a missing quote
    # timestamp is treated as stale rather than optimistically fresh.
    missing_time = compute_features(
        _market_row(high_time=polled_epoch, low_time=None)
    ).iloc[0]
    assert int(missing_time["is_stale_quote"]) == 1

    # Legacy frames without timestamp columns retain prior behavior.
    legacy = compute_features(_market_row()).iloc[0]
    assert int(legacy["is_stale_quote"]) == 0


def test_64_bit_prices_and_profits_are_preserved() -> None:
    features = compute_features(
        _market_row(
            high_price=18_672_424,
            low_price=16_505_606,
            buy_limit=10_000,
            high_time=1_767_268_800,
            low_time=1_767_268_800,
        )
    ).iloc[0]
    assert int(features["ge_tax"]) == 373_448
    assert int(features["net_margin"]) == 1_793_370
    assert int(features["max_4h_profit"]) == 17_933_700_000

    # A high-value item above the old 2.147B coin limit still gets the tax cap.
    capped = compute_features(
        _market_row(
            high_price=8_499_999_999,
            low_price=8_500_000_000,
            buy_limit=40,
            item_id=20014,
            high_time=1_767_268_800,
            low_time=1_767_268_800,
        ),
        exempt_item_ids=[],
    ).iloc[0]
    assert int(capped["ge_tax"]) == 5_000_000
    assert int(capped["net_margin"]) == -5_000_001
    assert int(capped["max_4h_profit"]) == -200_000_040


# ---------------------------------------------------------------------------
# Price-spike detection
# ---------------------------------------------------------------------------
def test_upward_spike_flagged_against_prior_24h_history() -> None:
    prices = [100, 101, 99, 100, 102, 98, 100, 101, 99, 100, 101, 99]
    history = _history(prices)

    spiked = flag_price_spikes(_current(120), history).iloc[0]
    expected_z = (120 - float(np.mean(prices))) / float(np.std(prices, ddof=0))
    assert bool(spiked["is_price_spike"]) is True
    assert float(spiked["z_score_24h"]) == pytest.approx(expected_z)
    assert float(spiked["z_score_24h"]) > 2.5

    normal = flag_price_spikes(_current(101), history).iloc[0]
    assert bool(normal["is_price_spike"]) is False
    assert float(normal["z_score_24h"]) < 2.5


def test_spike_requires_minimum_prior_observations() -> None:
    eleven = _history([100] * 11)
    twelve = _history([100, 101, 99, 100, 102, 98, 100, 101, 99, 100, 101, 99])

    insufficient = flag_price_spikes(_current(1_000), eleven).iloc[0]
    assert bool(insufficient["is_price_spike"]) is False
    assert pd.isna(insufficient["z_score_24h"])

    sufficient = flag_price_spikes(_current(1_000), twelve).iloc[0]
    assert bool(sufficient["is_price_spike"]) is True


def test_history_outside_24h_window_is_ignored() -> None:
    old_only = _history([100] * 12, minutes_before_current=25 * 60)
    result = flag_price_spikes(_current(1_000), old_only).iloc[0]
    assert bool(result["is_price_spike"]) is False
    assert pd.isna(result["z_score_24h"])


def test_history_at_same_timestamp_is_excluded_from_baseline() -> None:
    same_time = _history([100] * 12, minutes_before_current=0)
    result = flag_price_spikes(_current(1_000), same_time).iloc[0]
    assert bool(result["is_price_spike"]) is False
    assert pd.isna(result["z_score_24h"])


def test_zero_variance_upward_jump_is_flagged_with_null_z() -> None:
    flat_history = _history([100] * 12)

    up = flag_price_spikes(_current(101), flat_history).iloc[0]
    assert bool(up["is_price_spike"]) is True
    assert pd.isna(up["z_score_24h"])

    unchanged = flag_price_spikes(_current(100), flat_history).iloc[0]
    assert bool(unchanged["is_price_spike"]) is False

    downward = flag_price_spikes(_current(99), flat_history).iloc[0]
    assert bool(downward["is_price_spike"]) is False
    assert pd.isna(downward["z_score_24h"])


def test_z_score_uses_population_standard_deviation_and_strict_threshold() -> None:
    # [100] * 6 + [110] * 6 -> mean 105, population std 5, sample std ~5.22.
    history = _history([100] * 6 + [110] * 6)

    above = flag_price_spikes(_current(118), history).iloc[0]
    assert float(above["z_score_24h"]) == pytest.approx(2.6)
    assert bool(above["is_price_spike"]) is True

    exactly_threshold = flag_price_spikes(_current(117.5), history).iloc[0]
    assert float(exactly_threshold["z_score_24h"]) == pytest.approx(2.5)
    assert bool(exactly_threshold["is_price_spike"]) is False


def test_spikes_are_calculated_per_item() -> None:
    history = pd.concat(
        [
            _history([100, 101, 99, 100, 102, 98, 100, 101, 99, 100, 101, 99], item_id=1),
            _history([500, 501, 499, 500, 502, 498, 500, 501, 499, 500, 501, 499], item_id=2),
        ],
        ignore_index=True,
    )
    current = pd.DataFrame(
        [
            {"item_id": 1, "polled_at_utc": CURRENT_TIME, "high_price": 120},
            {"item_id": 2, "polled_at_utc": CURRENT_TIME, "high_price": 502},
            {"item_id": 3, "polled_at_utc": CURRENT_TIME, "high_price": 9_999},
        ]
    )
    result = flag_price_spikes(current, history).set_index("item_id")
    assert bool(result.loc[1, "is_price_spike"]) is True
    assert bool(result.loc[2, "is_price_spike"]) is False
    assert bool(result.loc[3, "is_price_spike"]) is False
    assert pd.isna(result.loc[3, "z_score_24h"])


def test_no_history_leaves_flags_clear() -> None:
    for history in (None, pd.DataFrame(columns=["item_id", "polled_at_utc", "high_price"])):
        result = flag_price_spikes(_current(1_000), history).iloc[0]
        assert bool(result["is_price_spike"]) is False
        assert pd.isna(result["z_score_24h"])


def test_flag_price_spikes_requires_columns() -> None:
    with pytest.raises(ValueError, match="missing columns"):
        flag_price_spikes(pd.DataFrame([{"item_id": 1}]))
