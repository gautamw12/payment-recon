-- Analysis queries over the reconciliation output (SQLite dialect).
-- Each block starts with "-- name:" so build_report.py can run it by name.
-- Run by hand with:  sqlite3 output/recon.db < sql/analysis.sql

-- name: headline
-- One-row summary of the run.
SELECT
    (SELECT COUNT(*) FROM ledger_txn)                                         AS ledger_txns,
    (SELECT COUNT(*) FROM statement_line)                                     AS statement_lines,
    SUM(CASE WHEN match_status = 'MATCHED' THEN 1 ELSE 0 END)                 AS matched,
    SUM(CASE WHEN match_status = 'BREAK' THEN 1 ELSE 0 END)                   AS breaks,
    ROUND(100.0 * SUM(CASE WHEN match_status = 'MATCHED' AND txn_id IS NOT NULL THEN 1 ELSE 0 END)
          / SUM(CASE WHEN txn_id IS NOT NULL THEN 1 ELSE 0 END), 2)           AS auto_match_rate_pct,
    ROUND(SUM(usd_at_risk), 0)                                                AS usd_at_risk,
    SUM(CASE WHEN priority = 'High' THEN 1 ELSE 0 END)                        AS high_priority
FROM recon_result;

-- name: match_rules
-- How each ledger transaction was matched: shows what the cleaning rules add.
SELECT
    match_rule,
    COUNT(*)                                                      AS records,
    ROUND(100.0 * COUNT(*) / SUM(COUNT(*)) OVER (), 2)            AS pct_of_matched
FROM recon_result
WHERE match_status = 'MATCHED'
GROUP BY match_rule
ORDER BY records DESC;

-- name: breaks_by_type
SELECT
    break_type,
    COUNT(*)                                                      AS breaks,
    ROUND(100.0 * COUNT(*) / SUM(COUNT(*)) OVER (), 1)            AS pct_of_breaks,
    ROUND(SUM(usd_at_risk), 0)                                    AS usd_at_risk,
    SUM(CASE WHEN priority = 'High' THEN 1 ELSE 0 END)            AS high_priority,
    ROUND(AVG(age_days), 1)                                       AS avg_age_days
FROM recon_result
WHERE match_status = 'BREAK'
GROUP BY break_type
ORDER BY breaks DESC;

-- name: ageing_by_team
-- Open breaks by owning team and age bucket (a pivot written with CASE).
SELECT
    t.team_name,
    SUM(CASE WHEN r.age_bucket = '0-2 days'  THEN 1 ELSE 0 END)   AS d0_2,
    SUM(CASE WHEN r.age_bucket = '3-7 days'  THEN 1 ELSE 0 END)   AS d3_7,
    SUM(CASE WHEN r.age_bucket = '8-30 days' THEN 1 ELSE 0 END)   AS d8_30,
    SUM(CASE WHEN r.age_bucket = '31+ days'  THEN 1 ELSE 0 END)   AS d31_plus,
    COUNT(*)                                                      AS total,
    ROUND(SUM(r.usd_at_risk), 0)                                  AS usd_at_risk
FROM recon_result r
JOIN ref_ops_team t ON t.ops_team_id = r.ops_team_id
WHERE r.match_status = 'BREAK'
GROUP BY t.team_name
ORDER BY total DESC;

-- name: counterparty_ranking
-- Break rate per counterparty against the overall rate, ranked.
WITH per_cp AS (
    SELECT
        l.counterparty_id,
        COUNT(*)                                                  AS txns,
        SUM(CASE WHEN r.match_status = 'BREAK' THEN 1 ELSE 0 END) AS breaks
    FROM recon_result r
    JOIN ledger_txn l ON l.txn_id = r.txn_id
    GROUP BY l.counterparty_id
),
overall AS (
    SELECT 1.0 * SUM(breaks) / SUM(txns) AS rate FROM per_cp
)
SELECT
    p.counterparty_id,
    cp.counterparty_name,
    cp.region,
    p.txns,
    p.breaks,
    ROUND(100.0 * p.breaks / p.txns, 2)                           AS break_rate_pct,
    ROUND((1.0 * p.breaks / p.txns) / o.rate, 2)                  AS times_overall_rate,
    RANK() OVER (ORDER BY 1.0 * p.breaks / p.txns DESC)           AS rank_by_rate
