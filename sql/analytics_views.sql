-- ============================================================================
-- OSRS GE Economy & Flipping Analyzer - analytical views
-- ============================================================================
-- These views are the Power BI consumption layer. They use CTEs and window
-- functions (LAG, FIRST_VALUE, AVG OVER, ROW_NUMBER) and avoid optional SQLite
-- math extensions so they also work through common SQLite ODBC drivers.
--
-- Conventions
--   * polled_at_utc is canonical UTC text: YYYY-MM-DDTHH:MM:SSZ
--   * high_price = sell price (what a seller receives before tax)
--   * low_price  = buy price  (what a buyer pays)
--   * total_vol_1h = high_vol_1h + low_vol_1h
--   * Min 1h volume for liquidity = 10 (sync with config.MIN_1H_VOLUME)
--   * vw_top_flips row cap = 25     (sync with config.TOP_FLIPS_LIMIT)
-- ============================================================================

DROP VIEW IF EXISTS vw_powerbi_fact_prices;
DROP VIEW IF EXISTS vw_top_flips;
DROP VIEW IF EXISTS vw_item_volatility_24h;

-- ----------------------------------------------------------------------------
-- vw_powerbi_fact_prices
-- One row per item at its most recent snapshot, enriched with item dimensions,
-- the previous snapshot's prices and Power BI friendly flags.
-- ----------------------------------------------------------------------------
CREATE VIEW vw_powerbi_fact_prices AS
WITH snapshot_metrics AS (
    SELECT
        f.snapshot_id,
        f.item_id,
        f.polled_at_utc,
        f.high_price,
        f.low_price,
        f.high_time,
        f.low_time,
        f.avg_1h_high,
        f.avg_1h_low,
        f.high_vol_1h,
        f.low_vol_1h,
        f.high_vol_1h + f.low_vol_1h AS total_vol_1h,
        f.net_margin,
        f.roi_pct,
        f.max_4h_profit,
        f.is_price_spike,
        f.is_stale_quote,
        f.liquidity_score,
        f.z_score_24h,
        LAG(f.high_price) OVER (
            PARTITION BY f.item_id
            ORDER BY f.polled_at_utc
        ) AS prev_high_price,
        LAG(f.low_price) OVER (
            PARTITION BY f.item_id
            ORDER BY f.polled_at_utc
        ) AS prev_low_price,
        ROW_NUMBER() OVER (
            PARTITION BY f.item_id
            ORDER BY f.polled_at_utc DESC
        ) AS recency_rank
    FROM fact_price_snapshots AS f
),
latest AS (
    SELECT *
    FROM snapshot_metrics
    WHERE recency_rank = 1
)
SELECT
    l.snapshot_id,
    l.item_id,
    d.name AS item_name,
    d.category,
    d.members,
    CASE WHEN d.members = 1 THEN 'Members' ELSE 'Free-to-play' END AS membership,
    d.buy_limit,
    d.high_alch,
    d.low_alch,
    d.value AS item_value,
    l.polled_at_utc,
    l.high_price,
    l.low_price,
    l.high_time,
    l.low_time,
    l.prev_high_price,
    l.prev_low_price,
    CASE
        WHEN l.high_price IS NOT NULL AND l.prev_high_price IS NOT NULL
        THEN l.high_price - l.prev_high_price
    END AS high_change_prev,
    l.avg_1h_high,
    l.avg_1h_low,
    l.high_vol_1h,
    l.low_vol_1h,
    l.total_vol_1h,
    CASE
        WHEN l.high_price IS NOT NULL AND l.low_price IS NOT NULL
        THEN l.high_price - l.low_price
    END AS gross_margin,
    CASE
        WHEN l.high_price IS NOT NULL
         AND l.low_price IS NOT NULL
         AND l.net_margin IS NOT NULL
        THEN (l.high_price - l.low_price) - l.net_margin
    END AS ge_tax,
    l.net_margin,
    l.roi_pct,
    l.max_4h_profit,
    l.liquidity_score,
    ROUND(l.z_score_24h, 4) AS z_score_24h,
    l.is_price_spike,
    l.is_stale_quote,
    CASE WHEN l.total_vol_1h >= 10 THEN 1 ELSE 0 END AS is_liquid,
    CASE WHEN l.net_margin > 0 THEN 1 ELSE 0 END AS is_profitable,
    CASE
        WHEN l.high_price IS NOT NULL
         AND l.low_price IS NOT NULL
         AND l.low_price > 0
         AND l.total_vol_1h >= 10
         AND l.is_price_spike = 0
         AND l.is_stale_quote = 0
         AND l.net_margin > 0
        THEN 1
        ELSE 0
    END AS is_flippable
FROM latest AS l
JOIN dim_items AS d
  ON d.item_id = l.item_id;

