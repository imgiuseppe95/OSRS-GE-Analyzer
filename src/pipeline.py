"""Command-line orchestration for the OSRS GE analyzer.

Examples
--------
    python -m src.pipeline --init
    python -m src.pipeline --run-once
    python -m src.pipeline --run-once --export-csv
    python -m src.pipeline --poll --interval 300
    python -m src.pipeline --export-csv exports

``--export-csv`` optionally takes an output directory; otherwise it writes to
``config.EXPORT_DIR`` (``exports/`` by default).
"""

from __future__ import annotations

import argparse
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from . import config
from .database import (
    EXPORT_VIEWS,
    connect,
    export_views_to_csv,
    get_dim_items,
    get_recent_history,
    init_db,
    save_cycle,
)
from .ingest import (
    OSRSApiClient,
    build_dim_items,
    combine_market_data,
    parse_hourly,
    parse_latest,
    parse_mapping,
    scrape_wiki_categories,
)
from .transform import compute_features, flag_price_spikes

LOGGER = logging.getLogger(__name__)


def format_utc(moment: datetime) -> str:
    """Format a datetime as canonical UTC text ``YYYY-MM-DDTHH:MM:SSZ``."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalise_now(now: datetime | None) -> datetime:
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).replace(microsecond=0)


def _to_python_scalar(value: Any) -> Any:
    if value is None or value is pd.NA:
        return None
    if hasattr(value, "item"):
        try:
            return value.item()
        except (ValueError, AttributeError):
            pass
    return value


_DRIFT_COLUMNS = ("name", "members", "buy_limit", "high_alch", "low_alch", "value")


def detect_item_metadata_drift(
    previous_items: pd.DataFrame,
    new_items: pd.DataFrame,
) -> dict[str, Any]:
    """Compare the stored dim_items rows with the latest /mapping frame.

    Renames, buy-limit changes, alchemy/value edits, newly appearing IDs and
    IDs that disappeared from the mapping are reported so shifted or stale
    mappings are visible instead of silently changing joins.
    """
    if previous_items is None or previous_items.empty:
        return {
            "changed_items": 0,
            "missing_items": 0,
            "new_items": len(new_items) if new_items is not None else 0,
            "changed_item_ids": [],
            "missing_item_ids": [],
        }
    if new_items is None or new_items.empty:
        missing = sorted(int(value) for value in previous_items["item_id"].tolist())
        return {
            "changed_items": 0,
            "missing_items": len(missing),
            "new_items": 0,
            "changed_item_ids": [],
            "missing_item_ids": missing[:10],
        }

    previous = previous_items.set_index("item_id")
    current = new_items.set_index("item_id")
    previous_ids = set(previous.index.tolist())
    current_ids = set(current.index.tolist())
    changed_ids: list[int] = []
    for item_id in sorted(previous_ids & current_ids):
        for column in _DRIFT_COLUMNS:
            if column not in previous.columns or column not in current.columns:
                continue
            old_value = previous.at[item_id, column]
            new_value = current.at[item_id, column]
            old_missing = bool(pd.isna(old_value))
            new_missing = bool(pd.isna(new_value))
            if old_missing and new_missing:
                continue
            if old_missing != new_missing or old_value != new_value:
                changed_ids.append(int(item_id))
                break
    missing_ids = sorted(int(value) for value in previous_ids - current_ids)
    return {
        "changed_items": len(changed_ids),
        "missing_items": len(missing_ids),
        "new_items": len(current_ids - previous_ids),
        "changed_item_ids": changed_ids[:10],
        "missing_item_ids": missing_ids[:10],
    }


def run_cycle(
    db_path: str | Path = config.DB_PATH,
    *,
    api_client: OSRSApiClient | None = None,
    now: datetime | None = None,
    scrape_categories: bool = True,
) -> dict[str, Any]:
    """Run one ingest -> transform -> load cycle and return a summary.

    The schema must already exist (call :func:`init_db` first, as the CLI does).
    Upstream requests happen before the database transaction; if any request
    fails, SQLite is left unchanged.
    """
    polled_dt = _normalise_now(now)
    polled_at = format_utc(polled_dt)

    client = api_client or OSRSApiClient()
    mapping_raw, latest_raw, hourly_raw = client.fetch_all()

    mapping_df = parse_mapping(mapping_raw, updated_at_utc=polled_at)
    latest_df = parse_latest(latest_raw)
    hourly_df = parse_hourly(hourly_raw)

    high_volume_names: list[str] = []
    if scrape_categories:
        try:
            wiki_df = scrape_wiki_categories()
        except Exception as exc:  # noqa: BLE001 - enrichment must never block ingestion
            LOGGER.warning(
                "Wiki category enrichment skipped (%s: %s); continuing without it",
                type(exc).__name__,
                exc,
            )
        else:
            if not wiki_df.empty:
                high_volume_names = wiki_df.loc[
                    wiki_df["category"] == "High Volume", "item_name"
                ].tolist()

    items_df = build_dim_items(
        mapping_df, high_volume_names, updated_at_utc=polled_at
    )
    market_df = combine_market_data(latest_df, hourly_df, items_df, polled_at)
    features_df = compute_features(market_df)

    # Read history with an exclusive upper bound of the current timestamp so
    # reruns at the same timestamp never use the current row in its baseline.
    history_start = format_utc(
        polled_dt - timedelta(hours=config.SPIKE_LOOKBACK_HOURS)
    )

    connection = connect(db_path)
    try:
        history_df = get_recent_history(connection, history_start, polled_at)
        features_df = flag_price_spikes(features_df, history_df)
        previous_items = get_dim_items(connection)
        drift = detect_item_metadata_drift(previous_items, items_df)
        if drift["changed_items"] or drift["missing_items"]:
            LOGGER.warning(
                "Item metadata drift detected: changed=%d missing=%d new=%d "
                "(changed_item_ids=%s missing_item_ids=%s)",
                drift["changed_items"],
                drift["missing_items"],
                drift["new_items"],
                drift["changed_item_ids"],
                drift["missing_item_ids"],
            )
        item_count, snapshot_count = save_cycle(connection, items_df, features_df)
        summary = _build_summary(
            connection,
            polled_at_utc=polled_at,
            items_upserted=item_count,
            snapshots_upserted=snapshot_count,
            high_volume_items=len(high_volume_names),
            spikes_flagged_this_cycle=int(features_df["is_price_spike"].sum())
            if not features_df.empty
            else 0,
            metadata_drift=drift,
        )
    finally:
        connection.close()

    return summary


def _query_one(connection: Any, sql: str, params: tuple[Any, ...] = ()) -> Any:
    row = connection.execute(sql, params).fetchone()
    return row[0] if row is not None else None


def _build_summary(
    connection: Any,
    *,
    polled_at_utc: str,
    items_upserted: int,
    snapshots_upserted: int,
    high_volume_items: int,
    spikes_flagged_this_cycle: int,
    metadata_drift: dict[str, Any] | None = None,
) -> dict[str, Any]:
    top_flip: dict[str, Any] | None = None
    top_frame = pd.read_sql_query(
        """
        SELECT flip_rank, item_name, buy_price, sell_price, ge_tax,
               net_margin, roi_pct, max_4h_profit
        FROM vw_top_flips
        ORDER BY flip_rank
        LIMIT 1
        """,
        connection,
    )
    if not top_frame.empty:
        top_flip = {key: _to_python_scalar(value) for key, value in top_frame.iloc[0].items()}

    return {
        "polled_at_utc": polled_at_utc,
        "items_upserted": items_upserted,
        "snapshots_upserted": snapshots_upserted,
        "high_volume_items_tagged": high_volume_items,
        "total_snapshots": int(
            _query_one(connection, "SELECT COUNT(*) FROM fact_price_snapshots") or 0
        ),
        "liquid_items": int(
            _query_one(
                connection,
                "SELECT COUNT(*) FROM vw_powerbi_fact_prices WHERE is_liquid = 1",
            )
            or 0
        ),
        "flippable_items": int(
            _query_one(
                connection,
                "SELECT COUNT(*) FROM vw_powerbi_fact_prices WHERE is_flippable = 1",
            )
            or 0
        ),
        "spikes_flagged_this_cycle": spikes_flagged_this_cycle,
        "metadata_changed_items": int(
            (metadata_drift or {}).get("changed_items", 0)
        ),
        "metadata_missing_items": int(
            (metadata_drift or {}).get("missing_items", 0)
        ),
        "metadata_new_items": int((metadata_drift or {}).get("new_items", 0)),
        "spikes_in_latest_view": int(
            _query_one(
                connection,
                "SELECT COUNT(*) FROM vw_item_volatility_24h WHERE is_price_spike = 1",
            )
            or 0
        ),
        "top_flip": top_flip,
    }


def format_summary(summary: dict[str, Any]) -> str:
    """Render a cycle summary as a compact human-readable log line."""
    parts = [
        f"at={summary['polled_at_utc']}",
        f"items_upserted={summary['items_upserted']}",
        f"snapshots_upserted={summary['snapshots_upserted']}",
        f"total_snapshots={summary['total_snapshots']}",
        f"high_volume_tagged={summary['high_volume_items_tagged']}",
        f"liquid={summary['liquid_items']}",
        f"flippable={summary['flippable_items']}",
        f"spikes_this_cycle={summary['spikes_flagged_this_cycle']}",
    ]
    top_flip = summary.get("top_flip")
    if top_flip:
        parts.append(
            "top_flip="
            f"{top_flip['item_name']} "
            f"(buy {top_flip['buy_price']}, sell {top_flip['sell_price']}, "
            f"net {top_flip['net_margin']}, ROI {float(top_flip['roi_pct']):.2f}%, "
            f"4h profit {top_flip['max_4h_profit']})"
        )
    else:
        parts.append("top_flip=none")
    return " ".join(parts)


def _export_and_log(db_path: str | Path, output_dir: str | Path) -> dict[str, Path]:
    exported = export_views_to_csv(db_path, output_dir, EXPORT_VIEWS)
    for view, file_path in exported.items():
        LOGGER.info("Exported %s -> %s", view, file_path)
    return exported


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.pipeline",
        description=(
            "OSRS Grand Exchange economy and flipping analyzer: ingest bulk "
            "prices, compute after-tax flip metrics and load SQLite for Power BI."
        ),
    )
    parser.add_argument(
        "--init",
        action="store_true",
        help="Create the SQLite schema/indexes and (re)create analytical views, then exit.",
    )
    parser.add_argument(
        "--run-once",
        action="store_true",
        help="Run a single ingest/transform/load cycle and exit.",
    )
    parser.add_argument(
        "--poll",
        action="store_true",
        help="Run a cycle immediately, then repeat every --interval seconds until Ctrl+C.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=config.POLL_INTERVAL_SECONDS,
        metavar="SECONDS",
        help=(
            "Seconds between --poll cycles "
            f"(default {config.POLL_INTERVAL_SECONDS}, minimum {config.MIN_POLL_INTERVAL_SECONDS})."
        ),
    )
    parser.add_argument(
        "--export-csv",
        nargs="?",
        const=str(config.EXPORT_DIR),
        default=None,
        metavar="DIR",
        help=(
            "Export analytical views to CSV in DIR (default: exports/). "
            "Combine with --run-once/--poll to export after each cycle, or use "
            "alone to export the current database."
        ),
    )
    return parser


def poll_forever(
    db_path: str | Path,
    interval: int,
    export_dir: str | Path | None = None,
    *,
    run_cycle_fn: Any = None,
    export_fn: Any = None,
    clock: Any = None,
    sleep_func: Any = None,
) -> int:
    """Run cycles on a drift-free monotonic cadence until interrupted.

    The next cycle is scheduled at ``previous_due + interval`` rather than
    ``cycle_end + interval``, so normal cycle duration does not accumulate as
    timestamp drift. If a cycle overruns one or more intervals, missed slots
    are logged and skipped instead of firing a burst of catch-up cycles.
    """
    cycle_runner = run_cycle_fn or run_cycle
    exporter = export_fn or _export_and_log
    monotonic = clock or time.monotonic
    sleeper = sleep_func or time.sleep
    next_due = monotonic()

    try:
        while True:
            try:
                summary = cycle_runner(db_path)
                LOGGER.info("Run complete: %s", format_summary(summary))
                if export_dir is not None:
                    exporter(db_path, export_dir)
            except Exception:
                LOGGER.exception(
                    "Poll cycle failed; retrying after %s seconds", interval
                )

            next_due += interval
            now = monotonic()
            if next_due <= now:
                missed = int((now - next_due) // max(1, interval)) + 1
                LOGGER.warning(
                    "Poll cycle overran its %ss interval; skipping %s missed slot(s)",
                    interval,
                    missed,
                )
                next_due += missed * interval
            delay = next_due - monotonic()
            if delay > 0:
                sleeper(delay)
    except KeyboardInterrupt:
        LOGGER.info("Polling stopped by user.")
        return 0


def configure_logging(level: int = logging.INFO) -> None:
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(
        level=level,
        format="%(asctime)sZ %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        force=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.poll and args.run_once:
        parser.error("--poll and --run-once cannot be used together")
    if args.poll and args.interval < config.MIN_POLL_INTERVAL_SECONDS:
        parser.error(
            f"--interval must be at least {config.MIN_POLL_INTERVAL_SECONDS} seconds"
        )

    export_dir: Path | None = (
        Path(args.export_csv).expanduser() if args.export_csv is not None else None
    )
    export_only = export_dir is not None and not (args.init or args.run_once or args.poll)
    if not (args.init or args.run_once or args.poll or export_dir is not None):
        parser.print_help()
        return 0

    configure_logging()
    db_path = Path(config.DB_PATH).expanduser()

    if export_only and not db_path.exists():
        LOGGER.error(
            "Database not found at %s. Run --init --run-once before exporting.",
            db_path,
        )
        return 2

    try:
        init_db(db_path)
    except Exception:
        LOGGER.exception("Database initialization failed for %s", db_path)
        return 1

    if export_only:
        try:
            _export_and_log(db_path, export_dir)  # type: ignore[arg-type]
        except Exception:
            LOGGER.exception("CSV export failed")
            return 1
        return 0

    if args.init and not (args.run_once or args.poll):
        LOGGER.info("Database initialized at %s", db_path)
        if export_dir is not None:
            try:
                _export_and_log(db_path, export_dir)
            except Exception:
                LOGGER.exception("CSV export failed")
                return 1
        return 0

    if args.run_once:
        try:
            summary = run_cycle(db_path)
        except Exception:
            LOGGER.exception("Run failed; database was not modified")
            return 1
        LOGGER.info("Run complete: %s", format_summary(summary))
        if export_dir is not None:
            try:
                _export_and_log(db_path, export_dir)
            except Exception:
                LOGGER.exception("CSV export failed")
                return 1
        return 0

    if args.poll:
        LOGGER.info(
            "Starting poll loop every %s seconds (Ctrl+C to stop); database=%s",
            args.interval,
            db_path,
        )
        return poll_forever(db_path, args.interval, export_dir)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