FROM per_cp p
JOIN ref_counterparty cp ON cp.counterparty_id = p.counterparty_id
CROSS JOIN overall o
ORDER BY rank_by_rate;

-- name: amount_mismatch_drilldown
-- Root cause 1: where do amount mismatches come from, and what do they look like?
SELECT
    l.counterparty_id,
    cp.counterparty_name,
    l.currency,
    l.direction,
    COUNT(*)                                                               AS txns,
    SUM(CASE WHEN r.break_type = 'AMOUNT_MISMATCH' THEN 1 ELSE 0 END)      AS amount_breaks,
    ROUND(100.0 * SUM(CASE WHEN r.break_type = 'AMOUNT_MISMATCH' THEN 1 ELSE 0 END)
          / COUNT(*), 2)                                                   AS mismatch_rate_pct,
    ROUND(AVG(CASE WHEN r.break_type = 'AMOUNT_MISMATCH' THEN r.amount_diff END), 2)
                                                                           AS avg_diff_local_ccy,
    ROUND(SUM(CASE WHEN r.break_type = 'AMOUNT_MISMATCH' THEN r.usd_at_risk ELSE 0 END), 0)
                                                                           AS usd_at_risk
FROM recon_result r
JOIN ledger_txn l        ON l.txn_id = r.txn_id
JOIN ref_counterparty cp ON cp.counterparty_id = l.counterparty_id
GROUP BY l.counterparty_id, cp.counterparty_name, l.currency, l.direction
HAVING amount_breaks > 0
ORDER BY mismatch_rate_pct DESC
LIMIT 8;

-- name: timing_vs_cutoff
-- Root cause 2: timing differences against the 17:00 booking cut-off, by region.
SELECT
    cp.region,
    CASE WHEN CAST(strftime('%H', l.booking_ts) AS INTEGER) >= 17
         THEN 'After 17:00' ELSE 'Before 17:00' END                        AS booked,
    COUNT(*)                                                               AS txns,
    SUM(CASE WHEN r.break_type = 'TIMING_DIFFERENCE' THEN 1 ELSE 0 END)    AS timing_breaks,
    ROUND(100.0 * SUM(CASE WHEN r.break_type = 'TIMING_DIFFERENCE' THEN 1 ELSE 0 END)
          / COUNT(*), 2)                                                   AS timing_rate_pct
FROM recon_result r
JOIN ledger_txn l        ON l.txn_id = r.txn_id
JOIN ref_counterparty cp ON cp.counterparty_id = l.counterparty_id
GROUP BY cp.region, booked
ORDER BY cp.region, booked DESC;

-- name: weekly_trend
-- Breaks raised per week of value date, with week-on-week change (LAG).
WITH weekly AS (
    SELECT
        date(l.value_date, 'weekday 0', '-6 days')                         AS week_start,
        COUNT(*)                                                           AS txns,
        SUM(CASE WHEN r.match_status = 'BREAK' THEN 1 ELSE 0 END)          AS breaks
    FROM recon_result r
    JOIN ledger_txn l ON l.txn_id = r.txn_id
    GROUP BY week_start
)
SELECT
    week_start,
    txns,
    breaks,
    ROUND(100.0 * breaks / txns, 2)                                        AS break_rate_pct,
    breaks - LAG(breaks) OVER (ORDER BY week_start)                        AS change_vs_prior_week
FROM weekly
ORDER BY week_start;

-- name: likely_causes
SELECT
    break_type,
    likely_cause,
    COUNT(*)                         AS breaks,
    ROUND(SUM(usd_at_risk), 0)       AS usd_at_risk
FROM recon_result
WHERE match_status = 'BREAK'
GROUP BY break_type, likely_cause
ORDER BY breaks DESC;

-- name: top_items
-- The fifteen open items carrying the most money.
SELECT
    priority, break_type, counterparty_name, currency, direction,
    COALESCE(ledger_ref, statement_ref)       AS reference,
    COALESCE(ledger_amount, statement_amount) AS amount,
    ROUND(usd_at_risk, 0)                     AS usd_at_risk,
    age_days, owner_team, likely_cause
FROM v_open_breaks
ORDER BY usd_at_risk DESC
LIMIT 15;

-- name: controls
SELECT check_id, stage, description, expected, actual,
       CASE passed WHEN 1 THEN 'PASS' ELSE 'FAIL' END AS result
FROM control_check
ORDER BY stage, check_id;
