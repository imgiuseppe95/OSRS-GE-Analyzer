"""Tests for API parsing, retry/header policy and BeautifulSoup enrichment."""

from __future__ import annotations

from typing import Any

import pandas as pd
import pytest
import requests

from src import config
from src.ingest import (
    IngestionError,
    OSRSApiClient,
    build_dim_items,
    combine_market_data,
    parse_hourly,
    parse_latest,
    parse_mapping,
    parse_wiki_most_traded_html,
    scrape_wiki_categories,
)

BASE_URL = "https://example.test/api/v1/osrs"
TEST_UA = "OSRS-GE-Test/1.0 (contact: test-runner)"


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        payload: Any = None,
        *,
        text: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.headers = headers or {}
        self.closed = False

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("No JSON payload")
        return self._payload

    def close(self) -> None:
        self.closed = True


class FakeSession:
    """Minimal requests.Session stand-in that records headers and calls."""

    def __init__(self, responses: dict[str, Any] | list[Any]) -> None:
        self.headers: dict[str, str] = {}
        self._responses = responses
        self.calls: list[dict[str, Any]] = []
        self._index = 0

    def get(self, url: str, params: Any = None, timeout: float | None = None) -> Any:
        self.calls.append(
            {
                "url": url,
                "params": params,
                "timeout": timeout,
                "headers": dict(self.headers),
            }
        )
        if isinstance(self._responses, dict):
            response = self._responses[url]
        else:
            response = self._responses[self._index]
            self._index += 1
        if isinstance(response, Exception):
            raise response
        return response


def _mapping_payload() -> list[dict[str, Any]]:
    return [
        {
            "id": 2,
            "name": "Cannonball",
            "examine": "Ammo for the Dwarf Cannon.",
            "members": True,
            "lowalch": 1,
            "highalch": 2,
            "limit": 11_000,
            "value": 4,
            "icon": "Steel_cannonball.png",
        },
        {
            "id": 558,
            "name": "Mind rune",
            "examine": "Used for low level missile spells.",
            "members": False,
            "lowalch": 1,
            "highalch": 1,
            "limit": 18_000,
            "value": 3,
        },
        {
            "id": 9001,
            "name": "No Limit Item",
            "examine": "An unusual tradeable item.",
            "members": False,
            "lowalch": None,
            "highalch": None,
            # limit intentionally missing
            "value": 100,
        },
    ]


# ---------------------------------------------------------------------------
# API client policy and retry behaviour
# ---------------------------------------------------------------------------
def test_bulk_client_sends_custom_user_agent_on_every_request() -> None:
    mapping = _mapping_payload()
    latest = {"data": {"2": {"high": 220, "highTime": 1, "low": 210, "lowTime": 2}}}
    hourly = {
        "data": {
            "2": {
                "avgHighPrice": 221,
                "highPriceVolume": 100,
                "avgLowPrice": 209,
                "lowPriceVolume": 50,
            }
        },
        "timestamp": 1,
    }
    session = FakeSession(
        {
            f"{BASE_URL}/mapping": FakeResponse(payload=mapping),
            f"{BASE_URL}/latest": FakeResponse(payload=latest),
            f"{BASE_URL}/1h": FakeResponse(payload=hourly),
        }
    )
    client = OSRSApiClient(
        base_url=BASE_URL,
        user_agent=TEST_UA,
        session=session,  # type: ignore[arg-type]
        sleep_func=lambda _: None,
    )

    mapping_result, latest_result, hourly_result = client.fetch_all()

    assert mapping_result == mapping
    assert latest_result == latest
    assert hourly_result == hourly
    assert [call["url"] for call in session.calls] == [
        f"{BASE_URL}/mapping",
        f"{BASE_URL}/latest",
        f"{BASE_URL}/1h",
    ]
    # Three bulk calls only: never one request per item.
    assert len(session.calls) == 3
    for call in session.calls:
        assert call["headers"]["User-Agent"] == TEST_UA
        assert call["headers"]["Accept"] == "application/json"
        assert call["timeout"] == config.REQUEST_TIMEOUT_SECONDS


def test_blank_user_agent_is_rejected() -> None:
    with pytest.raises(ValueError, match="User-Agent"):
        OSRSApiClient(user_agent="   ")


def test_client_uses_configured_default_user_agent() -> None:
    session = FakeSession({})
    OSRSApiClient(session=session, backoff_base=0.0)  # type: ignore[arg-type]
    assert session.headers["User-Agent"] == config.USER_AGENT
    assert "local-dev" not in session.headers["User-Agent"]
    assert "contact: " in session.headers["User-Agent"]


