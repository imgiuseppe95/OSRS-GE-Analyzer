"""Database schema, idempotency, SQL view and export tests."""

from __future__ import annotations

import math
import sqlite3
from pathlib import Path

import pandas as pd
import pytest

from src.database import (
    EXPORT_VIEWS,
    connect,
    export_views_to_csv,
    get_recent_history,
    init_db,
    save_cycle,
    upsert_items,
    upsert_snapshots,
)
from src.transform import compute_features


def _seed_sample(
    connection: sqlite3.Connection,
    items: pd.DataFrame,
    market: pd.DataFrame,
    *,
    spike_item_ids: tuple[int, ...] = (3,),
) -> tuple[int, int]:
    features = compute_features(market)
    if spike_item_ids:
        features.loc[features["item_id"].isin(spike_item_ids), "is_price_spike"] = 1
    return save_cycle(connection, items, features)


def _snapshot_record(
    item_id: int,
    polled_at_utc: str,
    high_price: int,
    *,
    low_price: int | None = None,
    is_price_spike: int = 0,
    z_score_24h: float | None = None,
) -> dict[str, object]:
    return {
        "item_id": item_id,
        "polled_at_utc": polled_at_utc,
        "high_price": high_price,
        "low_price": low_price if low_price is not None else high_price - 10,
        "high_vol_1h": 10,
        "low_vol_1h": 0,
        "is_price_spike": is_price_spike,
        "z_score_24h": z_score_24h,
    }


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------
def test_init_creates_tables_indexes_and_views(temp_db_path: Path) -> None:
    init_db(temp_db_path)
    connection = connect(temp_db_path)
    try:
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        views = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'view'"
            )
        }
        indexes = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        fact_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(fact_price_snapshots)")
        }
        dim_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(dim_items)")
        }
    finally:
        connection.close()

    assert {"dim_items", "fact_price_snapshots"} <= tables
    assert {"vw_top_flips", "vw_item_volatility_24h", "vw_powerbi_fact_prices"} <= views
    assert "idx_fact_polled_at" in indexes
    assert {
        "snapshot_id",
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
        "net_margin",
        "roi_pct",
        "max_4h_profit",
        "is_price_spike",
        "is_stale_quote",
        "liquidity_score",
        "z_score_24h",
    } <= fact_columns
    assert {
        "item_id",
        "name",
        "members",
        "buy_limit",
        "high_alch",
        "low_alch",
        "value",
        "category",
        "updated_at",
    } <= dim_columns


def test_init_is_idempotent_and_recreates_views(temp_db_path: Path) -> None:
    init_db(temp_db_path)
    init_db(temp_db_path)
    connection = connect(temp_db_path)
    try:
        views = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'view'"
            )
        }
    finally:
        connection.close()
    assert {"vw_top_flips", "vw_item_volatility_24h", "vw_powerbi_fact_prices"} <= views


# ---------------------------------------------------------------------------
# Idempotent upserts
# ---------------------------------------------------------------------------
def test_item_upsert_is_idempotent_and_preserves_existing_category(
    db_connection: sqlite3.Connection, sample_items: pd.DataFrame
) -> None:
    item = sample_items.iloc[[0]].copy()

    with db_connection:
        upsert_items(db_connection, item)
        item_again = item.copy()
        item_again["name"] = "Liquid Flip Renamed"
        item_again["category"] = "Uncategorised"
        item_again["updated_at"] = "2026-01-02T00:00:00Z"
        upsert_items(db_connection, item_again)

    rows = db_connection.execute("SELECT * FROM dim_items").fetchall()
    assert len(rows) == 1
    assert rows[0]["name"] == "Liquid Flip Renamed"
    # A failed scrape returning "Uncategorised" must not wipe a real category.
    assert rows[0]["category"] == "High Volume"
    assert rows[0]["updated_at"] == "2026-01-02T00:00:00Z"

    with db_connection:
        item_again["category"] = "High Volume"
        item_again["name"] = "Liquid Flip"
        upsert_items(db_connection, item_again)
    row = db_connection.execute("SELECT * FROM dim_items").fetchone()
    assert row["category"] == "High Volume"
    assert row["name"] == "Liquid Flip"


