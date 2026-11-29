"""Event studies: how fast do CSE prices absorb news? (docs/RESEARCH.md §3)

In plain words: for each kind of company news, compares the stock with similar stocks on the day the
news hit and over the weeks after. If prices kept moving the same way for weeks, someone who acted at
the end of the first day could profit; if the move is all on day one, only being first counts.

    python -m research.study_events     -> research/output/events_*.csv
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from cse import corpactions, storage
from cse.config import ROOT

from . import events, panel, stats

OUT = ROOT / "research" / "output"
COLS = ("pre", "react", "d1", "d5", "d10", "d20", "d40")


def _price_before(p, er: pd.DataFrame) -> pd.Series:
    pos = {d: i for i, d in enumerate(p.sessions)}
    cl = p.close.ffill()
    return pd.Series([cl.at[p.sessions[pos[d] - 1], s] if pos[d] > 0 else np.nan for d, s in zip(er["day0"], er["symbol"])],
                     index=er.index)


def earnings(p) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Surprise = (EPS - the report's own prior-year comparative) / price before the news."""
    e = events.earnings()
    e = e[e["comp"].notna()]
    er = stats.event_returns(p, e)
    er["px"] = _price_before(p, er)
    er["sue"] = (er["eps"] - er["comp"]) / er["px"]
    er = er[np.isfinite(er["sue"])].copy()
    er["tercile"] = pd.qcut(er["sue"].rank(method="first"), 3, labels=["1 worst", "2 middle", "3 best"])
    er["direction"] = np.where(er["sue"] > 0, "earnings up", "earnings down")
    summ = pd.concat([stats.summarise(er, COLS, by="tercile").assign(split="surprise tercile"),
                      stats.summarise(er, COLS, by="direction").assign(split="direction")])
    return er, summ


def dividends(p, ann) -> tuple[pd.DataFrame, pd.DataFrame]:
    d = events.dividends(ann=ann)
    er = stats.event_returns(p, d)
    er["px"] = _price_before(p, er)
    er["yield"] = er["dps"] / er["px"]
    er = er[np.isfinite(er["yield"])].sort_values("ts").copy()
    er["prev_dps"] = er.groupby("symbol")["dps"].shift()
    er["change"] = np.select([er["prev_dps"].isna(), er["dps"] > er["prev_dps"] * 1.001, er["dps"] < er["prev_dps"] * 0.999],
                             ["first in sample", "increase", "decrease"], "same")
    er["yield_tercile"] = pd.qcut(er["yield"].rank(method="first"), 3, labels=["1 low", "2 mid", "3 high"])
    summ = pd.concat([stats.summarise(er, COLS, by="yield_tercile").assign(split="yield tercile"),
                      stats.summarise(er, COLS, by="change").assign(split="vs previous dividend")])
    return er, summ


