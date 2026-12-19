"""Screener and sector view: the measures on hand-checkable series, an end-to-end build on the real
fixtures (LOLC, CIC, HAYL, COMB, NTB), and the switch that keeps signals off the public page."""
import json

import numpy as np
import pandas as pd
import pytest

from cse import screener
from tests.test_lab import setup_root

SESS = [f"2026-01-{d:02d}" for d in range(1, 31)]


def test_on_sessions_carries_the_last_trade_forward():
    lvl = screener.on_sessions(pd.Series({"2026-01-02": 1.0, "2026-01-05": 1.1}), SESS[:6])
    assert pd.isna(lvl["2026-01-01"]) and lvl["2026-01-04"] == 1.0 and lvl["2026-01-06"] == 1.1


def test_window_and_since_returns():
    lvl = pd.Series(np.linspace(1.0, 1.29, 30), index=SESS)
    assert screener.window_return(lvl, 5) == pytest.approx(1.29 / 1.24 - 1)
    assert screener.window_return(lvl, 30) is None                     # starts before the history
    assert screener.since_return(lvl, "2026-01-10") == pytest.approx(1.29 / 1.09 - 1)
    assert screener.since_return(lvl, "2025-12-31") is None


def test_lagged_beta_adds_the_late_reaction():
    rng = np.random.default_rng(0)
    m = pd.Series(rng.normal(0, 0.01, 300))
    stock = 0.6 * m + 0.4 * m.shift(1).fillna(0)                        # reacts 60 % today, 40 % tomorrow
    assert screener.lagged_beta(stock, m) == pytest.approx(1.0, abs=1e-6)
    assert screener.lagged_beta(stock.iloc[:50], m.iloc[:50]) is None   # too short


def test_spread_estimator_is_zero_without_bounce_and_positive_with_it():
    n = 60
    flat = pd.DataFrame({"close": [10.0] * n, "high": [10.0] * n, "low": [10.0] * n, "consecutive": [True] * n})
    assert screener.chl_spread(flat) == 0.0
    c = [10.2 if i % 2 else 9.8 for i in range(n)]                       # closes alternate between bid and ask
    bounce = pd.DataFrame({"close": c, "high": [10.2] * n, "low": [9.8] * n, "consecutive": [True] * n})
    assert 0.02 < screener.chl_spread(bounce) < 0.06
    assert screener.chl_spread(bounce.iloc[:10]) is None


def test_sector_table_weights_by_market_value():
    rows = [{"sector": "Banks", "mcap": 300.0, "median_turnover": 1.0, "pe": 5.0, "pb": 1.0, "dy": 0.05,
             **{k: 0.10 for k in list(screener.WINDOWS) + ["ytd"]}},
            {"sector": "Banks", "mcap": 100.0, "median_turnover": 3.0, "pe": 7.0, "pb": 2.0, "dy": None,
             **{k: -0.10 for k in list(screener.WINDOWS) + ["ytd"]}}]
    s = screener.sector_table(rows)[0]
    assert s["r1m"] == pytest.approx(0.05) and s["breadth_1m"] == 0.5 and s["pe"] == 6.0 and s["dy"] == 0.05
    assert s["cap_share"] == 1.0 and s["turnover_share"] == 1.0


def test_rights_monitor_values_a_right_at_share_minus_subscription():
    """SFIN, 6 Nov 2026 (RESEARCH.md §4.1): share 45.00, subscription 39.20, right 2.20 -> worth 5.80."""
    prices = pd.DataFrame({"date": ["2026-11-06"] * 2, "symbol": ["SFIN.N0000", "SFIN.R0000"], "close": [45.0, 2.2]})
    ca = [{"symbol": "SFIN.N0000", "type": "rights", "ex_date": "2026-10-16", "subscription_price": "39.2",
           "status": "needs_review"}]
    r = screener.rights_monitor(prices, "2026-11-06", ca, 0.0112)[0]
    assert r["value"] == pytest.approx(5.8) and r["gap"] == pytest.approx(3.6)
    assert r["gap_pct_share"] == pytest.approx(0.08) and r["terms_status"] == "needs_review"


def test_build_write_and_render_end_to_end(root, client):
    setup_root(root, client)
    res = screener.build(root)
    syms = {r["symbol"] for r in res["rows"]}
    assert {"LOLC.N0000", "COMB.N0000"} <= syms and all(s.endswith((".N0000", ".X0000")) for s in syms)
    lolc = next(r for r in res["rows"] if r["symbol"] == "LOLC.N0000")
    assert lolc["r1m"] is not None and lolc["median_turnover"] > 0 and lolc["round_trip"] > 2 * 0.0112
    ntb = next(r for r in res["rows"] if r["symbol"] == "NTB.N0000")
    assert ntb["excluded"]
    screener.write(res, root)
    assert json.loads((root / "data" / "screener" / "latest.json").read_text())["session"] == res["session"]
    out = root / "site" / "screener.html"
    assert screener.render(root, out)
    html = out.read_text()
    assert "LOLC.N0000" in html and "Rights entitlements" not in html


def test_signals_stay_off_the_public_page_unless_switched_on(root, client):
    setup_root(root, client)
    res = screener.build(root)
    res["rows"][0]["flags"] = [{"kind": "related_sell", "text": "SECRET-FLAG-TEXT"}]
    screener.write(res, root)
    out = root / "site" / "screener.html"
    screener.render(root, out)
    assert "SECRET-FLAG-TEXT" not in out.read_text()
    (root / "config" / "screener.yaml").write_text("show_signals: true\n")
    screener.render(root, out)
    html = out.read_text()
    assert "SECRET-FLAG-TEXT" in html and "Rights entitlements" in html
