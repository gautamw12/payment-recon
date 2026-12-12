"""
Payment reconciliation engine.

Matches the bank's internal ledger against counterparty statements, classifies
every record as MATCHED or as a typed BREAK, runs control checks, and writes
everything to a SQLite database with an audit trail.

Matching rules, applied in order:
  R1_EXACT            reference, amount and value date all agree
  R2_NORMALISED_REF   as R1 once reference formatting is cleaned
  R3_AMOUNT_TOLERANCE reference and date agree, amount within tolerance
  R4_ATTRIBUTE_MATCH  no usable reference; unique match on counterparty,
                      currency, direction and amount within a date window.
                      Raised as a break for manual confirmation.
Anything left over is a missing item on one side or the other.

Usage:
    python src/reconcile.py --as-of 2026-12-01
"""
from __future__ import annotations

import argparse
import hashlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ENGINE_VERSION = "1.0.0"
AMOUNT_TOLERANCE = 0.01      # local currency units
ATTRIBUTE_WINDOW_DAYS = 3    # R4 value-date window
CUT_OFF_HOUR = 17
ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- loading
def load_inputs(data_dir: Path) -> dict[str, pd.DataFrame]:
    as_text = {"payment_ref": "string"}
    ledger = pd.read_csv(data_dir / "internal_ledger.csv", dtype=as_text, keep_default_na=False,
                         na_values=[""], parse_dates=["value_date", "booking_ts"])
    stmt = pd.read_csv(data_dir / "counterparty_statement.csv", dtype=as_text,
                       keep_default_na=False, parse_dates=["value_date"])
    return {
        "ledger": ledger,
        "stmt": stmt,
        "cp": pd.read_csv(data_dir / "ref_counterparty.csv"),
        "ccy": pd.read_csv(data_dir / "ref_currency.csv"),
        "team": pd.read_csv(data_dir / "ref_ops_team.csv"),
    }


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ref_key(ref: pd.Series) -> pd.Series:
    """Upper-case and strip everything that is not a letter or digit."""
    return ref.fillna("").astype(str).str.upper().str.replace(r"[^A-Z0-9]", "", regex=True)


# ------------------------------------------------------------ input checks
def input_checks(d: dict[str, pd.DataFrame]) -> list[dict]:
    led, st = d["ledger"], d["stmt"]
    known_cp, known_ccy = set(d["cp"]["counterparty_id"]), set(d["ccy"]["currency"])
    mandatory_l = ["txn_id", "payment_ref", "counterparty_id", "currency", "amount", "value_date"]
    mandatory_s = ["stmt_line_id", "counterparty_id", "currency", "amount", "value_date"]

    def chk(cid, desc, bad):
        return {"check_id": cid, "stage": "INPUT", "description": desc,
                "expected": "0", "actual": str(int(bad)), "passed": int(bad == 0)}

    return [
        chk("IN-01", "Ledger: duplicate txn_id (primary key)", led["txn_id"].duplicated().sum()),
        chk("IN-02", "Statement: duplicate stmt_line_id (primary key)",
            st["stmt_line_id"].duplicated().sum()),
        chk("IN-03", "Ledger: nulls in mandatory fields", led[mandatory_l].isna().sum().sum()),
        chk("IN-04", "Statement: nulls in mandatory fields", st[mandatory_s].isna().sum().sum()),
        chk("IN-05", "Ledger: non-positive amounts", (led["amount"] <= 0).sum()),
        chk("IN-06", "Statement: non-positive amounts", (st["amount"] <= 0).sum()),
        chk("IN-07", "Ledger: unknown counterparty or currency",
            (~led["counterparty_id"].isin(known_cp) | ~led["currency"].isin(known_ccy)).sum()),
        chk("IN-08", "Statement: unknown counterparty or currency",
            (~st["counterparty_id"].isin(known_cp) | ~st["currency"].isin(known_ccy)).sum()),
    ]


