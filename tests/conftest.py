"""Shared pytest fixtures for the OSRS GE analyzer test suite."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.database import connect, init_db

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture
def temp_db_path(tmp_path: Path) -> Path:
    return tmp_path / "test_osrs_ge.db"


@pytest.fixture
def db_connection(temp_db_path: Path) -> Iterator[Any]:
    init_db(temp_db_path)
    connection = connect(temp_db_path)
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def most_traded_html() -> str:
    return (FIXTURES_DIR / "most_traded_snippet.html").read_text(encoding="utf-8")


@pytest.fixture
def sample_items() -> pd.DataFrame:
    """Six dimension rows covering the main analytical edge cases."""
    updated_at = "2026-01-01T00:00:00Z"
    records = [
        {
            "item_id": 1,
            "name": "Liquid Flip",
            "members": 0,
            "buy_limit": 10,
            "high_alch": 1200,
            "low_alch": 800,
            "value": 1000,
            "category": "High Volume",
            "updated_at": updated_at,
        },
        {
            "item_id": 2,
            "name": "Illiquid Trap",
            "members": 0,
            "buy_limit": 10,
            "high_alch": 5000,
            "low_alch": 2000,
            "value": 4000,
            "category": "Uncategorised",
            "updated_at": updated_at,
        },
        {
            "item_id": 3,
            "name": "Spike Item",
            "members": 1,
            "buy_limit": 10,
            "high_alch": 12000,
            "low_alch": 5000,
            "value": 10000,
            "category": "Uncategorised",
            "updated_at": updated_at,
        },
        {
            "item_id": 4,
            "name": "Loss Maker",
            "members": 0,
            "buy_limit": 5,
            "high_alch": 150,
            "low_alch": 100,
            "value": 120,
            "category": "Uncategorised",
            "updated_at": updated_at,
        },
        {
            # Mind rune ID is on the live tax-exempt list.
            "item_id": 558,
            "name": "Mind rune",
            "members": 0,
            "buy_limit": 100,
            "high_alch": 1,
            "low_alch": 1,
            "value": 3,
            "category": "High Volume",
            "updated_at": updated_at,
        },
        {
            "item_id": 6,
            "name": "Big Flip",
            "members": 1,
            "buy_limit": 20,
            "high_alch": 60000,
            "low_alch": 30000,
            "value": 45000,
            "category": "Uncategorised",
            "updated_at": updated_at,
        },
    ]
    return pd.DataFrame(records)


@pytest.fixture
def sample_market() -> pd.DataFrame:
    """Raw market rows matching ``sample_items`` at a single poll time."""
    polled_at = "2026-01-01T12:00:00Z"
    records = [
        # item_id, high, low, avg_high, avg_low, high_vol, low_vol, buy_limit
        (1, 1000, 900, 1005.0, 895.0, 6, 4, 10),          # liquid exactly at threshold
        (2, 5000, 100, 5100.0, 95.0, 5, 4, 10),           # illiquid (total 9), huge margin
        (3, 10000, 100, 9000.0, 110.0, 50, 50, 10),       # liquid, but flagged as spike later
        (4, 100, 200, 105.0, 195.0, 100, 100, 5),         # liquid, negative margin
        (558, 200, 150, 205.0, 150.0, 100, 100, 100),     # exempt: no tax
        (6, 50000, 45000, 49500.0, 45200.0, 30, 30, 20),  # best valid flip
    ]
    return pd.DataFrame(
        records,
        columns=[
            "item_id",
            "high_price",
            "low_price",
            "avg_1h_high",
            "avg_1h_low",
            "high_vol_1h",
            "low_vol_1h",
            "buy_limit",
        ],
    ).assign(polled_at_utc=polled_at)
