"""Refill sessions the daily fetch missed: `python -m cse.refill [--since YYYY-MM-DD] [--dry-run]`.

In plain words: The robot's catch-up trip. If it missed a day (it slept in, or turned up while the
market was still trading), that day's prices can no longer be read from the "today" page of the
exchange's website. They can still be read from each company's price-history chart, so this goes
back for them, checks the charts agree with the days it already has, and fills only the gaps.

Why it exists: tradeSummary serves only the current session, so a session no daily run collects
in time is gone from it for good. The history endpoints that `cse.backfill` uses still serve it.

What a refilled session gets, compared with a daily one (measured 2026-12-15 over the 10,117
stock-days and 1,012 index-days where both exist; docs/API_NOTES.md section 8):

- prices.csv, source=backfill, from companyChartDataByStock: close (identical on every
  overlapping day), high and low (identical on 99.9%), volume (includes negotiated/crossing trades,
  which tradeSummary's sharevolume leaves out: 1.7% of rows are higher), turnover empty and
  turnover_est = close x volume (decision D2), previous_close = the previous bar's close. Every
  equity, plus any other security (rights, unit trusts) with a stored price in the last 20 sessions.
- indices.csv: the 20 sector indices and S&P SL20 from chartData (identical on every overlapping
  day), source=backfill. ASPI's chartData history differs from the official close on 20 of 46
  days checked (by up to 0.23%), so ASI and S&P SL20 use the official figure from market.csv or
  dailyMarketSummery where one exists (source=daily); otherwise the chartData value (source=backfill,
  as in the original backfill).
- market.csv and the ASTRI / S&P SL20 TRI rows: dailyMarketSummery only, which serves the latest
  two sessions. Older sessions can't be refilled; the run reports them.
- Untouched responses under data/raw/<through>/refill/, including the dailyMarketSummery behind the official
  closes, TRI rows and market totals, so every refilled value can be replayed from its raw source.
- Not needed: announcements (the daily fetch picks up every unseen id from the rolling list) and the
  live record (it is never restated; its next update steps over the gap as it always has).

Which sessions: trading days (the ASPI history) from --since (default: the first daily session)
through the newest finished session, except the newest session while the daily fetch can still
collect it in full (`cse.fetch` takes precedence: it has turnover and the raw snapshot).
A session counts as missing when prices.csv has no row for it, or indices.csv no ASI row.

Before anything is written, the fetched histories are checked against the closes already stored
by the daily job; if fewer than 99% agree the run fails and writes nothing. Re-running is safe:
nothing already stored is written again.
"""
from __future__ import annotations

import argparse
import datetime as dt
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import storage
from .backfill import index_rows, price_rows
from .config import EQUITY_SUFFIXES, ROOT
from .fetch import Paths, log_run, market_rows, not_ready_reason, tri_rows
from .http import ApiError, CseClient
from .models import (DailyMarketSummary, IndexChart, MarketStatus, SectorList, SecurityList, StockChart,
                     ms_to_date, validate)

ASI_CHART = 1                         # chartData id of the ASPI, whose history is the trading calendar
PERIOD_ROWS = {2: 5, 3: 20, 4: 40, 5: 240}   # `period` -> daily bars served (docs/API_NOTES.md section 2)
RECENT_SESSIONS = 20                  # non-equities traded this recently are refilled too
MIN_AGREEMENT = 0.99                  # share of overlapping closes that must equal the stored daily close
OFFICIAL = {"ASI": "aspi", "S&P SL20": "spsl20"}   # index -> market.csv column with its official close


@dataclass
class Plan:
    latest: str                       # newest session the API serves (dailyMarketSummery)
    through: str | None               # newest session to refill
    note: str                         # why `through` is what it is
    calendar: list[str]               # trading sessions served by the ASPI history, oldest first
    since: str | None
    prices: list[str] = field(default_factory=list)     # sessions with no price rows
    indices: list[str] = field(default_factory=list)    # sessions with no ASI row
    market: list[str] = field(default_factory=list)     # no market row; dailyMarketSummery still serves it
    lost_market: list[str] = field(default_factory=list)  # no market row; no longer served anywhere
    dms_raw: bytes = field(default=b"", repr=False)       # the dailyMarketSummery response, kept with the refill

    @property
    def sessions(self) -> list[str]:
        return sorted(set(self.prices) | set(self.indices) | set(self.market))


def _dates(path: Path, column: str | None = None, value: str | None = None) -> set[str]:
    return {r["date"] for r in storage.read_rows(path) if column is None or r[column] == value}


