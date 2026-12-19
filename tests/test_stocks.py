"""Stock pages and the menu bar (docs/METHODS.md §15): the helpers on hand-checkable data and an
end-to-end build on the real fixtures."""
import pytest

from cse import screener, site_nav, stocks
from tests.test_lab import setup_root


def test_report_lag_is_the_median_of_past_filings():
    rows = [{"report_id": "1", "period_date": "2026-03-31"}, {"report_id": "2", "period_date": "2026-06-30"},
            {"report_id": "3", "period_date": "2026-09-30"}]
    up = {"1": "2026-05-15T10:00:00Z", "2": "2026-08-14T10:00:00Z", "3": "2026-11-20T10:00:00Z"}
    assert stocks.report_lag_days(rows, up) == 45                    # 45, 45, 51 days
    assert stocks.report_lag_days(rows[:1], up) is None             # one filing is not a pattern


@pytest.mark.parametrize("after, expected", [("2026-09-30", "2026-12-31"), ("2026-12-31", "2027-03-31"),
                                             ("2026-11-02", "2026-12-31")])
def test_next_quarter_end(after, expected):
    assert stocks.next_quarter_end(after) == expected


def test_holder_changes_compare_with_the_previous_verified_report():
    def h(rid, period, name, pct, status="verified", cls="N"):
        return {"code": "ABC", "report_id": rid, "period_date": period, "class": cls, "owner_name": name,
                "name_as_filed": name, "pct": str(pct), "table_status": status, "source_url": f"u{rid}"}
    rows = [h("1", "2026-06-30", "Parent Ltd", 50.0), h("1", "2026-06-30", "Fund A", 5.0),
            h("2", "2026-09-30", "Parent Ltd", 52.5), h("2", "2026-09-30", "Fund B", 3.0),
            h("3", "2026-12-31", "Parent Ltd", 99.0, status="unverified")]          # unverified: ignored
    meta, top = stocks.holder_changes(rows, "ABC")
    assert meta["period"] == "2026-09-30" and meta["previous"] == "1" and meta["url"] == "u2"
    parent = next(r for r in top if r["name"] == "Parent Ltd")
    assert parent["change"] == pytest.approx(2.5) and not parent["new"]
    assert next(r for r in top if r["name"] == "Fund B")["new"]
    assert stocks.holder_changes(rows, "XYZ") == (None, [])


def test_earnings_table_compares_with_a_year_earlier():
    rows = [{"period_date": p, "eps_status": "verified", "eps": "", "eps_class": "quarter", "profit": str(v),
             "eps_line": "", "report_id": p, "url": "u" + p}
            for p, v in [("2025-06-30", 100), ("2025-09-30", 110), ("2025-12-31", 90), ("2026-03-31", 120),
                         ("2026-06-30", 150)]]
    t = stocks.earnings_table(rows, "1")
    assert t[0]["period"] == "2026-06-30" and t[0]["prev"] == 100 and t[0]["change"] == pytest.approx(0.5)
    assert t[0]["ttm"] == pytest.approx(150 + 120 + 90 + 110) and t[-1]["ttm"] is None


def test_pages_search_and_menu_end_to_end(root, client):
    setup_root(root, client)
    screener.write(screener.build(root), root)
    site = root / "site"
    pages = stocks.build_pages(root, site)
    assert {"LOLC", "COMB", "HAYL", "CIC"} <= set(pages)
    html = (site / "stock" / "LOLC.html").read_text()
    assert "LOLC" in html and 'href="../screener.html"' in html and "../assets/search.js" in html
    assert '"stock":[' in html.replace(" ", "")                      # chart data embedded
    js = site_nav.write_search_index(root, site, pages).read_text()
    assert js.startswith("window.CSE_STOCKS=") and '"c":"LOLC"' in js and "<" not in js.split("=", 1)[1]
    assert screener.render(root, site / "screener.html")
    s = (site / "screener.html").read_text()
    assert 'aria-current="page"' in s and "stock/${encodeURIComponent(r.code)}.html" in s
