"""Data acquisition for the OSRS GE analyzer.

Two complementary sources are used:

* The OSRS Wiki real-time prices REST API (bulk JSON endpoints only).
* The OSRS Wiki "Most traded" HTML page, parsed with BeautifulSoup to enrich
  items with a high-volume category tag.

Every HTTP request carries a descriptive custom ``User-Agent``.
"""

from __future__ import annotations

import html
import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote

import pandas as pd
import requests
from bs4 import BeautifulSoup

from . import config

LOGGER = logging.getLogger(__name__)

_WIKI_EXCHANGE_MARKER = "/w/Exchange:"
_RETRYABLE_STATUS_CODES = frozenset({408, 425, 429})


class IngestionError(RuntimeError):
    """Raised when an upstream API or wiki request cannot be completed."""


def utc_now_string() -> str:
    """Return the current UTC time in the canonical storage format."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------
def _retry_delay(response: requests.Response | None, attempt: int, backoff_base: float) -> float:
    """Compute exponential backoff, honouring a numeric Retry-After header."""
    if response is not None:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return max(0.0, min(float(retry_after), 60.0))
            except ValueError:
                pass
    return max(0.0, backoff_base * (2**attempt))


def _request_with_retries(
    session: requests.Session,
    url: str,
    *,
    timeout: float,
    max_retries: int,
    backoff_base: float,
    sleep_func: Callable[[float], None],
    params: Mapping[str, Any] | None = None,
) -> requests.Response:
    """GET a URL, retrying transient network / throttling / server errors."""
    last_problem = "unknown error"
    attempts = max(0, int(max_retries)) + 1

    for attempt in range(attempts):
        response: requests.Response | None = None
        try:
            response = session.get(url, params=params, timeout=timeout)
        except requests.RequestException as exc:
            last_problem = f"{type(exc).__name__}: {exc}"
        else:
            status = response.status_code
            if 200 <= status < 300:
                return response
            last_problem = f"HTTP {status}"

            retryable = status in _RETRYABLE_STATUS_CODES or 500 <= status < 600
            if not retryable:
                response.close()
                raise IngestionError(f"GET {url} failed with {last_problem}")

        if attempt >= attempts - 1:
            break

        delay = _retry_delay(response, attempt, backoff_base)
        LOGGER.warning(
            "GET %s failed (%s); retry %s/%s in %.1fs",
            url,
            last_problem,
            attempt + 1,
            attempts - 1,
            delay,
        )
        if response is not None:
            response.close()
        sleep_func(delay)

    raise IngestionError(
        f"GET {url} failed after {attempts} attempt(s): {last_problem}"
    )


class OSRSApiClient:
    """Bulk JSON client for https://prices.runescape.wiki/api/v1/osrs."""

    def __init__(
        self,
        *,
        base_url: str = config.API_BASE_URL,
        user_agent: str = config.USER_AGENT,
        timeout: float = config.REQUEST_TIMEOUT_SECONDS,
        max_retries: int = config.REQUEST_MAX_RETRIES,
        backoff_base: float = config.REQUEST_BACKOFF_BASE_SECONDS,
        session: requests.Session | None = None,
        sleep_func: Callable[[float], None] = time.sleep,
    ) -> None:
        if not user_agent or not user_agent.strip():
            raise ValueError("A descriptive non-empty User-Agent is required")
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent.strip()
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self._sleep = sleep_func
        self.session = session or requests.Session()
        # Session-level headers guarantee the custom UA on EVERY request.
        self.session.headers.update(
            {
                "User-Agent": self.user_agent,
                "Accept": "application/json",
            }
        )

    def _get_json(self, path: str) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        response = _request_with_retries(
            self.session,
            url,
            timeout=self.timeout,
            max_retries=self.max_retries,
            backoff_base=self.backoff_base,
            sleep_func=self._sleep,
        )
        try:
            return response.json()
        except ValueError as exc:
            raise IngestionError(f"GET {url} returned invalid JSON") from exc

    def fetch_mapping(self) -> list[dict[str, Any]]:
        payload = self._get_json("/mapping")
        if not isinstance(payload, list):
            raise IngestionError("Unexpected /mapping payload: expected a list")
        return payload

    def fetch_latest(self) -> dict[str, Any]:
        payload = self._get_json("/latest")
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            raise IngestionError("Unexpected /latest payload: expected {'data': {...}}")
        return payload

    def fetch_hourly(self) -> dict[str, Any]:
        payload = self._get_json("/1h")
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            raise IngestionError("Unexpected /1h payload: expected {'data': {...}}")
        return payload

    def fetch_all(self) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
        """Fetch the three bulk endpoints. No per-item requests are made."""
        mapping = self.fetch_mapping()
        latest = self.fetch_latest()
        hourly = self.fetch_hourly()
        return mapping, latest, hourly


