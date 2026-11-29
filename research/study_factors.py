"""Cross-sectional signals: which stock characteristics predicted the next weeks' returns on the CSE?
(docs/RESEARCH.md §5)

In plain words: every Wednesday, line up the tradable stocks by one measurement (cheapness, recent
moves, size, directors selling, ...) and check whether the top of the line went on to beat the bottom
over the next week or month, and whether that would have survived trading costs.

Universe each week: traded on >= 80 % of the previous 60 sessions and median daily turnover >= Rs 1 mn
(the lab's filters). Signals use only information published before that Wednesday's close.
Statistics: weekly Spearman rank correlation (IC) between signal and forward return, its mean and
Newey-West t; quintile portfolios; the top quintile's excess return over the equal-weighted universe,
before and after the round-trip cost of the turnover it needs (fees + estimated spread).

    python -m research.study_factors      -> research/output/factors_*.csv
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from cse import corpactions, storage
from cse.config import ROOT

from . import events, panel, stats

OUT = ROOT / "research" / "output"
FEE = 0.0112


def wednesdays(p) -> list[str]:
    s = pd.Series(p.sessions, index=pd.to_datetime(p.sessions))
    weds = pd.date_range(s.index[0], s.index[-1], freq="W-WED")
    out = []
    for w in weds:
        x = s[s.index <= w]
        if len(x) and (not out or x.iloc[-1] != out[-1]):
            out.append(x.iloc[-1])
    return out


def signals(p, dates: list[str]) -> dict[str, pd.DataFrame]:
    """date x symbol frames, each computed from data available at that date's close."""
    S = p.sessions
    pos = {d: i for i, d in enumerate(S)}
    tri = p.tri
    out: dict[str, dict] = {k: {} for k in ("rev_1w", "rev_4w", "mom_26w_skip4", "size", "amihud", "volatility", "beta",
                                            "book_to_price", "sue_recent", "dividend_yield", "insider_sell", "insider_buy",
                                            "max_daily_ret")}
    ew = p.ew
    # fundamentals: NAV per share (report's own) with upload time; split factors to bring it to today's basis
    up = {r["id"]: r["uploaded_utc"][:10] for r in storage.read_rows(ROOT / "data/raw/ownership/reports.csv") if r["uploaded_utc"]}
    navs = [(r["code"] + ".N0000", up[r["report_id"]], float(r["nav"])) for r in storage.read_rows(ROOT / "data/fundamentals/reports.csv")
            if r["nav_status"] == "verified" and r["report_id"] in up]
    acts = corpactions.effective(storage.read_rows(ROOT / "data/history/corporate_actions.csv"),
                                 corpactions.load_reviews(ROOT / "config/corporate_actions_review.yaml"))
    splits = [(a["symbol"], a["ex_date"], a["factor"]) for a in acts if a["type"] in ("subdivision", "scrip") and a["factor"]]
    divs = [(a["symbol"], a["ex_date"], a["amount_per_share"]) for a in acts if a["type"] == "cash_dividend"]
    earn = pd.read_csv(OUT / "events_earnings.csv")[["symbol", "day0", "sue"]]
    deal = pd.read_csv(OUT / "events_dealings.csv")[["symbol", "day0", "net", "related", "mcap"]]
    cl = p.close.ffill()
    for d in dates:
        i = pos[d]
        if i < 60:
            continue
        w1, w4 = S[max(i - 5, 0)], S[max(i - 20, 0)]
        lv = tri.loc[d]
        out["rev_1w"][d] = lv / tri.loc[w1] - 1
        out["rev_4w"][d] = lv / tri.loc[w4] - 1
        if i >= 130:
            out["mom_26w_skip4"][d] = tri.loc[w4] / tri.loc[S[i - 130]] - 1
        out["size"][d] = np.log(p.mcap.loc[d])
        win = p.ret.iloc[i - 59:i + 1].where(p.traded.iloc[i - 59:i + 1])
        to = p.turnover.iloc[i - 59:i + 1].where(p.traded.iloc[i - 59:i + 1])
        out["amihud"][d] = (win.abs() / (to / 1e6)).replace([np.inf], np.nan).mean()
        out["volatility"][d] = win.std()
        out["max_daily_ret"][d] = win.max()
        m = ew.iloc[i - 59:i + 1]
        r = p.ret.iloc[i - 59:i + 1]
        out["beta"][d] = r.apply(lambda c: np.cov(c.fillna(0), m.fillna(0))[0, 1] / m.var() if c.notna().sum() > 30 else np.nan)
        px = cl.loc[d]
        # book to price: latest NAV/share published on or before d, on today's share basis
        bp = {}
        for s, u, nav in navs:
            if u <= d:
                bp[s] = (u, nav)
        bpv = {}
        for s, (u, nav) in bp.items():
            f = np.prod([fac for ss, ex, fac in splits if ss == s and u < ex <= d]) if splits else 1.0
            if s in px.index and px[s] > 0:
                bpv[s] = nav / f / px[s]
        out["book_to_price"][d] = pd.Series(bpv)
        e = earn[(earn["day0"] <= d) & (earn["day0"] > S[max(i - 65, 0)])].sort_values("day0").groupby("symbol")["sue"].last()
        out["sue_recent"][d] = e
        start = (pd.Timestamp(d) - pd.Timedelta(days=365)).strftime("%Y-%m-%d")
        dv = {}
        for s, ex, amt in divs:
            if start < ex <= d:
                dv[s] = dv.get(s, 0) + amt
        out["dividend_yield"][d] = pd.Series(dv).reindex(px.index).fillna(0) / px
        start90 = S[max(i - 60, 0)]
        dd = deal[(deal["day0"] <= d) & (deal["day0"] > start90)]
        sells = dd[(dd["net"] < 0) & (dd["related"])].groupby("symbol").apply(lambda g: (-g["net"] / g["mcap"]).sum(), include_groups=False)
        buys = dd[dd["net"] > 0].groupby("symbol").apply(lambda g: (g["net"] / g["mcap"]).sum(), include_groups=False)
        out["insider_sell"][d] = sells.reindex(px.index).fillna(0)
        out["insider_buy"][d] = buys.reindex(px.index).fillna(0)
    return {k: pd.DataFrame(v).T.reindex(columns=p.tri.columns) for k, v in out.items() if v}


