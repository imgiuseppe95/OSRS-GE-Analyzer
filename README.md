# OSRS Grand Exchange Economy & Flipping Analyzer

A portfolio-ready data-engineering and analytics capstone that turns live
Old School RuneScape Grand Exchange data into a query-ready SQLite star schema
and Power BI consumption layer.

It combines bulk REST JSON from the OSRS Wiki prices API with HTML table
enrichment from the OSRS Wiki, engineers after-tax flip features in Pandas,
persists snapshots idempotently, and exposes analytical SQL views built with
CTEs and window functions.

**Stack:** Python 3.11+ · `requests` · `beautifulsoup4` · `pandas` · standard-library `sqlite3` · SQL · Power BI (SQLite ODBC or CSV)

---

## 1. Problem Statement

Grand Exchange flipping is a high-volume, thin-margin, tax-sensitive market.
A raw "buy low / sell high" spread is misleading because:

- Sellers pay a **2% convenience fee** (rounded down, capped at 5,000,000 gp) on most items, with a specific exemption list.
- A great percentage return on a 1 gp item may be untradeable in practice or based on a stale print.
- High margin means nothing if the item cannot be bought within its **4-hour buy limit** or has almost no hourly volume.
- Sudden price spikes can be pump-and-dump traps rather than opportunities.
- OSRS Wiki APIs return bulk snapshots that must be joined, cleaned and stored repeatedly without creating duplicate facts.

This project answers three practical questions:

1. **Which items are genuinely flippable right now** after tax, buy limits and a liquidity floor?
2. **How much profit could a full 4-hour buy limit produce**, and at what capital requirement?
3. **Which items are showing anomalous upward price spikes** relative to their own recent history?

The output is a local SQLite database and three flat/ODBC-friendly SQL views designed for a Power BI report.

---

## 2. Architecture

```mermaid
flowchart LR
    A[OSRS Prices API<br/>/mapping, /latest, /1h] --> I[src/ingest.py<br/>requests + parsers]
    B[OSRS Wiki<br/>Most traded HTML table] --> I
    I -->|BeautifulSoup enrichment| I
    I --> T[src/transform.py<br/>Pandas feature engineering]
    T --> D[(data/osrs_ge.db<br/>SQLite star schema)]
    D --> V[sql/analytics_views.sql<br/>CTEs + window functions]
    V --> C[exports/*.csv]
    V --> P[Power BI<br/>SQLite ODBC or CSV]
```

### Project layout

```text
osrs-ge-analyzer/
├── src/
│   ├── config.py         # API URLs, User-Agent, paths, tax rules, thresholds, exemptions
│   ├── database.py       # connection manager, schema, idempotent upserts, CSV export
│   ├── ingest.py         # bulk API client, retries, parsers, wiki scraper, frame assembly
│   ├── transform.py      # tax, margin, ROI, 4h profit, liquidity, spike flags
│   └── pipeline.py       # CLI: --init, --run-once, --poll, --interval, --export-csv
├── sql/
│   └── analytics_views.sql
├── tests/                # 80 pytest tests; no network required
├── data/                 # generated SQLite DB (gitignored)
├── exports/              # generated Power BI CSVs (gitignored)
├── .env.example          # environment template (copy to gitignored .env)
├── requirements.txt
├── pytest.ini
└── README.md
```

### Design decisions

- **Bulk endpoints only.** One `/mapping`, one `/latest`, one `/1h` request per cycle — never one request per item.
- **Polite API client.** A descriptive `User-Agent` is applied at session level so it is sent on every request. Transient `429`/`5xx`/network failures are retried with exponential backoff and `Retry-After` support.
- **Idempotent loads.** `UNIQUE(item_id, polled_at_utc)` plus SQLite `ON CONFLICT DO UPDATE` makes a cycle at the same timestamp safe to rerun. The item and fact upserts share one transaction; a failed load rolls back both.
- **UTC everywhere.** `polled_at_utc` is canonical ISO-8601 text (`YYYY-MM-DDTHH:MM:SSZ`), so timestamps sort lexicographically and work with SQLite date functions.
- **WAL mode.** Power BI/ODBC readers can query while the poller writes.
- **Feature columns persisted in SQLite.** `liquidity_score` and `z_score_24h` are stored on the fact row (computed in Python) so the SQL views do not depend on optional SQLite math extensions. This keeps the views portable across SQLite ODBC drivers.
- **Graceful enrichment.** If the wiki page changes or is unavailable, the pipeline logs a warning and continues; the core market data still loads.

