"""Central configuration for the OSRS GE Economy & Flipping Analyzer.

Every setting has a working default so the project can run without a ``.env``
file. A local ``.env`` in the project root is loaded first (without overriding
already-exported variables), then the remaining environment overrides are read
once at import time.
"""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path


def load_local_dotenv(path: Path) -> None:
    """Load ``KEY=VALUE`` pairs from a local ``.env`` into ``os.environ``.

    Existing environment variables take precedence, so an explicitly exported
    ``OSRS_GE_USER_AGENT`` overrides the project-local file. Supports blank
    lines, ``#`` comments, an optional leading ``export`` and single- or
    double-quoted values. Uses only the standard library.
    """
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or not (key[0].isalpha() or key[0] == "_"):
            continue
        if not all(character.isalnum() or character == "_" for character in key):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_local_dotenv(PROJECT_ROOT / ".env")

DATA_DIR = PROJECT_ROOT / "data"
DEFAULT_DB_PATH = DATA_DIR / "osrs_ge.db"
DB_PATH = Path(os.getenv("OSRS_GE_DB_PATH", str(DEFAULT_DB_PATH))).expanduser()
EXPORT_DIR = Path(
    os.getenv("OSRS_GE_EXPORT_DIR", str(PROJECT_ROOT / "exports"))
).expanduser()
VIEWS_SQL_PATH = PROJECT_ROOT / "sql" / "analytics_views.sql"

# ---------------------------------------------------------------------------
# OSRS Wiki APIs
# ---------------------------------------------------------------------------
API_BASE_URL = os.getenv(
    "OSRS_API_BASE_URL", "https://prices.runescape.wiki/api/v1/osrs"
).rstrip("/")

# The OSRS Wiki API policy requires a descriptive User-Agent on EVERY request.
# Replace the placeholder below with your own contact via OSRS_GE_USER_AGENT
# (exported or in the project-local .env) before making live requests.
DEFAULT_USER_AGENT = (
    "OSRS-GE-Capstone-Analyzer/1.0 (contact: <your-email-or-profile-url>)"
)
USER_AGENT = os.getenv("OSRS_GE_USER_AGENT", DEFAULT_USER_AGENT).strip() or DEFAULT_USER_AGENT

WIKI_MOST_TRADED_URL = os.getenv(
    "OSRS_WIKI_MOST_TRADED_URL",
    "https://oldschool.runescape.wiki/w/RuneScape:Grand_Exchange_Market_Watch/Most_traded",
)

REQUEST_TIMEOUT_SECONDS = 30
REQUEST_MAX_RETRIES = 4
REQUEST_BACKOFF_BASE_SECONDS = 1.0

# ---------------------------------------------------------------------------
# Grand Exchange tax (live rule since 29 May 2025)
# ---------------------------------------------------------------------------
# 2% of the sell (high) price, rounded down, capped at 5,000,000 gp per item.
# Flooring naturally makes tax 0 for sell prices below 50 gp.
# Tax-exempt items pay 0 regardless of price.
# Set OSRS_GE_TAX_RATE=0.01 to reproduce the pre-May-2025 rule.
GE_TAX_RATE = Decimal(os.getenv("OSRS_GE_TAX_RATE", "0.02"))
GE_TAX_CAP = int(os.getenv("OSRS_GE_TAX_CAP", "5000000"))

# OSRS Wiki "Grand Exchange > Exempt from tax" list, captured 2026-12-15.
# Names are included for maintainability; IDs are the stable lookup key.
# Update this mapping if Jagex changes the exemption list.
TAX_EXEMPT_ITEMS: dict[int, str] = {
    # Bonds
    13190: "Old school bond",
    # Energy potions (all doses)
    3014: "Energy potion(1)",
    3012: "Energy potion(2)",
    3010: "Energy potion(3)",
    3008: "Energy potion(4)",
    # Low-level combat consumables
    882: "Bronze arrow",
    806: "Bronze dart",
    884: "Iron arrow",
    807: "Iron dart",
    558: "Mind rune",
    886: "Steel arrow",
    808: "Steel dart",
    # Low-level food
    365: "Bass",
    2309: "Bread",
    1891: "Cake",
    2140: "Cooked chicken",
    2142: "Cooked meat",
    347: "Herring",
    379: "Lobster",
    355: "Mackerel",
    2327: "Meat pie",
    351: "Pike",
    329: "Salmon",
    315: "Shrimps",
    361: "Tuna",
    # Teleport items
    8011: "Ardougne teleport (tablet)",
    8010: "Camelot teleport (tablet)",
    28824: "Civitas illa fortis teleport",
    8009: "Falador teleport (tablet)",
    3853: "Games necklace(8)",
    28790: "Kourend castle teleport (tablet)",
    8008: "Lumbridge teleport (tablet)",
    2552: "Ring of dueling(8)",
    8013: "Teleport to house (tablet)",
    8007: "Varrock teleport (tablet)",
    # Tools
    1755: "Chisel",
    5325: "Gardening trowel",
    1785: "Glassblowing pipe",
    2347: "Hammer",
    1733: "Needle",
    233: "Pestle and mortar",
    5341: "Rake",
    8794: "Saw",
    5329: "Secateurs",
    5343: "Seed dibber",
    1735: "Shears",
    952: "Spade",
    5331: "Watering can",
}
TAX_EXEMPT_ITEM_IDS = frozenset(TAX_EXEMPT_ITEMS)

# ---------------------------------------------------------------------------
# Flipping / analytics thresholds
# ---------------------------------------------------------------------------
# An item is liquid only when high_vol_1h + low_vol_1h >= MIN_1H_VOLUME.
# Keep the 10 in sql/analytics_views.sql in sync with this value.
MIN_1H_VOLUME = 10

# Price-spike detection: compare the current high price with the mean of the
# prior 24 hours of snapshots for the same item. Population standard deviation
# is used. At least 12 prior snapshots are required.
SPIKE_Z_THRESHOLD = 2.5
SPIKE_LOOKBACK_HOURS = 24
SPIKE_MIN_OBSERVATIONS = 12

# Quote freshness guard: /latest high/low timestamps must be within this many
# seconds of the poll timestamp, otherwise the quote is marked stale and is
# excluded from flippable/top-flip screens. Missing timestamps with a present
# price are also treated as stale.
MAX_QUOTE_AGE_SECONDS = int(os.getenv("OSRS_GE_MAX_QUOTE_AGE_SECONDS", "3600"))

# Number of rows exposed by vw_top_flips (keep in sync with the SQL view).
TOP_FLIPS_LIMIT = 25

# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------
POLL_INTERVAL_SECONDS = 300
MIN_POLL_INTERVAL_SECONDS = 30
