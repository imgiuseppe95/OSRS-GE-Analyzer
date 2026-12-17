# OSRS Grand Exchange Flipping Analyzer
## Dashboard Preview

![OSRS Grand Exchange Market Analyzer Dashboard](assets/dashboard-overview.png)

A friendly tool that collects live Old School RuneScape Grand Exchange prices and
turns them into ready-to-use flipping reports for Excel or Power BI.

Instead of comparing raw buy and sell prices, the analyzer does the boring math
for you: it subtracts GE tax, checks buy limits, filters out low-volume items,
and warns about unusual price spikes.

---

## What You Get

After running the analyzer, you get a local database and three simple CSV files:

| File | What it shows |
|---|---|
| `exports/vw_top_flips.csv` | The top 25 flip candidates, ranked by estimated 4-hour profit |
| `exports/vw_powerbi_fact_prices.csv` | Every item with its latest prices, taxes, margins and flags |
| `exports/vw_item_volatility_24h.csv` | Price changes and volatility over the last 24 hours |

The files are written to the `exports/` folder by default. The underlying data is
stored in `data/osrs_ge.db`.

---

## Quick Start

You need Python 3.11 or newer. No database server is required.

```bash
# 1. Enter the project folder
cd osrs-ge-analyzer

# 2. Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

# 3. Install the required packages
pip install -r requirements.txt
```

### Set your OSRS Wiki contact

The OSRS Wiki asks every tool that uses their API to identify itself with a real
contact. Copy the example settings file and replace the placeholder with your
email address or Wiki profile URL:

```bash
cp .env.example .env
```

Open `.env` and update this line:

```text
OSRS_GE_USER_AGENT="OSRS-GE-Capstone-Analyzer/1.0 (contact: your-email@example.com)"
```

You can also set it in your terminal instead of using `.env`:

```bash
export OSRS_GE_USER_AGENT="OSRS-GE-Capstone-Analyzer/1.0 (contact: your-email@example.com)"
```

### Run the analyzer

```bash
# Create the database and reports for the first time
python -m src.pipeline --run-once --export-csv
```

That single command fetches the latest market data, calculates the flips, saves
everything to `data/osrs_ge.db`, and writes the three CSV files to `exports/`.

---

## Everyday Commands

| Command | What it does |
|---|---|
| `python -m src.pipeline --init` | Creates or updates the database structure |
| `python -m src.pipeline --run-once` | Fetches data and saves one market snapshot |
| `python -m src.pipeline --run-once --export-csv` | Fetches data, saves it, and refreshes the CSV files |
| `python -m src.pipeline --export-csv` | Re-exports the CSV files from the current database without fetching new data |
| `python -m src.pipeline --export-csv my_folder` | Exports the CSV files to a custom folder |
| `python -m src.pipeline --poll --interval 300` | Keeps collecting data every 5 minutes until you press `Ctrl+C` |

### Why use polling?

A single run is useful for seeing current prices, but it cannot tell whether a
price is spiking because it has no history yet.

Running the poller every 5 minutes builds up a history:

- After about **1 hour**, price-spike detection starts working.
- After about **24 hours**, the 24-hour volatility report covers a full day.

You can stop polling at any time with `Ctrl+C`. Restarting it later is safe;
duplicate timestamps are handled automatically.

---

## Settings

Most users only need to change the contact in `.env`. The other settings are
optional.

| Setting | Default | What it controls |
|---|---|---|
| `OSRS_GE_USER_AGENT` | Placeholder contact | How the tool identifies itself to the OSRS Wiki. **Set your real contact before running.** |
| `OSRS_GE_DB_PATH` | `data/osrs_ge.db` | Where the local database is saved |
| `OSRS_GE_EXPORT_DIR` | `exports/` | Default folder for exported CSV files |
| `OSRS_GE_TAX_RATE` | `0.02` | GE tax rate (2%) |
| `OSRS_GE_TAX_CAP` | `5000000` | Maximum GE tax per item in gp |
| `OSRS_GE_MAX_QUOTE_AGE_SECONDS` | `3600` | How old a price quote can be before it is treated as stale |
| `OSRS_API_BASE_URL` | OSRS Wiki prices API | Where market data is downloaded from |
| `OSRS_WIKI_MOST_TRADED_URL` | OSRS Wiki Most traded page | Where High Volume item categories come from |

Settings can be placed in `.env` or exported in your terminal. Exported terminal
settings take priority over `.env`.

---

## Understanding the Numbers

Here is what the main columns mean in plain English:

| Column | Meaning |
|---|---|
| `item_name` | Name of the OSRS item |
| `buy_price` / `low_price` | Price you can buy the item for right now |
| `sell_price` / `high_price` | Price you can sell the item for right now |
| `ge_tax` | GE tax taken from the sale of one item |
| `net_margin` | Profit per item after GE tax |
| `roi_pct` | Percentage return on the buy price |
| `buy_limit` | Maximum number of items you can buy every 4 hours |
| `max_4h_profit` | Estimated profit if you filled your full buy limit |
| `total_vol_1h` | Number of items traded in the last hour |
| `is_liquid` | `1` if at least 10 items traded in the last hour |
| `is_profitable` | `1` if the item has a positive after-tax margin |
| `is_flippable` | `1` if the item is liquid, profitable, not spiking and has a fresh quote |
| `is_price_spike` | `1` if the price looks unusually high compared with its recent history |
| `is_stale_quote` | `1` if the latest price quote is missing or too old |
| `flip_rank` | Ranking in the top-flips list (`1` is best) |

### How the tool decides what is flippable

