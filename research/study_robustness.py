"""Robustness checks for the main findings (docs/RESEARCH.md §7).

In plain words: tries to break the best-looking results: would we have picked the same signals
without hindsight, do the earnings and dividend effects hold in easily traded stocks, and is the
dividend effect only "payers beat non-payers"?

    python -m research.study_robustness     -> research/output/robust_*.csv
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from cse.config import ROOT

from . import panel, stats
from .study_factors import evaluate, forward, signals, universe, wednesdays

OUT = ROOT / "research" / "output"
FEE = 0.0112
SIGNS = ["rev_4w", "mom_26w_skip4", "size", "amihud", "volatility", "beta", "book_to_price", "sue_recent",
         "dividend_yield", "insider_sell", "insider_buy", "max_daily_ret"]   # rev_1w left out: too costly to trade


def walk_forward(p, sig, dates, min_weeks: int = 12, t_min: float = 2.0) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Every 4 weeks, pick the signals whose weekly IC up to the previous week had |t| >= t_min, combine
    them (rank average, signed), hold the top quintile equally weighted for 4 weeks, pay costs."""
    weekly_ic = {k: {} for k in SIGNS if k in sig}
    for d in dates:
        u = universe(p, d) if p.sessions.index(d) >= 60 else []
        fr = forward(p, d, 5)
        for k in weekly_ic:
            f = sig[k]
            if d not in f.index or not u:
                continue
            x = pd.DataFrame({"s": f.loc[d].reindex(u), "r": fr.reindex(u)}).dropna()
            if len(x) >= 25 and x["s"].nunique() >= 5:
                weekly_ic[k][d] = x["s"].rank().corr(x["r"].rank())
    ic = pd.DataFrame(weekly_ic)
    S = p.sessions
    rt = 2 * FEE + p.spread_chl
    rows, picks, prev = [], [], set()
    for j in range(min_weeks + 1, len(dates), 4):
        d = dates[j]
        past = ic.loc[[x for x in ic.index if x <= dates[j - 1]]]         # weeks whose 1-week return is known by d
        chosen = {}
        for k in past.columns:
            s = past[k].dropna()
            if len(s) >= min_weeks:
                m, t = stats.newey_west_t(s, 0)
                if abs(t) >= t_min:
                    chosen[k] = np.sign(m)
        picks.append({"date": d, "signals": ", ".join(f"{'+' if v > 0 else '-'}{k}" for k, v in chosen.items()) or "(none)"})
        u = universe(p, d)
        if not chosen:
            continue
        z = pd.DataFrame({k: (v * sig[k].loc[d].reindex(u)).rank(pct=True) for k, v in chosen.items()}).mean(axis=1).dropna()
        top = set(z[z >= z.quantile(0.8)].index)
        d1 = dates[j + 4] if j + 4 < len(dates) else S[-1]
        fr = forward(p, d, S.index(d1) - S.index(d))
        new = top - prev
        cost = len(new) / len(top) * float(rt.reindex(list(new)).mean()) if new else 0.0
        rows.append({"date": d, "to": d1, "stocks": len(top), "top_return": fr.reindex(list(top)).mean(),
                     "universe_return": fr.reindex(u).mean(), "cost": cost})
        prev = top
    r = pd.DataFrame(rows)
    r["excess"] = r["top_return"] - r["universe_return"]
    r["excess_after_cost"] = r["excess"] - r["cost"]
    return r, pd.DataFrame(picks)


def liquid_earnings(p) -> pd.DataFrame:
    e = pd.read_csv(OUT / "events_earnings.csv")
    t = p.median_turnover
    e["liquid"] = e["symbol"].map(t) >= 1e6
    out = []
    for liq, g in e.groupby("liquid"):
        s = stats.summarise(g, ("react", "d5", "d20", "d40"), by="tercile")
        s["universe"] = "median turnover >= Rs 1 mn" if liq else "less liquid"
        out.append(s)
    return pd.concat(out)


def dividend_payers(p, sig, dates) -> pd.DataFrame:
    """Dividend-yield IC among payers only (zero-yield stocks removed each week)."""
    f = sig["dividend_yield"].where(sig["dividend_yield"] > 0)
    rows = []
    for horizon, step in ((5, 1), (20, 4)):
        r, _ = evaluate(p, {"dividend_yield_payers_only": f}, dates, horizon, step)
        rows.append(r)
    # payer vs non-payer spread
    pay = (sig["dividend_yield"] > 0).astype(float)
    for horizon, step in ((5, 1), (20, 4)):
        diffs = []
        for d in dates[::step]:
            if d not in pay.index or p.sessions.index(d) < 60:
                continue
            u = universe(p, d)
            fr = forward(p, d, horizon).reindex(u)
            x = pd.DataFrame({"pay": pay.loc[d].reindex(u), "r": fr}).dropna()
            if x["pay"].nunique() == 2:
                diffs.append(x.loc[x["pay"] == 1, "r"].mean() - x.loc[x["pay"] == 0, "r"].mean())
        m, t = stats.newey_west_t(pd.Series(diffs), 0)
        rows.append(pd.DataFrame([{"signal": "payers minus non-payers", "horizon_sessions": horizon, "periods": len(diffs),
                                   "top_minus_bottom%": round(100 * m, 2), "top_minus_bottom_t": round(t, 2)}]))
    return pd.concat(rows)


def main() -> None:
    p = panel.load()
    dates = wednesdays(p)
    sig = signals(p, dates)
    r, picks = walk_forward(p, sig, dates)
    r.to_csv(OUT / "robust_walk_forward.csv", index=False, float_format="%.6g")
    picks.to_csv(OUT / "robust_walk_forward_picks.csv", index=False)
    print(picks.to_string(index=False))
    print(r.round(4).to_string(index=False))
    tot = (1 + r["top_return"] - r["cost"]).prod() - 1, (1 + r["universe_return"]).prod() - 1
    print("walk-forward top quintile after costs vs universe (compounded):", [round(100 * x, 2) for x in tot])
    le = liquid_earnings(p)
    le.to_csv(OUT / "robust_earnings_liquidity.csv", index=False)
    print(le.to_string(index=False))
    dp = dividend_payers(p, sig, dates)
    dp.to_csv(OUT / "robust_dividend_payers.csv", index=False)
    print(dp.to_string(index=False))


if __name__ == "__main__":
    main()