def test_snapshot_upsert_same_timestamp_updates_in_place(
    db_connection: sqlite3.Connection,
    sample_items: pd.DataFrame,
    sample_market: pd.DataFrame,
) -> None:
    market = sample_market[sample_market["item_id"] == 1].copy()
    first = compute_features(market)
    second = compute_features(
        market.assign(high_price=1100, low_price=950, avg_1h_high=1100.0)
    )

    save_cycle(db_connection, sample_items, first)
    first_row = db_connection.execute(
        "SELECT * FROM fact_price_snapshots WHERE item_id = 1"
    ).fetchone()
    assert first_row["net_margin"] == 80
    assert first_row["max_4h_profit"] == 800

    # Same (item_id, polled_at_utc) -> update, not insert.
    save_cycle(db_connection, sample_items, second)
    rows = db_connection.execute(
        "SELECT * FROM fact_price_snapshots WHERE item_id = 1"
    ).fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["snapshot_id"] == first_row["snapshot_id"]
    assert row["high_price"] == 1100
    assert row["low_price"] == 950
    assert row["net_margin"] == 128  # 1100 - 950 - floor(1100 * 0.02)
    assert row["roi_pct"] == pytest.approx(128 / 950 * 100)
    assert row["max_4h_profit"] == 1280
    assert row["avg_1h_high"] == 1100.0
    assert row["liquidity_score"] == pytest.approx(first.iloc[0]["liquidity_score"])

    # A new poll timestamp appends a new time-series row.
    third = compute_features(
        market.assign(polled_at_utc="2026-01-01T12:05:00Z", high_price=1200)
    )
    save_cycle(db_connection, sample_items, third)
    count = db_connection.execute(
        "SELECT COUNT(*) FROM fact_price_snapshots WHERE item_id = 1"
    ).fetchone()[0]
    assert count == 2


def test_unique_constraint_and_foreign_key_are_enforced(
    db_connection: sqlite3.Connection, sample_items: pd.DataFrame, sample_market: pd.DataFrame
) -> None:
    _seed_sample(db_connection, sample_items, sample_market)

    with pytest.raises(sqlite3.IntegrityError):
        db_connection.execute(
            """
            INSERT INTO fact_price_snapshots (item_id, polled_at_utc, high_price)
            VALUES (1, '2026-01-01T12:00:00Z', 999)
            """
        )
    db_connection.rollback()

    with pytest.raises(sqlite3.IntegrityError):
        upsert_snapshots(
            db_connection,
            [_snapshot_record(999_999, "2026-01-01T12:00:00Z", 100)],
        )
    db_connection.rollback()


def test_save_cycle_rolls_back_when_snapshot_load_fails(
    db_connection: sqlite3.Connection, sample_items: pd.DataFrame
) -> None:
    # Snapshot for an unknown item fails the FK check; the new item upsert in
    # the same transaction must roll back too.
    new_item = sample_items.iloc[[0]].copy()
    new_item["item_id"] = 42
    new_item["name"] = "Rolled Back Item"
    bad_snapshot = _snapshot_record(999_999, "2026-01-01T12:00:00Z", 100)

    with pytest.raises(sqlite3.IntegrityError):
        save_cycle(db_connection, new_item, [bad_snapshot])

    assert db_connection.execute("SELECT COUNT(*) FROM dim_items").fetchone()[0] == 0
    assert (
        db_connection.execute("SELECT COUNT(*) FROM fact_price_snapshots").fetchone()[0]
        == 0
    )


# ---------------------------------------------------------------------------
# Power BI views
# ---------------------------------------------------------------------------
def test_vw_top_flips_applies_liquidity_spike_and_profit_filters(
    db_connection: sqlite3.Connection,
    sample_items: pd.DataFrame,
    sample_market: pd.DataFrame,
) -> None:
    _seed_sample(db_connection, sample_items, sample_market)

    top = pd.read_sql_query(
        "SELECT * FROM vw_top_flips ORDER BY flip_rank", db_connection
    )

    assert list(top["item_name"]) == ["Big Flip", "Mind rune", "Liquid Flip"]
    assert list(top["flip_rank"]) == [1, 2, 3]

    by_name = top.set_index("item_name")
    big = by_name.loc["Big Flip"]
    assert big["flip_rank"] == 1
    assert big["buy_price"] == 45_000
    assert big["sell_price"] == 50_000
    assert big["ge_tax"] == 1_000
    assert big["net_margin"] == 4_000
    assert big["roi_pct"] == pytest.approx(4_000 / 45_000 * 100)
    assert big["max_4h_profit"] == 80_000
    assert big["total_vol_1h"] == 60
    assert big["membership"] == "Members"

    rune = by_name.loc["Mind rune"]
    assert rune["ge_tax"] == 0  # exempt item
    assert rune["net_margin"] == 50
    assert rune["max_4h_profit"] == 5_000

    liquid = by_name.loc["Liquid Flip"]
    assert liquid["ge_tax"] == 20
    assert liquid["net_margin"] == 80
    assert liquid["max_4h_profit"] == 800
    assert liquid["total_vol_1h"] == 10  # inclusive liquidity boundary

    # Excluded: Illiquid Trap (vol 9), Spike Item (flag), Loss Maker (margin < 0).
    assert set(top["item_name"]).isdisjoint({"Illiquid Trap", "Spike Item", "Loss Maker"})


