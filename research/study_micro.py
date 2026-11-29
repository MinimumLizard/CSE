"""Market microstructure: real trading costs, limit-up days, news vs no-news moves, and how slowly
prices move together (docs/RESEARCH.md §4).

In plain words: how much it really costs to buy and sell (fees plus the gap between buyers' and
sellers' prices), what usually happens after a stock jumps the maximum 25% in a day, whether a big
move backed by news behaves differently from one without news, and whether small companies follow
big ones with a delay.

    python -m research.study_micro     -> research/output/micro_*.csv
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from cse.config import ROOT

from . import events, panel, stats

OUT = ROOT / "research" / "output"
FEE = 0.0112
LIMIT = 0.235            # closes at +23.5% or more: the +25% daily cap (rounded to the tick)


def costs(p) -> pd.DataFrame:
    """Round-trip cost by liquidity quintile: 2 x fee + the Abdi-Ranaldo effective spread."""
    t = p.median_turnover
    q = pd.qcut(t.rank(method="first"), 5, labels=["1 least liquid", "2", "3", "4", "5 most liquid"])
    df = pd.DataFrame({"turnover": t, "spread": p.spread_chl, "q": q, "traded_share": p.traded.mean()})
    g = df.groupby("q", observed=True).agg(stocks=("spread", "size"), median_daily_turnover_Rs_mn=("turnover", lambda s: s.median() / 1e6),
                                           median_spread=("spread", "median"), traded_share=("traded_share", "median"))
    g["round_trip_cost"] = 2 * FEE + g["median_spread"]
    for c in ("median_spread", "round_trip_cost", "traded_share"):
        g[c] = (100 * g[c]).round(2)
    g["median_daily_turnover_Rs_mn"] = g["median_daily_turnover_Rs_mn"].round(2)
    return g.reset_index()


def _forward(p, sym, i, k):
    S = p.sessions
    if i + k >= len(S):
        return np.nan
    r = p.window_ret(sym, S[i], S[i + k])
    return np.nan if r is None else r - p.bench_ret(sym, S[i], S[i + k])


def limit_up(p) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Days a stock closed at the +25% cap (traded day, previous traded close >= Rs 2 so tick size
    can't fake it, no share event in the window): what happened from that close onwards."""
    S = p.sessions
    rows = []
    for s in p.close.columns:
        c = p.close[s]
        last = c.ffill().shift()
        r = c / last - 1
        for i in np.where((r >= LIMIT) & (last >= 2) & p.traded[s])[0]:
            if i == 0 or p.contaminated(s, S[i - 1], S[min(i + 20, len(S) - 1)]):
                continue
            nxt = r.iloc[i + 1] if i + 1 < len(S) and p.traded[s].iloc[i + 1] else np.nan
            rows.append({"symbol": s, "date": S[i], "move": r.iloc[i], "run_length_before": int(((r.iloc[max(0, i - 5):i] >= LIMIT)).sum()),
                         "next_day": nxt, "next_day_limit_up": bool(nxt >= LIMIT) if pd.notna(nxt) else np.nan,
                         "d1": _forward(p, s, i, 1), "d5": _forward(p, s, i, 5), "d20": _forward(p, s, i, 20),
                         "turnover": p.turnover[s].iloc[i]})
    x = pd.DataFrame(rows)
    x["day0"] = x["date"]
    x["first_in_run"] = x["run_length_before"] == 0
    summ = []
    for name, g in (("all limit-up closes", x), ("first limit-up of a run", x[x["first_in_run"]]),
                    ("second or later in a run", x[~x["first_in_run"]])):
        row = {"group": name, "events": len(g), "stocks": g["symbol"].nunique(),
               "p_next_day_limit_up": round(g["next_day_limit_up"].mean(), 2)}
        for c in ("d1", "d5", "d20"):
            m, t, n = stats.clustered_mean(g[c], stats.week(g["day0"]))
            row[f"{c}%"], row[f"{c}_t"] = round(100 * m, 2), round(t, 2)
            row[f"{c}_median%"] = round(100 * g[c].median(), 2)
        summ.append(row)
    return x, pd.DataFrame(summ)