def make_plan(client, paths: Paths, since: str | None = None) -> tuple[Plan, DailyMarketSummary]:
    status = validate(MarketStatus, client.call("marketStatus").data, "marketStatus")
    r_dms = client.call("dailyMarketSummery")
    dms = validate(DailyMarketSummary, r_dms.data, "dailyMarketSummery")
    latest = dms.latest.session.isoformat()
    cal_chart = validate(IndexChart, client.call("chartData", chartId=ASI_CHART, period=5).data, "chartData ASPI")
    calendar = sorted({ms_to_date(p.d).isoformat() for p in cal_chart.root})
    earlier = [d for d in calendar if d < latest]

    stored_daily = storage.last_daily_session(paths.prices)
    if stored_daily == latest:
        through, note = latest, f"{latest} is already stored by the daily fetch"
    else:
        reason = not_ready_reason(status.status, latest, client.call("tradeSummary").data)
        if reason is None:
            through = earlier[-1] if earlier else None
            note = f"{latest} is left to the daily fetch (`python -m cse.fetch`), which can still collect it in full"
        else:
            through, note = latest, f"{latest} can no longer be collected by the daily fetch ({reason})"

    if since is None:
        daily = sorted(_dates(paths.prices, "source", "daily"))
        since = daily[0] if daily else None
    plan = Plan(latest=latest, through=through, note=note, calendar=calendar, since=since, dms_raw=r_dms.raw)
    if through is None or since is None:
        return plan, dms
    window = [d for d in calendar if since <= d <= through]
    price_dates = _dates(paths.prices)
    asi_dates = {r["date"] for r in storage.read_rows(paths.indices) if r["index"] == "ASI"}
    market_dates = _dates(paths.market)
    served = {r.session.isoformat() for r in dms.rows}
    plan.prices = [d for d in window if d not in price_dates]
    plan.indices = [d for d in window if d not in asi_dates]
    plan.market = [d for d in window if d not in market_dates and d in served]
    plan.lost_market = [d for d in window if d not in market_dates and d not in served]
    return plan, dms


def _period(calendar: list[str], first_missing: str) -> int:
    """Smallest history period whose bars reach the session before `first_missing` (for previous_close)."""
    need = sum(1 for d in calendar if d >= first_missing) + 2   # + the bar before + a possible partial bar today
    return next((p for p, n in sorted(PERIOD_ROWS.items(), key=lambda kv: kv[1]) if n >= need), 5)


def _agreement(name: str, matched: int, total: int) -> None:
    if total == 0:
        raise ApiError(f"{name}: no day overlaps with stored daily data, so the history can't be checked")
    if matched / total < MIN_AGREEMENT:
        raise ApiError(f"{name}: only {matched}/{total} history values equal the stored daily ones "
                       f"(need {MIN_AGREEMENT:.0%}); the endpoint may have changed, nothing written")


def _with_change(rows: list[dict], known: dict[str, float], calendar: list[str]) -> list[dict]:
    """Set each new row's change against the previous session's value (stored or new)."""
    series = dict(known)
    series.update({r["date"]: r["value"] for r in rows})
    prev = {d: calendar[i - 1] for i, d in enumerate(calendar) if i}
    for r in rows:
        p = prev.get(r["date"])
        r["change"] = (r["value"] - series[p]) if p in series else None
    return rows


