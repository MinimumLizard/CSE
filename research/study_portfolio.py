"""Out-of-sample test of the portfolio lab's machinery: risk models and portfolio rules
(docs/RESEARCH.md §6).

In plain words: pretends to run the lab every four weeks over the past year using only what was
known at the time, holds each portfolio for four weeks, pays realistic costs, and compares how bumpy
and how profitable each rule really was. The best risk model is the one whose "calmest portfolio"
really turned out calmest.

Rebalance every 20 sessions once 125 sessions (about 26 weeks) of history exist. Universe: the lab's
liquidity filters (traded >= 80 % of the last 60 sessions, median turnover >= Rs 1 mn). Constraints as
the lab: long-only, <= 10 % per stock, <= 30 % per sector, liquidity caps for a Rs 5 mn portfolio.
Costs at each rebalance: |weight change| x (fee 1.12 % + half the estimated spread).

    python -m research.study_portfolio      -> research/output/portfolio_*.csv
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.covariance import LedoitWolf

from cse import optimize
from cse.config import ROOT
from cse.fetch import Paths
from cse.lab import load_config, sector_map

from . import panel
from .study_factors import universe

OUT = ROOT / "research" / "output"
FEE = 0.0112
LOOKBACK, STEP = 125, 20


def weekly(p, syms, d, n_weeks=26):
    """Wednesday-to-Wednesday style: every 5th session back from d."""
    i = p.sessions.index(d)
    idx = [p.sessions[i - 5 * k] for k in range(n_weeks, -1, -1) if i - 5 * k >= 0]
    lv = p.tri.loc[idx, syms]
    return lv.pct_change().iloc[1:]


def cov_lab(p, syms, d):
    R = weekly(p, syms, d).fillna(0)
    return LedoitWolf().fit(R.to_numpy()).covariance_ * 52


def cov_2day(p, syms, d):
    i = p.sessions.index(d)
    lv = p.tri.iloc[i - LOOKBACK:i + 1][syms]
    R = lv.iloc[::2].pct_change().iloc[1:].fillna(0)
    return LedoitWolf().fit(R.to_numpy()).covariance_ * 125


def cov_index(p, syms, d):
    """Single-index model on daily data with a one-day lag (Dimson) to allow for stale prices."""
    i = p.sessions.index(d)
    r = p.ret.iloc[i - LOOKBACK:i + 1][syms].fillna(0)
    m = p.ew.iloc[i - LOOKBACK:i + 1].fillna(0)
    X = np.column_stack([np.ones(len(m)), m, m.shift(1).fillna(0)])
    coef, *_ = np.linalg.lstsq(X, r.to_numpy(), rcond=None)
    beta = coef[1] + coef[2]
    resid = r.to_numpy() - X @ coef
    var_m = m.var() * 250 * (1 + 2 * m.autocorr(1))           # lag-adjusted market variance
    D = np.diag(resid.var(axis=0) * 250)
    return np.outer(beta, beta) * var_m + D


def realised(p, w: pd.Series, d0: str, d1: str) -> pd.Series:
    """Daily returns of a buy-and-hold portfolio from d0's close to d1's close (contaminated stocks dropped)."""
    S = p.sessions
    i0, i1 = S.index(d0), S.index(d1)
    keep = [s for s in w.index if not p.contaminated(s, d0, d1)]
    w = w[keep] / w[keep].sum()
    path = p.tri.iloc[i0:i1 + 1][keep].div(p.tri.loc[d0, keep])
    value = (path * w).sum(axis=1)
    return value.pct_change().iloc[1:]


def composite(p, syms, d) -> pd.Series:
    """Rank average of the signals that survived the factor study (docs/RESEARCH.md §5): dividend yield
    (+), size (+), 60-session volatility (-), largest daily gain in 60 sessions (-). Chosen on this same
    sample, so its backtest here is in-sample by construction."""
    from cse import corpactions, storage
    i = p.sessions.index(d)
    win = p.ret.iloc[i - 59:i + 1][syms].where(p.traded.iloc[i - 59:i + 1][syms])
    acts = corpactions.effective(storage.read_rows(ROOT / "data/history/corporate_actions.csv"),
                                 corpactions.load_reviews(ROOT / "config/corporate_actions_review.yaml"))
    start = (pd.Timestamp(d) - pd.Timedelta(days=365)).strftime("%Y-%m-%d")
    dv = pd.Series(0.0, index=syms)
    for a in acts:
        if a["type"] == "cash_dividend" and a["symbol"] in dv.index and start < a["ex_date"] <= d:
            dv[a["symbol"]] += a["amount_per_share"]
    px = p.close.ffill().loc[d, syms]
    z = pd.DataFrame({"dy": (dv / px).rank(pct=True), "size": p.mcap.loc[d, syms].rank(pct=True),
                      "lowvol": (-win.std()).rank(pct=True), "nomax": (-win.max()).rank(pct=True)})
    return z.mean(axis=1)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    p = panel.load()
    cfg = load_config(ROOT)
    sectors, _ = sector_map(Paths(ROOT), list(p.tri.columns))
    S = p.sessions
    dates = [S[i] for i in range(LOOKBACK, len(S) - 1, STEP)]
    rules = ["min_var_lab_cov", "min_var_2day_cov", "min_var_index_cov", "max_sharpe_capm_lab", "equal_weight",
             "composite_top_quintile", "composite_min_var"]
    held = {r: pd.Series(dtype=float) for r in rules}
    daily = {r: [] for r in rules + ["aspi", "ew_universe"]}
    log = []
    for k, d in enumerate(dates):
        d1 = dates[k + 1] if k + 1 < len(dates) else S[-1]
        if d1 == d:
            break
        u = [s for s in universe(p, d) if sectors.get(s) and p.tri.loc[S[S.index(d) - LOOKBACK], s] == p.tri.loc[S[S.index(d) - LOOKBACK], s]]
        sec = [sectors[s] for s in u]
        med = p.turnover.iloc[S.index(d) - 59:S.index(d) + 1][u].where(p.traded.iloc[S.index(d) - 59:S.index(d) + 1][u], 0).median()
        liq = cfg["participation"] * med.to_numpy() * cfg["days_to_build"] / cfg["portfolio_size_lkr"]
        caps = np.minimum(cfg["max_weight"], liq)
        weights = {}
        for name, fn in (("min_var_lab_cov", cov_lab), ("min_var_2day_cov", cov_2day), ("min_var_index_cov", cov_index)):
            prob = optimize.Problem(u, sec, fn(p, u, d), np.zeros(len(u)), 0.0, caps, liq, cfg["max_weight"], cfg["max_sector_weight"])
            try:
                optimize.check_feasible(prob)
                weights[name] = pd.Series(optimize.min_variance(prob), index=u)
            except optimize.Infeasible:
                pass
        # the lab's maximum Sharpe: CAPM expected return from Dimson beta on weekly returns vs ASPI
        R = weekly(p, u, d).fillna(0)
        i = S.index(d)
        idx = [S[i - 5 * j] for j in range(26, -1, -1) if i - 5 * j >= 0]
        aspi = p.aspi.loc[idx].pct_change().iloc[1:].to_numpy()
        rf_w = (1 + cfg["risk_free_annual"]) ** (1 / 52) - 1
        X = np.column_stack([np.ones(len(aspi)), aspi - rf_w, np.r_[0, aspi[:-1]] - rf_w])
        coef, *_ = np.linalg.lstsq(X, R.to_numpy() - rf_w, rcond=None)
        er = cfg["risk_free_annual"] + (coef[1] + coef[2]) * cfg["equity_risk_premium"]
        prob = optimize.Problem(u, sec, cov_lab(p, u, d), er, cfg["risk_free_annual"], caps, liq, cfg["max_weight"], cfg["max_sector_weight"])
        try:
            weights["max_sharpe_capm_lab"] = pd.Series(optimize.max_sharpe(prob), index=u)
        except optimize.Infeasible:
            pass
        weights["equal_weight"] = pd.Series(1 / len(u), index=u)
        c = composite(p, u, d)
        top = c[c >= c.quantile(0.8)].index
        weights["composite_top_quintile"] = pd.Series(1 / len(top), index=top)
        half = [s for s in u if c[s] >= c.median()]
        prob = optimize.Problem(half, [sectors[s] for s in half], cov_index(p, half, d), np.zeros(len(half)), 0.0,
                                np.minimum(cfg["max_weight"], liq[[u.index(s) for s in half]]), liq[[u.index(s) for s in half]],
                                cfg["max_weight"], cfg["max_sector_weight"])
        try:
            optimize.check_feasible(prob)
            weights["composite_min_var"] = pd.Series(optimize.min_variance(prob), index=half)
        except optimize.Infeasible:
            pass
        for r in rules:
            if r not in weights:
                continue
            w = weights[r][weights[r] > 1e-6]
            prev = held[r]
            allsyms = w.index.union(prev.index)
            dw = (w.reindex(allsyms, fill_value=0) - prev.reindex(allsyms, fill_value=0)).abs()
            cost = float((dw * (FEE + p.spread_chl.reindex(allsyms).fillna(0.03) / 2)).sum())
            rr = realised(p, w, d, d1)
            rr.iloc[0] -= cost
            daily[r].append(rr)
            # drifted weights at d1 for the next turnover calculation
            path = p.tri.loc[d1, w.index] / p.tri.loc[d, w.index]
            held[r] = (w * path) / (w * path).sum()
            log.append({"rule": r, "date": d, "stocks": len(w), "max_weight": round(float(w.max()), 3), "cost%": round(100 * cost, 2),
                        "period_return%": round(100 * float((1 + rr).prod() - 1), 2)})
        i0, i1 = S.index(d), S.index(d1)
        daily["aspi"].append(p.aspi.iloc[i0:i1 + 1].pct_change().iloc[1:])
        daily["ew_universe"].append(realised(p, pd.Series(1 / len(u), index=u), d, d1))
    rows = []
    for r, parts in daily.items():
        if not parts:
            continue
        x = pd.concat(parts)
        v = (1 + x).cumprod()
        years = len(x) / 250
        ann = v.iloc[-1] ** (1 / years) - 1
        vol = x.std() * np.sqrt(250)
        rows.append({"rule": r, "sessions": len(x), "total_return%": round(100 * (v.iloc[-1] - 1), 2), "annualised%": round(100 * ann, 2),
                     "volatility%": round(100 * vol, 2), "sharpe_vs_9.9%": round((ann - cfg["risk_free_annual"]) / vol, 2) if vol else np.nan,
                     "max_drawdown%": round(100 * float((v / v.cummax() - 1).min()), 2)})
    res = pd.DataFrame(rows)
    res.to_csv(OUT / "portfolio_summary.csv", index=False)
    pd.DataFrame(log).to_csv(OUT / "portfolio_rebalances.csv", index=False)
    print(f"{len(dates)} rebalances from {dates[0]} to {S[-1]}")
    print(res.to_string(index=False))


if __name__ == "__main__":
    main()