def news_vs_noise(p, ann: pd.DataFrame, threshold: float = 0.08) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Large abnormal moves (|stock - size benchmark| >= threshold on a traded day): those with a
    company announcement published since the previous close vs those without. Does the move
    continue (news) or reverse (noise)? Measured from that day's close, as a signed continuation."""
    S = p.sessions
    news_days = set()
    for _, a in ann.iterrows():
        d = events.day0(a["ts"], S)
        if d:
            news_days.add((a["symbol"], d))
    bench = p.ew_size
    rows = []
    for s in p.ret.columns:
        t = p.size_tercile.get(s)
        if t is None or pd.isna(t):
            continue
        ab = (p.ret[s] - bench[t]).where(p.traded[s])
        for i in np.where(ab.abs() >= threshold)[0]:
            if i + 1 >= len(S) or p.contaminated(s, S[max(i - 1, 0)], S[min(i + 20, len(S) - 1)]):
                continue
            if p.ret[s].iloc[i] >= LIMIT:       # limit-locked closes are studied separately
                continue
            sign = np.sign(ab.iloc[i])
            rows.append({"symbol": s, "day0": S[i], "move": ab.iloc[i], "news": (s, S[i]) in news_days,
                         "cont_d1": sign * _forward(p, s, i, 1), "cont_d5": sign * _forward(p, s, i, 5),
                         "cont_d20": sign * _forward(p, s, i, 20)})
    x = pd.DataFrame(rows)
    x["direction"] = np.where(x["move"] > 0, "up", "down")
    summ = []
    for (news, d), g in x.groupby(["news", "direction"]):
        row = {"news": "announcement" if news else "no announcement", "direction": d, "moves": len(g)}
        for c in ("cont_d1", "cont_d5", "cont_d20"):
            m, t, n = stats.clustered_mean(g[c], stats.week(g["day0"]))
            row[f"{c}%"], row[f"{c}_t"] = round(100 * m, 2), round(t, 2)
        summ.append(row)
    return x, pd.DataFrame(summ)


def lead_lag(p) -> pd.DataFrame:
    """Daily autocorrelation of the market and size portfolios, and whether yesterday's large-cap
    return predicts today's small-cap return (Newey-West t, 5 lags)."""
    rows = []
    series = {"ASPI": p.mkt, "equal-weighted": p.ew, "small third": p.ew_size[0], "middle third": p.ew_size[1],
              "large third": p.ew_size[2]}
    for name, s in series.items():
        s = s.dropna()
        rows.append({"series": name, "ac1": round(s.autocorr(1), 3), "ac2": round(s.autocorr(2), 3),
                     "ac5": round(s.autocorr(5), 3), "n": len(s)})
    out = pd.DataFrame(rows)
    # predictive regression small(t) = a + b large(t-1)
    df = pd.DataFrame({"small": p.ew_size[0], "large_lag": p.ew_size[2].shift(), "small_lag": p.ew_size[0].shift()}).dropna()
    X = np.column_stack([np.ones(len(df)), df["large_lag"], df["small_lag"]])
    beta, *_ = np.linalg.lstsq(X, df["small"].to_numpy(), rcond=None)
    resid = df["small"].to_numpy() - X @ beta
    # Newey-West covariance
    n, L = len(df), 5
    XtX_inv = np.linalg.inv(X.T @ X)
    S0 = (X * resid[:, None]).T @ (X * resid[:, None])
    for l in range(1, L + 1):
        w = 1 - l / (L + 1)
        G = (X[l:] * resid[l:, None]).T @ (X[:-l] * resid[:-l, None])
        S0 += w * (G + G.T)
    V = XtX_inv @ S0 @ XtX_inv
    tstats = beta / np.sqrt(np.diag(V))
    out.attrs["regression"] = {"b_large_lag": round(float(beta[1]), 3), "t_large_lag": round(float(tstats[1]), 2),
                               "b_small_lag": round(float(beta[2]), 3), "t_small_lag": round(float(tstats[2]), 2), "days": n}
    return out


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    p = panel.load()
    ann = events.announcements()
    c = costs(p)
    c.to_csv(OUT / "micro_costs.csv", index=False)
    print(c.to_string(index=False))
    x, s = limit_up(p)
    x.to_csv(OUT / "micro_limit_up_events.csv", index=False, float_format="%.6g")
    s.to_csv(OUT / "micro_limit_up.csv", index=False)
    print(s.to_string(index=False))
    x, s = news_vs_noise(p, ann)
    x.to_csv(OUT / "micro_big_moves.csv", index=False, float_format="%.6g")
    s.to_csv(OUT / "micro_news_vs_noise.csv", index=False)
    print(s.to_string(index=False))
    ll = lead_lag(p)
    ll.to_csv(OUT / "micro_autocorrelation.csv", index=False)
    pd.DataFrame([ll.attrs["regression"]]).to_csv(OUT / "micro_lead_lag.csv", index=False)
    print(ll.to_string(index=False))
    print(ll.attrs["regression"])


if __name__ == "__main__":
    main()
