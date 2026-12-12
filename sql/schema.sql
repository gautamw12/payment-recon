-- Payment reconciliation schema (SQLite dialect).
-- Reference tables -> source tables -> reconciliation output and audit tables.

PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------- reference
CREATE TABLE ref_currency (
    currency    TEXT PRIMARY KEY,
    usd_rate    REAL NOT NULL CHECK (usd_rate > 0),   -- illustrative static rate
    decimals    INTEGER NOT NULL CHECK (decimals IN (0, 2))
);

CREATE TABLE ref_counterparty (
    counterparty_id   TEXT PRIMARY KEY,
    counterparty_name TEXT NOT NULL,
    region            TEXT NOT NULL CHECK (region IN ('AMER', 'EMEA', 'APAC')),
    currency          TEXT NOT NULL REFERENCES ref_currency (currency)
);

CREATE TABLE ref_ops_team (
    ops_team_id TEXT PRIMARY KEY,
    team_name   TEXT NOT NULL,
    region      TEXT NOT NULL
);

-- ------------------------------------------------------------------ sources
-- What the bank booked.
CREATE TABLE ledger_txn (
    txn_id          TEXT PRIMARY KEY,
    payment_ref     TEXT NOT NULL,
    counterparty_id TEXT NOT NULL REFERENCES ref_counterparty (counterparty_id),
    currency        TEXT NOT NULL REFERENCES ref_currency (currency),
    amount          REAL NOT NULL CHECK (amount > 0),
    value_date      TEXT NOT NULL,            -- ISO date
    booking_ts      TEXT NOT NULL,            -- ISO timestamp
    direction       TEXT NOT NULL CHECK (direction IN ('IN', 'OUT')),
    payment_type    TEXT NOT NULL,
    ops_team_id     TEXT NOT NULL REFERENCES ref_ops_team (ops_team_id)
);

-- What the correspondent bank reported. payment_ref can be blank or malformed,
-- so it is deliberately not constrained.
CREATE TABLE statement_line (
    stmt_line_id    TEXT PRIMARY KEY,
    counterparty_id TEXT NOT NULL REFERENCES ref_counterparty (counterparty_id),
    payment_ref     TEXT,
    currency        TEXT NOT NULL REFERENCES ref_currency (currency),
    amount          REAL NOT NULL CHECK (amount > 0),
    value_date      TEXT NOT NULL,
    direction       TEXT NOT NULL CHECK (direction IN ('IN', 'OUT'))
);

-- ------------------------------------------------------------ recon outputs
-- One row per run: the audit trail.
CREATE TABLE recon_run (
    run_id            TEXT PRIMARY KEY,
    run_ts_utc        TEXT NOT NULL,
    as_of_date        TEXT NOT NULL,
    engine_version    TEXT NOT NULL,
    amount_tolerance  REAL NOT NULL,
    ledger_sha256     TEXT NOT NULL,
    statement_sha256  TEXT NOT NULL,
    ledger_rows       INTEGER NOT NULL,
    statement_rows    INTEGER NOT NULL,
    matched_ledger    INTEGER NOT NULL,
    break_count       INTEGER NOT NULL,
    controls_passed   INTEGER NOT NULL,
    controls_total    INTEGER NOT NULL
);

-- One row per ledger transaction, plus one per statement line with no ledger
-- partner. Every source record lands here exactly once (see control checks).
CREATE TABLE recon_result (
    result_id        INTEGER PRIMARY KEY,
    run_id           TEXT NOT NULL REFERENCES recon_run (run_id),
    txn_id           TEXT REFERENCES ledger_txn (txn_id),
    stmt_line_id     TEXT REFERENCES statement_line (stmt_line_id),
    match_status     TEXT NOT NULL CHECK (match_status IN ('MATCHED', 'BREAK')),
    match_rule       TEXT NOT NULL,
    break_type       TEXT,
    likely_cause     TEXT,
    amount_diff      REAL,                    -- ledger minus statement, local ccy
    value_date_diff  INTEGER,                 -- statement minus ledger, days
    usd_amount       REAL NOT NULL,
    usd_at_risk      REAL NOT NULL,
    age_days         INTEGER NOT NULL,
    age_bucket       TEXT NOT NULL,
    priority         TEXT CHECK (priority IN ('High', 'Medium', 'Low')),
    ops_team_id      TEXT REFERENCES ref_ops_team (ops_team_id),
    CHECK (txn_id IS NOT NULL OR stmt_line_id IS NOT NULL),
    CHECK ((match_status = 'BREAK') = (break_type IS NOT NULL))
);

CREATE TABLE control_check (
    run_id      TEXT NOT NULL REFERENCES recon_run (run_id),
    check_id    TEXT NOT NULL,
    stage       TEXT NOT NULL CHECK (stage IN ('INPUT', 'OUTPUT')),
    description TEXT NOT NULL,
    expected    TEXT NOT NULL,
    actual      TEXT NOT NULL,
    passed      INTEGER NOT NULL CHECK (passed IN (0, 1)),
    PRIMARY KEY (run_id, check_id)
);

CREATE INDEX ix_ledger_ref     ON ledger_txn (payment_ref);
CREATE INDEX ix_ledger_cp_date ON ledger_txn (counterparty_id, value_date);
CREATE INDEX ix_stmt_cp_date   ON statement_line (counterparty_id, value_date);
CREATE INDEX ix_result_status  ON recon_result (match_status, break_type);
CREATE INDEX ix_result_txn     ON recon_result (txn_id);

-- ---------------------------------------------------------------------- view
-- Open breaks with everything an analyst needs to work the item.
CREATE VIEW v_open_breaks AS
SELECT
    r.result_id,
    r.priority,
    r.break_type,
    r.likely_cause,
    r.age_days,
    r.age_bucket,
    COALESCE(l.counterparty_id, s.counterparty_id) AS counterparty_id,
    cp.counterparty_name,
    COALESCE(l.currency, s.currency)               AS currency,
    COALESCE(l.direction, s.direction)             AS direction,
    r.txn_id,
    l.payment_ref                                  AS ledger_ref,
    l.amount                                       AS ledger_amount,
    l.value_date                                   AS ledger_value_date,
    l.booking_ts,
    r.stmt_line_id,
    s.payment_ref                                  AS statement_ref,
    s.amount                                       AS statement_amount,
    s.value_date                                   AS statement_value_date,
    r.amount_diff,
    r.value_date_diff,
    r.usd_amount,
    r.usd_at_risk,
    t.team_name                                    AS owner_team,
    r.match_rule
FROM recon_result r
LEFT JOIN ledger_txn       l  ON l.txn_id = r.txn_id
LEFT JOIN statement_line   s  ON s.stmt_line_id = r.stmt_line_id
LEFT JOIN ref_counterparty cp ON cp.counterparty_id = COALESCE(l.counterparty_id, s.counterparty_id)
LEFT JOIN ref_ops_team     t  ON t.ops_team_id = r.ops_team_id
WHERE r.match_status = 'BREAK';