def test_vw_powerbi_fact_prices_exposes_flags_and_tax(
    db_connection: sqlite3.Connection,
    sample_items: pd.DataFrame,
    sample_market: pd.DataFrame,
) -> None:
    _seed_sample(db_connection, sample_items, sample_market)

    fact = pd.read_sql_query(
        "SELECT * FROM vw_powerbi_fact_prices", db_connection
    ).set_index("item_name")

    assert len(fact) == 6

    big = fact.loc["Big Flip"]
    assert big["is_liquid"] == 1
    assert big["is_profitable"] == 1
    assert big["is_flippable"] == 1
    assert big["ge_tax"] == 1_000
    assert big["gross_margin"] == 5_000
    assert big["total_vol_1h"] == 60
    assert big["is_price_spike"] == 0
    assert pd.isna(big["z_score_24h"])
    assert big["membership"] == "Members"

    illiquid = fact.loc["Illiquid Trap"]
    assert illiquid["is_liquid"] == 0
    assert illiquid["is_flippable"] == 0
    assert illiquid["total_vol_1h"] == 9
    assert illiquid["net_margin"] == 4_800
    assert illiquid["max_4h_profit"] == 48_000

    spike = fact.loc["Spike Item"]
    assert spike["is_price_spike"] == 1
    assert spike["is_liquid"] == 1
    assert spike["is_profitable"] == 1
    assert spike["is_flippable"] == 0

    loss = fact.loc["Loss Maker"]
    assert loss["net_margin"] == -102
    assert loss["is_profitable"] == 0
    assert loss["is_flippable"] == 0

    rune = fact.loc["Mind rune"]
    assert rune["ge_tax"] == 0
    assert rune["is_flippable"] == 1
    assert rune["category"] == "High Volume"

    liquid = fact.loc["Liquid Flip"]
    assert liquid["is_flippable"] == 1
    assert liquid["ge_tax"] == 20
    assert liquid["liquidity_score"] == pytest.approx(round(math.log1p(10), 6))


def test_vw_powerbi_fact_prices_uses_latest_snapshot_and_lag(
    db_connection: sqlite3.Connection,
    sample_items: pd.DataFrame,
    sample_market: pd.DataFrame,
) -> None:
    base_market = sample_market[sample_market["item_id"] == 1].copy()
    first = compute_features(base_market)
    second = compute_features(
        base_market.assign(
            polled_at_utc="2026-01-01T12:05:00Z",
            high_price=1100,
            low_price=950,
            high_vol_1h=8,
            low_vol_1h=7,
        )
    )
    save_cycle(db_connection, sample_items, first)
    save_cycle(db_connection, sample_items, second)

    fact = pd.read_sql_query(
        "SELECT * FROM vw_powerbi_fact_prices WHERE item_id = 1", db_connection
    )
    assert len(fact) == 1
    row = fact.iloc[0]
    assert row["polled_at_utc"] == "2026-01-01T12:05:00Z"
    assert row["high_price"] == 1100
    assert row["low_price"] == 950
    assert row["prev_high_price"] == 1000
    assert row["prev_low_price"] == 900
    assert row["high_change_prev"] == 100
    assert row["net_margin"] == 128
    assert row["roi_pct"] == pytest.approx(128 / 950 * 100)
    assert row["total_vol_1h"] == 15
    assert row["max_4h_profit"] == 1280