---

## 3. Quickstart

Tested with Python 3.13.14, SQLite 3.53.1, pandas 3.1.2, requests 2.34.2, beautifulsoup4 4.15.0 and pytest 9.2.0. No external database server is required.

```bash
cd osrs-ge-analyzer
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 1. Create tables, indexes and views
python -m src.pipeline --init

# 2. Run one live ingest/transform/load cycle
python -m src.pipeline --run-once

# 3. Run once and export all three views to exports/
python -m src.pipeline --run-once --export-csv

# 4. Poll every 5 minutes until Ctrl+C (accumulates history for spike flags)
python -m src.pipeline --poll --interval 300

# 5. Export the current database without ingesting
python -m src.pipeline --export-csv exports
```

`--export-csv` accepts an optional directory: `--export-csv path/to/dir`. With no directory it writes to `exports/`. Combine it with `--init`, `--run-once`, or `--poll` to export as part of that action; used alone, it exports the current database. `--poll` and `--run-once` are mutually exclusive, and poll intervals below 30 seconds are rejected.

Run tests with:

```bash
python -m pytest
```

### Environment and User-Agent

The OSRS Wiki API policy requires a descriptive custom `User-Agent` with a real
contact on every request. The contact is supplied through the
`OSRS_GE_USER_AGENT` environment variable so each user can set their own value.
Replace the placeholder with your email address or profile URL:

```bash
export OSRS_GE_USER_AGENT="OSRS-GE-Capstone-Analyzer/1.0 (contact: <your-email-or-profile-url>)"
```

`src/config.py` loads an optional project-local `.env` before reading overrides.
The file is gitignored; a template is committed as `.env.example`. Already
exported shell variables take precedence over `.env`, and both override the
built-in default in `src/config.py` (`DEFAULT_USER_AGENT`). The same User-Agent
is sent by the prices API client and the wiki HTML scraper.

```bash
# Optional: copy the template once and set your own contact in .env.
cp .env.example .env
```

| Variable | Default | Purpose |
|---|---|---|
| `OSRS_GE_DB_PATH` | `data/osrs_ge.db` | SQLite file location |
| `OSRS_GE_EXPORT_DIR` | `exports/` | Default CSV output directory |
| `OSRS_GE_USER_AGENT` | `OSRS-GE-Capstone-Analyzer/1.0 (contact: <your-email-or-profile-url>)` | Descriptive User-Agent with **your** contact, sent on every API/wiki request; override via environment or `.env` before live requests |
| `OSRS_GE_TAX_RATE` | `0.02` | Tax fraction; use `0.01` to reproduce the pre-May-2025 rule |
| `OSRS_GE_TAX_CAP` | `5000000` | Per-item tax cap in gp |
| `OSRS_GE_MAX_QUOTE_AGE_SECONDS` | `3600` | `/latest` high/low quote timestamps older than this are marked stale and excluded from flippable/top-flip screens |
| `OSRS_API_BASE_URL` | `https://prices.runescape.wiki/api/v1/osrs` | Prices API base URL |
| `OSRS_WIKI_MOST_TRADED_URL` | OSRS Wiki Most traded page | HTML enrichment source |

---

## 4. Data Sources & Ingestion

### OSRS Wiki Prices API

Base URL: `https://prices.runescape.wiki/api/v1/osrs`

| Endpoint | Fetched fields | Used for |
|---|---|---|
| `GET /mapping` | `id`, `name`, `examine`, `members`, `lowalch`, `highalch`, `limit`, `value` | `dim_items`; `limit` becomes 4-hour buy limit. Missing limits are stored as `0`. |
| `GET /latest` | `high`, `highTime`, `low`, `lowTime` | Latest buy/sell prices. `high_price` = sell price, `low_price` = buy price. |
| `GET /1h` | `avgHighPrice`, `highPriceVolume`, `avgLowPrice`, `lowPriceVolume` | 1-hour volume, volume-weighted context and liquidity. |

