"""
Build the Excel exception report from the reconciliation database.

Reads output/recon.db through the named queries in sql/analysis.sql and writes
output/exception_report.xlsx. Summary figures are Excel formulas over the
Breaks sheet, so they update when an analyst changes a break's Status.

Usage:
    python src/build_report.py
"""
from __future__ import annotations

import argparse
import re
import sqlite3
from pathlib import Path

import pandas as pd
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

ROOT = Path(__file__).resolve().parents[1]

NAVY, GREY, PALE, INPUT = "1F3864", "595959", "F2F2F2", "FFF2CC"
FONT = "Arial"
F_BODY = Font(name=FONT, size=10)
F_BOLD = Font(name=FONT, size=10, bold=True)
F_HEAD = Font(name=FONT, size=10, bold=True, color="FFFFFF")
F_TITLE = Font(name=FONT, size=16, bold=True, color=NAVY)
F_SECTION = Font(name=FONT, size=12, bold=True, color=NAVY)
F_NOTE = Font(name=FONT, size=9, italic=True, color=GREY)
FILL_HEAD = PatternFill("solid", fgColor=NAVY)
FILL_PALE = PatternFill("solid", fgColor=PALE)
FILL_INPUT = PatternFill("solid", fgColor=INPUT)
LINE = Side(style="thin", color="BFBFBF")
BOX = Border(left=LINE, right=LINE, top=LINE, bottom=LINE)
WRAP = Alignment(wrap_text=True, vertical="top")

BREAK_TYPES = ["AMOUNT_MISMATCH", "TIMING_DIFFERENCE", "MISSING_IN_STATEMENT", "MISSING_IN_LEDGER",
               "DUPLICATE_IN_LEDGER", "DUPLICATE_IN_STATEMENT", "REFERENCE_MISMATCH"]
BUCKETS = ["0-2 days", "3-7 days", "8-30 days", "31+ days"]
PRIORITIES = ["High", "Medium", "Low"]
STATUSES = ["Open", "Investigating", "Resolved"]