def ex_dividend(p, fee: float = 0.0112, wht: float = 0.15) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Ex-date: does the price fall by the dividend? Abnormal total return from the last cum-dividend
    close to the ex-date close, both sessions traded, no other action in between."""
    rows = storage.read_rows(ROOT / "data/history/corporate_actions.csv")
    acts = corpactions.effective(rows, corpactions.load_reviews(ROOT / "config/corporate_actions_review.yaml"))
    S = p.sessions
    pos = {d: i for i, d in enumerate(S)}
    out = []
    for a in acts:
        if a["type"] != "cash_dividend" or a["symbol"] not in p.tri.columns:
            continue
        s, D = a["symbol"], a["amount_per_share"]
        ex = next((d for d in S if d >= a["ex_date"]), None)
        if ex is None or pos[ex] == 0:
            continue
        cum = S[pos[ex] - 1]
        if not (p.traded.at[cum, s] and p.traded.at[ex, s]) or p.contaminated(s, cum, ex):
            continue
        if any(b["symbol"] == s and b["type"] != "cash_dividend" and cum < b["ex_date"] <= ex for b in acts):
            continue
        pc, pe = p.close.at[cum, s], p.close.at[ex, s]
        bench = p.bench_ret(s, cum, ex)
        out.append({"symbol": s, "ex": ex, "dps": D, "yield": D / pc, "drop_ratio": (pc - pe) / D,
                    "abnormal": (pe + D) / pc - 1 - bench,
                    "capture_net": (pe + D * (1 - wht)) / pc - 1 - bench - 2 * fee - p.spread_chl.get(s, np.nan)})
    x = pd.DataFrame(out)
    x["yield_quartile"] = pd.qcut(x["yield"].rank(method="first"), 4, labels=["1", "2", "3", "4"])
    x["week"] = stats.week(x["ex"])
    summ = []
    for q, g in x.groupby("yield_quartile", observed=True):
        m, t, n = stats.clustered_mean(g["abnormal"], g["week"])
        summ.append({"yield_quartile": q, "n": n, "median_yield%": round(100 * g["yield"].median(), 2),
                     "median_drop_ratio": round(g["drop_ratio"].median(), 2), "abnormal_mean%": round(100 * m, 2), "t": round(t, 2),
                     "one_day_capture_net_mean%": round(100 * g["capture_net"].mean(), 2)})
    return x, pd.DataFrame(summ)


def dealings(p, ann) -> tuple[pd.DataFrame, pd.DataFrame]:
    dl = events.dealings(ann=ann)
    dl = dl[(dl["buy"] > 0) | (dl["sell"] > 0)]
    er = stats.event_returns(p, dl)
    mc = p.mcap
    er["mcap"] = [mc.at[d, s] for d, s in zip(er["day0"], er["symbol"])]
    er["side"] = np.where(er["net"] > 0, "net buy", "net sell")
    er["account"] = np.where(er["related"], "related account", "own account")
    rows = [stats.summarise(er, COLS, by="side").assign(split="all notices")]
    # robustness for sells: one notice per company per 30 days; and own vs related account
    s = er[er["side"] == "net sell"].sort_values("ts")
    keep, last = [], {}
    for i, r in s.iterrows():
        if r["symbol"] in last and (r["ts"] - last[r["symbol"]]).days < 30:
            continue
        last[r["symbol"]] = r["ts"]
        keep.append(i)
    first = s.loc[keep]
    rows.append(stats.summarise(first, COLS).assign(split="net sells, first per company per 30 days", group="net sell"))
    rows.append(stats.summarise(first, COLS, by="account").assign(split="net sells (first per 30 days) by account"))
    b = er[er["side"] == "net buy"].sort_values("ts")
    rows.append(stats.summarise(b, COLS, by="account").assign(split="net buys by account"))
    summ = pd.concat(rows)
    # per-company averages (each company counted once)
    per = []
    for side, g in er.groupby("side"):
        for c in ("d20", "d40"):
            m = g.groupby("symbol")[c].mean().dropna()
            per.append({"side": side, "window": c, "companies": len(m), "mean%": round(100 * m.mean(), 2),
                        "t": round(m.mean() / m.std(ddof=1) * np.sqrt(len(m)), 2), "median%": round(100 * m.median(), 2),
                        "share_negative": round((m < 0).mean(), 2)})
    return er, pd.concat([summ, pd.DataFrame(per).assign(split="per-company average")])


def categories(p, ann) -> tuple[pd.DataFrame, pd.DataFrame]:
    er = stats.event_returns(p, ann)
    er = er[er["traded0"]]
    res = []
    for cat, g in er.groupby("category"):
        if len(g) < 20 or g["day0"].nunique() < 15:
            continue
        cl = stats.week(g["day0"])
        row = {"category": cat, "events": len(g), "share_after_close": round((g["timing"] == "after close").mean(), 2),
               "mean_abs_react%": round(100 * g["react"].abs().mean(), 2)}
        for c in ("react", "d5", "d20"):
            m, t, n = stats.clustered_mean(g[c], cl)
            row[f"{c}%"], row[f"{c}_t"] = round(100 * m, 2), round(t, 2)
        m, t, n = stats.clustered_mean(np.sign(g["react"]) * g["d20"], cl)
        row["continuation20%"], row["continuation20_t"] = round(100 * m, 2), round(t, 2)
        res.append(row)
    r = pd.DataFrame(res).sort_values("events", ascending=False)
    # false-discovery control across every category x window tested
    tests = [(i, c) for i in r.index for c in ("react_t", "d5_t", "d20_t", "continuation20_t")]
    passed = stats.bh_fdr([stats.t_to_p(r.at[i, c]) for i, c in tests], q=0.10)
    for (i, c), ok in zip(tests, passed):
        r.at[i, c.replace("_t", "_fdr10")] = bool(ok)
    return er, r


def main() -> dict:
    OUT.mkdir(parents=True, exist_ok=True)
    p = panel.load()
    ann = events.announcements()
    summary = {}
    for name, fn in (("earnings", lambda: earnings(p)), ("dividends", lambda: dividends(p, ann)),
                     ("exdividend", lambda: ex_dividend(p)), ("dealings", lambda: dealings(p, ann)),
                     ("categories", lambda: categories(p, ann))):
        ev, summ = fn()
        keep = [c for c in ev.columns if c not in ("ts",)] if name != "categories" else ["aid", "symbol", "category", "day0", "timing", *COLS]
        ev[keep].to_csv(OUT / f"events_{name}.csv", index=False, float_format="%.6g")
        summ.to_csv(OUT / f"events_{name}_summary.csv", index=False)
        summary[name] = len(ev)
        print(f"{name}: {len(ev)} events")
    return summary


if __name__ == "__main__":
    main()
