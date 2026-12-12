"""
Scores the engine against the planted ground truth, record by record.

The engine never sees data/ground_truth.csv. These tests do, and they fail if
any planted break is missed, mis-typed, or if a clean payment is flagged.
"""
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import reconcile as rc  # noqa: E402


@pytest.fixture(scope="module")
def run():
    d = rc.load_inputs(ROOT / "data")
    res = rc.enrich(rc.reconcile(d), d, pd.Timestamp("2026-12-01"))
    truth = pd.read_csv(ROOT / "data" / "ground_truth.csv")
    return d, res, truth


def _actual(res: pd.DataFrame) -> pd.Series:
    outcome = res["break_type"].fillna("MATCHED")
    by_txn = pd.Series(outcome.values, index=res["txn_id"])[res["txn_id"].notna().values]
    stmt_only = res[res["txn_id"].isna()]
    by_stl = pd.Series(stmt_only["break_type"].values, index=stmt_only["stmt_line_id"])
    return pd.concat([by_txn, by_stl])


def test_every_record_gets_the_planted_outcome(run):
    _, res, truth = run
    actual = _actual(res)
    expected = truth.set_index("record_id")["expected_outcome"]
    assert set(actual.index) == set(expected.index)
    wrong = expected[expected != actual.reindex(expected.index)]
    assert wrong.empty, f"{len(wrong)} records misclassified:\n{wrong.head(10)}"


def test_no_clean_payment_is_flagged(run):
    _, res, truth = run
    clean = set(truth.loc[truth["expected_outcome"] == "MATCHED", "record_id"])
    flagged = res[(res["match_status"] == "BREAK") & res["txn_id"].isin(clean)]
    assert flagged.empty


def test_reference_formatting_is_resolved_not_raised(run):
    _, res, truth = run
    ids = truth.loc[truth["scenario"] == "REF_FORMAT", "record_id"]
    rules = res.set_index("txn_id").loc[ids, "match_rule"]
    assert (rules == "R2_NORMALISED_REF").all()


def test_fee_and_keying_errors_are_told_apart(run):
    _, res, truth = run
    by_txn = res.set_index("txn_id")["likely_cause"]
    fee = by_txn.loc[truth.loc[truth["scenario"] == "AMOUNT_FEE", "record_id"]]
    keyed = by_txn.loc[truth.loc[truth["scenario"] == "AMOUNT_KEYING", "record_id"]]
    assert fee.str.contains("fee").all()
    assert keyed.str.contains("transposed").mean() > 0.95


def test_controls_all_pass(run):
    d, res, _ = run
    checks = rc.input_checks(d) + rc.output_checks(res, d)
    assert all(c["passed"] for c in checks), [c for c in checks if not c["passed"]]


def test_transposition_check():
    assert rc._is_transposition(15840.0, 18540.0)
    assert not rc._is_transposition(15840.0, 15815.0)
    assert not rc._is_transposition(15840.0, 15840.0)
