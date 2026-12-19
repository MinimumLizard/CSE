"""Fixes from the December 2026 review: each test reproduces a problem found in the real data
(the numbers in the docstrings are the real cases) and checks the fix."""
import pandas as pd
import pytest

from cse import fundamentals as f
from cse import record
from cse.corpactions import effective
from cse.estimates import build_tris
from cse.returns import total_returns


# --- rights / scrip still waiting for review must not enter returns as a crash ---------------------------

def _closes():
    return pd.Series({"2025-12-03": 10.0, "2025-12-04": 10.0, "2025-12-05": 3.0, "2025-12-08": 3.3})


def test_unconfirmed_rights_drop_is_masked_not_counted_as_a_loss():
    """DOCK closed 70 % lower on its rights ex-date (5 Dec 2025) while the rights row waited for review."""
    df = total_returns(_closes(), [], masked=["2025-12-05"])
    assert df.loc["2025-12-05", "ret"] == 0.0
    assert "masked" in df.loc["2025-12-05", "events"]
    assert df.loc["2025-12-08", "ret"] == pytest.approx(0.1)           # later days are untouched
    assert total_returns(_closes(), [])["ret"]["2025-12-05"] == pytest.approx(-0.7)   # the old behaviour


def test_masked_date_on_a_non_trading_day_lands_on_the_next_trade():
    df = total_returns(_closes(), [], masked=["2025-12-04T00:00"[:10]])
    assert df.loc["2025-12-04", "ret"] == 0.0


def test_a_confirmed_action_is_applied_even_if_a_pending_row_shares_its_date():
    rights = {"symbol": "X", "type": "rights", "ex_date": "2025-12-05", "ratio_new": 7, "ratio_held": 3,
              "subscription_price": 0.0}
    df = total_returns(_closes(), [rights], masked=["2025-12-05"])
    assert df.loc["2025-12-05", "ret"] == pytest.approx(3.0 / 3.0 - 1)  # TERP = 3 × 10 / 10 = 3


def test_build_tris_masks_only_dated_pending_share_events():
    prices = pd.DataFrame({"date": list(_closes().index), "symbol": "X.N0000", "close": list(_closes().values)})
    pending = [{"symbol": "X.N0000", "type": "rights", "ex_date": "2025-12-05"},
               {"symbol": "X.N0000", "type": "cash_dividend", "ex_date": "2025-12-08"},   # not a share event
               {"symbol": "X.N0000", "type": "scrip", "ex_date": ""}]                      # undated: can't place
    t = build_tris(prices, [], ["X.N0000"], 0.0, False, pending)["X.N0000"]
    assert t.loc["2025-12-05", "ret"] == 0.0 and t.loc["2025-12-08", "ret"] == pytest.approx(0.1)


# --- a restated dividend is one dividend -----------------------------------------------------------------

def _div(aid, ex, amt):
    return {"id": f"{aid}:HARI.N0000", "symbol": "HARI.N0000", "type": "cash_dividend", "ex_date": ex,
            "amount_per_share": str(amt), "ratio_new": "", "ratio_held": "", "factor": "", "subscription_price": "",
            "status": "confirmed", "note": "", "source_url": ""}


def test_further_announcement_moving_the_ex_date_is_not_a_second_dividend():
    """HARI: Rs 73 ex 23 Sep 2026 (38259), restated as Rs 73 ex 24 Sep (38788)."""
    eff = effective([_div(38259, "2026-09-23", 73), _div(38788, "2026-09-24", 73), _div(32343, "2025-09-08", 40)],
                    ({}, set()))
    assert sorted(r["id"] for r in eff) == ["32343:HARI.N0000", "38788:HARI.N0000"]


def test_two_different_dividends_close_together_are_both_kept():
    eff = effective([_div(1, "2026-09-01", 5), _div(2, "2026-09-20", 3)], ({}, set()))
    assert len(eff) == 2


# --- trailing dividends on today's share count -------------------------------------------------------------