# ---------------------------------------------------------------------------
# Payload parsing
# ---------------------------------------------------------------------------
def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_nullable_int(series: pd.Series) -> pd.Series:
    return pd.to_numeric(series, errors="coerce").round().astype("Int64")


def _to_nullable_float(series: pd.Series) -> pd.Series:
    return pd.to_numeric(series, errors="coerce").astype("Float64")


def parse_mapping(payload: list[Mapping[str, Any]], updated_at_utc: str) -> pd.DataFrame:
    """Normalize the /mapping list into one row per item."""
    columns = [
        "item_id",
        "name",
        "examine",
        "members",
        "buy_limit",
        "high_alch",
        "low_alch",
        "value",
        "updated_at",
    ]
    records: list[dict[str, Any]] = []
    seen: dict[int, dict[str, Any]] = {}
    for position, entry in enumerate(payload):
        if not isinstance(entry, Mapping):
            raise IngestionError(f"Unexpected /mapping entry at position {position}: expected an object")
        item_id = _to_int(entry.get("id"))
        name = str(entry.get("name") or "").strip()
        if item_id is None or item_id <= 0 or not name:
            raise IngestionError(
                f"Unexpected /mapping entry at position {position}: missing/invalid id or name"
            )
        buy_limit = _to_int(entry.get("limit")) or 0
        if buy_limit < 0:
            raise IngestionError(f"Unexpected negative buy limit for item_id {item_id}")
        record = {
            "item_id": item_id,
            "name": name,
            "examine": entry.get("examine"),
            "members": 1 if bool(entry.get("members")) else 0,
            "buy_limit": buy_limit,
            "high_alch": _to_int(entry.get("highalch")),
            "low_alch": _to_int(entry.get("lowalch")),
            "value": _to_int(entry.get("value")),
            "updated_at": updated_at_utc,
        }
        previous = seen.get(item_id)
        if previous is not None:
            # Duplicate IDs with different metadata indicate shifted/corrupt
            # mapping rows; fail instead of silently attaching one item's
            # name or buy_limit to another item_id.
            if previous != record:
                raise IngestionError(
                    f"Conflicting duplicate /mapping entries for item_id {item_id}"
                )
            continue
        seen[item_id] = record
        records.append(record)

    frame = pd.DataFrame(records, columns=columns)
    if frame.empty:
        return frame

    frame = frame.drop_duplicates(subset=["item_id"], keep="last").sort_values("item_id")
    frame = frame.reset_index(drop=True)
    frame["item_id"] = frame["item_id"].astype("int64")
    frame["members"] = frame["members"].astype("int64")
    for column in ("buy_limit", "high_alch", "low_alch", "value"):
        frame[column] = _to_nullable_int(frame[column])
    frame["buy_limit"] = frame["buy_limit"].fillna(0)
    return frame[columns]


def _keyed_data(payload: Mapping[str, Any], endpoint: str) -> Mapping[str, Any]:
    data = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(data, Mapping):
        raise IngestionError(f"Unexpected {endpoint} payload: expected {{'data': {{...}}}}")
    return data


def parse_latest(payload: Mapping[str, Any]) -> pd.DataFrame:
    """Normalize /latest into prices plus their UTC epoch quote timestamps."""
    data = _keyed_data(payload, "/latest")
    records: list[dict[str, Any]] = []
    for raw_id, values in data.items():
        item_id = _to_int(raw_id)
        if item_id is None or not isinstance(values, Mapping):
            continue
        records.append(
            {
                "item_id": item_id,
                "high_price": _to_int(values.get("high")),
                "low_price": _to_int(values.get("low")),
                "high_time": _to_int(values.get("highTime")),
                "low_time": _to_int(values.get("lowTime")),
            }
        )

    columns = ["item_id", "high_price", "low_price", "high_time", "low_time"]
    frame = pd.DataFrame(records, columns=columns)
    if frame.empty:
        return frame
    frame = frame.drop_duplicates(subset=["item_id"], keep="last").sort_values("item_id")
    frame = frame.reset_index(drop=True)
    frame["item_id"] = frame["item_id"].astype("int64")
    for column in ("high_price", "low_price", "high_time", "low_time"):
        frame[column] = _to_nullable_int(frame[column])
    return frame[columns]


