"""SQLite storage layer: schema, idempotent upserts and CSV exports.

SQLite is Python's built-in ``sqlite3`` module backed by a local file, so no
database server or ORM is required.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from . import config

# Star-schema tables plus two persisted feature columns (liquidity_score and
# z_score_24h) so the SQL views stay free of optional SQLite math functions.
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS dim_items (
    item_id     INTEGER PRIMARY KEY,
    name        TEXT    NOT NULL,
    members     INTEGER NOT NULL CHECK (members IN (0, 1)),
    buy_limit   INTEGER NOT NULL DEFAULT 0 CHECK (buy_limit >= 0),
    high_alch   INTEGER,
    low_alch    INTEGER,
    value       INTEGER,
    category    TEXT    NOT NULL DEFAULT 'Uncategorised',
    updated_at  TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS fact_price_snapshots (
    snapshot_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id         INTEGER NOT NULL,
    polled_at_utc   TEXT    NOT NULL,
    high_price      INTEGER,
    low_price       INTEGER,
    high_time       INTEGER,
    low_time        INTEGER,
    avg_1h_high     REAL,
    avg_1h_low      REAL,
    high_vol_1h     INTEGER NOT NULL DEFAULT 0 CHECK (high_vol_1h >= 0),
    low_vol_1h      INTEGER NOT NULL DEFAULT 0 CHECK (low_vol_1h >= 0),
    net_margin      INTEGER,
    roi_pct         REAL,
    max_4h_profit   INTEGER,
    is_price_spike  INTEGER NOT NULL DEFAULT 0 CHECK (is_price_spike IN (0, 1)),
    is_stale_quote  INTEGER NOT NULL DEFAULT 0 CHECK (is_stale_quote IN (0, 1)),
    liquidity_score REAL,
    z_score_24h     REAL,
    FOREIGN KEY (item_id) REFERENCES dim_items (item_id) ON DELETE CASCADE,
    UNIQUE (item_id, polled_at_utc)
);

CREATE INDEX IF NOT EXISTS idx_fact_polled_at
    ON fact_price_snapshots (polled_at_utc);
"""

ITEM_COLUMNS = (
    "item_id",
    "name",
    "members",
    "buy_limit",
    "high_alch",
    "low_alch",
    "value",
    "category",
    "updated_at",
)

SNAPSHOT_COLUMNS = (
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
)

# Columns added after the initial schema. init_db() applies these with ALTER
# TABLE so existing SQLite files are upgraded in place before views are built.
_ADDED_FACT_COLUMNS = (
    ("high_time", "INTEGER"),
    ("low_time", "INTEGER"),
    ("is_stale_quote", "INTEGER NOT NULL DEFAULT 0"),
)

EXPORT_VIEWS = (
    "vw_top_flips",
    "vw_item_volatility_24h",
    "vw_powerbi_fact_prices",
)

_UPSERT_ITEM_SQL = f"""
INSERT INTO dim_items ({", ".join(ITEM_COLUMNS)})
VALUES ({", ".join(f":{column}" for column in ITEM_COLUMNS)})
ON CONFLICT (item_id) DO UPDATE SET
    name       = excluded.name,
    members    = excluded.members,
    buy_limit  = excluded.buy_limit,
    high_alch  = excluded.high_alch,
    low_alch   = excluded.low_alch,
    value      = excluded.value,
    category   = CASE
                     WHEN excluded.category = 'Uncategorised'
                          AND dim_items.category <> 'Uncategorised'
                     THEN dim_items.category
                     ELSE excluded.category
                 END,
    updated_at = excluded.updated_at
"""

_UPSERT_SNAPSHOT_SQL = f"""
INSERT INTO fact_price_snapshots ({", ".join(SNAPSHOT_COLUMNS)})
VALUES ({", ".join(f":{column}" for column in SNAPSHOT_COLUMNS)})
ON CONFLICT (item_id, polled_at_utc) DO UPDATE SET
    high_price      = excluded.high_price,
    low_price       = excluded.low_price,
    high_time       = excluded.high_time,
    low_time        = excluded.low_time,
    avg_1h_high     = excluded.avg_1h_high,
    avg_1h_low      = excluded.avg_1h_low,
    high_vol_1h     = excluded.high_vol_1h,
    low_vol_1h      = excluded.low_vol_1h,
    net_margin      = excluded.net_margin,
    roi_pct         = excluded.roi_pct,
    max_4h_profit   = excluded.max_4h_profit,
    is_price_spike  = excluded.is_price_spike,
    is_stale_quote  = excluded.is_stale_quote,
    liquidity_score = excluded.liquidity_score,
    z_score_24h     = excluded.z_score_24h
"""

_VIEW_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def connect(db_path: str | Path = config.DB_PATH) -> sqlite3.Connection:
    """Open a SQLite connection with sensible concurrency and FK settings."""
    path = Path(db_path).expanduser()
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(str(path), timeout=30.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    return connection


def init_db(
    db_path: str | Path = config.DB_PATH,
    views_sql_path: str | Path | None = None,
) -> None:
    """Create tables/indexes and (re)create all analytical SQL views.

    Safe to call repeatedly. Views are dropped and recreated so edits to
    ``sql/analytics_views.sql`` take effect on the next initialization.
    """
    sql_path = Path(views_sql_path or config.VIEWS_SQL_PATH)
    if not sql_path.exists():
        raise FileNotFoundError(f"Analytics views SQL not found: {sql_path}")

    connection = connect(db_path)
    try:
        # WAL lets Power BI / ODBC readers query while the poller writes.
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(SCHEMA_SQL)
        _migrate_fact_schema(connection)
        connection.executescript(sql_path.read_text(encoding="utf-8"))
        connection.commit()
    finally:
        connection.close()


def _migrate_fact_schema(connection: sqlite3.Connection) -> None:
    """Add newly introduced fact columns to existing databases in place."""
    existing = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(fact_price_snapshots)")
    }
    for column, definition in _ADDED_FACT_COLUMNS:
        if column not in existing:
            connection.execute(
                f"ALTER TABLE fact_price_snapshots ADD COLUMN {column} {definition}"
            )