-- ----------------------------------------------------------------------------
-- vw_top_flips
-- Top 25 currently flippable opportunities at each item's latest snapshot.
-- Excludes illiquid traps (volume < 10), pump-and-dump spikes, stale quotes,
-- missing prices, zero buy prices and unprofitable spreads. Ranked by estimated 4-hour profit
-- (net margin after GE tax * 4-hour buy limit).
-- ----------------------------------------------------------------------------
CREATE VIEW vw_top_flips AS
WITH snapshot_metrics AS (
    SELECT
        f.*,
        f.high_vol_1h + f.low_vol_1h AS total_vol_1h,
        ROW_NUMBER() OVER (
            PARTITION BY f.item_id
            ORDER BY f.polled_at_utc DESC
        ) AS recency_rank
    FROM fact_price_snapshots AS f
),
latest AS (
    SELECT *
    FROM snapshot_metrics
    WHERE recency_rank = 1
),
candidates AS (
    SELECT
        l.snapshot_id,
        l.item_id,
        d.name AS item_name,
        d.category,
        d.members,
        CASE WHEN d.members = 1 THEN 'Members' ELSE 'Free-to-play' END AS membership,
        d.buy_limit,
        l.polled_at_utc,
        l.low_price AS buy_price,
        l.high_price AS sell_price,
        l.high_time,
        l.low_time,
        (l.high_price - l.low_price) - l.net_margin AS ge_tax,
        l.net_margin,
        l.roi_pct,
        l.max_4h_profit,
        l.total_vol_1h,
        l.high_vol_1h,
        l.low_vol_1h,
        l.avg_1h_high,
        l.avg_1h_low,
        l.liquidity_score,
        ROUND(l.z_score_24h, 4) AS z_score_24h,
        l.is_price_spike,
        l.is_stale_quote
    FROM latest AS l
    JOIN dim_items AS d
      ON d.item_id = l.item_id
    WHERE l.high_price IS NOT NULL
      AND l.low_price IS NOT NULL
      AND l.low_price > 0
      AND l.total_vol_1h >= 10
      AND l.is_price_spike = 0
      AND l.is_stale_quote = 0
      AND l.net_margin > 0
),
ranked AS (
    SELECT
        c.*,
        ROW_NUMBER() OVER (
            ORDER BY c.max_4h_profit DESC, c.roi_pct DESC, c.item_id
        ) AS flip_rank
    FROM candidates AS c
)
SELECT *
FROM ranked
WHERE flip_rank <= 25
ORDER BY flip_rank;

-- ----------------------------------------------------------------------------
-- vw_item_volatility_24h
-- One row per item at its latest snapshot, with trailing 24-hour window stats.
--
-- "Prior" metrics and the stored z-score deliberately exclude the current
-- snapshot (RANGE ... 1 PRECEDING). The spike flag is computed in Python from
-- at least 12 prior snapshots with population standard deviation:
--     z = (high_price - prior_mean) / prior_std ; flag when z > 2.5
-- A zero-variance upward jump is flagged with a NULL z-score.
-- 'Trailing' metrics include the current snapshot for descriptive context.
-- ----------------------------------------------------------------------------
CREATE VIEW vw_item_volatility_24h AS
WITH snapshots AS (
    SELECT
        f.item_id,
        f.polled_at_utc,
        CAST(strftime('%s', f.polled_at_utc) AS INTEGER) AS poll_epoch,
        f.high_price,
        f.low_price,
        f.high_vol_1h + f.low_vol_1h AS total_vol_1h,
        f.net_margin,
        f.roi_pct,
        f.z_score_24h,
        f.is_price_spike
    FROM fact_price_snapshots AS f
    WHERE f.high_price IS NOT NULL
),
rolling AS (
    SELECT
        s.*,
        LAG(s.high_price) OVER w_all AS prev_high_price,
        LAG(s.poll_epoch) OVER w_all AS prev_poll_epoch,
        FIRST_VALUE(s.high_price) OVER w_trailing AS first_high_24h,
        COUNT(*) OVER w_trailing AS observations_24h,
        AVG(s.high_price) OVER w_trailing AS avg_high_24h,
        MIN(s.high_price) OVER w_trailing AS min_high_24h,
        MAX(s.high_price) OVER w_trailing AS max_high_24h,
        COUNT(*) OVER w_prior AS prior_observations_24h,
        AVG(s.high_price) OVER w_prior AS prior_avg_high_24h,
        ROW_NUMBER() OVER (
            PARTITION BY s.item_id
            ORDER BY s.poll_epoch DESC
        ) AS recency_rank
    FROM snapshots AS s
    WINDOW
        w_all AS (
            PARTITION BY s.item_id
            ORDER BY s.poll_epoch
        ),
        w_trailing AS (
            PARTITION BY s.item_id
            ORDER BY s.poll_epoch
            RANGE BETWEEN 86400 PRECEDING AND CURRENT ROW
        ),
        w_prior AS (
            PARTITION BY s.item_id
            ORDER BY s.poll_epoch
            RANGE BETWEEN 86400 PRECEDING AND 1 PRECEDING
        )
),
latest AS (
    SELECT *
    FROM rolling
    WHERE recency_rank = 1
)
SELECT
    l.item_id,
    d.name AS item_name,
    d.category,
    d.members,
    CASE WHEN d.members = 1 THEN 'Members' ELSE 'Free-to-play' END AS membership,
    l.polled_at_utc AS latest_polled_at_utc,
    l.high_price AS latest_high_price,
    l.low_price AS latest_low_price,
    l.prev_high_price,
    CASE
        WHEN l.prev_high_price IS NOT NULL
        THEN l.high_price - l.prev_high_price
    END AS high_change_prev,
    l.first_high_24h,
    l.high_price - l.first_high_24h AS high_change_24h,
    ROUND(
        CASE
            WHEN l.first_high_24h > 0
            THEN (l.high_price - l.first_high_24h) * 100.0 / l.first_high_24h
        END,
        4
    ) AS high_change_pct_24h,
    l.min_high_24h,
    l.max_high_24h,
    ROUND(l.avg_high_24h, 2) AS avg_high_24h,
    ROUND(l.prior_avg_high_24h, 2) AS prior_avg_high_24h,
    l.observations_24h,
    l.prior_observations_24h,
    ROUND(l.z_score_24h, 4) AS z_score_24h,
    l.is_price_spike,
    l.total_vol_1h,
    l.net_margin,
    l.roi_pct
FROM latest AS l
JOIN dim_items AS d
  ON d.item_id = l.item_id
ORDER BY l.is_price_spike DESC, ABS(COALESCE(l.z_score_24h, 0.0)) DESC, d.name;
