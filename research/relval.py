"""Relative value without short selling: switching between a company's voting (N) and non-voting (X)
shares, and rights entitlements against the shares.

In plain words: the same company sometimes has two kinds of shares that pay the same dividends but
trade at different prices. When the gap between them is unusually wide, owning the cheap one and
swapping back later can earn a little extra, if the gap closes by more than the cost of swapping.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

FEE = 0.0112          # per side, the record's cost_per_side


def switch_backtest(p, company: str, k: float = 2.0, window: int = 60, min_periods: int = 40) -> dict:
    """Hold the N or X line of `company`. Signal on day t's close (z-score of log X/N price ratio vs its
    trailing `window`), trade at day t+1's close. Switching costs: fee and half the estimated spread on
    both legs. Returns daily excess return of the switching book over holding N throughout."""
    n, x = company + ".N0000", company + ".X0000"
    both = p.traded[n] & p.traded[x]
    lr = np.log(p.close[x] / p.close[n]).where(both).ffill()
    mu = lr.rolling(window, min_periods=min_periods).mean()
    sd = lr.rolling(window, min_periods=min_periods).std()
    z = (lr - mu) / sd
    rn, rx = p.ret[n].fillna(0), p.ret[x].fillna(0)
    cost = 2 * FEE + (p.spread_chl[n] + p.spread_chl[x]) / 2
    hold = "N"
    book, switches = [], 0
    sessions = p.sessions
    pending = None
    for i, d in enumerate(sessions):
        if pending is not None and both.iloc[i]:          # execute yesterday's signal at today's close
            hold, pending = pending, None
            switches += 1
            r = (rn.iloc[i] if hold == "X" else rx.iloc[i])  # return earned today on the line we sold at the close
            book.append(r - cost - rn.iloc[i])
        else:
            book.append((rx.iloc[i] if hold == "X" else rn.iloc[i]) - rn.iloc[i])
        zi = z.iloc[i]
        if pd.isna(zi):
            continue
        if hold == "N" and zi < -k:
            pending = "X"
        elif hold == "X" and zi > k:
            pending = "N"
    s = pd.Series(book, index=sessions)
    start = z.first_valid_index()
    s = s.loc[start:] if start else s.iloc[0:0]
    return {"company": company, "days": len(s), "switches": switches, "excess_total%": round(100 * float((1 + s).prod() - 1), 2),
            "excess_ann%": round(100 * float((1 + s).prod() ** (250 / max(len(s), 1)) - 1), 2),
            "cost_per_switch%": round(100 * float(cost), 2)}


def rights_scan(root=None) -> pd.DataFrame:
    """Every session on which a rights entitlement (.R) and its share both traded (daily feed, from
    2026-10-02): intrinsic value per right = share price - subscription price (one right subscribes
    one new share), the discount at the closes, and a worst-case discount using the right's high and
    the share's low of the day. Terms come from the rights rows in corporate_actions.csv (needs_review
    rows carry ratio and price read from the announcement; the evidence sheet checks them)."""
    import glob
    import json
    from pathlib import Path
    from cse import storage
    from cse.config import ROOT
    root = root or ROOT
    terms = {}
    for r in storage.read_rows(root / "data/history/corporate_actions.csv"):
        if r["type"] == "rights" and r["subscription_price"] and r["ex_date"]:
            terms.setdefault(r["symbol"].split(".")[0], []).append((r["ex_date"], float(r["subscription_price"]), r["id"]))
    rows = []
    for f in sorted(glob.glob(str(root / "data/raw/20*/tradeSummary.json"))):
        d = Path(f).parent.name
        ts = {r["symbol"]: r for r in json.loads(Path(f).read_bytes())["reqTradeSummery"]}
        for sym, r in ts.items():
            if ".R" not in sym:
                continue
            code = sym.split(".")[0]
            share = ts.get(code + ".N0000")
            cand = [t for t in terms.get(code, []) if t[0] <= d]
            if not share or not cand:
                continue
            ex, k, rid = max(cand)
            intrinsic = share["closingPrice"] - k
            rows.append({"date": d, "right": sym, "terms_id": rid, "subscription": k, "share_close": share["closingPrice"],
                         "share_low": share["low"], "right_close": r["closingPrice"], "right_high": r["high"],
                         "right_turnover": r["turnover"], "intrinsic": round(intrinsic, 4),
                         "discount": round(intrinsic - r["closingPrice"], 4),
                         "discount_%_of_share": round(100 * (intrinsic - r["closingPrice"]) / share["closingPrice"], 2),
                         "worst_case_discount": round(share["low"] - k - r["high"], 4)})
    return pd.DataFrame(rows)


def switch_table(p, companies, ks=(1.5, 2.0, 2.5)) -> pd.DataFrame:
    """Net and gross (zero-cost) switching results for each company and threshold."""
    global FEE
    rows = []
    fee, sp = FEE, p.spread_chl.copy()
    for gross in (False, True):
        FEE = 0.0 if gross else fee
        p.__dict__["spread_chl"] = sp * 0 if gross else sp
        for c in companies:
            for k in ks:
                rows.append({**switch_backtest(p, c, k), "k": k, "costs": "none (gross)" if gross else "fees + spread"})
    FEE = fee
    p.__dict__["spread_chl"] = sp
    return pd.DataFrame(rows)


def main() -> None:
    from cse.config import ROOT
    from . import panel
    out = ROOT / "research" / "output"
    p = panel.load()
    pairs = [s.split(".")[0] for s in p.tri.columns if s.endswith(".X0000") and s.replace(".X0000", ".N0000") in p.tri.columns]
    pairs = [c for c in pairs if c != "NTB"]                      # excluded stock (conflict of interest)
    t = switch_table(p, pairs)
    t.to_csv(out / "relval_nx_switching.csv", index=False)
    print(t.groupby(["costs", "k"])["excess_total%"].agg(["mean", "median", lambda s: (s > 0).mean()]).round(2))
    r = rights_scan()
    r.to_csv(out / "relval_rights.csv", index=False)
    print(r.to_string(index=False))


if __name__ == "__main__":
    main()