def parse_hourly(payload: Mapping[str, Any]) -> pd.DataFrame:
    """Normalize /1h into 1-hour averages and volumes."""
    data = _keyed_data(payload, "/1h")
    records: list[dict[str, Any]] = []
    for raw_id, values in data.items():
        item_id = _to_int(raw_id)
        if item_id is None or not isinstance(values, Mapping):
            continue
        high_volume = max(0, _to_int(values.get("highPriceVolume")) or 0)
        low_volume = max(0, _to_int(values.get("lowPriceVolume")) or 0)
        records.append(
            {
                "item_id": item_id,
                "avg_1h_high": _to_float(values.get("avgHighPrice")),
                "avg_1h_low": _to_float(values.get("avgLowPrice")),
                "high_vol_1h": high_volume,
                "low_vol_1h": low_volume,
            }
        )

    columns = ["item_id", "avg_1h_high", "avg_1h_low", "high_vol_1h", "low_vol_1h"]
    frame = pd.DataFrame(records, columns=columns)
    if frame.empty:
        return frame
    frame = frame.drop_duplicates(subset=["item_id"], keep="last").sort_values("item_id")
    frame = frame.reset_index(drop=True)
    frame["item_id"] = frame["item_id"].astype("int64")
    frame["avg_1h_high"] = _to_nullable_float(frame["avg_1h_high"])
    frame["avg_1h_low"] = _to_nullable_float(frame["avg_1h_low"])
    frame["high_vol_1h"] = _to_nullable_int(frame["high_vol_1h"]).fillna(0)
    frame["low_vol_1h"] = _to_nullable_int(frame["low_vol_1h"]).fillna(0)
    return frame[columns]


# ---------------------------------------------------------------------------
# OSRS Wiki HTML enrichment (BeautifulSoup)
# ---------------------------------------------------------------------------
def parse_wiki_most_traded_html(html_text: str) -> pd.DataFrame:
    """Parse the "Most traded" wikitables into high-volume item rows.

    Item names are taken from the row's ``/w/Exchange:<Item>`` link. Membership
    comes from the Members/Free-to-play icon link. Raises ``ValueError`` if the
    expected table or rows cannot be found, so callers can fall back cleanly.
    """
    soup = BeautifulSoup(html_text, "html.parser")
    table = None
    for candidate in soup.select("table.wikitable"):
        header_text = " ".join(
            cell.get_text(" ", strip=True).casefold()
            for cell in candidate.select("tr")[:1]
        )
        if "item" in header_text and "volume" in header_text:
            table = candidate
            break
    if table is None:
        raise ValueError("Could not locate the Most traded table on the OSRS Wiki page")

    first_row = table.find("tr")
    header_cells = first_row.find_all(["th", "td"], recursive=False) if first_row else []
    headers = [cell.get_text(" ", strip=True).casefold() for cell in header_cells]
    try:
        volume_index = headers.index("volume")
        members_index = headers.index("members")
    except ValueError:
        volume_index, members_index = 6, 7

    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in table.find_all("tr")[1:]:
        exchange_link = row.select_one('a[href*="/w/Exchange:"]')
        if exchange_link is None:
            continue
        href = exchange_link.get("href", "")
        if _WIKI_EXCHANGE_MARKER not in href:
            continue
        raw_name = href.split(_WIKI_EXCHANGE_MARKER, 1)[1]
        item_name = html.unescape(unquote(raw_name)).replace("_", " ").strip()
        if not item_name or item_name.casefold() in seen:
            continue
        seen.add(item_name.casefold())

        cells = row.find_all("td", recursive=False)
        members: int | None = None
        if len(cells) > members_index:
            members_cell = cells[members_index]
            member_links = {
                unquote(anchor.get("href", "")) for anchor in members_cell.find_all("a", href=True)
            }
            if "/w/Members" in member_links:
                members = 1
            elif "/w/Free-to-play" in member_links:
                members = 0

        wiki_volume: int | None = None
        if len(cells) > volume_index:
            digits = re.sub(r"[^0-9]", "", cells[volume_index].get_text(" ", strip=True))
            wiki_volume = int(digits) if digits else None

        records.append(
            {
                "item_name": item_name,
                "members": members,
                "category": "High Volume",
                "wiki_volume": wiki_volume,
            }
        )

    if not records:
        raise ValueError("Most traded table was found but contained no item rows")

    frame = pd.DataFrame(records, columns=["item_name", "members", "category", "wiki_volume"])
    frame["members"] = _to_nullable_int(frame["members"])
    frame["wiki_volume"] = _to_nullable_int(frame["wiki_volume"])
    return frame


