"""Clean daily panel for research: corporate-action-adjusted total-return indices, benchmarks,
liquidity and spread estimates.

In plain words: turns the saved daily prices into "what one rupee invested in each stock would be
worth each day", with dividends added back and splits fixed, so that returns between any two dates
can be compared fairly. Days spoiled by share events we haven't confirmed are marked so they can be
left out.

Conventions
- Sessions = days on which ASPI has a value.
- A stock's total-return index (TRI) moves only on days it trades; on other days it carries the last
  traded level forward. A return between two sessions is the ratio of TRI levels.
- Returns use confirmed corporate actions only (cse.corpactions.effective). Unconfirmed actions
  (cse.corpactions.pending_review) whose ex-date falls in a window make that window unusable for the
  stock: `contaminated(sym, d0, d1)`.
- Benchmarks: ASPI (cap-weighted price index) and an equal-weighted index of all ordinary shares
  (same stale-price convention), plus equal-weighted size-tercile indices.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

import numpy as np
import pandas as pd

from cse import corpactions, metrics, storage
from cse.config import ROOT
from cse.fetch import Paths
from cse.returns import total_returns

EQUITY = (".N0000", ".X0000")


@dataclass
class Panel:
    sessions: list[str]
    close: pd.DataFrame          # unadjusted close, traded sessions only (NaN otherwise)
    tri: pd.DataFrame            # total-return index, carried forward over non-trading sessions
    ret: pd.DataFrame            # daily TRI return (0 on non-trading sessions after the first trade)
    traded: pd.DataFrame         # bool
    volume: pd.DataFrame
    turnover: pd.DataFrame       # real turnover where the daily feed has it, else close x volume
    high: pd.DataFrame
    low: pd.DataFrame
    aspi: pd.Series              # ASPI level
    pending: dict[str, list[str]] = field(default_factory=dict)   # symbol -> ex-dates of unconfirmed actions
    issued: dict[str, float] = field(default_factory=dict)

    # --- benchmarks -----------------------------------------------------------------------------
    @cached_property
    def mkt(self) -> pd.Series:
        return self.aspi.pct_change()

    @cached_property
    def ew(self) -> pd.Series:
        """Equal-weighted daily return of every ordinary share that has started trading."""
        r = self.ret.where(self.tri.notna())
        return r.mean(axis=1)

    @cached_property
    def mcap(self) -> pd.DataFrame:
        """Approximate market value: unadjusted close (carried forward) x today's shares issued.
        Used for size ranks only (a split changes the count and the price in opposite directions)."""
        last = self.close.ffill()
        shares = pd.Series({s: self.issued.get(s, np.nan) for s in last.columns})
        return last * shares

    @cached_property
    def size_tercile(self) -> pd.Series:
        """Size tercile (0 small .. 2 large) by median approximate market value over the sample."""
        m = self.mcap.median()
        return pd.qcut(m.rank(method="first"), 3, labels=False)

    @cached_property
    def ew_size(self) -> pd.DataFrame:
        r = self.ret.where(self.tri.notna())
        out = {}
        for t in range(3):
            cols = self.size_tercile.index[self.size_tercile == t]
            out[t] = r[cols].mean(axis=1)
        return pd.DataFrame(out)

    def level(self, series: pd.Series) -> pd.Series:
        return (1 + series.fillna(0)).cumprod()

    @cached_property
    def ew_level(self) -> pd.Series:
        return self.level(self.ew)

    @cached_property
    def ew_size_level(self) -> pd.DataFrame:
        return pd.DataFrame({t: self.level(self.ew_size[t]) for t in self.ew_size})

    # --- helpers --------------------------------------------------------------------------------
    def idx(self, d: str) -> int:
        return self.sessions.index(d)

    def contaminated(self, sym: str, d0: str, d1: str) -> bool:
        return any(d0 < x <= d1 for x in self.pending.get(sym, []))

    def window_ret(self, sym: str, d0: str, d1: str) -> float | None:
        """Total return from the close of session d0 to the close of session d1 (carried-forward levels)."""
        if self.contaminated(sym, d0, d1):
            return None
        a, b = self.tri.at[d0, sym], self.tri.at[d1, sym]
        if pd.isna(a) or pd.isna(b) or a <= 0:
            return None
        return float(b / a - 1)

    def bench_ret(self, sym: str, d0: str, d1: str, kind: str = "size") -> float:
        if kind == "aspi":
            return float(self.aspi[d1] / self.aspi[d0] - 1)
        if kind == "ew":
            return float(self.ew_level[d1] / self.ew_level[d0] - 1)
        t = self.size_tercile.get(sym)
        lv = self.ew_size_level[t] if t is not None and not pd.isna(t) else self.ew_level
        return float(lv[d1] / lv[d0] - 1)

    # --- liquidity and cost estimates ------------------------------------------------------------
    @cached_property
    def spread_chl(self) -> pd.Series:
        """Abdi-Ranaldo (2017) close-high-low effective spread estimate per stock, from days on which
        the stock traded on two consecutive sessions."""
        c, h, l = np.log(self.close), np.log(self.high), np.log(self.low)
        eta = (h + l) / 2
        prod = (c - eta) * (c - eta.shift(-1))
        both = self.traded & self.traded.shift(-1, fill_value=False)
        m = prod.where(both).mean()
        return np.sqrt((4 * m).clip(lower=0))

    @cached_property
    def median_turnover(self) -> pd.Series:
        return self.turnover.where(self.traded, 0.0).median()


def load(root: Path = ROOT) -> Panel:
    paths = Paths(root)
    prices = metrics.load_prices(paths.prices)
    prices = prices[prices["symbol"].str.endswith(EQUITY)]
    indices = metrics.load_indices(paths.indices)
    aspi = indices[indices["index"] == "ASI"].set_index("date")["value"].astype(float).sort_index()
    sessions = list(aspi.index)

    def piv(col):
        return prices.pivot(index="date", columns="symbol", values=col).reindex(sessions).astype(float)

    close, volume = piv("close"), piv("volume")
    high, low = piv("high"), piv("low")
    real = pd.to_numeric(prices["turnover"], errors="coerce")
    prices = prices.assign(to=real.fillna(pd.to_numeric(prices["turnover_est"], errors="coerce")))
    turnover = piv("to")
    traded = close.notna()

    rows = storage.read_rows(paths.history / "corporate_actions.csv")
    reviews = corpactions.load_reviews(root / "config" / "corporate_actions_review.yaml")
    actions = corpactions.effective(rows, reviews)
    by_sym: dict[str, list[dict]] = {}
    for a in actions:
        by_sym.setdefault(a["symbol"], []).append(a)
    pending: dict[str, list[str]] = {}
    for r in corpactions.pending_review(rows, reviews):
        if r["ex_date"]:
            pending.setdefault(r["symbol"], []).append(r["ex_date"])

    tri = {}
    for s in close.columns:
        c = close[s].dropna()
        if len(c) < 2:
            continue
        tr = total_returns(c, sorted(by_sym.get(s, []), key=lambda a: a["ex_date"]))
        tri[s] = tr["tri"].reindex(sessions).ffill()
    tri = pd.DataFrame(tri)
    ret = tri.pct_change(fill_method=None)
    from cse.ownership.analyse import load_market
    issued = load_market(root).issued
    cols = tri.columns
    return Panel(sessions, close[cols], tri, ret, traded[cols], volume[cols], turnover[cols], high[cols], low[cols],
                 aspi, pending, issued)


if __name__ == "__main__":
    p = load()
    print(f"{len(p.sessions)} sessions {p.sessions[0]}..{p.sessions[-1]}, {p.tri.shape[1]} stocks")
    print("median CHL spread", round(float(p.spread_chl.median()), 4))