# ---------------------------------------------------------------- matching
def reconcile(d: dict[str, pd.DataFrame]) -> pd.DataFrame:
    led = d["ledger"].copy()
    st = d["stmt"].copy()
    led["ref_key"] = ref_key(led["payment_ref"])
    st["ref_key"] = ref_key(st["payment_ref"])
    results: list[pd.DataFrame] = []

    # Step 1: duplicates. The earliest booking is the genuine one; later
    # bookings of the same reference are breaks and take no part in matching.
    led = led.sort_values(["booking_ts", "txn_id"], kind="stable")
    led_dup = led.duplicated(subset=["ref_key", "counterparty_id"], keep="first")
    results.append(_one_sided(led[led_dup], "ledger", "DUPLICATE_IN_LEDGER", "DUPLICATE_CHECK"))
    led = led[~led_dup]

    st = st.sort_values("stmt_line_id", kind="stable")
    st_dup = (st["ref_key"] != "") & st.duplicated(
        subset=["ref_key", "counterparty_id", "currency", "amount", "value_date", "direction"],
        keep="first")
    results.append(_one_sided(st[st_dup], "stmt", "DUPLICATE_IN_STATEMENT", "DUPLICATE_CHECK"))
    st = st[~st_dup]

    # Step 2: pair on cleaned reference within the same counterparty. If a
    # reference appears on several statement lines, keep the closest amount.
    pairs = led.merge(st[st["ref_key"] != ""], on=["ref_key", "counterparty_id"],
                      suffixes=("_l", "_s"))
    pairs["abs_diff"] = (pairs["amount_l"] - pairs["amount_s"]).abs()
    pairs = (pairs.sort_values(["txn_id", "abs_diff"], kind="stable")
                  .drop_duplicates("txn_id")
                  .sort_values(["stmt_line_id", "abs_diff"], kind="stable")
                  .drop_duplicates("stmt_line_id"))

    pairs["amount_diff"] = (pairs["amount_l"] - pairs["amount_s"]).round(2)
    pairs["value_date_diff"] = (pairs["value_date_s"] - pairs["value_date_l"]).dt.days
    amt_exact = pairs["amount_diff"] == 0
    amt_tol = pairs["amount_diff"].abs() <= AMOUNT_TOLERANCE + 1e-9
    same_day = pairs["value_date_diff"] == 0
    raw_same = pairs["payment_ref_l"] == pairs["payment_ref_s"]

    pairs["match_status"] = np.where(amt_tol & same_day, "MATCHED", "BREAK")
    pairs["match_rule"] = np.select(
        [amt_exact & same_day & raw_same, amt_exact & same_day, amt_tol & same_day],
        ["R1_EXACT", "R2_NORMALISED_REF", "R3_AMOUNT_TOLERANCE"],
        default="REFERENCE_PAIRED")
    pairs["break_type"] = np.select(
        [amt_tol & same_day, ~amt_tol], [None, "AMOUNT_MISMATCH"], default="TIMING_DIFFERENCE")
    pairs["currency"], pairs["direction"] = pairs["currency_l"], pairs["direction_l"]
    results.append(pairs)

    led_left = led[~led["txn_id"].isin(pairs["txn_id"])]
    st_left = st[~st["stmt_line_id"].isin(pairs["stmt_line_id"])]

    # Step 3: attribute match for records with no usable reference. Only
    # accepted when the candidate is unique in both directions.
    cand = led_left.merge(st_left, on=["counterparty_id", "currency", "direction", "amount"],
                          suffixes=("_l", "_s"))
    cand["value_date_diff"] = (cand["value_date_s"] - cand["value_date_l"]).dt.days
    cand = cand[cand["value_date_diff"].abs() <= ATTRIBUTE_WINDOW_DAYS]
    unique = (~cand["txn_id"].duplicated(keep=False)) & (~cand["stmt_line_id"].duplicated(keep=False))
    probable = cand[unique].copy()
    probable["amount_l"] = probable["amount_s"] = probable["amount"]
    probable["amount_diff"] = 0.0
    probable["match_status"] = "BREAK"
    probable["match_rule"] = "R4_ATTRIBUTE_MATCH"
    probable["break_type"] = "REFERENCE_MISMATCH"
    results.append(probable)

    # Step 4: whatever is left exists on one side only.
    led_left = led_left[~led_left["txn_id"].isin(probable["txn_id"])]
    st_left = st_left[~st_left["stmt_line_id"].isin(probable["stmt_line_id"])]
    results.append(_one_sided(led_left, "ledger", "MISSING_IN_STATEMENT", "UNMATCHED"))
    results.append(_one_sided(st_left, "stmt", "MISSING_IN_LEDGER", "UNMATCHED"))

    keep = ["txn_id", "stmt_line_id", "match_status", "match_rule", "break_type", "amount_diff",
            "value_date_diff", "counterparty_id", "currency", "direction", "amount_l", "amount_s",
            "value_date_l", "value_date_s", "booking_ts", "ops_team_id"]
    out = pd.concat([r.reindex(columns=keep) for r in results if len(r)], ignore_index=True)
    for col in ("value_date_l", "value_date_s", "booking_ts"):
        out[col] = pd.to_datetime(out[col])
    for col in ("amount_l", "amount_s", "amount_diff", "value_date_diff"):
        out[col] = pd.to_numeric(out[col])
    return out