def run(client: CseClient | None = None, root: Path = ROOT, since: str | None = None,
        dry_run: bool = False) -> tuple[Plan, str]:
    paths = Paths(root)
    client = client or CseClient()
    try:
        plan, dms = make_plan(client, paths, since)
        if dry_run or not plan.sessions:
            return plan, ("nothing to refill" if not plan.sessions else "dry run: nothing fetched or written")
        through, cal = plan.through, plan.calendar
        raw_dir = paths.raw(through) / "refill"
        # The market summary is the source of the official ASPI and S&P SL20 closes, the TRI rows and the market
        # totals refilled below, so it is kept beside the history responses: every refilled value has its raw source.
        raw: dict[str, bytes] = {"dailyMarketSummery.json": plan.dms_raw} if plan.dms_raw else {}
        period = _period(cal, plan.sessions[0])

        prices: list[dict] = []
        n_securities = 0
        if plan.prices:
            r = client.call("allSecurityCode")
            securities = validate(SecurityList, r.data, "allSecurityCode").root
            raw["allSecurityCode.json"] = r.raw
            stored = storage.read_rows(paths.prices)
            recent = set([d for d in cal if d <= through][-RECENT_SESSIONS:])
            wanted = {r["symbol"] for r in stored if r["date"] in recent}
            daily_close = {(r["date"], r["symbol"]): float(r["close"]) for r in stored if r["source"] == "daily"}
            missing, matched, total = set(plan.prices), 0, 0
            for sec in securities:
                if not (sec.symbol.endswith(EQUITY_SUFFIXES) or sec.symbol in wanted):
                    continue
                r = client.call("companyChartDataByStock", stockId=sec.id, period=period)
                chart = validate(StockChart, r.data, f"companyChartDataByStock {sec.symbol}")
                raw[f"companyChartDataByStock/{sec.symbol}.json"] = r.raw
                n_securities += 1
                for row in price_rows(sec.symbol, chart):
                    known = daily_close.get((row["date"], sec.symbol))
                    if known is not None:
                        total += 1
                        matched += math.isclose(row["close"], known, rel_tol=1e-9)
                    if row["date"] in missing:
                        prices.append(row)
            _agreement("companyChartDataByStock closes", matched, total)

        indices: list[dict] = []
        official_asi, chart_asi = [], []
        if plan.indices:
            r = client.call("allSectors")
            sectors = validate(SectorList, r.data, "allSectors").root
            raw["allSectors.json"] = r.raw
            stored = storage.read_rows(paths.indices)
            market = {m["date"]: m for m in storage.read_rows(paths.market)}
            market.update({m["date"]: m for m in market_rows(dms)})     # still-served sessions
            missing, matched, total = set(plan.indices), 0, 0
            for s in sectors:
                r = client.call("chartData", chartId=s.sectorId, period=period)
                chart = validate(IndexChart, r.data, f"chartData {s.sectorId}")
                raw[f"chartData/{s.sectorId}.json"] = r.raw
                have = {x["date"]: x for x in stored if x["index"] == s.symbol}
                known = {d: float(x["value"]) for d, x in have.items()}
                new = []
                for row in index_rows(s.symbol, chart):
                    x = have.get(row["date"])
                    if x is not None and x["source"] == "daily" and s.symbol != "ASI":   # ASI history is known to differ
                        total += 1
                        matched += math.isclose(row["value"], float(x["value"]), rel_tol=1e-9)
                    if row["date"] not in missing or row["date"] in have:
                        continue
                    col = OFFICIAL.get(s.symbol)
                    official = market.get(row["date"], {}).get(col) if col else None
                    if official not in (None, ""):
                        row.update(value=float(official), source="daily")
                    if s.symbol == "ASI":
                        (official_asi if row["source"] == "daily" else chart_asi).append(row["date"])
                    new.append(row)
                indices += _with_change(new, known, cal)
            _agreement("chartData index values", matched, total)

        stored_idx = storage.read_rows(paths.indices)
        have_idx = {(r["date"], r["index"]) for r in stored_idx}
        for row in tri_rows(dms):
            if row["date"] in plan.sessions and (row["date"], row["index"]) not in have_idx:
                known = {r["date"]: float(r["value"]) for r in stored_idx if r["index"] == row["index"]}
                indices += _with_change([row], known, cal)
        market_new = [m for m in market_rows(dms) if m["date"] in plan.market]

        plans = {
            "prices": (paths.prices, *storage.plan_append(paths.prices, storage.PRICE_COLS,
                                                           sorted(prices, key=lambda r: (r["date"], r["symbol"])),
                                                           key=("date", "symbol"))),
            "indices": (paths.indices, *storage.plan_append(paths.indices, storage.INDEX_COLS,
                                                             sorted(indices, key=lambda r: (r["date"], r["index"])),
                                                             key=("date", "index"))),
            "market": (paths.market, *storage.plan_append(paths.market, storage.MARKET_COLS, market_new,
                                                           key=("date",))),
        }
        for rel, body in raw.items():
            storage.atomic_write_bytes(raw_dir / rel, body)
        added = {}
        for name, (path, content, n) in plans.items():
            if n:
                storage.atomic_write_bytes(path, content)
            added[name] = n

        refilled = sorted({r["date"] for r in prices} | {r["date"] for r in indices} | {m["date"] for m in market_new})
        lost = [d for d in plan.lost_market if d in refilled]
        msg = (f"refilled {', '.join(refilled) or 'nothing'}: " + ", ".join(f"{k} +{v}" for k, v in added.items())
               + f" ({n_securities} securities, history period {period})"
               + (f"; ASI official {','.join(official_asi)}" if official_asi else "")
               + (f"; ASI from price history {','.join(chart_asi)}" if chart_asi else "")
               + (f"; market totals and TRI no longer served for {','.join(lost)}" if lost else "")
               + f" ({client.calls} API calls)")
        log_run(paths, "refill", "ok", through, msg)
        return plan, msg
    except BaseException as exc:
        log_run(paths, "refill", "failed", None, f"{type(exc).__name__}: {exc}")
        raise


def describe(plan: Plan) -> str:
    lines = [f"API latest session {plan.latest}; refilling through {plan.through}: {plan.note}"]
    if plan.since and plan.calendar and plan.since < plan.calendar[0]:
        lines.append(f"sessions before {plan.calendar[0]} are beyond the API's history and can't be checked")
    for d in plan.sessions + [d for d in plan.lost_market if d not in plan.sessions]:
        parts = []
        if d in plan.prices:
            parts.append("prices")
        if d in plan.indices:
            parts.append("indices")
        if d in plan.market:
            parts.append("market totals + TRI (still served)")
        if d in plan.lost_market:
            parts.append("market totals + TRI: no longer served, can't be refilled")
        lines.append(f"  {d}: missing {'; '.join(parts)}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--since", type=dt.date.fromisoformat,
                    help="first session to consider (default: the first session the daily job stored)")
    ap.add_argument("--dry-run", action="store_true", help="list what is missing; fetch and write nothing")
    args = ap.parse_args(argv)
    try:
        plan, msg = run(since=args.since.isoformat() if args.since else None, dry_run=args.dry_run)
    except Exception as exc:
        sys.exit(f"refill failed: {exc}")
    print(describe(plan))
    print(msg)


if __name__ == "__main__":
    main()