def test_client_retries_transient_statuses_with_backoff() -> None:
    throttled = FakeResponse(429, headers={"Retry-After": "0.5"})
    unavailable = FakeResponse(503)
    ok = FakeResponse(payload=_mapping_payload())
    session = FakeSession([throttled, unavailable, ok])
    sleeps: list[float] = []
    client = OSRSApiClient(
        base_url=BASE_URL,
        user_agent=TEST_UA,
        session=session,  # type: ignore[arg-type]
        max_retries=2,
        backoff_base=1.0,
        sleep_func=sleeps.append,
    )

    assert client.fetch_mapping() == _mapping_payload()
    assert len(session.calls) == 3
    assert sleeps == [0.5, 2.0]
    assert throttled.closed is True
    assert unavailable.closed is True


def test_client_retries_network_errors_then_fails_cleanly() -> None:
    session = FakeSession([requests.ConnectionError("offline"), requests.Timeout("slow")])
    sleeps: list[float] = []
    client = OSRSApiClient(
        base_url=BASE_URL,
        user_agent=TEST_UA,
        session=session,  # type: ignore[arg-type]
        max_retries=1,
        backoff_base=0.25,
        sleep_func=sleeps.append,
    )

    with pytest.raises(IngestionError, match="failed after 2 attempt"):
        client.fetch_latest()
    assert sleeps == [0.25]


def test_client_does_not_retry_non_retryable_4xx() -> None:
    not_found = FakeResponse(404)
    session = FakeSession([not_found])
    sleeps: list[float] = []
    client = OSRSApiClient(
        base_url=BASE_URL,
        user_agent=TEST_UA,
        session=session,  # type: ignore[arg-type]
        max_retries=3,
        sleep_func=sleeps.append,
    )

    with pytest.raises(IngestionError, match="HTTP 404"):
        client.fetch_mapping()
    assert len(session.calls) == 1
    assert sleeps == []
    assert not_found.closed is True


# ---------------------------------------------------------------------------
# Payload parsing
# ---------------------------------------------------------------------------
def test_parse_mapping_normalizes_fields_and_missing_limits() -> None:
    mapping = parse_mapping(_mapping_payload(), "2026-01-01T00:00:00Z")

    assert list(mapping["item_id"]) == [2, 558, 9001]
    cannonball = mapping.set_index("item_id").loc[2]
    assert cannonball["name"] == "Cannonball"
    assert cannonball["examine"] == "Ammo for the Dwarf Cannon."
    assert int(cannonball["members"]) == 1
    assert int(cannonball["buy_limit"]) == 11_000
    assert int(cannonball["high_alch"]) == 2
    assert int(cannonball["low_alch"]) == 1
    assert int(cannonball["value"]) == 4
    assert cannonball["updated_at"] == "2026-01-01T00:00:00Z"

    no_limit = mapping.set_index("item_id").loc[9001]
    assert int(no_limit["buy_limit"]) == 0
    assert pd.isna(no_limit["high_alch"])
    assert int(no_limit["members"]) == 0


def test_parse_mapping_rejects_conflicting_duplicate_ids_and_bad_rows() -> None:
    payload = _mapping_payload()
    conflicting = payload + [
        {
            "id": 2,
            "name": "Cannonball renamed",
            "members": True,
            "limit": 11_000,
            "value": 4,
        }
    ]
    with pytest.raises(IngestionError, match="Conflicting duplicate"):
        parse_mapping(conflicting, "2026-01-01T00:00:00Z")

    # Exact duplicate rows are harmless and collapse to one item.
    identical = parse_mapping(payload + [payload[0]], "2026-01-01T00:00:00Z")
    assert identical["item_id"].tolist() == [2, 558, 9001]

    with pytest.raises(IngestionError, match="missing/invalid id or name"):
        parse_mapping([{"id": 2, "name": ""}], "2026-01-01T00:00:00Z")
    with pytest.raises(IngestionError, match="negative buy limit"):
        parse_mapping(
            [{"id": 2, "name": "Bad Limit", "limit": -1}],
            "2026-01-01T00:00:00Z",
        )


def test_shifted_latest_ids_join_their_own_name_and_buy_limit() -> None:
    mapping = parse_mapping(
        [
            {"id": 100, "name": "Alpha", "limit": 5, "members": False},
            {"id": 200, "name": "Beta", "limit": 7, "members": False},
        ],
        "2026-01-01T00:00:00Z",
    )
    items = build_dim_items(
        mapping, updated_at_utc="2026-01-01T12:00:00Z"
    ).set_index("item_id")
    latest = parse_latest(
        {
            "data": {
                "200": {"high": 20, "highTime": 100, "low": 10, "lowTime": 101},
                "100": {"high": 2, "highTime": 100, "low": 1, "lowTime": 101},
            }
        }
    )
    hourly = parse_hourly({"data": {}})
    market = combine_market_data(
        latest, hourly, items.reset_index(), "2026-01-01T12:00:00Z"
    ).set_index("item_id")

    assert int(market.loc[100, "buy_limit"]) == 5
    assert int(market.loc[200, "buy_limit"]) == 7
    assert int(market.loc[100, "high_price"]) == 2
    assert int(market.loc[200, "high_price"]) == 20
    assert items.loc[100, "name"] == "Alpha"
    assert items.loc[200, "name"] == "Beta"