def _one_sided(df: pd.DataFrame, side: str, break_type: str, rule: str) -> pd.DataFrame:
    out = df.copy()
    sfx = "_l" if side == "ledger" else "_s"
    out = out.rename(columns={"amount": f"amount{sfx}", "value_date": f"value_date{sfx}"})
    out["match_status"], out["match_rule"], out["break_type"] = "BREAK", rule, break_type
    return out


# ---------------------------------------------------------------- enrichment
def enrich(res: pd.DataFrame, d: dict[str, pd.DataFrame], as_of: pd.Timestamp) -> pd.DataFrame:
    res = res.copy()
    rate = d["ccy"].set_index("currency")["usd_rate"]
    region_team = d["team"].set_index("region")["ops_team_id"]
    cp_region = d["cp"].set_index("counterparty_id")["region"]

    amount = res["amount_l"].fillna(res["amount_s"])
    value_date = res["value_date_l"].fillna(res["value_date_s"])
    fx = res["currency"].map(rate)
    res["usd_amount"] = (amount * fx).round(2)

    # Money actually in question. A timing difference moves no money.
    bt = res["break_type"]
    res["usd_at_risk"] = np.select(
        [res["match_status"] == "MATCHED", bt == "TIMING_DIFFERENCE", bt == "AMOUNT_MISMATCH"],
        [0.0, 0.0, (res["amount_diff"].abs() * fx).round(2)],
        default=res["usd_amount"])

    res["age_days"] = (as_of - value_date).dt.days.clip(lower=0)
    res["age_bucket"] = pd.cut(res["age_days"], [-1, 2, 7, 30, 10_000],
                               labels=["0-2 days", "3-7 days", "8-30 days", "31+ days"]).astype(str)
    res["ops_team_id"] = res["ops_team_id"].fillna(
        res["counterparty_id"].map(cp_region).map(region_team))

    # Priority is driven by money in question first, age second. Timing
    # differences carry no money, so they are always Low.
    is_break = res["match_status"] == "BREAK"
    risk, age = res["usd_at_risk"], res["age_days"]
    high = is_break & ((risk >= 100_000) | ((risk >= 10_000) & (age > 30)))
    medium = is_break & ~high & ((risk >= 10_000) | ((risk >= 1_000) & (age > 7)))
    res["priority"] = np.select([high, medium, is_break], ["High", "Medium", "Low"], default=None)

    res["likely_cause"] = _likely_cause(res)
    return res