def load_queries() -> dict[str, str]:
    text = (ROOT / "sql" / "analysis.sql").read_text()
    parts = re.split(r"^-- name:\s*(\w+)\s*$", text, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


def header(ws, row: int, labels: list[str], col: int = 1) -> None:
    for i, label in enumerate(labels):
        c = ws.cell(row=row, column=col + i, value=label)
        c.font, c.fill, c.border = F_HEAD, FILL_HEAD, BOX
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def body(ws, row: int, col: int, value, fmt: str | None = None, bold: bool = False):
    c = ws.cell(row=row, column=col, value=value)
    c.font, c.border = (F_BOLD if bold else F_BODY), BOX
    if fmt:
        c.number_format = fmt
    return c


def widths(ws, sizes: list[float]) -> None:
    for i, w in enumerate(sizes, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w


# ------------------------------------------------------------------ Breaks
BREAK_COLS = [
    # header, source column, width, number format
    ("Priority", "priority", 9, None),
    ("Break type", "break_type", 24, None),
    ("Likely cause", "likely_cause", 52, None),
    ("Counterparty", "counterparty_name", 22, None),
    ("Ccy", "currency", 6, None),
    ("Dir", "direction", 6, None),
    ("Ledger ref", "ledger_ref", 21, None),
    ("Statement ref", "statement_ref", 21, None),
    ("Ledger amount", "ledger_amount", 17, "#,##0.00"),
    ("Statement amount", "statement_amount", 17, "#,##0.00"),
    ("Amount diff", "amount_diff", 14, "#,##0.00;[Red]-#,##0.00"),
    ("Ledger value date", "ledger_value_date", 13, "yyyy-mm-dd"),
    ("Statement value date", "statement_value_date", 13, "yyyy-mm-dd"),
    ("Date diff (days)", "value_date_diff", 9, "0"),
    ("USD at risk", "usd_at_risk", 15, "#,##0"),
    ("Age (days)", "age_days", 8, "0"),
    ("Age bucket", "age_bucket", 11, None),
    ("Owner team", "owner_team", 24, None),
    ("Txn ID", "txn_id", 12, None),
    ("Statement line ID", "stmt_line_id", 13, None),
    ("Match rule", "match_rule", 20, None),
    ("Status", None, 14, None),
]


def sheet_breaks(wb: Workbook, con: sqlite3.Connection) -> dict[str, str]:
    df = pd.read_sql("SELECT * FROM v_open_breaks", con,
                     parse_dates=["ledger_value_date", "statement_value_date"])
    df["p"] = df["priority"].map({p: i for i, p in enumerate(PRIORITIES)})
    df = df.sort_values(["p", "usd_at_risk", "age_days"], ascending=[True, False, False])

    ws = wb.create_sheet("Breaks")
    header(ws, 1, [c[0] for c in BREAK_COLS])
    ws.row_dimensions[1].height = 30
    for r, rec in enumerate(df.to_dict("records"), start=2):
        for c, (_, src, _, fmt) in enumerate(BREAK_COLS, start=1):
            if src is None:
                cell = ws.cell(row=r, column=c, value="Open")
                cell.fill = FILL_INPUT
            else:
                v = rec[src]
                if pd.isna(v) or v == "":
                    v = None
                elif isinstance(v, pd.Timestamp):
                    v = v.to_pydatetime()
                cell = ws.cell(row=r, column=c, value=v)
                if fmt:
                    cell.number_format = fmt
            cell.font = F_BODY
    last = len(df) + 1
    widths(ws, [c[2] for c in BREAK_COLS])
    ws.freeze_panes = "D2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(BREAK_COLS))}{last}"

    status_col = get_column_letter(len(BREAK_COLS))
    dv = DataValidation(type="list", formula1='"' + ",".join(STATUSES) + '"', allow_blank=False)
    dv.error, dv.errorTitle = "Pick Open, Investigating or Resolved.", "Status"
    ws.add_data_validation(dv)
    dv.add(f"{status_col}2:{status_col}{last}")
    for label, colour in (("High", "F8CBAD"), ("Medium", "FFE699")):
        ws.conditional_formatting.add(
            f"A2:A{last}", CellIsRule(operator="equal", formula=[f'"{label}"'],
                                      fill=PatternFill("solid", bgColor=colour)))

    def rng(title: str) -> str:
        col = get_column_letter([c[0] for c in BREAK_COLS].index(title) + 1)
        return f"Breaks!${col}$2:${col}${last}"

    return {k: rng(v) for k, v in {
        "priority": "Priority", "type": "Break type", "risk": "USD at risk",
        "bucket": "Age bucket", "team": "Owner team", "txn": "Txn ID", "status": "Status"}.items()}


# ----------------------------------------------------------------- Summary
def sheet_summary(ws, con, q: dict[str, str], rg: dict[str, str]) -> None:
    run = pd.read_sql("SELECT * FROM recon_run", con).iloc[0]
    ws.title = "Summary"
    ws.sheet_view.showGridLines = False
    widths(ws, [34, 16, 14, 16, 14, 14, 14, 4, 12, 12, 12, 12, 12, 12])

    ws["A1"] = "Payment Reconciliation: Exception Report"
    ws["A1"].font = F_TITLE
    ws["A2"] = (f"Run {run.run_id}   |   As of {run.as_of_date}   |   "
                "Synthetic data for a fictional bank. No real customer or bank data.")
    ws["A2"].font = F_NOTE

    # Headline
    ws["A4"], ws["A4"].font = "Headline", F_SECTION
    header(ws, 5, ["Measure", "Value", "", "How it is calculated"])
    ws.merge_cells("B5:C5")
    ws.merge_cells("D5:G5")
    kpis = [
        ("Ledger transactions", int(run.ledger_rows), "#,##0",
         "Rows loaded from the internal ledger (recon_run table)"),
        ("Statement lines", int(run.statement_rows), "#,##0",
         "Rows loaded from counterparty statements (recon_run table)"),
        ("Total breaks", f"=ROWS({rg['type']})", "#,##0", "Rows on the Breaks sheet"),
        ("Auto-match rate", f'=(B6-COUNTIF({rg["txn"]},"?*"))/B6', "0.00%",
         "Ledger transactions matched without manual work"),
        ("USD at risk", f"=SUM({rg['risk']})", "$#,##0",
         "Money in question across all breaks (timing differences count as 0)"),
        ("High priority, still open",
         f'=COUNTIFS({rg["priority"]},"High",{rg["status"]},"<>Resolved")', "#,##0",
         "Updates as Status changes on the Breaks sheet"),
        ("Breaks resolved", f'=COUNTIF({rg["status"]},"Resolved")/B8', "0.0%",
         "Share of breaks marked Resolved"),
        ("Control checks passed", '=COUNTIF(Controls!$F$5:$F$20,"PASS")&" of "&COUNTA(Controls!$F$5:$F$20)',
         None, "Input and output controls (Controls sheet)"),
    ]
    for i, (label, value, fmt, note) in enumerate(kpis):
        r = 6 + i
        body(ws, r, 1, label)
        c = body(ws, r, 2, value, fmt, bold=True)
        c.alignment = Alignment(horizontal="right", indent=1)
        ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=3)
        body(ws, r, 3, None)
        n = body(ws, r, 4, note)
        n.font, n.alignment = F_NOTE, Alignment(indent=1)
        ws.merge_cells(start_row=r, start_column=4, end_row=r, end_column=7)
        for col in (5, 6, 7):
            ws.cell(row=r, column=col).border = BOX

    # Key findings
    r = 15
    ws.cell(row=r, column=1, value="Key findings").font = F_SECTION
    for i, text in enumerate(findings(con, q)):
        row = r + 1 + i
        c = ws.cell(row=row, column=1, value=f"{i + 1}.  {text}")
        c.font, c.alignment, c.fill = F_BODY, WRAP, FILL_PALE
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=7)
        ws.row_dimensions[row].height = 30

    # Breaks by type
    r = 21
    ws.cell(row=r, column=1, value="Breaks by type").font = F_SECTION
    header(ws, r + 1, ["Break type", "Breaks", "% of breaks", "USD at risk", "High priority",
                       "Not resolved"])
    first = r + 2
    for i, bt in enumerate(BREAK_TYPES):
        row = first + i
        body(ws, row, 1, bt)
        body(ws, row, 2, f'=COUNTIF({rg["type"]},$A{row})', "#,##0")
        body(ws, row, 3, f"=IF($B${first + len(BREAK_TYPES)}=0,0,B{row}/$B${first + len(BREAK_TYPES)})", "0.0%")
        body(ws, row, 4, f'=SUMIF({rg["type"]},$A{row},{rg["risk"]})', "$#,##0")
        body(ws, row, 5, f'=COUNTIFS({rg["type"]},$A{row},{rg["priority"]},"High")', "#,##0")
        body(ws, row, 6, f'=COUNTIFS({rg["type"]},$A{row},{rg["status"]},"<>Resolved")', "#,##0")
    tot = first + len(BREAK_TYPES)
    body(ws, tot, 1, "Total", bold=True)
    for col, fmt in ((2, "#,##0"), (4, "$#,##0"), (5, "#,##0"), (6, "#,##0")):
        L = get_column_letter(col)
        body(ws, tot, col, f"=SUM({L}{first}:{L}{tot - 1})", fmt, bold=True)
    body(ws, tot, 3, f"=SUM(C{first}:C{tot - 1})", "0.0%", bold=True)
    type_rows = (first, tot - 1)

    # Ageing by team
    r = tot + 2
    ws.cell(row=r, column=1, value="Open breaks by owner team and age").font = F_SECTION
    header(ws, r + 1, ["Owner team"] + BUCKETS + ["Total", "USD at risk"])
    teams = pd.read_sql("SELECT team_name FROM ref_ops_team ORDER BY ops_team_id", con)["team_name"]
    first = r + 2
    for i, team in enumerate(teams):
        row = first + i
        body(ws, row, 1, team)
        for j, b in enumerate(BUCKETS):
            body(ws, row, 2 + j,
                 f'=COUNTIFS({rg["team"]},$A{row},{rg["bucket"]},"{b}",{rg["status"]},"<>Resolved")',
                 "#,##0")
        body(ws, row, 6, f"=SUM(B{row}:E{row})", "#,##0", bold=True)
        body(ws, row, 7, f'=SUMIFS({rg["risk"]},{rg["team"]},$A{row},{rg["status"]},"<>Resolved")',
             "$#,##0")
    tot2 = first + len(teams)
    body(ws, tot2, 1, "Total", bold=True)
    for col in range(2, 8):
        L = get_column_letter(col)
        body(ws, tot2, col, f"=SUM({L}{first}:{L}{tot2 - 1})", "$#,##0" if col == 7 else "#,##0",
             bold=True)

    # Priority
    r = tot2 + 2
    ws.cell(row=r, column=1, value="Breaks by priority").font = F_SECTION
    header(ws, r + 1, ["Priority", "Breaks", "% of breaks", "USD at risk"])
    first = r + 2
    for i, p in enumerate(PRIORITIES):
        row = first + i
        body(ws, row, 1, p)
        body(ws, row, 2, f'=COUNTIF({rg["priority"]},$A{row})', "#,##0")
        body(ws, row, 3, f"=IF($B$8=0,0,B{row}/$B$8)", "0.0%")
        body(ws, row, 4, f'=SUMIF({rg["priority"]},$A{row},{rg["risk"]})', "$#,##0")

    # Legend
    r = first + len(PRIORITIES) + 1
    ws.cell(row=r, column=1, value="How to use this workbook").font = F_SECTION
    notes = [
        "Breaks sheet: one row per exception, sorted by priority then money at risk. Filter by owner team to get a work queue.",
        "The yellow Status column on Breaks is the only column to edit. Choose Open, Investigating or Resolved from the dropdown.",
        "The tables on this sheet are formulas over Breaks, so the counts update as Status changes. Key findings are text written at run time.",
        "Root cause, Controls and Method sheets hold values taken from the database at run time; rerun the pipeline to refresh them.",
    ]
    for i, text in enumerate(notes):
        c = ws.cell(row=r + 1 + i, column=1, value=text)
        c.font = F_BODY
    ws.cell(row=r + 2, column=1).fill = FILL_INPUT

    # Chart
    chart = BarChart()
    chart.type, chart.style = "bar", 10
    chart.title = "Breaks by type"
    chart.add_data(Reference(ws, min_col=2, min_row=type_rows[0] - 1, max_row=type_rows[1]),
                   titles_from_data=True)
    chart.set_categories(Reference(ws, min_col=1, min_row=type_rows[0], max_row=type_rows[1]))
    chart.legend = None
    chart.roundedCorners = False
    chart.title.overlay = False
    chart.x_axis.delete = False
    chart.y_axis.delete = False
    chart.x_axis.scaling.orientation = "maxMin"
    chart.y_axis.majorGridlines = None
    chart.height, chart.width = 8.5, 15.5
    ws.add_chart(chart, "I4")


