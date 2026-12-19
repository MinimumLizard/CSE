"""Daily data job: `python -m cse.fetch`.

In plain words: The nightly shopping trip. After the market closes it collects the day's prices,
index levels, market totals and new announcements, checks every one, and only then writes them into
the notebooks. If anything is wrong it writes nothing at all, so yesterday's good data stays safe.

1. Pull every endpoint the site needs, sequentially and politely (cse.http).
2. Validate every response (cse.models). Any failure aborts the run before anything is written.
3. Take the session date from the API (dailyMarketSummery.tradeDate), not the clock. If it
   equals the last stored daily session, append nothing and report "no new session".
4. Write untouched responses to data/raw/<session>/ and append to data/history/*.csv.

Between the open of a session and the end-of-day update (about 09:30-14:57 SLT) the API is
half-way between two sessions: tradeSummary already shows today's trades (closingPrice 0 until
the close) while dailyMarketSummery still shows yesterday. GitHub starts scheduled runs up to a
day late, so runs do land in that window. The run then ends as "not_ready": nothing is written
and it is not an error. A later run collects the session; a session no run catches in time is
filled from the history endpoints by cse.refill.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import sys
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from . import storage
from .config import ROOT, load_universe, resolve
from .http import ApiError, CseClient
from .models import (AnnouncementDetail, ApprovedAnnouncements, CompanyInfo, CompanyProfile, DailyMarketSummary,
                     FinancialAnnouncements, IndexTick, MarketStatus, MarketSummery, SectorList,
                     SecurityList, TradeSummary, ms_to_date, validate)

CDN = "https://cdn.cse.lk/"
TRI_INDICES = {"triasi": "ASTRI", "spt": "S&P SL20 TRI"}
# marketStatus values that mean "no trading under way". Only "Market Closed" has ever been seen
# (every saved data/raw/*/marketStatus.json). Anything else, including wording never seen before,
# is treated as "not closed": the run waits for a later one instead of guessing.
CLOSED_STATUSES = frozenset({"MARKET CLOSED"})


class NotReady(ApiError):
    """The API is between sessions (trading under way, or end-of-day figures not yet published).
    Expected when a scheduled run starts late; the run writes nothing and a later one retries."""


@dataclass(frozen=True)
class Outcome:
    status: str          # ok / no_new_session / not_ready
    message: str

    def __str__(self) -> str:
        return self.message


def market_closed(status: str) -> bool:
    return " ".join(status.upper().split()) in CLOSED_STATUSES


def not_ready_reason(status: str, dms_session: str, trade_data) -> str | None:
    """Why the API is not serving a finished session that matches dailyMarketSummery, or None.

    Uses the raw tradeSummary body so the check runs before strict validation (mid-session every
    closingPrice is 0, which would otherwise surface as a validation error). The data checks do not
    depend on the marketStatus wording, which has only ever been observed while closed."""
    if not market_closed(status):
        return f"market status is {status!r}, not closed"
    rows = trade_data.get("reqTradeSummery") if isinstance(trade_data, dict) else None
    if not rows:
        return None   # let validation report it
    stamps = [r.get("lastTradedTime") for r in rows if isinstance(r, dict)]
    stamps = [s for s in stamps if isinstance(s, (int, float))]
    newest = max(ms_to_date(s) for s in stamps).isoformat() if stamps else None
    if newest and newest > dms_session:
        return (f"tradeSummary already shows {newest} but dailyMarketSummery is still on {dms_session}: "
                f"end-of-day figures for {newest} are not published yet")
    if all(isinstance(r, dict) and r.get("closingPrice") == 0 for r in rows):
        return "closingPrice is 0 for every security: the session's closing prices are not set yet"
    return None


@dataclass
class Paths:
    root: Path

    @property
    def history(self) -> Path:
        return self.root / "data" / "history"

    @property
    def prices(self) -> Path:
        return self.history / "prices.csv"

    @property
    def indices(self) -> Path:
        return self.history / "indices.csv"

    @property
    def market(self) -> Path:
        return self.history / "market.csv"

    @property
    def announcements(self) -> Path:
        return self.history / "announcements.csv"

    @property
    def runs(self) -> Path:
        return self.root / "data" / "runs.csv"

    def raw(self, session: str) -> Path:
        return self.root / "data" / "raw" / session


@dataclass
class Snapshot:
    session: str
    raw: dict[str, bytes] = field(default_factory=dict)
    prices: list[dict] = field(default_factory=list)
    indices: list[dict] = field(default_factory=list)
    market: list[dict] = field(default_factory=list)
    announcements: list[dict] = field(default_factory=list)


def _norm_name(name: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", name.upper())


def doc_url(detail: AnnouncementDetail | None) -> str:
    if not detail or not detail.reqAnnouncementDocs:
        return ""
    d = detail.reqAnnouncementDocs[0]
    base = d.baseUrl if (d.baseUrl or "").startswith("https://") else CDN  # never emit a non-https href
    return base.rstrip("/") + "/" + quote(d.fileUrl.lstrip("/"), safe="/")


def announcement_detail(client: CseClient, aid: int) -> tuple[AnnouncementDetail | None, str | None, bytes]:
    """Typed detail first; "dates" and general items return 204 there and are served by
    getGeneralAnnouncementById instead (docs/API_NOTES.md §4 Q2). Returns (detail, endpoint, raw)."""
    for endpoint in ("getAnnouncementById", "getGeneralAnnouncementById"):
        r = client.call(endpoint, announcementId=aid)
        if r.status == 200 and r.data:
            return validate(AnnouncementDetail, r.data, f"{endpoint} {aid}"), endpoint, r.raw
    return None, None, b""


def tri_rows(dms: DailyMarketSummary) -> list[dict]:
    """ASPI TRI and S&P SL20 TRI rows for every session dailyMarketSummery serves (the latest two)."""
    out, rows = [], dms.rows
    for i, row in enumerate(rows):
        prev = rows[i + 1] if i + 1 < len(rows) else None
        for attr, name in TRI_INDICES.items():
            v = getattr(row, attr)
            if v is None:
                continue
            pv = getattr(prev, attr) if prev else None
            out.append({"date": row.session.isoformat(), "index": name, "value": v,
                        "change": (v - pv) if pv is not None else None, "source": "daily"})
    return out


def market_rows(dms: DailyMarketSummary) -> list[dict]:
    """market.csv rows for every session dailyMarketSummery serves (the latest two)."""
    return [{
        "date": row.session.isoformat(), "turnover": row.marketTurnover,
        "volume": row.volumeOfTurnOverNumber, "trades": row.tradesNo,
        "foreign_buy": row.equityForeignPurchase, "foreign_sell": row.equityForeignSales,
        "listed": row.listedCompanyNumber, "traded": row.tradeCompanyNumber,
        "market_cap": row.marketCap, "aspi": row.asi, "spsl20": row.spp, "astri": row.triasi,
        "spsl20_tri": row.spt, "per": row.per, "pbv": row.pbv, "dy": row.dy, "source": "daily",
    } for row in dms.rows]


def log_run(paths: Paths, command: str, status: str, session: str | None, message: str) -> None:
    row = {"run_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "command": command, "status": status, "session": session, "message": message[:300]}
    content, _ = storage.plan_append(paths.runs, storage.RUN_COLS, [row], key=storage.RUN_COLS)
    storage.atomic_write_bytes(paths.runs, content)


def collect(client: CseClient, paths: Paths, universe_path: Path | None = None) -> Snapshot | None:
    """Fetch and validate everything in memory. Returns None when there is no new session."""
    universe = load_universe(universe_path or paths.root / "config" / "universe.yaml")
    raw: dict[str, bytes] = {}

    def get(endpoint, model, name=None, **params):
        r = client.call(endpoint, **params)
        obj = validate(model, r.data, f"{endpoint} {params or ''}".strip())
        raw[name or f"{endpoint.replace('/', '_')}.json"] = r.raw
        return obj

    status = get("marketStatus", MarketStatus)
    securities = get("allSecurityCode", SecurityList).root
    resolve(universe, securities)  # exits naming any unknown symbol
    dms = get("dailyMarketSummery", DailyMarketSummary)
    session = dms.latest.session.isoformat()

    last = storage.last_daily_session(paths.prices)
    if last == session:
        return None
    if last and session < last:
        raise ApiError(f"API session {session} is older than the last stored session {last}")
    if not market_closed(status.status):
        raise NotReady(f"market status is {status.status!r}, not closed; refusing to snapshot a session in progress")

    r = client.call("tradeSummary")
    reason = not_ready_reason(status.status, session, r.data)
    if reason:
        raise NotReady(reason)
    trade = validate(TradeSummary, r.data, "tradeSummary")
    raw["tradeSummary.json"] = r.raw
    newest_trade = max(ms_to_date(r.lastTradedTime) for r in trade.reqTradeSummery).isoformat()
    if newest_trade != session:
        raise ApiError(f"tradeSummary is for {newest_trade} but dailyMarketSummery says {session}")
    sectors = get("allSectors", SectorList)
    get("aspiData", IndexTick)
    get("snpData", IndexTick)
    get("marketSummery", MarketSummery)

    for sym in universe.all_symbols:
        info = get("companyInfoSummery", CompanyInfo, f"companyInfoSummery/{sym}.json", symbol=sym)
        if info.reqSymbolInfo.symbol != sym:
            raise ApiError(f"companyInfoSummery for {sym} returned {info.reqSymbolInfo.symbol}")

    # Sector labels (Phase 2) come from companyProfile. Fetch it once for any ordinary share that
    # has no cached profile yet (in practice: new listings).
    have = {p.stem for p in (paths.root / "data" / "raw").glob("*/companyProfile/*.json")}
    for s in securities:
        if s.symbol.endswith((".N0000", ".X0000")) and s.symbol not in have:
            get("companyProfile", CompanyProfile, f"companyProfile/{s.symbol}.json", symbol=s.symbol)

    snap = Snapshot(session=session, raw=raw)

    for r in trade.reqTradeSummery:
        snap.prices.append({
            "date": session, "symbol": r.symbol, "close": r.closingPrice,
            "previous_close": r.previousClose or None, "high": r.high, "low": r.low,
            "volume": r.sharevolume, "turnover": r.turnover, "turnover_est": None, "source": "daily",
        })

    for s in sectors.root:
        snap.indices.append({"date": session, "index": s.symbol, "value": s.indexValue,
                             "change": s.change, "source": "daily"})
    snap.indices += tri_rows(dms)
    snap.market += market_rows(dms)

    # Announcements: the list has no symbol or PDF, so fetch detail once per new announcementId.
    by_name: dict[str, str] = {}
    for s in sorted(securities, key=lambda s: (not s.symbol.endswith(".N0000"), s.symbol)):
        by_name.setdefault(_norm_name(s.name), s.symbol.split(".")[0])
    known = {r["id"] for r in storage.read_rows(paths.announcements)}
    approved = get("approvedAnnouncement", ApprovedAnnouncements)
    for a in approved.approvedAnnouncements:
        aid = str(a.announcementId)
        if aid in known:
            continue
        detail, endpoint, body = announcement_detail(client, a.announcementId)
        if detail:
            raw[f"{endpoint}/{aid}.json"] = body
        symbol = (detail.reqBaseAnnouncement.symbol if detail else None) or by_name.get(_norm_name(a.company), "")
        snap.announcements.append({
            "id": aid, "date": a.date.isoformat(), "symbol": symbol, "company": a.company.strip(),
            "title": (a.remarks or "").strip() or a.announcementCategory.strip(),
            "category": a.announcementCategory.strip(), "url": doc_url(detail),
        })
    fin = get("getFinancialAnnouncement", FinancialAnnouncements)
    for f in fin.reqFinancialAnnouncemnets:
        snap.announcements.append({
            "id": f"F{f.id}", "date": f.date.isoformat(), "symbol": f.symbol or by_name.get(_norm_name(f.name), ""),
            "company": f.name.strip(), "title": f.fileText.strip(), "category": "FINANCIAL REPORT",
            "url": CDN + quote(f.path.lstrip("/"), safe="/"),
        })
    return snap


def commit(snap: Snapshot, paths: Paths) -> dict[str, int]:
    """Write a fully validated snapshot. Plans every CSV first so header errors abort early."""
    plans = {
        "prices": (paths.prices, *storage.plan_append(paths.prices, storage.PRICE_COLS, snap.prices,
                                                       key=("date", "symbol", "source"))),
        "indices": (paths.indices, *storage.plan_append(paths.indices, storage.INDEX_COLS, snap.indices,
                                                         key=("date", "index", "source"))),
        "market": (paths.market, *storage.plan_append(paths.market, storage.MARKET_COLS, snap.market,
                                                       key=("date", "source"))),
        "announcements": (paths.announcements, *storage.plan_append(
            paths.announcements, storage.ANNOUNCEMENT_COLS, snap.announcements, key=("id",))),
    }
    raw_dir = paths.raw(snap.session)
    for rel, body in snap.raw.items():
        storage.atomic_write_bytes(raw_dir / rel, body)
    added = {}
    for name, (path, content, n) in plans.items():
        if n:
            storage.atomic_write_bytes(path, content)
        added[name] = n
    return added


def run(client: CseClient | None = None, root: Path = ROOT, universe_path: Path | None = None) -> Outcome:
    paths = Paths(root)
    client = client or CseClient()
    try:
        snap = collect(client, paths, universe_path)
        if snap is None:
            msg = f"no new session (latest stored daily session {storage.last_daily_session(paths.prices)})"
            log_run(paths, "fetch", "no_new_session", storage.last_daily_session(paths.prices), msg)
            return Outcome("no_new_session", msg)
        added = commit(snap, paths)
        msg = f"session {snap.session}: " + ", ".join(f"{k} +{v}" for k, v in added.items()) + f" ({client.calls} API calls)"
        log_run(paths, "fetch", "ok", snap.session, msg)
        return Outcome("ok", msg)
    except NotReady as exc:
        msg = f"not ready, nothing written: {exc}"
        log_run(paths, "fetch", "not_ready", None, msg)
        return Outcome("not_ready", msg)
    except BaseException as exc:  # includes SymbolResolutionError (SystemExit)
        log_run(paths, "fetch", "failed", None, f"{type(exc).__name__}: {exc}")
        raise


def main() -> None:
    try:
        outcome = run()
    except SystemExit:
        raise
    except Exception as exc:
        traceback.print_exc()
        sys.exit(f"fetch failed: {exc}")
    print(outcome)
    if os.environ.get("GITHUB_OUTPUT"):   # lets the workflow skip the build when there is no new session
        with open(os.environ["GITHUB_OUTPUT"], "a") as fh:
            fh.write(f"status={outcome.status}\n")
    if outcome.status == "not_ready" and os.environ.get("GITHUB_ACTIONS"):
        print(f"::notice::{outcome.message}")


if __name__ == "__main__":
    main()