def test_stale_quote_is_exposed_and_excluded_from_flippable_views(
    db_connection: sqlite3.Connection,
    sample_items: pd.DataFrame,
    sample_market: pd.DataFrame,
) -> None:
    market = sample_market[sample_market["item_id"] == 6].copy()
    polled_epoch = 1_767_268_800  # 2026-01-01T12:00:00Z
    stale = compute_features(
        market.assign(
            high_time=polled_epoch - 2 * 3600,
            low_time=polled_epoch - 2 * 3600,
        )
    )
    fresh = compute_features(
        market.assign(high_time=polled_epoch, low_time=polled_epoch)
    )
    save_cycle(db_connection, sample_items, stale)

    fact = pd.read_sql_query(
        "SELECT * FROM vw_powerbi_fact_prices WHERE item_id = 6", db_connection
    ).iloc[0]
    assert fact["is_stale_quote"] == 1
    assert fact["is_liquid"] == 1
    assert fact["is_profitable"] == 1
    assert fact["is_flippable"] == 0
    assert int(fact["high_time"]) == polled_epoch - 2 * 3600
    assert int(fact["low_time"]) == polled_epoch - 2 * 3600
    assert (
        db_connection.execute(
            "SELECT COUNT(*) FROM vw_top_flips WHERE item_id = 6"
        ).fetchone()[0]
        == 0
    )

    # A fresh snapshot at a later poll time becomes flippable again.
    fresh = fresh.assign(polled_at_utc="2026-01-01T12:05:00Z")
    save_cycle(db_connection, sample_items, fresh)
    fact = pd.read_sql_query(
        "SELECT * FROM vw_powerbi_fact_prices WHERE item_id = 6", db_connection
    ).iloc[0]
    assert fact["is_stale_quote"] == 0
    assert fact["is_flippable"] == 1


def test_sqlite_round_trips_64_bit_prices_and_profits(
    db_connection: sqlite3.Connection,
    sample_items: pd.DataFrame,
    sample_market: pd.DataFrame,
) -> None:
    market = sample_market[sample_market["item_id"] == 6].copy()
    market = market.assign(
        high_price=18_672_424,
        low_price=16_505_606,
        buy_limit=10_000,
    )
    save_cycle(db_connection, sample_items, compute_features(market))

    row = db_connection.execute(
        """
        SELECT high_price, max_4h_profit, typeof(max_4h_profit) AS profit_type
        FROM fact_price_snapshots
        WHERE item_id = 6
        """
    ).fetchone()
    assert row["high_price"] == 18_672_424
    assert row["max_4h_profit"] == 17_933_700_000
    assert row["profit_type"] == "integer"


def test_init_db_migrates_legacy_fact_table_in_place(temp_db_path: Path) -> None:
    connection = connect(temp_db_path)
    try:
        connection.executescript(
            """
            CREATE TABLE dim_items (
                item_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                members INTEGER NOT NULL,
                buy_limit INTEGER NOT NULL DEFAULT 0,
                high_alch INTEGER,
                low_alch INTEGER,
                value INTEGER,
                category TEXT NOT NULL DEFAULT 'Uncategorised',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE fact_price_snapshots (
                snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL,
                polled_at_utc TEXT NOT NULL,
                high_price INTEGER,
                low_price INTEGER,
                avg_1h_high REAL,
                avg_1h_low REAL,
                high_vol_1h INTEGER NOT NULL DEFAULT 0,
                low_vol_1h INTEGER NOT NULL DEFAULT 0,
                net_margin INTEGER,
                roi_pct REAL,
                max_4h_profit INTEGER,
                is_price_spike INTEGER NOT NULL DEFAULT 0,
                liquidity_score REAL,
                z_score_24h REAL,
                UNIQUE (item_id, polled_at_utc)
            );
            """
        )
        connection.commit()
    finally:
        connection.close()

    init_db(temp_db_path)
    connection = connect(temp_db_path)
    try:
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(fact_price_snapshots)")
        }
        views = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'view'"
            )
        }
    finally:
        connection.close()
    assert {"high_time", "low_time", "is_stale_quote"} <= columns
    assert {"vw_top_flips", "vw_powerbi_fact_prices"} <= views