def findings(con, q: dict[str, str]) -> list[str]:
    head = pd.read_sql(q["headline"], con).iloc[0]
    types = pd.read_sql(q["breaks_by_type"], con).set_index("break_type")
    rules = pd.read_sql(q["match_rules"], con).set_index("match_rule")["records"]
    fee = pd.read_sql(q["amount_mismatch_drilldown"], con).iloc[0]
    cut = pd.read_sql(q["timing_vs_cutoff"], con)
    worst = cut.sort_values("timing_rate_pct", ascending=False).iloc[0]
    base = cut[(cut["region"] == worst["region"]) & (cut["booked"] != worst["booked"])].iloc[0]
    breaks = int(head["breaks"])

    saved = int(rules.get("R2_NORMALISED_REF", 0) + rules.get("R3_AMOUNT_TOLERANCE", 0))
    dups = types.loc[["DUPLICATE_IN_LEDGER", "DUPLICATE_IN_STATEMENT"]]
    missing = types.loc[["MISSING_IN_STATEMENT", "MISSING_IN_LEDGER"]]
    noise = int(fee["amount_breaks"] + worst["timing_breaks"])
    return [
        f"{int(fee['amount_breaks'])} of {int(types.loc['AMOUNT_MISMATCH', 'breaks'])} amount mismatches "
        f"are outgoing payments through {fee['counterparty_name']}, short by about "
        f"{fee['currency']} {fee['avg_diff_local_ccy']:.0f} each ({fee['mismatch_rate_pct']:.0f}% of that flow). This "
        f"looks like a fee taken from principal. It is {fee['amount_breaks'] / breaks:.0%} of all "
        f"breaks but only ${fee['usd_at_risk']:,.0f} at risk, so it is one conversation, not "
        f"{int(fee['amount_breaks'])} investigations.",
        f"{worst['region']} payments booked {worst['booked'].lower()} settle on a later value date "
        f"{worst['timing_rate_pct']:.0f}% of the time, against {base['timing_rate_pct']:.1f}% "
        f"otherwise. That is {int(worst['timing_breaks'])} breaks "
        f"({worst['timing_breaks'] / breaks:.0%} of the total) with no money at risk. Value-dating "
        "late bookings to the next business day would remove them.",
        f"Those two causes are {noise / breaks:.0%} of break volume and almost none of the value. "
        f"The money is in {int(dups['breaks'].sum())} duplicates (${dups['usd_at_risk'].sum() / 1e6:.1f}M) "
        f"and {int(missing['breaks'].sum())} one-sided items (${missing['usd_at_risk'].sum() / 1e6:.1f}M). "
        "Work the queue by money at risk, not by count.",
        f"Cleaning reference formats and allowing a 0.01 rounding tolerance auto-matched {saved:,} "
        f"payments that an exact match would have raised as breaks: {saved / (saved + breaks):.0%} "
        "fewer exceptions for the team to work.",
    ]