def scrape_wiki_categories(
    *,
    url: str = config.WIKI_MOST_TRADED_URL,
    user_agent: str = config.USER_AGENT,
    timeout: float = config.REQUEST_TIMEOUT_SECONDS,
    max_retries: int = config.REQUEST_MAX_RETRIES,
    backoff_base: float = config.REQUEST_BACKOFF_BASE_SECONDS,
    session: requests.Session | None = None,
    sleep_func: Callable[[float], None] = time.sleep,
) -> pd.DataFrame:
    """Fetch and parse the OSRS Wiki high-volume (Most traded) item table.

    Returns columns: item_name, members, category, wiki_volume.
    """
    if not user_agent or not user_agent.strip():
        raise ValueError("A descriptive non-empty User-Agent is required")

    http_session = session or requests.Session()
    http_session.headers.update(
        {
            "User-Agent": user_agent.strip(),
            "Accept": "text/html,application/xhtml+xml",
        }
    )
    response = _request_with_retries(
        http_session,
        url,
        timeout=timeout,
        max_retries=max_retries,
        backoff_base=backoff_base,
        sleep_func=sleep_func,
    )
    return parse_wiki_most_traded_html(response.text)


# ---------------------------------------------------------------------------
# Frame assembly helpers
# ---------------------------------------------------------------------------
def normalise_item_name(name: Any) -> str:
    """Case/whitespace-insensitive key used to join wiki names to API names."""
    return " ".join(str(name).replace("_", " ").split()).casefold()


def build_dim_items(
    mapping_df: pd.DataFrame,
    high_volume_items: Iterable[str] | None = None,
    *,
    updated_at_utc: str | None = None,
) -> pd.DataFrame:
    """Build the ``dim_items`` load frame, assigning wiki category tags."""
    required = {"item_id", "name", "members", "buy_limit", "high_alch", "low_alch", "value"}
    missing = required - set(mapping_df.columns)
    if missing:
        raise ValueError(f"mapping frame is missing columns: {sorted(missing)}")

    updated_at = updated_at_utc or utc_now_string()
    high_volume_keys = {
        normalise_item_name(name) for name in (high_volume_items or []) if str(name).strip()
    }

    frame = mapping_df.copy()
    frame["category"] = [
        "High Volume" if normalise_item_name(name) in high_volume_keys else "Uncategorised"
        for name in frame["name"]
    ]
    frame["updated_at"] = updated_at

    columns = [
        "item_id",
        "name",
        "members",
        "buy_limit",
        "high_alch",
        "low_alch",
        "value",
        "category",
        "updated_at",
    ]
    return frame[columns].reset_index(drop=True)


def combine_market_data(
    latest_df: pd.DataFrame,
    hourly_df: pd.DataFrame,
    items_df: pd.DataFrame,
    polled_at_utc: str,
) -> pd.DataFrame:
    """Join latest prices, 1-hour metrics and buy limits into snapshot inputs.

    Items without a /latest row are excluded from the fact load. Items missing
    a /1h row still load, with zero volume and NULL averages.
    """
    columns = [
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
    ]
    if latest_df.empty or items_df.empty:
        return pd.DataFrame(columns=columns)

    latest = latest_df.drop_duplicates(subset=["item_id"], keep="last")
    hourly = hourly_df.drop_duplicates(subset=["item_id"], keep="last")
    limits = items_df[["item_id", "buy_limit"]].drop_duplicates(subset=["item_id"], keep="last")

    mapped_ids = set(limits["item_id"].tolist())
    latest_ids = set(latest["item_id"].tolist())
    unknown_latest = sorted(latest_ids - mapped_ids)
    if unknown_latest:
        LOGGER.warning(
            "Dropping %d /latest item_id(s) absent from /mapping: %s",
            len(unknown_latest),
            unknown_latest[:10],
        )

    for time_column in ("high_time", "low_time"):
        if time_column not in latest.columns:
            latest = latest.assign(**{time_column: pd.NA})

    market = latest[
        ["item_id", "high_price", "low_price", "high_time", "low_time"]
    ].merge(limits, on="item_id", how="inner")
    market = market.merge(
        hourly[["item_id", "avg_1h_high", "avg_1h_low", "high_vol_1h", "low_vol_1h"]],
        on="item_id",
        how="left",
    )
    market["polled_at_utc"] = polled_at_utc
    market["high_vol_1h"] = _to_nullable_int(market["high_vol_1h"]).fillna(0).clip(lower=0)
    market["low_vol_1h"] = _to_nullable_int(market["low_vol_1h"]).fillna(0).clip(lower=0)
    market["avg_1h_high"] = _to_nullable_float(market["avg_1h_high"])
    market["avg_1h_low"] = _to_nullable_float(market["avg_1h_low"])
    market["high_price"] = _to_nullable_int(market["high_price"])
    market["low_price"] = _to_nullable_int(market["low_price"])
    market["high_time"] = _to_nullable_int(market["high_time"])
    market["low_time"] = _to_nullable_int(market["low_time"])
    market["buy_limit"] = _to_nullable_int(market["buy_limit"]).fillna(0).clip(lower=0)
    market = market.sort_values("item_id").reset_index(drop=True)
    return market[columns]