def _clean_value(value: Any) -> Any:
    """Convert pandas/numpy missing values and scalars for sqlite3."""
    if value is None or value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, np.generic):
        value = value.item()
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return value


def _as_records(
    source: pd.DataFrame | Iterable[Mapping[str, Any]],
    columns: tuple[str, ...],
    label: str,
) -> list[dict[str, Any]]:
    if isinstance(source, pd.DataFrame):
        missing = [column for column in columns if column not in source.columns]
        if missing:
            raise ValueError(f"{label} is missing required columns: {missing}")
        raw_records: list[Mapping[str, Any]] = source[list(columns)].to_dict("records")
    else:
        raw_records = [dict(record) for record in source]

    records: list[dict[str, Any]] = []
    for raw in raw_records:
        records.append({column: _clean_value(raw.get(column)) for column in columns})
    return records


def upsert_items(
    connection: sqlite3.Connection,
    items: pd.DataFrame | Iterable[Mapping[str, Any]],
) -> int:
    """Insert or update item dimension rows without committing."""
    records = _as_records(items, ITEM_COLUMNS, "items")
    for record in records:
        record["members"] = int(bool(record["members"])) if record["members"] is not None else 0
        record["buy_limit"] = int(record["buy_limit"] or 0)
        record["category"] = record["category"] or "Uncategorised"

    if records:
        connection.executemany(_UPSERT_ITEM_SQL, records)
    return len(records)


def upsert_snapshots(
    connection: sqlite3.Connection,
    snapshots: pd.DataFrame | Iterable[Mapping[str, Any]],
) -> int:
    """Insert or update fact snapshots without committing.

    The conflict target is ``(item_id, polled_at_utc)``: re-running a cycle
    with the same timestamp updates values in place and preserves snapshot_id.
    """
    records = _as_records(snapshots, SNAPSHOT_COLUMNS, "snapshots")
    for record in records:
        record["high_vol_1h"] = int(record["high_vol_1h"] or 0)
        record["low_vol_1h"] = int(record["low_vol_1h"] or 0)
        record["is_price_spike"] = int(bool(record["is_price_spike"]))
        record["is_stale_quote"] = int(bool(record["is_stale_quote"]))

    if records:
        connection.executemany(_UPSERT_SNAPSHOT_SQL, records)
    return len(records)


def save_cycle(
    connection: sqlite3.Connection,
    items: pd.DataFrame | Iterable[Mapping[str, Any]],
    snapshots: pd.DataFrame | Iterable[Mapping[str, Any]],
) -> tuple[int, int]:
    """Upsert dimensions and facts atomically; return (items, snapshots) counts."""
    with connection:  # commits on success, rolls back on exception
        item_count = upsert_items(connection, items)
        snapshot_count = upsert_snapshots(connection, snapshots)
    return item_count, snapshot_count


def get_dim_items(connection: sqlite3.Connection) -> pd.DataFrame:
    """Return the current item dimension table for drift comparison."""
    return pd.read_sql_query(
        f"SELECT {', '.join(ITEM_COLUMNS)} FROM dim_items ORDER BY item_id",
        connection,
    )


def get_recent_history(
    connection: sqlite3.Connection,
    start_utc: str,
    end_utc_exclusive: str,
) -> pd.DataFrame:
    """Return prior high prices in ``[start_utc, end_utc_exclusive)``.

    ``end_utc_exclusive`` is normally the current poll timestamp, which keeps
    the current snapshot out of its own rolling baseline on reruns.
    """
    query = """
        SELECT item_id, polled_at_utc, high_price
        FROM fact_price_snapshots
        WHERE polled_at_utc >= ?
          AND polled_at_utc < ?
          AND high_price IS NOT NULL
        ORDER BY item_id, polled_at_utc
    """
    history = pd.read_sql_query(
        query, connection, params=(start_utc, end_utc_exclusive)
    )
    if history.empty:
        return pd.DataFrame(columns=["item_id", "polled_at_utc", "high_price"])
    return history


def export_views_to_csv(
    db_path: str | Path,
    output_dir: str | Path,
    views: Iterable[str] = EXPORT_VIEWS,
) -> dict[str, Path]:
    """Export analytical views as flat CSV files for Power BI."""
    output_path = Path(output_dir).expanduser()
    output_path.mkdir(parents=True, exist_ok=True)

    exported: dict[str, Path] = {}
    connection = connect(db_path)
    try:
        for view in views:
            if not _VIEW_NAME_RE.match(view):
                raise ValueError(f"Invalid view name: {view!r}")
            frame = pd.read_sql_query(f'SELECT * FROM "{view}"', connection)
            file_path = output_path / f"{view}.csv"
            frame.to_csv(file_path, index=False)
            exported[view] = file_path
    finally:
        connection.close()
    return exported
