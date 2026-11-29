"""Event-study engine and the statistics used throughout (docs/RESEARCH.md §2).

In plain words: for each news moment, measures how the stock did compared with similar stocks just
before the news, on the day the news hit, and over the days and weeks after. Then it checks whether
the average is bigger than luck would explain, allowing for the fact that many companies publish in
the same week.

Windows (sessions relative to day 0, the first close after publication):
  pre      close(-6) -> close(-1)    run-up / leakage
  react    close(-1) -> close(0)     the first-day reaction
  d1..d40  close(0)  -> close(+k)    drift you could still capture by trading at the day-0 close
Abnormal return = stock total return - benchmark (equal-weighted size tercile by default).
Standard errors are clustered by the calendar week of day 0.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from .events import day0, timing

WINDOWS = {"pre": (-6, -1), "react": (-1, 0), "d1": (0, 1), "d5": (0, 5), "d10": (0, 10), "d20": (0, 20), "d40": (0, 40)}


def event_returns(panel, ev: pd.DataFrame, bench: str = "size", windows=WINDOWS) -> pd.DataFrame:
    """Adds day0, timing and abnormal returns for each window to a frame with `symbol` and `ts`."""
    sess = panel.sessions
    sset = set(sess)
    pos = {d: i for i, d in enumerate(sess)}
    rows = []
    for _, e in ev.iterrows():
        sym = e["symbol"]
        if sym not in panel.tri.columns:
            continue
        d = day0(e["ts"], sess)
        if d is None:
            continue
        i0 = pos[d]
        out = {"day0": d, "timing": timing(e["ts"], sset)}
        for name, (a, b) in windows.items():
            if i0 + a < 0 or i0 + b >= len(sess):
                out[name] = np.nan
                continue
            d0, d1 = sess[i0 + a], sess[i0 + b]
            r = panel.window_ret(sym, d0, d1)
            out[name] = np.nan if r is None else r - panel.bench_ret(sym, d0, d1, bench)
        # was the stock traded on day 0 (else the "reaction" is stale)
        out["traded0"] = bool(panel.traded.at[d, sym])
        rows.append({**e.to_dict(), **out})
    return pd.DataFrame(rows)


def clustered_mean(x: pd.Series, cluster: pd.Series) -> tuple[float, float, int]:
    """Mean, cluster-robust t-statistic and N (clusters = groups of correlated observations)."""
    m = x.notna() & cluster.notna()
    x, cl = x[m].astype(float), cluster[m]
    n = len(x)
    if n < 3:
        return (float(x.mean()) if n else np.nan), np.nan, n
    mu = x.mean()
    g = (x - mu).groupby(cl).sum()
    k = len(g)
    if k < 2:
        return float(mu), np.nan, n
    var = (g ** 2).sum() / n ** 2 * k / (k - 1)
    return float(mu), float(mu / math.sqrt(var)) if var > 0 else np.nan, n


def week(d: pd.Series) -> pd.Series:
    return pd.to_datetime(d).dt.to_period("W").astype(str)


def summarise(er: pd.DataFrame, cols=("pre", "react", "d1", "d5", "d10", "d20", "d40"), by=None) -> pd.DataFrame:
    """Mean abnormal return (%), clustered t and N per window, optionally per group."""
    out = []
    groups = [(None, er)] if by is None else list(er.groupby(by))
    for key, g in groups:
        row = {"group": key, "events": len(g)}
        cl = week(g["day0"])
        for c in cols:
            mu, t, n = clustered_mean(g[c], cl)
            row[f"{c}_mean%"] = round(100 * mu, 2) if not np.isnan(mu) else np.nan
            row[f"{c}_t"] = round(t, 2) if not np.isnan(t) else np.nan
        out.append(row)
    return pd.DataFrame(out)


def newey_west_t(x: pd.Series, lags: int) -> tuple[float, float]:
    """Mean and Newey-West t-statistic of a time series (for overlapping returns)."""
    x = x.dropna().astype(float)
    n = len(x)
    if n < 3:
        return float(x.mean()) if n else np.nan, np.nan
    mu = x.mean()
    e = x - mu
    v = (e ** 2).sum() / n
    for l in range(1, min(lags, n - 1) + 1):
        w = 1 - l / (lags + 1)
        v += 2 * w * (e[l:].values * e[:-l].values).sum() / n
    se = math.sqrt(v / n) if v > 0 else np.nan
    return float(mu), float(mu / se) if se else np.nan


def bh_fdr(pvals: list[float], q: float = 0.10) -> list[bool]:
    """Benjamini-Hochberg: which hypotheses survive a false-discovery rate of q."""
    p = np.asarray(pvals, dtype=float)
    order = np.argsort(p)
    m = len(p)
    passed = np.zeros(m, bool)
    thresh = q * (np.arange(1, m + 1)) / m
    ok = p[order] <= thresh
    if ok.any():
        k = np.max(np.where(ok)[0])
        passed[order[: k + 1]] = True
    return passed.tolist()


def t_to_p(t: float) -> float:
    """Two-sided p-value from a t-statistic (normal approximation)."""
    if t is None or np.isnan(t):
        return np.nan
    return math.erfc(abs(t) / math.sqrt(2))