Notes:

- `/latest` is joined to `/mapping` by item ID. Items without a `/latest` row do not create a fact row. `/1h` is left-joined: items missing from `/1h` load with zero volume and NULL averages.
- `/latest` can legitimately contain `null` high or low prices. Those snapshots are stored, but margin, ROI and 4h profit are NULL rather than invented.
- The `examine` field is parsed from `/mapping` but is not persisted because the requested `dim_items` schema does not include it.
- Only three HTTP requests are made per cycle.

### OSRS Wiki HTML enrichment

`scrape_wiki_categories()` fetches the **Grand Exchange Market Watch / Most traded** page and parses the main `wikitable` with BeautifulSoup:

- Item names come from the row's `/w/Exchange:<Item>` link, URL-decoded into canonical names (including apostrophes and `(u)` suffixes).
- Membership is read from each row's Members / Free-to-play icon link.
- Volume is parsed from the table's Volume column.
- The top 100 items are tagged `category = 'High Volume'`; all other mapped items are `Uncategorised`.

This demonstrates HTML/table parsing alongside REST JSON ingestion without making per-item page requests.

---

## 5. Domain Methodology

### 5.1 Grand Exchange tax

OSRS increased the GE tax from **1% to 2% on 29 May 2025**. The analyzer implements
the live rule as of 2026-12-15:

```text
tax = 0                                                       if item is tax-exempt
tax = min(floor(sell_price * 0.02), 5_000_000)                otherwise
```

- **Floor:** tax is rounded down to a whole gp. `floor(49 × 0.02) = 0`, so items selling below 50 gp are naturally tax-free; 50 gp is the first taxable price (1 gp tax).
- **Cap:** 5,000,000 gp per item, reached at a 250,000,000 gp sell price.
- **Exemptions:** `config.TAX_EXEMPT_ITEMS` holds 48 item IDs captured from the OSRS Wiki *Grand Exchange → Exempt from tax* list: Old school bond, Energy potion(1–4), 7 low-level combat consumables, 13 low-level foods, 10 teleport items, and 13 tools. Exempt items pay 0 tax at any price.
- **Legacy override:** set `OSRS_GE_TAX_RATE=0.01` or pass `tax_rate=Decimal("0.01")` to reproduce the former 1% rule (tax-free below 100 gp). The old "0 gp under 100 gp" rule is a consequence of the old rate, not a separate threshold.
- Arithmetic uses `Decimal` and `ROUND_FLOOR`, avoiding floating-point boundary errors. The exemption list is static configuration because Jagex/Wiki can change it; update `src/config.py` when it changes.

### 5.2 Feature engineering

| Feature | Formula / rule |
|---|---|
| `ge_tax` | Tax formula above. Stored in the views; recomputable from `high_price - low_price - net_margin`. |
| `net_margin` | `high_price - low_price - ge_tax` (gp per item) |
| `roi_pct` | `net_margin / low_price × 100`; NULL when `low_price` is NULL or ≤ 0 |
| `max_4h_profit` | `net_margin × buy_limit`; zero limit yields 0; negative margins stay negative |
| `liquidity_score` | `ln(1 + high_vol_1h + low_vol_1h)`, rounded to 6 dp |
| `is_liquid` | `high_vol_1h + low_vol_1h >= 10` (inclusive; defined in `config.MIN_1H_VOLUME`) |
| `is_price_spike` | `1` when current `high_price` is more than 2.5 **population** standard deviations above the mean of the prior 24 hours; else `0` |
| `is_flippable` | valid high/low, `low_price > 0`, liquid, not a spike, and `net_margin > 0` |

**Price-spike details**

- History window: snapshots for the same item with `polled_at - 24h <= history_polled_at < polled_at`. The current snapshot is excluded from its own baseline, so rerunning the same timestamp is deterministic.
- Minimum history: **12 prior snapshots** inside the window.
- Direction: upward only (`z > +2.5`). Downward crashes are not flagged as pump-and-dump spikes.
- If prior prices were completely flat and the current price jumps upward, the item is flagged and `z_score_24h` stays NULL because division by zero is undefined.
- A fresh database with one `--run-once` produces zero spike flags and NULL z-scores. Polling at 5-minute intervals accumulates the 12 observations in about one hour.