def universe(p, d: str) -> list[str]:
    i = p.sessions.index(d)
    tr = p.traded.iloc[i - 59:i + 1]
    to = p.turnover.iloc[i - 59:i + 1].where(tr, 0)
    ok = (tr.mean() >= 0.8) & (to.median() >= 1e6)
    return list(ok[ok].index)


def forward(p, d: str, k: int) -> pd.Series:
    S = p.sessions
    i = S.index(d)
    if i + k >= len(S):
        return pd.Series(dtype=float)
    r = p.tri.loc[S[i + k]] / p.tri.loc[d] - 1
    bad = [s for s in r.index if p.contaminated(s, d, S[i + k])]
    return r.drop(bad)


def evaluate(p, sig: dict[str, pd.DataFrame], dates: list[str], horizon: int, step: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    """IC and quintile statistics per signal at a given horizon (sessions) and rebalance step (weeks)."""
    rt = 2 * FEE + p.spread_chl
    rows, series = [], []
    use = dates[::step]
    for name, f in sig.items():
        ics, q5x, q5_minus_q1, turns, costs, prev = [], [], [], [], [], None
        for d in use:
            if d not in f.index:
                continue
            u = universe(p, d)
            fr = forward(p, d, horizon)
            x = pd.DataFrame({"s": f.loc[d].reindex(u), "r": fr.reindex(u)}).dropna()
            if len(x) < 25 or x["s"].nunique() < 5:
                continue
            ics.append(x["s"].rank().corr(x["r"].rank()))
            q = pd.qcut(x["s"].rank(method="first"), 5, labels=False)
            top = set(x.index[q == 4])
            q5x.append(x.loc[q == 4, "r"].mean() - x["r"].mean())
            q5_minus_q1.append(x.loc[q == 4, "r"].mean() - x.loc[q == 0, "r"].mean())
            if prev is not None:
                new = top - prev
                turns.append(len(new) / max(len(top), 1))
                costs.append(len(new) / max(len(top), 1) * rt.reindex(list(new)).mean() if new else 0.0)
            prev = top
            series.append({"signal": name, "date": d, "ic": ics[-1], "q5_excess": q5x[-1], "q5_minus_q1": q5_minus_q1[-1]})
        if len(ics) < 8:
            continue
        lags = max(0, horizon // 5 // step - 1)
        mic, tic = stats.newey_west_t(pd.Series(ics), lags)
        mq, tq = stats.newey_west_t(pd.Series(q5x), lags)
        ml, tl = stats.newey_west_t(pd.Series(q5_minus_q1), lags)
        cost = float(np.mean(costs)) if costs else np.nan
        rows.append({"signal": name, "horizon_sessions": horizon, "periods": len(ics), "mean_ic": round(mic, 3), "ic_t": round(tic, 2),
                     "share_positive_ic": round(float(np.mean(np.array(ics) > 0)), 2),
                     "top_quintile_excess%": round(100 * mq, 2), "top_t": round(tq, 2),
                     "top_minus_bottom%": round(100 * ml, 2), "top_minus_bottom_t": round(tl, 2),
                     "top_turnover_per_rebalance": round(float(np.mean(turns)), 2) if turns else np.nan,
                     "top_cost_per_rebalance%": round(100 * cost, 2),
                     "top_excess_after_cost%": round(100 * (mq - cost), 2)})
    return pd.DataFrame(rows), pd.DataFrame(series)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    p = panel.load()
    dates = wednesdays(p)
    sig = signals(p, dates)
    res = []
    for horizon, step in ((5, 1), (20, 4)):
        r, s = evaluate(p, sig, dates, horizon, step)
        res.append(r)
        s.to_csv(OUT / f"factors_series_h{horizon}.csv", index=False, float_format="%.6g")
    out = pd.concat(res)
    tests = list(out.index)
    out = out.reset_index(drop=True)
    out["ic_fdr10"] = stats.bh_fdr([stats.t_to_p(t) for t in out["ic_t"]], q=0.10)
    out.to_csv(OUT / "factors_summary.csv", index=False)
    pd.set_option("display.width", 250)
    print(out.to_string(index=False))


if __name__ == "__main__":
    main()