# ------------------------------------------------------- Root cause sheet
def table(ws, top: int, df: pd.DataFrame, formats: dict[str, str],
          span: dict[str, int] | None = None) -> int:
    """Write a query result as a table. `span` merges a wide text column over several cells."""
    span = span or {}
    start, col = {}, 1
    for name in df.columns:
        start[name] = col
        col += span.get(name, 1)
    rows = [[c.replace("_", " ").capitalize() for c in df.columns]] + df.values.tolist()
    for i, rec in enumerate(rows):
        r = top + i
        for name, v in zip(df.columns, rec):
            v = None if pd.isna(v) else (v.item() if hasattr(v, "item") else v)
            c0, n = start[name], span.get(name, 1)
            if i == 0:
                header(ws, r, [v] + [None] * (n - 1), col=c0)
            else:
                body(ws, r, c0, v, formats.get(name))
                for extra in range(1, n):
                    ws.cell(row=r, column=c0 + extra).border = BOX
            if n > 1:
                ws.merge_cells(start_row=r, start_column=c0, end_row=r, end_column=c0 + n - 1)
    ws.row_dimensions[top].height = 30
    return top + len(df) + 1


def sheet_root_cause(wb, con, q) -> None:
    ws = wb.create_sheet("Root cause")
    ws.sheet_view.showGridLines = False
    widths(ws, [27, 26, 12, 12, 12, 16, 17, 18, 14])
    ws["A1"], ws["A1"].font = "Root cause analysis", F_TITLE
    ws["A2"] = "Values from the named queries in sql/analysis.sql, taken at run time."
    ws["A2"].font = F_NOTE
    money, pct = "#,##0", '0.00"%"'
    sections = [
        ("1. Break rate by counterparty  (query: counterparty_ranking)", "counterparty_ranking",
         {"txns": money, "breaks": money, "break_rate_pct": pct, "times_overall_rate": '0.00"x"'},
         None),
        ("2. Amount mismatches by counterparty and direction  (query: amount_mismatch_drilldown)",
         "amount_mismatch_drilldown",
         {"txns": money, "amount_breaks": money, "mismatch_rate_pct": pct,
          "avg_diff_local_ccy": "#,##0.00;[Red]-#,##0.00", "usd_at_risk": "$#,##0"}, None),
        ("3. Timing differences against the 17:00 booking cut-off  (query: timing_vs_cutoff)",
         "timing_vs_cutoff", {"txns": money, "timing_breaks": money, "timing_rate_pct": pct}, None),
        ("4. Likely cause assigned by the engine  (query: likely_causes)", "likely_causes",
         {"breaks": money, "usd_at_risk": "$#,##0"}, {"likely_cause": 4}),
        ("5. Breaks by week of value date  (query: weekly_trend)", "weekly_trend",
         {"txns": money, "breaks": money, "break_rate_pct": pct, "change_vs_prior_week": "+0;-0;0"}, None),
    ]
    r = 4
    for title, name, fmts, span in sections:
        ws.cell(row=r, column=1, value=title).font = F_SECTION
        r = table(ws, r + 1, pd.read_sql(q[name], con), fmts, span) + 1
    ws.cell(row=r, column=1,
            value="Note on section 5: the last two weeks are high because recent payments are "
                  "still in transit and have not reached the statement yet.").font = F_NOTE


