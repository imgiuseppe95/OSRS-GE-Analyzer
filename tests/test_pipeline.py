"""End-to-end pipeline tests using an in-memory fake API client."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from src import pipeline
from src.database import connect, init_db


class FakeApiClient:
    def __init__(self) -> None:
        self.calls = 0

    def fetch_all(self) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
        self.calls += 1
        mapping = [
            {
                "id": 2,
                "name": "Cannonball",
                "examine": "Ammo.",
                "members": True,
                "lowalch": 1,
                "highalch": 2,
                "limit": 11_000,
                "value": 4,
            },
            {
                "id": 558,
                "name": "Mind rune",
                "examine": "Rune.",
                "members": False,
                "lowalch": 1,
                "highalch": 1,
                "limit": 18_000,
                "value": 3,
            },
            {
                "id": 1,
                "name": "Liquid Flip",
                "examine": "Test item.",
                "members": False,
                "lowalch": 500,
                "highalch": 1200,
                "limit": 10,
                "value": 1000,
            },
        ]
        quote_time = 1_768_478_400  # NOW = 2026-01-15T12:00:00Z
        latest = {
            "data": {
                "2": {"high": 212, "highTime": quote_time, "low": 207, "lowTime": quote_time},
                "558": {"high": 6, "highTime": quote_time, "low": 5, "lowTime": quote_time},
                "1": {"high": 1000, "highTime": quote_time, "low": 900, "lowTime": quote_time},
            }
        }
        hourly = {
            "data": {
                "2": {
                    "avgHighPrice": 215.0,
                    "highPriceVolume": 100,
                    "avgLowPrice": 209.0,
                    "lowPriceVolume": 50,
                },
                "558": {
                    "avgHighPrice": 6.0,
                    "highPriceVolume": 50,
                    "avgLowPrice": 5.0,
                    "lowPriceVolume": 50,
                },
                "1": {
                    "avgHighPrice": 1005.0,
                    "highPriceVolume": 6,
                    "avgLowPrice": 895.0,
                    "lowPriceVolume": 4,
                },
            },
            "timestamp": 1_768_478_400,
        }
        return mapping, latest, hourly


def _fake_wiki() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "item_name": "Cannonball",
                "members": 1,
                "category": "High Volume",
                "wiki_volume": 5_000_000,
            }
        ]
    )


NOW = datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)


def test_run_cycle_loads_items_snapshots_and_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "pipeline.db"
    init_db(db_path)
    monkeypatch.setattr(pipeline, "scrape_wiki_categories", _fake_wiki)
    client = FakeApiClient()

    summary = pipeline.run_cycle(db_path, api_client=client, now=NOW)
    assert client.calls == 1

    assert summary["polled_at_utc"] == "2026-01-15T12:00:00Z"
    assert summary["items_upserted"] == 3
    assert summary["snapshots_upserted"] == 3
    assert summary["total_snapshots"] == 3
    assert summary["high_volume_items_tagged"] == 1
    assert summary["liquid_items"] == 3
    assert summary["flippable_items"] == 3
    assert summary["spikes_flagged_this_cycle"] == 0
    assert summary["spikes_in_latest_view"] == 0
    # Mind rune is exempt: net 1 gp * 18,000 limit = 18,000 beats Cannonball's
    # 1 gp * 11,000 = 11,000 and Liquid Flip's 80 gp * 10 = 800.
    top_flip = summary["top_flip"]
    assert top_flip["item_name"] == "Mind rune"
    assert top_flip["ge_tax"] == 0
    assert top_flip["max_4h_profit"] == 18_000
    assert float(top_flip["roi_pct"]) == pytest.approx(20.0)

    rendered = pipeline.format_summary(summary)
    assert "items_upserted=3" in rendered
    assert "top_flip=Mind rune" in rendered

    connection = connect(db_path)
    try:
        categories = dict(
            connection.execute("SELECT name, category FROM dim_items").fetchall()
        )
        assert categories == {
            "Cannonball": "High Volume",
            "Mind rune": "Uncategorised",
            "Liquid Flip": "Uncategorised",
        }
        snapshots = pd.read_sql_query(
            "SELECT * FROM fact_price_snapshots ORDER BY item_id", connection
        )
        assert len(snapshots) == 3
        assert set(snapshots["polled_at_utc"]) == {"2026-01-15T12:00:00Z"}
        assert (snapshots["is_price_spike"] == 0).all()
        assert snapshots["z_score_24h"].isna().all()
        cannonball = snapshots.set_index("item_id").loc[2]
        assert cannonball["avg_1h_high"] == 215.0
        assert cannonball["high_vol_1h"] == 100
    finally:
        connection.close()


def test_run_cycle_same_timestamp_is_idempotent_and_later_appends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "pipeline.db"
    init_db(db_path)
    monkeypatch.setattr(pipeline, "scrape_wiki_categories", _fake_wiki)

    def snapshot_ids() -> list[int]:
        connection = connect(db_path)
        try:
            return [
                int(row[0])
                for row in connection.execute(
                    "SELECT snapshot_id FROM fact_price_snapshots ORDER BY item_id, polled_at_utc"
                )
            ]
        finally:
            connection.close()

    first = pipeline.run_cycle(db_path, api_client=FakeApiClient(), now=NOW)
    ids_after_first = snapshot_ids()
    second = pipeline.run_cycle(db_path, api_client=FakeApiClient(), now=NOW)
    ids_after_second = snapshot_ids()
    later = pipeline.run_cycle(
        db_path,
        api_client=FakeApiClient(),
        now=datetime(2026, 1, 15, 12, 5, 0, tzinfo=UTC),
    )

    assert first["total_snapshots"] == 3
    assert second["total_snapshots"] == 3
    assert later["total_snapshots"] == 6
    # Same-timestamp rerun updates rows in place and preserves snapshot_id.
    assert ids_after_second == ids_after_first

    connection = connect(db_path)
    try:
        count = connection.execute("SELECT COUNT(*) FROM fact_price_snapshots").fetchone()[0]
        latest = pd.read_sql_query(
            "SELECT * FROM vw_powerbi_fact_prices WHERE item_id = 2", connection
        )
    finally:
        connection.close()

    assert count == 6
    assert latest.iloc[0]["polled_at_utc"] == "2026-01-15T12:05:00Z"
    assert latest.iloc[0]["prev_high_price"] == 212


def test_run_cycle_continues_when_wiki_scraper_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_scraper() -> pd.DataFrame:
        raise RuntimeError("wiki unavailable")

    db_path = tmp_path / "pipeline.db"
    init_db(db_path)
    monkeypatch.setattr(pipeline, "scrape_wiki_categories", broken_scraper)

    summary = pipeline.run_cycle(db_path, api_client=FakeApiClient(), now=NOW)

    assert summary["items_upserted"] == 3
    assert summary["snapshots_upserted"] == 3
    assert summary["high_volume_items_tagged"] == 0

    connection = connect(db_path)
    try:
        categories = {
            row[0] for row in connection.execute("SELECT category FROM dim_items")
        }
    finally:
        connection.close()
    assert categories == {"Uncategorised"}


class DriftApiClient(FakeApiClient):
    def fetch_all(self) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
        mapping, latest, hourly = super().fetch_all()
        drifted = [dict(entry) for entry in mapping]
        drifted[0]["name"] = "Cannonball Renamed"
        drifted[1]["limit"] = 99
        # Remove Liquid Flip (id 1) from mapping while /latest still has it.
        drifted = [entry for entry in drifted if entry["id"] != 1]
        return drifted, latest, hourly


def test_run_cycle_reports_mapping_metadata_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_path = tmp_path / "pipeline.db"
    init_db(db_path)
    monkeypatch.setattr(pipeline, "scrape_wiki_categories", _fake_wiki)

    first = pipeline.run_cycle(db_path, api_client=FakeApiClient(), now=NOW)
    assert first["metadata_changed_items"] == 0
    assert first["metadata_missing_items"] == 0
    assert first["metadata_new_items"] == 3

    with caplog.at_level("WARNING"):
        second = pipeline.run_cycle(db_path, api_client=DriftApiClient(), now=NOW)
    assert second["items_upserted"] == 2
    assert second["metadata_changed_items"] == 2
    assert second["metadata_missing_items"] == 1
    assert second["metadata_new_items"] == 0
    assert "Item metadata drift detected" in caplog.text
    assert "changed=2 missing=1" in caplog.text


def _summary(timestamp: str = "2026-01-15T12:00:00Z") -> dict[str, Any]:
    return {
        "polled_at_utc": timestamp,
        "items_upserted": 1,
        "snapshots_upserted": 1,
        "total_snapshots": 1,
        "high_volume_items_tagged": 0,
        "liquid_items": 1,
        "flippable_items": 1,
        "spikes_flagged_this_cycle": 0,
        "top_flip": None,
    }


class FakeClock:
    def __init__(self, *, stop_after_sleeps: int | None = None) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []
        self.stop_after_sleeps = stop_after_sleeps

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(round(seconds, 3))
        self.now += seconds
        if (
            self.stop_after_sleeps is not None
            and len(self.sleeps) >= self.stop_after_sleeps
        ):
            raise KeyboardInterrupt


def test_poll_forever_keeps_fixed_cadence_without_accumulated_drift() -> None:
    clock = FakeClock(stop_after_sleeps=3)
    starts: list[float] = []

    def cycle(_db_path: object) -> dict[str, Any]:
        starts.append(clock.now)
        clock.now += 12  # cycle duration is absorbed into the next sleep
        return _summary()

    code = pipeline.poll_forever(
        "ignored.db", 300, run_cycle_fn=cycle, clock=clock, sleep_func=clock.sleep
    )

    assert code == 0
    assert starts == [0.0, 300.0, 600.0]
    assert clock.sleeps == [288.0, 288.0, 288.0]


def test_poll_forever_skips_missed_slots_after_overrun(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = FakeClock(stop_after_sleeps=1)

    def slow_cycle(_db_path: object) -> dict[str, Any]:
        clock.now += 650
        return _summary()

    with caplog.at_level("WARNING"):
        code = pipeline.poll_forever(
            "ignored.db",
            300,
            run_cycle_fn=slow_cycle,
            clock=clock,
            sleep_func=clock.sleep,
        )

    assert code == 0
    assert clock.sleeps == [250.0]
    assert "skipping 2 missed slot(s)" in caplog.text


def test_poll_forever_survives_cycle_failure_and_sleep_interrupt(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = FakeClock(stop_after_sleeps=2)
    calls = 0

    def flaky_cycle(_db_path: object) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("upstream down")
        return _summary("2026-01-15T12:05:00Z")

    with caplog.at_level("WARNING"):
        code = pipeline.poll_forever(
            "ignored.db",
            300,
            run_cycle_fn=flaky_cycle,
            clock=clock,
            sleep_func=clock.sleep,
        )

    assert code == 0
    assert calls == 2
    assert "Poll cycle failed" in caplog.text
    assert clock.sleeps == [300.0, 300.0]


def test_cli_init_and_export_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "cli.db"
    export_dir = tmp_path / "cli_exports"
    monkeypatch.setattr(pipeline.config, "DB_PATH", db_path)
    monkeypatch.setattr(pipeline, "scrape_wiki_categories", _fake_wiki)

    assert pipeline.main(["--init"]) == 0
    assert db_path.exists()

    # Export-only mode initializes/reuses the existing DB and writes CSVs.
    assert pipeline.main(["--export-csv", str(export_dir)]) == 0
    for view in ("vw_top_flips", "vw_item_volatility_24h", "vw_powerbi_fact_prices"):
        assert (export_dir / f"{view}.csv").exists()

    # Export-only against a missing database returns a helpful error code.
    missing_dir = tmp_path / "does_not_exist"
    monkeypatch.setattr(pipeline.config, "DB_PATH", missing_dir / "missing.db")
    assert pipeline.main(["--export-csv", str(export_dir)]) == 2
    assert not (missing_dir / "missing.db").exists()


def test_cli_poll_interval_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit):
        pipeline.main(["--poll", "--interval", "5"])
    with pytest.raises(SystemExit):
        pipeline.main(["--poll", "--run-once"])