def test_dividend_before_a_split_is_divided_by_the_split(tmp_path):
    """CDB paid Rs 7.50 before a 10-for-1 sub-division and Rs 1 after: Rs 1.75 on today's shares, not 8.50."""
    (tmp_path / "data" / "history").mkdir(parents=True)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "corporate_actions_review.yaml").write_text("confirm: {}\nreject: []\n")
    cols = ["id", "symbol", "type", "ex_date", "amount_per_share", "ratio_new", "ratio_held", "factor",
            "subscription_price", "status", "note", "source_url"]
    rows = [["1:CDB.N0000", "CDB.N0000", "cash_dividend", "2026-03-02", "7.5", "", "", "", "", "confirmed", "", ""],
            ["2:CDB.N0000", "CDB.N0000", "subdivision", "2026-06-01", "", "9", "1", "10", "", "confirmed", "", ""],
            ["3:CDB.N0000", "CDB.N0000", "cash_dividend", "2026-09-01", "1", "", "", "", "", "confirmed", "", ""]]
    (tmp_path / "data" / "history" / "corporate_actions.csv").write_text(
        ",".join(cols) + "\n" + "\n".join(",".join(r) for r in rows) + "\n")
    assert f.dividends_ttm(tmp_path, "2026-12-17")["CDB.N0000"] == pytest.approx(1.75)


# --- year-to-date EPS columns labelled 'quarter', and the reverse ------------------------------------------

def _row(period, eps, cls, profit, line):
    return {"period_date": period, "eps_status": "verified", "eps": eps, "eps_class": cls, "profit": profit,
            "eps_line": line}


def test_ytd_columns_labelled_quarter_are_not_summed_as_quarters():
    """NDB (31 Dec year end), real EPS lines: 4.06 / 11.19 / 17.84 are 3, 6 and 9 months. Summing them as
    quarters gave a trailing profit of Rs 25.3 bn and a P/E of 1.9; the true figure is about Rs 11.2 bn."""
    rows = [
        _row("2025-03-31", 4.52, "quarter", 1.92e9, "Basic earnings per share (in LKR)  4.52  2.30"),
        _row("2025-06-30", 9.93, "quarter", 4.224884e9, "Basic earnings per share (in LKR)  9.93  7.55  32  5.41  5.86"),
        _row("2025-09-30", 17.63, "quarter", 7.507735e9, "Basic earnings per share (in LKR)  17.63  10.68  65  7.71  3.13"),
        _row("2025-12-31", 25.9, "quarter", 11.03984e9, "Basic earnings per share (in LKR)  25.90  21.25  22  8.29  10.57"),
        _row("2026-03-31", 4.06, "quarter", 1.754881e9, "Basic earnings per share (in LKR)  4.06  0.09  3.71  0.35"),
        _row("2026-06-30", 11.19, "quarter", 4.834272e9, "Basic earnings per share (in LKR)  11.19  4.46  6.97  4.37"),
        _row("2026-09-30", 17.84, "quarter", 7.711356e9, "Basic earnings per share (in LKR)  17.84  11.78  6.68  7.33"),
    ]
    profit, to, _ = f.ttm(rows, "2")
    assert to == "2026-09-30"
    assert profit == pytest.approx(11.039840e9 - 7.507735e9 + 7.711356e9, rel=1e-9)


def test_quarter_column_labelled_ytd_is_read_as_a_quarter():
    """LITE (31 Mar year end): the Mar 2026 line '1.22 0.62 4.85 2.53' follows a 9-month EPS of 3.63, so 1.22 is
    the quarter (3.63 + 1.22 = 4.85), whatever the header above it says."""
    rows = [
        _row("2025-06-30", 0.95, "quarter", 63.2e6, "Earnings Per Share ( Rs.)  0.95  0.29"),
        _row("2025-09-30", 1.48, "quarter", 97.9e6, "Earnings Per Share ( Rs.)  1.48  0.50  2.43  0.79"),
        _row("2025-12-31", 1.20, "quarter", 79.2e6, "Earnings Per Share (Rs.)  1.20  1.12  3.63  1.90"),
        _row("2026-03-31", 1.22, "ytd", 81.0e6, "Earnings Per Share (Rs.)  1.22  0.62  4.85  2.53"),
        _row("2026-06-30", 1.07, "quarter", 71.0e6, "Earnings Per Share (Rs.)  1.07  0.95"),
        _row("2026-09-30", 0.80, "quarter", 52.7e6, "Earnings Per Share (Rs.)  0.80  1.48  1.87  2.43"),
    ]
    profit, _, _ = f.ttm(rows, "1")
    assert profit == pytest.approx((79.2 + 81.0 + 71.0 + 52.7) * 1e6)