### 5.3 Rationale for the liquidity filter

Low-volume items can display spectacular spreads that are impossible to execute at
scale; a single stale or manipulated print can dominate returns. Requiring at
least 10 total trades in the last hour is a deliberately simple, explainable
trap filter. It is a screen, not a guarantee of executable depth — see
[Limitations](#11-limitations--next-steps).

---

## 6. Data Dictionary

### 6.1 `dim_items`

| Column | Type | Notes |
|---|---|---|
| `item_id` | INTEGER PK | OSRS item ID from `/mapping` |
| `name` | TEXT | Canonical item name |
| `members` | INTEGER | `1` = Members, `0` = Free-to-play |
| `buy_limit` | INTEGER | 4-hour GE buy limit; `0` when the API omits it |
| `high_alch` | INTEGER | High Alchemy value (NULL if absent) |
| `low_alch` | INTEGER | Low Alchemy value (NULL if absent) |
| `value` | INTEGER | Item value / guide value from mapping |
| `category` | TEXT | `High Volume` for the wiki's 100 most traded items, else `Uncategorised` |
| `updated_at` | TEXT | UTC timestamp of the last mapping upsert |

### 6.2 `fact_price_snapshots`

| Column | Type | Notes |
|---|---|---|
| `snapshot_id` | INTEGER PK | Surrogate key; preserved on same-timestamp upsert |
| `item_id` | INTEGER FK | References `dim_items.item_id` (`ON DELETE CASCADE`) |
| `polled_at_utc` | TEXT | Canonical UTC poll timestamp; unique with `item_id` |
| `high_price` | INTEGER | Latest high / instant-sell price; NULL if none |
| `low_price` | INTEGER | Latest low / instant-buy price; NULL if none |
| `avg_1h_high` | REAL | 1-hour average high price; NULL when absent |
| `avg_1h_low` | REAL | 1-hour average low price; NULL when absent |
| `high_vol_1h` | INTEGER | 1-hour high-price volume; 0 when absent |
| `low_vol_1h` | INTEGER | 1-hour low-price volume; 0 when absent |
| `net_margin` | INTEGER | After-tax margin per item; NULL if prices missing |
| `roi_pct` | REAL | Return on buy price (`low_price`); NULL if undefined |
| `max_4h_profit` | INTEGER | `net_margin × buy_limit`; NULL if margin missing |
| `is_price_spike` | INTEGER | `0`/`1`; see spike methodology |
| `liquidity_score` | REAL | `ln(1 + high_vol_1h + low_vol_1h)` |
| `z_score_24h` | REAL | Current high vs prior 24h mean, in population standard deviations; NULL without enough history or when variance is zero |

Unique constraint: `(item_id, polled_at_utc)`. Index: `idx_fact_polled_at (polled_at_utc)`.

### 6.3 Analytical views

All views are defined in [`sql/analytics_views.sql`](sql/analytics_views.sql). One row per item at its latest snapshot.

#### `vw_powerbi_fact_prices` — main Power BI view

| Column(s) | Description |
|---|---|
| `snapshot_id`, `item_id`, `item_name`, `category`, `members`, `membership` | Snapshot and item identity/dimensions; `membership` is `Members` or `Free-to-play` |
| `buy_limit`, `high_alch`, `low_alch`, `item_value` | Item attributes |
| `polled_at_utc` | Snapshot time |
| `high_price`, `low_price` | Latest sell and buy prices |
| `prev_high_price`, `prev_low_price`, `high_change_prev` | Prior snapshot values via `LAG()` and the high-price change |
| `avg_1h_high`, `avg_1h_low`, `high_vol_1h`, `low_vol_1h`, `total_vol_1h` | 1-hour metrics; total = high + low volume |
| `gross_margin` | `high_price - low_price` before tax |
| `ge_tax` | Tax actually applied: `(high_price - low_price) - net_margin` |
| `net_margin`, `roi_pct`, `max_4h_profit`, `liquidity_score`, `z_score_24h` | Engineered features |
| `is_price_spike`, `is_liquid`, `is_profitable`, `is_flippable` | `0`/`1` flags; `is_flippable` is the combined opportunity screen |

#### `vw_top_flips` — top 25 candidates

Latest snapshot per item, filtered to `total_vol_1h >= 10`, `is_price_spike = 0`,
valid positive buy price and `net_margin > 0`, then ranked by
`max_4h_profit DESC, roi_pct DESC, item_id`. Columns:

`flip_rank`, `snapshot_id`, `item_id`, `item_name`, `category`, `members`,
`membership`, `buy_limit`, `polled_at_utc`, `buy_price` (`low_price`),
`sell_price` (`high_price`), `ge_tax`, `net_margin`, `roi_pct`,
`max_4h_profit`, `total_vol_1h`, `high_vol_1h`, `low_vol_1h`,
`avg_1h_high`, `avg_1h_low`, `liquidity_score`, `z_score_24h`,
`is_price_spike`.

#### `vw_item_volatility_24h` — trailing 24-hour window

One row per item with a non-NULL high price at its latest snapshot. Uses
`LAG()`, `FIRST_VALUE()`, `AVG() OVER`, `MIN/MAX OVER`, `COUNT() OVER` and
`ROW_NUMBER()` with a numeric `RANGE ... PRECEDING` window over epoch seconds.

| Column(s) | Description |
|---|---|
| `item_id`, `item_name`, `category`, `members`, `membership` | Dimensions |
| `latest_polled_at_utc`, `latest_high_price`, `latest_low_price` | Latest snapshot |
| `prev_high_price`, `high_change_prev` | Previous snapshot via `LAG()` |
| `first_high_24h`, `high_change_24h`, `high_change_pct_24h` | Change vs first snapshot inside the trailing 24h window |
| `min_high_24h`, `max_high_24h`, `avg_high_24h`, `observations_24h` | Trailing 24h descriptive stats (include current) |
| `prior_avg_high_24h`, `prior_observations_24h` | Prior-only 24h baseline (excludes current) |
| `z_score_24h`, `is_price_spike` | Stored spike features |
| `total_vol_1h`, `net_margin`, `roi_pct` | Latest snapshot context |

`vw_item_volatility_24h` excludes the two items with NULL high price, so it can
have fewer rows than `vw_powerbi_fact_prices` (4531 vs 4532 in the live run).

---

## 7. Key Analytical Findings

**Live snapshot:** 2026-12-15 21:37:10 UTC, `data/osrs_ge.db`, one poll.
Numbers below are from that run and will drift as the market moves. This is a
descriptive capstone snapshot, not trading advice.

### 7.1 Market coverage and quality

| Metric | Value |
|---|---:|
| Mapped items (`dim_items`) | 4,682 |
| Items with a latest-price fact row | 4,532 |
| Items with both high and low present | 4,530 |
| High Volume wiki tag | 100 items (39 F2P, 61 Members) |
| F2P / Members in dimension | 821 / 3,861 |
| Liquid at ≥ 10 hourly trades | 2,209 |
| Profitable (`net_margin > 0`) | 3,336 |
| Flippable (`is_flippable = 1`) | 1,637 |
| Zero 1h volume (trap-screen exclusions) | 1,227 |
| Taxed items (`ge_tax > 0`) | 4,097 |
| Tax-free items with sell price ≥ 50 gp (exempt list) | 33 |
| Tax-free items with sell price < 50 gp (floor effect) | 400 |
| Average tax among taxed items | 68,651 gp |

All 48 configured exempt item IDs were present in `/mapping` and in the facts.
The 2% tax is not cosmetic: it can turn thin nominal spreads negative, which
is why pre-tax margin screens overstate opportunities.

### 7.2 Top flips by theoretical 4-hour profit

| Rank | Item | Buy (gp) | Sell (gp) | Buy limit | GE tax | Net margin | ROI | Max 4h profit | Capital at full limit | 1h volume |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | Onyx | 2,224,331 | 2,299,996 | 11,000 | 45,999 | 29,666 | 1.33% | 326,326,000 | 24.47b | 12 |
| 2 | Rock-shell splinter | 5,011 | 19,729 | 11,000 | 394 | 14,324 | 285.85% | 157,564,000 | 55.1m | 50 |
| 3 | Godsword shard 3 | 154,000 | 169,000 | 11,000 | 3,380 | 11,620 | 7.55% | 127,820,000 | 1.69b | 12 |
| 4 | Magic stone | 973,518 | 999,399 | 11,000 | 19,987 | 5,894 | 0.61% | 64,834,000 | 10.71b | 70 |
| 5 | Dragon impling jar | 391,337 | 402,297 | 18,000 | 8,045 | 2,915 | 0.74% | 52,470,000 | 7.04b | 26 |

**Reading this table:** `max_4h_profit` is a theoretical ceiling (full buy limit
at the low price, sold at the high price). The top ranks are dominated by
expensive items whose capital requirement is enormous. Only 12–70 trades
occurred in the last hour for these names, so the full limit is unlikely to fill
at the quoted prices. Onyx ranks first on raw profit but returns only 1.33%
after a 45,999 gp tax.

### 7.3 Category and membership patterns

- **High Volume is a tag, not an edge.** Only 64 of 1,637 flippable items are on
  the wiki's 100-item High Volume list. They average **15.94% ROI** and
  **33,539 gp** theoretical 4h profit, versus **160.42%** and **1,044,526 gp**
  for `Uncategorised` items. The untagged group includes most niche items and
  most micro-price outliers, so its average ROI is heavily right-skewed.
- **Members items dominate absolute profit; F2P items show higher percentage
  returns on cheap goods.** Among flippable items: 369 F2P items average 260.07%
  ROI, 539 gp net margin and 181,851 gp theoretical 4h profit; 1,268 Members
  items average 124.12% ROI, 16,864 gp net margin and 1,244,545 gp theoretical
  4h profit.

### 7.4 Liquidity and micro-price traps

The liquidity floor removes 1,227 zero-volume items, but it does not remove
every suspicious spread. **305 flippable items have a buy price below 50 gp and
111 below 10 gp.** A 1 gp low price can produce four-digit ROI from a single
stale or implausible print: Larupia fur (buy 1 gp, sell 432 gp, 42,300% ROI,
1h volume 29) passes the simple screen. Percent-return rankings should therefore
be paired with minimum absolute margin, volume and capital filters.

A more practical low-capital shortlist (flippable, full-limit capital ≤ 10m gp)
includes:

| Item | Membership | Buy → Sell (gp) | Net margin | ROI | Max 4h profit | 1h volume | Capital at full limit |
|---|---|---|---:|---:|---:|---:|---:|
| Willow shortbow | Free-to-play | 280 → 2,000 | 1,680 | 600.00% | 30,240,000 | 478 | 5.04m |
| Vegetable batta | Members | 129 → 3,241 | 3,048 | 2,362.79% | 18,288,000 | 131 | 774k |
| Toad crunchies | Members | 1,000 → 3,443 | 2,375 | 237.50% | 14,250,000 | 14 | 6.00m |
| Kebbit spike | Members | 625 → 2,000 | 1,335 | 213.60% | 13,350,000 | 45 | 6.25m |
| Lemon chunks | Members | 159 → 940 | 763 | 479.87% | 9,919,000 | 42 | 2.07m |

### 7.5 Volatility and spikes

- With only one snapshot, **0 items carry a spike flag and all `z_score_24h`
  values are NULL**. This is expected: the model requires at least 12 prior
  observations inside a 24-hour window.
- Run `python -m src.pipeline --poll --interval 300` to accumulate history.
  After roughly one hour of polling, items with enough observations receive
  z-scores; at around 24 hours the trailing window covers a full day.
- `vw_item_volatility_24h` currently returns 4,531 rows (all latest items with a
  non-NULL high price), one fewer than the fact view because one item lacks a
  latest high quote.

---

## 8. Power BI Setup

The data model is intentionally flat at the consumption layer: one row per item
in each view. That makes Power BI import trivial, while the underlying SQLite
schema remains normalized for reproducible ETL.

### Option A — CSV export (simplest, no driver required)

```bash
python -m src.pipeline --run-once --export-csv
# or refresh from an existing database:
python -m src.pipeline --export-csv
```

This writes:

```text
exports/vw_powerbi_fact_prices.csv     # all items, main fact table
exports/vw_top_flips.csv               # top 25 ranked flips
exports/vw_item_volatility_24h.csv     # trailing 24h stats per item
```

In Power BI Desktop:

1. **Home → Get Data → Text/CSV** and load all three files.
2. In **Transform Data**, set `polled_at_utc` / `latest_polled_at_utc` to Date/Time (UTC), and set text columns such as `item_name` and `membership` to Text.
3. Check numeric types: prices, volumes, margins and profits as Whole Number; `roi_pct`, `liquidity_score`, `z_score_24h`, 1h averages as Decimal Number.
4. Optionally create a relationship `vw_top_flips[item_id]` → `vw_powerbi_fact_prices[item_id]` (many-to-one) if you want slicers from the fact view to filter the top-flips table. `item_id` is unique in the fact view.
5. Refresh by rerunning `--export-csv` and clicking **Refresh** in Power BI.

### Option B — direct SQLite connection via ODBC

1. Install a 64-bit SQLite ODBC driver (for example `sqliteodbc` on Linux, or a Windows SQLite3 ODBC driver).
2. Create a user/system DSN pointing at the **absolute path** of `data/osrs_ge.db`, e.g. `/path/to/osrs-ge-analyzer/data/osrs_ge.db`.
3. In Power BI Desktop: **Get Data → ODBC → DSN → select the three `vw_*` views**.
4. Keep the database path stable; if you move the project, update the DSN. The SQLite file uses WAL mode, so reads can coexist with the poller.
5. Refresh the ODBC queries to pull the latest snapshot.

If the ODBC driver is older and lacks SQLite window-function support, use the CSV option; SQLite window functions require SQLite 3.25+ and a numeric `RANGE` frame (3.28+).

### Recommended report pages

| Page | Visuals | Useful fields |
|---|---|---|
| **Market Overview** | KPI cards, donut by membership, bar by category | `is_flippable`, `is_liquid`, `net_margin`, `membership`, `category` |
| **Top Flips** | Ranked table with conditional data bars | `flip_rank`, `item_name`, `buy_price`, `sell_price`, `ge_tax`, `net_margin`, `roi_pct`, `max_4h_profit`, `total_vol_1h` |
| **Capital & ROI Explorer** | Scatter (ROI vs capital at full limit), ROI slicer | `roi_pct`, `low_price * buy_limit` (capital), `net_margin`, `liquidity_score` |
| **Volatility & Spikes** | Line/table of z-scores and 24h change, spike alert card | `z_score_24h`, `is_price_spike`, `high_change_pct_24h`, `avg_high_24h` |
| **Data Quality** | Missing prices, zero-volume count, snapshots per poll | `high_price`, `low_price`, `total_vol_1h`, `polled_at_utc` |

### Example DAX measures

```dax
Flippable Items =
CALCULATE (
    COUNTROWS ( 'vw_powerbi_fact_prices' ),
    'vw_powerbi_fact_prices'[is_flippable] = 1
)

Total 4h Profit Potential =
SUMX (
    FILTER ( 'vw_powerbi_fact_prices', 'vw_powerbi_fact_prices'[is_flippable] = 1 ),
    'vw_powerbi_fact_prices'[max_4h_profit]
)

Capital Required at Full Limit =
SUMX (
    FILTER ( 'vw_powerbi_fact_prices', 'vw_powerbi_fact_prices'[is_flippable] = 1 ),
    'vw_powerbi_fact_prices'[low_price] * 'vw_powerbi_fact_prices'[buy_limit]
)

Median ROI (Flippable) =
MEDIANX (
    FILTER ( 'vw_powerbi_fact_prices', 'vw_powerbi_fact_prices'[is_flippable] = 1 ),
    'vw_powerbi_fact_prices'[roi_pct]
)

Spike Flags =
CALCULATE (
    COUNTROWS ( 'vw_item_volatility_24h' ),
    'vw_item_volatility_24h'[is_price_spike] = 1
)
```

---

## 9. Testing

```bash
python -m pytest
# 91 passed
```

The suite is fully offline (all upstream requests are mocked or parsed from a
local HTML fixture) and covers:

- **GE tax:** 2% live default, floor boundaries at 50/99/100 gp, the 5,000,000 gp cap, 1% override, exempt items, missing/invalid prices.
- **Margin math:** net margin, ROI, 4h profit, zero buy price, missing prices, zero/missing buy limit, negative margin preservation, exempt flow-through.
- **Liquidity:** inclusive threshold at 10, log score, zero/missing volume.
- **Spike flags:** upward only, minimum 12 observations, 24h window bounds, same-timestamp exclusion, population vs sample std, zero-variance jump, per-item isolation.
- **Ingestion:** bulk-only calls (3 per cycle), custom User-Agent on every call, retry/backoff and non-retryable 4xx, Retry-After, payload normalization, BeautifulSoup fixture parsing, F2P/Membership extraction, name/category joins, empty `/1h` handling.
- **Database:** schema/views creation, idempotent item and snapshot upserts preserving `snapshot_id`, UNIQUE and FK enforcement, transaction rollback, history query bounds, CSV export.
- **Views:** all liquidity/spike/profit filters, top-25 ranking, latest snapshot + `LAG`, 24h window boundaries, single-snapshot behavior, Power BI flags.
- **Accuracy guards:** conflicting mapping duplicates and malformed rows rejected, metadata drift reported in cycle summaries/logs, quote staleness stored in SQLite and excluded from `is_flippable`/`vw_top_flips`, 64-bit price/profit round-trips, legacy schema migration, and fixed-cadence polling that absorbs cycle duration and skips overrun slots.
- **Pipeline:** summary metrics, same-timestamp idempotency, later-timestamp append, scraper failure fallback, CLI init/export-only behavior, poll interval validation, and poll-loop failure/interrupt handling.

Manual live verification on 2026-12-15:

```text
--init                         -> schema and views created
--run-once --export-csv        -> 4,682 items, 4,532 snapshots, 25 top flips
PRAGMA integrity_check         -> ok
PRAGMA foreign_key_check       -> []
duplicate (item_id, timestamp) -> 0 groups
CSV exports                    -> 25 / 4,531 / 4,532 rows
```

---

## 10. Repository Notes

- Generated files under `data/` and `exports/` are gitignored; run the commands in [Quickstart](#3-quickstart) to recreate them.
- `sql/analytics_views.sql` is re-executed on every `--init` or CLI startup, so view edits take effect on the next run.
- Constants mirrored in SQL and Python (`MIN_1H_VOLUME = 10`, top-25 cap, minimum 12 prior spike observations) are documented in both `src/config.py` and the SQL comments. Update both if you change them.
- `.venv/` is local and not committed.

---

## 11. Limitations & Next Steps

- **One snapshot is not a time series.** Live findings above are a single poll. Volatility, `z_score_24h` and spike flags become meaningful only after sustained polling (or a future historical backfill).
- **No order-book depth.** `/latest` and `/1h` do not reveal executable size at the quoted price. `max_4h_profit` assumes the full buy limit fills at `low_price` and sells at `high_price`; it is a ranking ceiling, not a realized P&L forecast.
- **Capital is not constrained in `vw_top_flips`.** Ranking by raw 4h profit favors extremely capital-intensive items. The README's capital-at-full-limit analysis is the starting point for a capital-budgeted optimizer or a second ROI/capital view.
- **Micro-price outliers survive the simple liquidity floor.** Stale `/latest` quotes are now flagged and excluded, but consider adding minimum buy price / minimum absolute margin filters for actionable signals.
- **Tax rules are configurable but static.** The 2% rate, 5,000,000 gp cap and 48-item exemption list reflect the OSRS Wiki on 2026-12-15. Jagex can change them; update `src/config.py` and tests when rules change.
- **`/latest` can lag or contain NULLs.** Null highs/lows are stored honestly; one fact row is excluded from the volatility view when its high is NULL.
- **Wiki HTML layout can change.** Scraping failures degrade gracefully to `Uncategorised`; parser tests use a local fixture so changes to the live page only affect enrichment, not core ingestion.
- **Long-running storage growth.** At 5-minute polling, roughly 1.3 million fact rows accumulate per day. For a multi-week deployment, add a retention/rollup job or move to a larger analytical store.

**Possible extensions:** capital-constrained ranking view, minimum absolute margin and quote-staleness filters, 24h rolling median baseline robust to spikes, Power BI report template (`.pbix`), scheduled refresh, and historical backfill from API time-series endpoints.
