"""
Generate synthetic payment data for the reconciliation project.

Produces two independent views of the same payment flow for a fictional bank:
  - data/internal_ledger.csv        what the bank booked
  - data/counterparty_statement.csv what the correspondent banks reported

Breaks are planted on purpose so the reconciliation engine has something real
to find. The planted labels are written to data/ground_truth.csv, which the
engine never reads. Only the tests use it, to score the engine.

All names, amounts and FX rates are invented. Nothing here is real bank data.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

SEED = 42
N_LEDGER = 25_000
START, END = "2026-09-01", "2026-11-30"

COUNTERPARTIES = [
    # id, name, region, main currency
    ("CP01", "Northbridge Trust", "AMER", "USD"),
    ("CP02", "Calloway National", "AMER", "USD"),
    ("CP03", "Rhinehaus Kreditbank", "EMEA", "EUR"),
    ("CP04", "Banque Montclair", "EMEA", "EUR"),
    ("CP05", "Thamesgate Bank", "EMEA", "GBP"),
    ("CP06", "Al Noor Commercial", "EMEA", "AED"),
    ("CP07", "Ostrava Handelsbank", "EMEA", "EUR"),
    ("CP08", "Sahyadri Co-operative", "APAC", "INR"),
    ("CP09", "Lion City Merchant", "APAC", "SGD"),
    ("CP10", "Kiso Valley Bank", "APAC", "JPY"),
    ("CP11", "Coral Strait Bank", "APAC", "SGD"),
    ("CP12", "Deccan Mercantile", "APAC", "INR"),
]
# Illustrative rates only: units of USD per 1 unit of currency.
CURRENCIES = [
    ("USD", 1.0, 2), ("EUR", 1.08, 2), ("GBP", 1.27, 2), ("AED", 0.2723, 2),
    ("INR", 0.0118, 2), ("SGD", 0.745, 2), ("JPY", 0.0066, 0),
]
TEAMS = [
    ("T1", "Payments Ops - Americas", "AMER"),
    ("T2", "Payments Ops - EMEA", "EMEA"),
    ("T3", "Payments Ops - APAC", "APAC"),
]
PAYMENT_TYPES = ["WIRE", "RTGS", "ACH", "BOOK_TRANSFER"]


def build(rng: np.random.Generator) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    cp = pd.DataFrame(COUNTERPARTIES, columns=["counterparty_id", "name", "region", "ccy"])
    decimals = {c: d for c, _, d in CURRENCIES}
    team_by_region = {r: t for t, _, r in TEAMS}

    bdays = pd.bdate_range(START, END)
    n = N_LEDGER

    # --- clean ledger -------------------------------------------------------
    cp_idx = rng.choice(len(cp), size=n, p=_weights(len(cp), rng))
    led = pd.DataFrame({
        "counterparty_id": cp["counterparty_id"].to_numpy()[cp_idx],
        "region": cp["region"].to_numpy()[cp_idx],
        "currency": cp["ccy"].to_numpy()[cp_idx],
    })
    led["value_date"] = rng.choice(bdays, size=n)
    # Booking hour, local ops time. Most volume in office hours, with a late tail.
    hour = np.clip(rng.normal(13.0, 2.6, size=n), 7.0, 19.99)
    led["booking_ts"] = led["value_date"] + pd.to_timedelta((hour * 3600).astype(int), unit="s")
    led["direction"] = rng.choice(["OUT", "IN"], size=n, p=[0.6, 0.4])
    led["payment_type"] = rng.choice(PAYMENT_TYPES, size=n, p=[0.5, 0.2, 0.2, 0.1])
    usd = np.exp(rng.normal(np.log(45_000), 1.3, size=n)).clip(250, 25_000_000)
    rate = led["currency"].map({c: r for c, r, _ in CURRENCIES}).to_numpy()
    dec = led["currency"].map(decimals).to_numpy()
    amt = usd / rate
    led["amount"] = np.where(dec == 0, np.round(amt, 0), np.round(amt, 2))
    led["ops_team_id"] = led["region"].map(team_by_region)

    led = led.sort_values("booking_ts", kind="stable").reset_index(drop=True)
    led["txn_id"] = [f"TXN{i:07d}" for i in range(1, n + 1)]
    led["payment_ref"] = [
        f"HBL{d:%Y%m%d}-{i:07d}" for d, i in zip(led["value_date"], range(1, n + 1))
    ]

    # --- assign one scenario per transaction --------------------------------
    scen = np.full(n, "CLEAN", dtype=object)
    u = rng.random(n)
    late = led["booking_ts"].dt.hour.to_numpy() >= 17
    apac = (led["region"] == "APAC").to_numpy()
    last2 = led["value_date"].isin(bdays[-2:]).to_numpy()

    # Root cause 1: APAC payments booked after the 17:00 cut-off settle a day late.
    scen[(scen == "CLEAN") & late & apac & (u < 0.55)] = "TIMING"
    # Root cause 2: one correspondent deducts its fee from outgoing principal.
    cp07_out = ((led["counterparty_id"] == "CP07") & (led["direction"] == "OUT")).to_numpy()
    u = rng.random(n)
    scen[(scen == "CLEAN") & cp07_out & (u < 0.30)] = "AMOUNT_FEE"
    # In-transit items: recent payments not yet on the statement.
    u = rng.random(n)
    scen[(scen == "CLEAN") & last2 & (u < 0.22)] = "MISSING_IN_STATEMENT"

    # Background noise at low rates across everything else.
    background = [
        ("TIMING", 0.006), ("AMOUNT_KEYING", 0.004), ("MISSING_IN_STATEMENT", 0.004),
        ("DUP_LEDGER", 0.004), ("DUP_STATEMENT", 0.001), ("REF_GARBLED", 0.004),
        ("REF_FORMAT", 0.030), ("ROUNDING", 0.010),
    ]
    u = rng.random(n)
    lo = 0.0
    for name, p in background:
        mask = (scen == "CLEAN") & (u >= lo) & (u < lo + p)
        if name == "ROUNDING":
            mask &= dec == 2
        scen[mask] = name
        lo += p
    led["scenario"] = scen

    # --- statement = ledger as the counterparty saw it -----------------------
    st = led.loc[led["scenario"] != "MISSING_IN_STATEMENT",
                 ["txn_id", "counterparty_id", "payment_ref", "currency", "amount",
                  "value_date", "direction", "scenario"]].copy()
    k = len(st)
    s = st["scenario"].to_numpy()

    shift = np.where(s == "TIMING", rng.choice([1, 1, 1, 2, 3], size=k), 0)
    st["value_date"] = [d + pd.offsets.BDay(int(x)) if x else d
                        for d, x in zip(st["value_date"], shift)]

    amount = st["amount"].to_numpy().copy()
    ccy_dec = st["currency"].map(decimals).to_numpy()
    fee = rng.choice([15.0, 20.0, 25.0], size=k)
    amount = np.where(s == "AMOUNT_FEE", amount - fee, amount)
    keyed = np.array([_transpose(a, d, rng) for a, d in zip(amount, ccy_dec)])
    amount = np.where(s == "AMOUNT_KEYING", keyed, amount)
    amount = np.where(s == "ROUNDING", amount + rng.choice([-0.01, 0.01], size=k), amount)
    st["amount"] = np.round(amount, 2)

    ref = st["payment_ref"].to_numpy().copy()
    ref = np.array([_reformat(r, rng) if x == "REF_FORMAT" else r for r, x in zip(ref, s)],
                   dtype=object)
    ref = np.array([_garble(r, rng) if x == "REF_GARBLED" else r for r, x in zip(ref, s)],
                   dtype=object)
    st["payment_ref"] = ref

    # Counterparty reports the same line twice.
    dup_st = st[st["scenario"] == "DUP_STATEMENT"].copy()
    dup_st["scenario"] = "DUP_STATEMENT_EXTRA"
    # Receipts the bank never booked.
    m = int(n * 0.005)
    ghost_cp = rng.choice(len(cp), size=m)
    ghost = pd.DataFrame({
        "txn_id": None,
        "counterparty_id": cp["counterparty_id"].to_numpy()[ghost_cp],
        "payment_ref": [f"EXT{rng.integers(10**9, 10**10)}" for _ in range(m)],
        "currency": cp["ccy"].to_numpy()[ghost_cp],
        "value_date": rng.choice(bdays, size=m),
        "direction": "IN",
        "scenario": "MISSING_IN_LEDGER",
    })
    g_usd = np.exp(rng.normal(np.log(30_000), 1.2, size=m)).clip(250, 5_000_000)
    g_rate = ghost["currency"].map({c: r for c, r, _ in CURRENCIES}).to_numpy()
    g_dec = ghost["currency"].map(decimals).to_numpy()
    ghost["amount"] = np.where(g_dec == 0, np.round(g_usd / g_rate, 0), np.round(g_usd / g_rate, 2))

    st = pd.concat([st, dup_st, ghost], ignore_index=True)
    st = st.sample(frac=1.0, random_state=SEED).reset_index(drop=True)
    st["stmt_line_id"] = [f"STL{i:07d}" for i in range(1, len(st) + 1)]
    # The two copies of a double-reported line are identical, so call the
    # later line id the extra one, which is how any reviewer would see it.
    twice = st["scenario"].isin(["DUP_STATEMENT", "DUP_STATEMENT_EXTRA"])
    first = ~st.loc[twice].duplicated("txn_id", keep="first")
    st.loc[twice, "scenario"] = np.where(first, "DUP_STATEMENT", "DUP_STATEMENT_EXTRA")

    # Bank books the same payment twice (new txn_id, same reference).
    dup_led = led[led["scenario"] == "DUP_LEDGER"].copy()
    dup_led["booking_ts"] = dup_led["booking_ts"] + pd.to_timedelta(
        rng.integers(60, 5400, size=len(dup_led)), unit="s")
    dup_led["txn_id"] = [f"TXN{i:07d}" for i in range(n + 1, n + 1 + len(dup_led))]
    dup_led["scenario"] = "DUP_LEDGER_EXTRA"
    led = pd.concat([led, dup_led], ignore_index=True).sort_values("booking_ts", kind="stable")

    # --- ground truth (never read by the engine) -----------------------------
    label = {
        "CLEAN": "MATCHED", "REF_FORMAT": "MATCHED", "ROUNDING": "MATCHED",
        "DUP_LEDGER": "MATCHED", "DUP_STATEMENT": "MATCHED",
        "TIMING": "TIMING_DIFFERENCE", "AMOUNT_FEE": "AMOUNT_MISMATCH",
        "AMOUNT_KEYING": "AMOUNT_MISMATCH", "REF_GARBLED": "REFERENCE_MISMATCH",
        "MISSING_IN_STATEMENT": "MISSING_IN_STATEMENT",
        "DUP_LEDGER_EXTRA": "DUPLICATE_IN_LEDGER",
        "DUP_STATEMENT_EXTRA": "DUPLICATE_IN_STATEMENT",
        "MISSING_IN_LEDGER": "MISSING_IN_LEDGER",
    }
    truth_l = led[["txn_id", "scenario"]].assign(side="LEDGER").rename(columns={"txn_id": "record_id"})
    extra = st[st["scenario"].isin(["DUP_STATEMENT_EXTRA", "MISSING_IN_LEDGER"])]
    truth_s = extra[["stmt_line_id", "scenario"]].assign(side="STATEMENT").rename(
        columns={"stmt_line_id": "record_id"})
    truth = pd.concat([truth_l, truth_s], ignore_index=True)
    truth["expected_outcome"] = truth["scenario"].map(label)

    led["value_date"] = led["value_date"].dt.strftime("%Y-%m-%d")
    st["value_date"] = pd.to_datetime(st["value_date"]).dt.strftime("%Y-%m-%d")
    ledger_out = led[["txn_id", "payment_ref", "counterparty_id", "currency", "amount",
                      "value_date", "booking_ts", "direction", "payment_type", "ops_team_id"]]
    stmt_out = st[["stmt_line_id", "counterparty_id", "payment_ref", "currency", "amount",
                   "value_date", "direction"]]
    return ledger_out, stmt_out, truth


def _weights(k: int, rng: np.random.Generator) -> np.ndarray:
    w = rng.uniform(0.6, 1.6, size=k)
    return w / w.sum()


def _transpose(amount: float, decimals: int, rng: np.random.Generator) -> float:
    """Swap two adjacent, different digits in the whole-number part (a keying error)."""
    whole = str(int(amount))
    frac = round(amount - int(amount), 2)
    spots = [i for i in range(len(whole) - 1) if whole[i] != whole[i + 1] and not (i == 0 and whole[1] == "0")]
    if not spots:
        return amount + 100.0
    i = int(rng.choice(spots))
    swapped = whole[:i] + whole[i + 1] + whole[i] + whole[i + 2:]
    return float(int(swapped)) + (frac if decimals else 0.0)


def _reformat(ref: str, rng: np.random.Generator) -> str:
    """Same reference, different formatting. Normalisation should resolve these."""
    style = int(rng.integers(0, 4))
    if style == 0:
        return ref.lower()
    if style == 1:
        return ref.replace("-", "")
    if style == 2:
        return f"  {ref} "
    return ref.replace("-", " ")


def _garble(ref: str, rng: np.random.Generator) -> str:
    """Reference lost or replaced. Only attribute matching can pair these."""
    style = int(rng.integers(0, 3))
    if style == 0:
        return ""
    if style == 1:
        return ref[:-5]
    return f"CPREF{rng.integers(10**7, 10**8)}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(Path(__file__).resolve().parents[1] / "data"))
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    rng = np.random.default_rng(SEED)
    ledger, stmt, truth = build(rng)

    ledger.to_csv(out / "internal_ledger.csv", index=False, date_format="%Y-%m-%d %H:%M:%S")
    stmt.to_csv(out / "counterparty_statement.csv", index=False, date_format="%Y-%m-%d")
    truth.to_csv(out / "ground_truth.csv", index=False)
    pd.DataFrame(COUNTERPARTIES, columns=["counterparty_id", "counterparty_name", "region",
                                          "currency"]).to_csv(out / "ref_counterparty.csv", index=False)
    pd.DataFrame(CURRENCIES, columns=["currency", "usd_rate", "decimals"]).to_csv(
        out / "ref_currency.csv", index=False)
    pd.DataFrame(TEAMS, columns=["ops_team_id", "team_name", "region"]).to_csv(
        out / "ref_ops_team.csv", index=False)

    print(f"ledger rows:    {len(ledger):,}")
    print(f"statement rows: {len(stmt):,}")
    print(truth["expected_outcome"].value_counts().to_string())


if __name__ == "__main__":
    main()