def test_vw_item_volatility_24h_window_and_lag(
    db_connection: sqlite3.Connection, sample_items: pd.DataFrame
) -> None:
    with db_connection:
        upsert_items(db_connection, sample_items.iloc[[0]])
        upsert_snapshots(
            db_connection,
            [
                # Outside the trailing 24h window for the latest snapshot.
                _snapshot_record(1, "2025-12-31T23:59:59Z", 50),
                # Exactly 24h before the latest snapshot -> included.
                _snapshot_record(1, "2026-01-01T00:00:00Z", 100),
                _snapshot_record(1, "2026-01-01T01:00:00Z", 110),
                _snapshot_record(
                    1,
                    "2026-01-02T00:00:00Z",
                    120,
                    low_price=100,
                    is_price_spike=1,
                    z_score_24h=2.75,
                ),
            ],
        )

    volatility = pd.read_sql_query(
        "SELECT * FROM vw_item_volatility_24h WHERE item_id = 1", db_connection
    )
    assert len(volatility) == 1
    row = volatility.iloc[0]

    assert row["latest_polled_at_utc"] == "2026-01-02T00:00:00Z"
    assert row["latest_high_price"] == 120
    assert row["latest_low_price"] == 100
    assert row["prev_high_price"] == 110
    assert row["high_change_prev"] == 10
    assert row["first_high_24h"] == 100
    assert row["high_change_24h"] == 20
    assert row["high_change_pct_24h"] == pytest.approx(20.0)
    assert row["min_high_24h"] == 100
    assert row["max_high_24h"] == 120
    assert row["avg_high_24h"] == pytest.approx(110.0)
    assert row["prior_avg_high_24h"] == pytest.approx(105.0)
    assert row["observations_24h"] == 3
    assert row["prior_observations_24h"] == 2
    assert row["z_score_24h"] == pytest.approx(2.75)
    assert row["is_price_spike"] == 1


def test_vw_item_volatility_24h_handles_single_snapshot(
    db_connection: sqlite3.Connection, sample_items: pd.DataFrame
) -> None:
    with db_connection:
        upsert_items(db_connection, sample_items.iloc[[0]])
        upsert_snapshots(
            db_connection, [_snapshot_record(1, "2026-01-01T00:00:00Z", 100)]
        )

    row = pd.read_sql_query(
        "SELECT * FROM vw_item_volatility_24h WHERE item_id = 1", db_connection
    ).iloc[0]
    assert row["observations_24h"] == 1
    assert row["prior_observations_24h"] == 0
    assert row["high_change_24h"] == 0
    assert row["high_change_pct_24h"] == pytest.approx(0.0)
    assert row["prev_high_price"] is None or pd.isna(row["prev_high_price"])
    assert pd.isna(row["prior_avg_high_24h"])
    assert row["is_price_spike"] == 0


# ---------------------------------------------------------------------------
# History and CSV export
# ---------------------------------------------------------------------------
def test_get_recent_history_is_bounded_and_skips_null_highs(
    db_connection: sqlite3.Connection, sample_items: pd.DataFrame
) -> None:
    with db_connection:
        upsert_items(db_connection, sample_items.iloc[[0]])
        upsert_snapshots(
            db_connection,
            [
                _snapshot_record(1, "2026-01-01T00:00:00Z", 100),
                _snapshot_record(1, "2026-01-01T00:05:00Z", 100) | {"high_price": None},
                _snapshot_record(1, "2026-01-01T00:10:00Z", 105),
                _snapshot_record(1, "2026-01-01T00:15:00Z", 110),
            ],
        )

    history = get_recent_history(
        db_connection, "2026-01-01T00:00:00Z", "2026-01-01T00:15:00Z"
    )
    # Start inclusive, end exclusive, NULL high excluded.
    assert list(history["polled_at_utc"]) == [
        "2026-01-01T00:00:00Z",
        "2026-01-01T00:10:00Z",
    ]
    assert list(history["high_price"]) == [100, 105]


def test_export_views_to_csv_writes_all_views(
    temp_db_path: Path,
    db_connection: sqlite3.Connection,
    sample_items: pd.DataFrame,
    sample_market: pd.DataFrame,
    tmp_path: Path,
) -> None:
    _seed_sample(db_connection, sample_items, sample_market)

    exported = export_views_to_csv(temp_db_path, tmp_path / "exports")

    assert set(exported) == set(EXPORT_VIEWS)
    for view, file_path in exported.items():
        assert file_path.exists()
        assert file_path.name == f"{view}.csv"
        assert file_path.stat().st_size > 0

    top = pd.read_csv(exported["vw_top_flips"])
    assert list(top["item_name"]) == ["Big Flip", "Mind rune", "Liquid Flip"]
    fact = pd.read_csv(exported["vw_powerbi_fact_prices"])
    assert len(fact) == 6
    volatility = pd.read_csv(exported["vw_item_volatility_24h"])
    assert len(volatility) == 6