def _likely_cause(res: pd.DataFrame) -> pd.Series:
    """Rule-based hint from the data itself, to speed up investigation."""
    bt = res["break_type"]
    diff = res["amount_diff"]
    booked_late = res["booking_ts"].dt.hour >= CUT_OFF_HOUR
    transposed = pd.Series(
        [_is_transposition(a, b) for a, b in zip(res["amount_l"], res["amount_s"])], index=res.index)
    small_short = diff.between(0.02, 50)
    return pd.Series(np.select(
        [
            (bt == "AMOUNT_MISMATCH") & transposed,
            (bt == "AMOUNT_MISMATCH") & small_short,
            bt == "AMOUNT_MISMATCH",
            (bt == "TIMING_DIFFERENCE") & booked_late,
            bt == "TIMING_DIFFERENCE",
            (bt == "MISSING_IN_STATEMENT") & (res["age_days"] <= 2),
            bt == "MISSING_IN_STATEMENT",
            bt == "MISSING_IN_LEDGER",
            bt == "DUPLICATE_IN_LEDGER",
            bt == "DUPLICATE_IN_STATEMENT",
            bt == "REFERENCE_MISMATCH",
        ],
        [
            "Keying error: adjacent digits transposed",
            "Counterparty short-paid: possible fee deducted from principal",
            "Amount differs: investigate",
            "Booked after 17:00 cut-off: settled on a later value date",
            "Value date differs: confirm with counterparty",
            "Recent item: likely still in transit",
            "Not on statement after 2+ days: chase counterparty",
            "On statement, not booked: possible unbooked receipt",
            "Same reference booked twice: possible double payment",
            "Same line reported twice: possible double debit/credit",
            "Reference missing or altered: confirm pairing manually",
        ],
        default=None), index=res.index).where(res["match_status"] == "BREAK")


def _is_transposition(a: float, b: float) -> bool:
    """Classic check: two adjacent digits swapped (difference is a multiple of 9)."""
    if pd.isna(a) or pd.isna(b):
        return False
    x, y = str(int(a)), str(int(b))
    if len(x) != len(y) or x == y:
        return False
    pos = [i for i in range(len(x)) if x[i] != y[i]]
    return len(pos) == 2 and pos[1] == pos[0] + 1 and x[pos[0]] == y[pos[1]] and x[pos[1]] == y[pos[0]]


# ------------------------------------------------------------ output checks
def output_checks(res: pd.DataFrame, d: dict[str, pd.DataFrame]) -> list[dict]:
    led, st = d["ledger"], d["stmt"]

    def chk(cid, desc, expected, actual):
        return {"check_id": cid, "stage": "OUTPUT", "description": desc,
                "expected": str(expected), "actual": str(actual), "passed": int(expected == actual)}

    txn = res["txn_id"].dropna()
    stl = res["stmt_line_id"].dropna()
    matched = res[res["match_status"] == "MATCHED"]

    led_ccy = led.groupby("currency")["amount"].sum().round(2)
    res_ccy = res[res["txn_id"].notna()].groupby("currency")["amount_l"].sum().round(2)
    ccy_ok = int(led_ccy.sub(res_ccy, fill_value=0).abs().lt(0.005).sum())

    return [
        chk("OUT-01", "Every ledger transaction classified", len(led), txn.nunique()),
        chk("OUT-02", "No ledger transaction classified twice", 0, int(txn.duplicated().sum())),
        chk("OUT-03", "Every statement line classified", len(st), stl.nunique()),
        chk("OUT-04", "No statement line used twice", 0, int(stl.duplicated().sum())),
        chk("OUT-05", "Ledger control total agrees, by currency (currencies agreeing)",
            len(led_ccy), ccy_ok),
        chk("OUT-06", "Matched pairs outside amount tolerance", 0,
            int((matched["amount_diff"].abs() > AMOUNT_TOLERANCE + 1e-9).sum())),
        chk("OUT-07", "Matched pairs with different value dates", 0,
            int((matched["value_date_diff"] != 0).sum())),
        chk("OUT-08", "Breaks without type, priority or owner", 0,
            int(res.loc[res["match_status"] == "BREAK",
                        ["break_type", "priority", "ops_team_id"]].isna().any(axis=1).sum())),
    ]