An item is marked as flippable when all of these are true:

- It has both a current buy price and sell price.
- The buy price is greater than zero.
- It traded at least **10 times in the last hour**.
- Its latest price quote is fresh.
- It is not showing a price spike.
- It makes a profit after GE tax.

### GE tax rules

The analyzer uses the current OSRS GE tax rules:

- **2% tax** on most sales, rounded down.
- **Capped at 5,000,000 gp** per item.
- Items selling for under **50 gp** pay no tax because the tax rounds down to zero.
- A configured list of exempt items (including Old school bonds) pays no tax.

The tax rate and cap can be changed in `.env` if Jagex changes the rules.

### Liquidity and stale prices

An item with a great-looking spread may be impossible to sell if hardly anyone is
trading it. The analyzer requires at least 10 trades in the last hour before an
item can appear as flippable.

It also checks the timestamp on each latest price quote. If a quote is old or
missing, it is marked as stale and left out of the flippable and top-flip lists.

### Price spikes

Price spikes are detected by comparing the current price with the previous 24
hours of snapshots for the same item. An item needs at least 12 earlier snapshots
before it can be flagged. Only sudden upward jumps are flagged as spikes.

If you have only run the analyzer once, you will see no spike flags yet. That is
expected — start the poller to build history.

---

## Using the Results in Power BI

You do not need any special driver if you use the CSV files.

1. Run `python -m src.pipeline --run-once --export-csv`.
2. Open Power BI Desktop.
3. Choose **Home → Get Data → Text/CSV**.
4. Load the three files from the `exports/` folder:
   - `vw_powerbi_fact_prices.csv`
   - `vw_top_flips.csv`
   - `vw_item_volatility_24h.csv`
5. In **Transform Data**, set timestamp columns such as `polled_at_utc` and
   `latest_polled_at_utc` to **Date/Time**.
6. Set price, volume, margin and profit columns to **Whole Number**.
7. Set percentage/score columns such as `roi_pct`, `liquidity_score`,
   `z_score_24h`, `avg_1h_high` and `avg_1h_low` to **Decimal Number**.
8. When you want fresh data, run `python -m src.pipeline --export-csv` and click
   **Refresh** in Power BI.

### Optional: connect directly to SQLite

If you prefer a live database connection, install a 64-bit SQLite ODBC driver,
create a DSN pointing to `data/osrs_ge.db`, and connect Power BI through
**Get Data → ODBC**. The three `vw_*` views are ready to import. If your driver
does not support SQLite window functions, use the CSV method instead.

### Suggested report pages

- **Market Overview:** total flippable items, members vs free-to-play breakdown,
  High Volume vs Uncategorised items.
- **Top Flips:** ranked table of the best current opportunities with buy price,
  sell price, tax, margin and estimated 4-hour profit.
- **Capital Explorer:** compare ROI against the cost of buying a full buy limit.
- **Volatility & Spikes:** items with large 24-hour price changes or spike flags.
- **Data Quality:** missing prices, zero-volume items, and snapshots per poll.

---

## A Few Caveats

- **Estimated profit is a ceiling, not a guarantee.** `max_4h_profit` assumes you
  can buy your entire buy limit at the low price and sell it all at the high
  price. Real trades may fill more slowly or at different prices.
- **Volume is not order-book depth.** The API shows how many items traded in the
  last hour, not how many are waiting to be bought or sold at a specific price.
- **Not every cheap item is a good flip.** Very low-priced items can show huge
  percentage returns from a single unusual trade. Consider filtering by minimum
  price, absolute margin and available capital.
- **The OSRS Wiki can change.** If the Wiki page layout changes, High Volume
  tagging may pause, but the core price analysis will continue.
- **Tax rules can change.** The configured 2% rate, 5,000,000 gp cap and exemption
  list reflect the OSRS rules at the time of writing. Update `.env` or
  `src/config.py` if Jagex changes them.
- **Long-term polling creates a lot of data.** Each 5-minute cycle saves a snapshot
  for every item with a price. For multi-week use, plan for database growth or
  periodic cleanup.
- **This tool is for analysis, not trading advice.**

---

## Troubleshooting

**The CSV files were created but the top-flips list is empty.**

Run `python -m src.pipeline --run-once --export-csv` again or check that your
contact is set correctly in `.env`. If the OSRS Wiki is temporarily unavailable,
the analyzer may skip the price update.

**I see no price-spike flags.**

Spike detection needs at least 12 earlier snapshots for the same item. Run
`python -m src.pipeline --poll --interval 300` for about an hour.

**The OSRS Wiki rejected my request.**

Make sure `OSRS_GE_USER_AGENT` contains a real contact, such as your email address
or OSRS Wiki profile URL, instead of the placeholder text.

**I want to start over with a fresh database.**

Stop the poller, delete `data/osrs_ge.db`, then run
`python -m src.pipeline --run-once --export-csv` again.

---

## For Developers

The project uses Python, pandas, SQLite, requests and BeautifulSoup. The code is
organized into small modules:

```text
src/config.py       Settings and tax/exemption rules
src/ingest.py       Downloads and cleans OSRS Wiki data
src/transform.py    Calculates tax, margins, liquidity and spikes
src/database.py     SQLite storage and CSV exports
src/pipeline.py     Command-line interface and polling loop
sql/                Analytical views used by the exports
tests/              Offline test suite
```

Run the tests with:

```bash
python -m pytest
```

The test suite is fully offline and does not call the OSRS Wiki. Generated files
in `data/` and `exports/`, local `.env` settings, and virtual environments are
ignored by Git.