def test_parse_latest_handles_null_and_missing_prices() -> None:
    payload = {
        "data": {
            "2": {"high": 212, "highTime": 10, "low": 207, "lowTime": 11},
            "3": {"high": None, "highTime": None, "low": None, "lowTime": None},
            "4": {"high": 150, "low": None},
        }
    }
    latest = parse_latest(payload).set_index("item_id")

    assert int(latest.loc[2, "high_price"]) == 212
    assert int(latest.loc[2, "low_price"]) == 207
    assert int(latest.loc[2, "high_time"]) == 10
    assert int(latest.loc[2, "low_time"]) == 11
    assert pd.isna(latest.loc[3, "high_price"])
    assert pd.isna(latest.loc[3, "low_price"])
    assert pd.isna(latest.loc[3, "high_time"])
    assert pd.isna(latest.loc[3, "low_time"])
    assert int(latest.loc[4, "high_price"]) == 150
    assert pd.isna(latest.loc[4, "low_price"])
    assert pd.isna(latest.loc[4, "high_time"])
    assert pd.isna(latest.loc[4, "low_time"])


def test_parse_hourly_fills_missing_volumes_and_keeps_null_averages() -> None:
    payload = {
        "data": {
            "2": {
                "avgHighPrice": 215,
                "highPriceVolume": 897_807,
                "avgLowPrice": 209,
                "lowPriceVolume": 709_501,
            },
            "3": {
                "avgHighPrice": None,
                "highPriceVolume": None,
                "avgLowPrice": None,
                "lowPriceVolume": 0,
            },
        },
        "timestamp": 1_797_000_000,
    }
    hourly = parse_hourly(payload).set_index("item_id")

    assert float(hourly.loc[2, "avg_1h_high"]) == 215.0
    assert float(hourly.loc[2, "avg_1h_low"]) == 209.0
    assert int(hourly.loc[2, "high_vol_1h"]) == 897_807
    assert int(hourly.loc[2, "low_vol_1h"]) == 709_501
    assert pd.isna(hourly.loc[3, "avg_1h_high"])
    assert int(hourly.loc[3, "high_vol_1h"]) == 0
    assert int(hourly.loc[3, "low_vol_1h"]) == 0


def test_keyed_parsers_reject_malformed_payloads() -> None:
    with pytest.raises(IngestionError):
        parse_latest({"unexpected": []})
    with pytest.raises(IngestionError):
        parse_hourly([])  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# OSRS Wiki BeautifulSoup enrichment
# ---------------------------------------------------------------------------
def test_parse_wiki_most_traded_html_extracts_items_and_membership(
    most_traded_html: str,
) -> None:
    wiki = parse_wiki_most_traded_html(most_traded_html)

    assert len(wiki) == 3
    by_name = wiki.set_index("item_name")
    assert list(wiki["item_name"]) == ["Fire rune", "Zulrah's scales", "Yew longbow (u)"]
    assert int(by_name.loc["Fire rune", "members"]) == 0
    assert int(by_name.loc["Zulrah's scales", "members"]) == 1
    assert int(by_name.loc["Yew longbow (u)", "members"]) == 1
    assert int(by_name.loc["Fire rune", "wiki_volume"]) == 12_318_790
    assert int(by_name.loc["Zulrah's scales", "wiki_volume"]) == 5_106_793
    assert set(wiki["category"]) == {"High Volume"}


def test_parse_wiki_html_defaults_membership_when_icon_missing(
    most_traded_html: str,
) -> None:
    html_without_membership = most_traded_html.replace(
        '<a href="/w/Free-to-play" title="Free-to-play"><img src="/images/Free-to-play_icon.png"></a>',
        "",
    )
    wiki = parse_wiki_most_traded_html(html_without_membership)
    assert pd.isna(wiki.set_index("item_name").loc["Fire rune", "members"])


def test_parse_wiki_html_raises_when_table_missing() -> None:
    with pytest.raises(ValueError, match="Could not locate"):
        parse_wiki_most_traded_html("<html><body><table class='wikitable'></table></body></html>")


def test_scrape_wiki_categories_sets_headers_and_parses(
    most_traded_html: str,
) -> None:
    url = "https://example.test/wiki/most-traded"
    session = FakeSession({url: FakeResponse(text=most_traded_html)})
    wiki = scrape_wiki_categories(
        url=url,
        user_agent=TEST_UA,
        session=session,  # type: ignore[arg-type]
        max_retries=0,
    )

    assert len(wiki) == 3
    assert session.calls[0]["headers"]["User-Agent"] == TEST_UA
    assert session.calls[0]["headers"]["Accept"].startswith("text/html")
    assert session.calls[0]["url"] == url