@pytest.mark.parametrize("eps, prev, line, kind", [
    (17.84, 11.19, "Basic EPS  17.84  11.78  6.68  7.33", "ytd"),
    (1.22, 3.63, "Earnings Per Share (Rs.)  1.22  0.62  4.85  2.53", "quarter"),
    (1.48, 0.95, "Earnings Per Share ( Rs.)  1.48  0.50  2.43  0.79", None),   # both appear (0.50 is last year's quarter): the header decides
    (0.53, 0.55, "Basic EPS  0.53  0.01", None),                                      # too close to zero to judge
    (5.0, 2.0, "Basic EPS  5.00", None),                                               # nothing else on the line
])
def test_column_kind(eps, prev, line, kind):
    assert f.column_kind(eps, prev, line) == kind


# --- the quarterly rebalance is not skipped when the month's first session is missed ----------------------

def test_rebalance_runs_on_the_first_lab_run_of_the_month():
    sessions = ["2026-12-31", "2027-01-02", "2027-01-05", "2027-01-06"]
    assert record.is_scheduled("2027-01-05", sessions, [1, 4, 7, 10], done={"2026-10"})
    assert not record.is_scheduled("2027-01-06", sessions, [1, 4, 7, 10], done={"2026-10", "2027-01"})
    assert not record.is_scheduled("2027-02-01", sessions, [1, 4, 7, 10], done=set())
    assert not record.is_scheduled("2026-10-20", sessions, [1, 4, 7, 10], done={"2026-10"})   # month of inception


def test_rebalanced_months_reads_inception_and_completed_rebalances(tmp_path):
    rp = record.RecordPaths(tmp_path)
    rp.dir.mkdir()
    rp.nav.write_text("date,series,portfolio,nav,cash,holdings_value,note\n"
                      "2026-10-07,v1,min_variance,1,0,1,inception\n"
                      "2027-01-02,v1,min_variance,1,0,1,scheduled rebalance skipped: no valid targets today\n"
                      "2027-04-01,v1,min_variance,1,0,1,scheduled rebalance\n"
                      "2027-07-01,v0,min_variance,1,0,1,scheduled rebalance\n")
    assert record.rebalanced_months(rp, "v1") == {"2026-10", "2027-04"}


def test_nav_is_written_last_and_a_nav_without_holdings_is_refused(tmp_path):
    rp = record.RecordPaths(tmp_path)
    rp.dir.mkdir()
    rp.nav.write_text("date,series,portfolio,nav,cash,holdings_value,note\n2026-10-07,v1,min_variance,10,0,10,inception\n")
    rp.holdings.write_text(",".join(record.HOLD_COLS) + "\n")
    with pytest.raises(RuntimeError, match="interrupted write"):
        record.last_state(rp, "v1")


def test_ytd_found_without_a_first_quarter_marks_the_earlier_column_too():
    """With no Q1 report, 9.93 can't be checked directly; 17.63's line prints 7.71 = 17.63 - 9.93, so both
    9.93 and 17.63 are year to date."""
    rows = [
        _row("2025-06-30", 9.93, "quarter", 4.224884e9, "Basic earnings per share (in LKR)  9.93  7.55  32  5.41  5.86"),
        _row("2025-09-30", 17.63, "quarter", 7.507735e9, "Basic earnings per share (in LKR)  17.63  10.68  65  7.71  3.13"),
        _row("2025-12-31", 25.9, "quarter", 11.03984e9, "Basic earnings per share (in LKR)  25.90  21.25  22  8.29  10.57"),
        _row("2026-03-31", 4.06, "quarter", 1.754881e9, "Basic earnings per share (in LKR)  4.06  0.09  3.71  0.35"),
        _row("2026-06-30", 11.19, "quarter", 4.834272e9, "Basic earnings per share (in LKR)  11.19  4.46  6.97  4.37"),
        _row("2026-09-30", 17.84, "quarter", 7.711356e9, "Basic earnings per share (in LKR)  17.84  11.78  6.68  7.33"),
    ]
    profit, _, _ = f.ttm(rows, "2")
    assert profit == pytest.approx(11.039840e9 - 7.507735e9 + 7.711356e9, rel=1e-9)