# ---------------------------------------------------------------- persistence
def write_db(db_path: Path, d: dict[str, pd.DataFrame], res: pd.DataFrame, checks: list[dict],
             run: dict) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    con = sqlite3.connect(db_path)
    try:
        con.executescript((ROOT / "sql" / "schema.sql").read_text())
        d["ccy"].to_sql("ref_currency", con, if_exists="append", index=False)
        d["cp"].to_sql("ref_counterparty", con, if_exists="append", index=False)
        d["team"].to_sql("ref_ops_team", con, if_exists="append", index=False)

        led = d["ledger"].copy()
        led["value_date"] = led["value_date"].dt.strftime("%Y-%m-%d")
        led["booking_ts"] = led["booking_ts"].dt.strftime("%Y-%m-%d %H:%M:%S")
        led.to_sql("ledger_txn", con, if_exists="append", index=False)
        st = d["stmt"].copy()
        st["value_date"] = st["value_date"].dt.strftime("%Y-%m-%d")
        st.to_sql("statement_line", con, if_exists="append", index=False)

        pd.DataFrame([run]).to_sql("recon_run", con, if_exists="append", index=False)
        cols = ["run_id", "txn_id", "stmt_line_id", "match_status", "match_rule", "break_type",
                "likely_cause", "amount_diff", "value_date_diff", "usd_amount", "usd_at_risk",
                "age_days", "age_bucket", "priority", "ops_team_id"]
        out = res.assign(run_id=run["run_id"])[cols]
        out = out.astype(object).where(out.notna(), None)
        out.to_sql("recon_result", con, if_exists="append", index=False)
        pd.DataFrame(checks).assign(run_id=run["run_id"]).to_sql(
            "control_check", con, if_exists="append", index=False)
        con.commit()
    finally:
        con.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--data", default=str(ROOT / "data"))
    ap.add_argument("--db", default=str(ROOT / "output" / "recon.db"))
    ap.add_argument("--as-of", default="2026-12-01", help="ageing date, YYYY-MM-DD")
    args = ap.parse_args()
    data_dir, as_of = Path(args.data), pd.Timestamp(args.as_of)

    d = load_inputs(data_dir)
    checks = input_checks(d)
    res = enrich(reconcile(d), d, as_of)
    checks += output_checks(res, d)

    l_hash = sha256(data_dir / "internal_ledger.csv")
    s_hash = sha256(data_dir / "counterparty_statement.csv")
    run = {
        "run_id": f"RUN-{as_of:%Y%m%d}-{hashlib.sha256((l_hash + s_hash).encode()).hexdigest()[:8]}",
        "run_ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "as_of_date": f"{as_of:%Y-%m-%d}",
        "engine_version": ENGINE_VERSION,
        "amount_tolerance": AMOUNT_TOLERANCE,
        "ledger_sha256": l_hash,
        "statement_sha256": s_hash,
        "ledger_rows": len(d["ledger"]),
        "statement_rows": len(d["stmt"]),
        "matched_ledger": int((res["match_status"] == "MATCHED").sum()),
        "break_count": int((res["match_status"] == "BREAK").sum()),
        "controls_passed": sum(c["passed"] for c in checks),
        "controls_total": len(checks),
    }
    write_db(Path(args.db), d, res, checks, run)

    log = Path(args.db).parent / "run_log.csv"
    pd.DataFrame([run]).to_csv(log, mode="a", header=not log.exists(), index=False)

    print(f"{run['run_id']}  as of {run['as_of_date']}")
    print(f"ledger {run['ledger_rows']:,} | statement {run['statement_rows']:,} | "
          f"matched {run['matched_ledger']:,} | breaks {run['break_count']:,}")
    print(res.loc[res["match_status"] == "BREAK", "break_type"].value_counts().to_string())
    print(f"controls passed: {run['controls_passed']}/{run['controls_total']}")
    failed = [c for c in checks if not c["passed"]]
    for c in failed:
        print(f"  FAILED {c['check_id']}: {c['description']} (expected {c['expected']}, got {c['actual']})")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