# ---------------------------------------------------------------------------
# Frame assembly
# ---------------------------------------------------------------------------
def test_build_dim_items_tags_high_volume_case_insensitively() -> None:
    mapping = parse_mapping(_mapping_payload(), "2026-01-01T00:00:00Z")
    items = build_dim_items(
        mapping,
        ["  mind rune ", "Cannonball"],
        updated_at_utc="2026-01-01T12:00:00Z",
    ).set_index("item_id")

    assert items.loc[558, "category"] == "High Volume"
    assert items.loc[2, "category"] == "High Volume"
    assert items.loc[9001, "category"] == "Uncategorised"
    assert items.loc[558, "updated_at"] == "2026-01-01T12:00:00Z"
    assert "examine" not in items.reset_index().columns


def test_build_dim_items_matches_wiki_names_with_apostrophes() -> None:
    mapping_payload = _mapping_payload() + [
        {
            "id": 12934,
            "name": "Zulrah's scales",
            "examine": "Scales.",
            "members": True,
            "lowalch": 8,
            "highalch": 12,
            "limit": 30_000,
            "value": 110,
        }
    ]
    mapping = parse_mapping(mapping_payload, "2026-01-01T00:00:00Z")
    items = build_dim_items(
        mapping,
        ["zulrah's scales"],
        updated_at_utc="2026-01-01T12:00:00Z",
    ).set_index("item_id")
    assert items.loc[12934, "category"] == "High Volume"
    assert items.loc[558, "category"] == "Uncategorised"


def test_combine_market_data_joins_and_fills_missing_hourly_metrics() -> None:
    mapping = parse_mapping(_mapping_payload(), "2026-01-01T00:00:00Z")
    items = build_dim_items(
        mapping, ["Cannonball"], updated_at_utc="2026-01-01T12:00:00Z"
    )
    latest = parse_latest(
        {
            "data": {
                "2": {"high": 212, "highTime": 100, "low": 207, "lowTime": 101},
                "558": {"high": 6, "low": 5},
                "999": {"high": 100, "low": 90},  # unknown to mapping -> dropped
            }
        }
    )
    hourly = parse_hourly(
        {
            "data": {
                "2": {
                    "avgHighPrice": 215,
                    "highPriceVolume": 100,
                    "avgLowPrice": 209,
                    "lowPriceVolume": 50,
                }
            }
        }
    )

    market = combine_market_data(latest, hourly, items, "2026-01-01T12:00:00Z")
    market = market.set_index("item_id")

    assert list(market.index) == [2, 558]
    assert int(market.loc[2, "high_price"]) == 212
    assert int(market.loc[2, "low_price"]) == 207
    assert float(market.loc[2, "avg_1h_high"]) == 215.0
    assert int(market.loc[2, "high_vol_1h"]) == 100
    assert int(market.loc[2, "low_vol_1h"]) == 50
    assert int(market.loc[2, "buy_limit"]) == 11_000
    assert int(market.loc[2, "high_time"]) == 100
    assert int(market.loc[2, "low_time"]) == 101
    assert market.loc[2, "polled_at_utc"] == "2026-01-01T12:00:00Z"

    # Mind rune has no /1h row: volumes become 0 and averages stay NULL.
    assert int(market.loc[558, "high_vol_1h"]) == 0
    assert int(market.loc[558, "low_vol_1h"]) == 0
    assert pd.isna(market.loc[558, "avg_1h_high"])
    assert pd.isna(market.loc[558, "avg_1h_low"])
    assert int(market.loc[558, "buy_limit"]) == 18_000


def test_combine_market_data_handles_empty_hourly_and_latest_frames() -> None:
    mapping = parse_mapping(_mapping_payload(), "2026-01-01T00:00:00Z")
    items = build_dim_items(mapping, updated_at_utc="2026-01-01T12:00:00Z")
    latest = parse_latest({"data": {"2": {"high": 212, "low": 207}}})
    empty_hourly = parse_hourly({"data": {}})

    market = combine_market_data(latest, empty_hourly, items, "2026-01-01T12:00:00Z")
    assert len(market) == 1
    assert int(market.iloc[0]["high_vol_1h"]) == 0
    assert pd.isna(market.iloc[0]["avg_1h_high"])

    empty_latest = parse_latest({"data": {}})
    empty_market = combine_market_data(
        empty_latest, empty_hourly, items, "2026-01-01T12:00:00Z"
    )
    assert empty_market.empty
    assert "buy_limit" in empty_market.columns