# ---------------------------------------------------------------- Controls
def sheet_controls(wb, con, q) -> None:
    ws = wb.create_sheet("Controls")
    ws.sheet_view.showGridLines = False
    widths(ws, [15, 15, 70, 12, 12, 10])
    ws["A1"], ws["A1"].font = "Control checks and audit trail", F_TITLE
    ws["A2"] = "Every source record must be accounted for exactly once before the report is released."
    ws["A2"].font = F_NOTE
    df = pd.read_sql(q["controls"], con)
    header(ws, 4, ["Check", "Stage", "Description", "Expected", "Actual", "Result"])
    for i, rec in enumerate(df.itertuples(index=False), start=5):
        for j, v in enumerate(rec, start=1):
            c = body(ws, i, j, v)
            if j in (4, 5):
                c.alignment = Alignment(horizontal="right")
        ws.cell(row=i, column=6).font = Font(
            name=FONT, size=10, bold=True, color="00803C" if rec[-1] == "PASS" else "C00000")
    r = 5 + len(df) + 1
    ws.cell(row=r, column=1, value="Run audit trail").font = F_SECTION
    run = pd.read_sql("SELECT * FROM recon_run", con).iloc[0]
    labels = {
        "run_id": "Run ID", "run_ts_utc": "Run time (UTC)", "as_of_date": "As-of date",
        "engine_version": "Engine version", "amount_tolerance": "Amount tolerance (local ccy)",
        "ledger_sha256": "Ledger file SHA-256", "statement_sha256": "Statement file SHA-256",
        "ledger_rows": "Ledger rows", "statement_rows": "Statement rows",
        "matched_ledger": "Ledger transactions matched", "break_count": "Breaks raised",
    }
    for i, (k, label) in enumerate(labels.items(), start=r + 1):
        body(ws, i, 1, label)
        ws.merge_cells(start_row=i, start_column=1, end_row=i, end_column=2)
        ws.cell(row=i, column=2).border = BOX
        v = run[k]
        c = body(ws, i, 3, v.item() if hasattr(v, "item") else v)
        c.alignment = Alignment(horizontal="left")


# ------------------------------------------------------------------ Method
def sheet_method(wb) -> None:
    ws = wb.create_sheet("Method")
    ws.sheet_view.showGridLines = False
    widths(ws, [38, 100])
    ws["A1"], ws["A1"].font = "Method and assumptions", F_TITLE
    blocks = [
        ("Matching rules (applied in order)", [
            ("Duplicate check", "Same reference booked more than once for a counterparty. The earliest booking is treated as genuine; later ones are raised as breaks and excluded from matching."),
            ("R1_EXACT", "Reference, amount and value date all agree."),
            ("R2_NORMALISED_REF", "As R1 after upper-casing the reference and removing spaces and punctuation."),
            ("R3_AMOUNT_TOLERANCE", "Reference and value date agree; amount differs by no more than 0.01 in local currency (rounding)."),
            ("R4_ATTRIBUTE_MATCH", "No usable reference. Paired only when counterparty, currency, direction and amount agree, value dates are within 3 days, and the candidate is unique on both sides. Raised as a break for manual confirmation, never auto-matched."),
        ]),
        ("Break types", [
            ("AMOUNT_MISMATCH", "Reference pairs, amounts differ by more than the tolerance."),
            ("TIMING_DIFFERENCE", "Reference and amount agree, value dates differ."),
            ("MISSING_IN_STATEMENT", "Booked in the ledger, not on any statement."),
            ("MISSING_IN_LEDGER", "On a statement, not booked in the ledger."),
            ("DUPLICATE_IN_LEDGER / _STATEMENT", "Same payment recorded twice on one side."),
            ("REFERENCE_MISMATCH", "Probable pair found by rule R4; reference missing or altered."),
        ]),
        ("Priority", [
            ("High", "USD at risk of 100,000 or more, or 10,000 or more and older than 30 days."),
            ("Medium", "USD at risk of 10,000 or more, or 1,000 or more and older than 7 days."),
            ("Low", "Everything else, including all timing differences."),
        ]),
        ("Assumptions", [
            ("Data", "Synthetic. Generated by src/generate_data.py with a fixed seed for a fictional bank and fictional counterparties. Breaks were planted on purpose."),
            ("USD at risk", "Amount mismatch: the difference. Timing difference: zero. All other breaks: the full payment amount."),
            ("FX rates", "Static illustrative rates in data/ref_currency.csv, used only to rank breaks by size. Not market rates."),
            ("Age", "As-of date minus value date, in calendar days."),
            ("Cut-off", "17:00 booking time, used only to label the likely cause of timing differences."),
        ]),
    ]
    r = 3
    for title, rows in blocks:
        ws.cell(row=r, column=1, value=title).font = F_SECTION
        for k, v in rows:
            r += 1
            a = body(ws, r, 1, k, bold=True)
            b = body(ws, r, 2, v)
            a.alignment = b.alignment = WRAP
            ws.row_dimensions[r].height = 15 * (1 + len(v) // 105)
        r += 2


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "output" / "recon.db"))
    ap.add_argument("--out", default=str(ROOT / "output" / "exception_report.xlsx"))
    args = ap.parse_args()

    con = sqlite3.connect(args.db)
    q = load_queries()
    wb = Workbook()
    summary = wb.active
    ranges = sheet_breaks(wb, con)
    sheet_summary(summary, con, q, ranges)
    sheet_root_cause(wb, con, q)
    sheet_controls(wb, con, q)
    sheet_method(wb)
    wb.save(args.out)
    con.close()
    print(f"wrote {args.out}")
    for line in findings(sqlite3.connect(args.db), q):
        print(" -", line)


if __name__ == "__main__":
    main()
