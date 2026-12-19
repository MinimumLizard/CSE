"""One page per company: site/stock/<CODE>.html (docs/METHODS.md §15).

In plain words: For every company, one page with everything the terminal knows about it: a year of
returns against the market and its industry with dividends, splits, rights and directors' trades marked;
its quarterly profits against a year earlier and when the next report usually arrives; who owns it and
who changed their stake; what it costs to trade; its news; and how it compares with its peers.

Built by `cse.build` from files already in the repo (prices, indices, corporate actions, dealings,
announcements, fundamentals, ownership, and data/screener/latest.json). No network.
"""
from __future__ import annotations

import datetime as dt
import json
import statistics
from collections import defaultdict
from pathlib import Path

import pandas as pd

from . import corpactions, metrics, storage
from .config import ROOT, load_universe
from .estimates import MARKET_INDEX, build_tris, trading_sessions
from .fetch import Paths
from .screener import SECTOR_INDEX, load_settings, on_sessions

CHART_SESSIONS = 252
QUARTERS_SHOWN = 8


def report_lag_days(rows: list[dict], uploaded: dict[str, str]) -> int | None:
    """Median days from quarter end to publication over a company's past interim reports."""
    lags = []
    for r in rows:
        up = uploaded.get(r["report_id"], "")
        if up and r.get("period_date"):
            d = (dt.date.fromisoformat(up[:10]) - dt.date.fromisoformat(r["period_date"])).days
            if 0 <= d <= 200:
                lags.append(d)
    return int(statistics.median(lags)) if len(lags) >= 2 else None


def next_quarter_end(after: str) -> str:
    d = dt.date.fromisoformat(after)
    for y in (d.year, d.year + 1):
        for m, dd in ((3, 31), (6, 30), (9, 30), (12, 31)):
            q = dt.date(y, m, dd)
            if q > d:
                return q.isoformat()
    return after


def earnings_table(rows: list[dict], fye: str) -> list[dict]:
    """Latest quarters' profit attributable to owners, against the same quarter a year earlier."""
    from .fundamentals import quarters
    q, rep = quarters(rows, fye)
    out = []
    for key in sorted(q, reverse=True)[:QUARTERS_SHOWN]:
        fy, n = key
        prev = q.get((fy - 1, n))
        ttm = [q.get(k) for k in _last4(key)]
        out.append({"period": rep[key]["period_date"], "label": f"FY{fy} Q{n}", "profit": q[key], "prev": prev,
                    "change": (q[key] - prev) / abs(prev) if prev not in (None, 0) else None,
                    "ttm": sum(ttm) if all(v is not None for v in ttm) else None, "url": rep[key]["url"]})
    return out


def _last4(key: tuple[int, int]) -> list[tuple[int, int]]:
    fy, q = key
    out = []
    for _ in range(4):
        out.append((fy, q))
        fy, q = (fy, q - 1) if q > 1 else (fy - 1, 4)
    return out


def holder_changes(holdings: list[dict], code: str) -> tuple[dict | None, list[dict]]:
    """(latest verified report, its top holders with the change in percentage points since the previous
    verified report) for one company, voting shares first."""
    mine = [h for h in holdings if h["code"] == code and h["table_status"] in ("verified", "verified_total")]
    reports = sorted({(h["period_date"], h["report_id"]) for h in mine})
    if not reports:
        return None, []
    (p1, r1) = reports[-1]
    prev = reports[-2][1] if len(reports) > 1 else None
    def pct_by(rid, cls):
        out: dict[str, float] = defaultdict(float)
        for h in mine:
            if h["report_id"] == rid and h["class"] == cls:
                out[h["owner_name"] or h["name_as_filed"]] += float(h["pct"] or 0)
        return out
    rows = []
    for cls in ("N", "X"):
        now = pct_by(r1, cls)
        before = pct_by(prev, cls) if prev else {}
        for name, pct in sorted(now.items(), key=lambda kv: -kv[1])[:10]:
            rows.append({"class": cls, "name": name, "pct": pct,
                         "change": (pct - before.get(name, 0.0)) if prev else None, "new": bool(prev) and name not in before})
    url = next((h["source_url"] for h in mine if h["report_id"] == r1), "")
    return {"period": p1, "report_id": r1, "previous": prev, "url": url}, rows


def build_pages(root: Path, site: Path) -> list[str]:
    """Write site/stock/<CODE>.html for every company with prices. Returns the codes written."""
    from .lab import latest_securities, load_config, sector_map
    from .ownership.analyse import load_market
    from .site_nav import env as site_env
    from .build import script_json

    paths = Paths(root)
    cfg = load_config(root)
    prices = metrics.load_prices(paths.prices)
    indices = metrics.load_indices(paths.indices)
    sessions = trading_sessions(indices)
    if prices.empty or not sessions:
        return []
    session = sessions[-1]
    securities = latest_securities(paths)
    names = {s.symbol: s.name for s in securities}
    codes = sorted({s.symbol.split(".")[0] for s in securities if s.symbol.endswith(".N0000")})
    equities = [c + ".N0000" for c in codes] + [s.symbol for s in securities if s.symbol.endswith(".X0000")]
    sectors, _ = sector_map(paths, equities)
    market = load_market(root)
    try:
        uni = load_universe(root / "config" / "universe.yaml")
        watch, excluded = set(uni.watchlist), set(uni.excluded)
    except Exception:  # noqa: BLE001
        watch, excluded = set(), set()

    ca_rows = storage.read_rows(paths.history / "corporate_actions.csv")
    reviews = corpactions.load_reviews(root / "config" / "corporate_actions_review.yaml")
    actions = corpactions.effective(ca_rows, reviews)
    pending = corpactions.pending_review(ca_rows, reviews)
    tris = build_tris(prices, actions, equities, cfg["dividend_withholding"], cfg["history_adjusted"], pending)
    win = sessions[-(CHART_SESSIONS + 1):]

    def rebased(s: pd.Series | None) -> list:
        if s is None:
            return []
        s = s.reindex(win)
        first = s.dropna()
        if first.empty:
            return []
        base = float(first.iloc[0])
        return [round(float(v) / base * 100, 2) if pd.notna(v) else None for v in s]

    idx = {name: g.set_index("date")["value"].astype(float) for name, g in indices.groupby("index")}
    aspi_line = rebased(idx.get(MARKET_INDEX))

    def read(path: Path) -> list[dict]:
        return storage.read_rows(path) if path.exists() else []

    dealings = defaultdict(list)
    for d in read(root / "data" / "dealings" / "dealings.csv"):
        dealings[d["symbol"]].append(d)
    news = defaultdict(list)
    for a in read(paths.history / "announcements.csv"):
        news[a["symbol"]].append(a)
    reports_by = defaultdict(list)
    for r in read(root / "data" / "fundamentals" / "reports.csv"):
        reports_by[r["code"]].append(r)
    latest_f = {r["code"]: r for r in read(root / "data" / "fundamentals" / "latest.csv")}
    uploaded = {r["id"]: r["uploaded_utc"] for r in read(root / "data" / "raw" / "ownership" / "reports.csv")}
    holdings = read(root / "data" / "ownership" / "holdings.csv")
    companies = {c["code"]: c for c in read(root / "data" / "ownership" / "companies.csv")}
    scr_path = root / "data" / "screener" / "latest.json"
    scr = json.loads(scr_path.read_bytes()) if scr_path.exists() else {"rows": []}
    scr_rows = {r["symbol"]: r for r in scr["rows"]}
    show_signals = load_settings(root)["show_signals"]
    from .fundamentals import fyes
    fye = fyes(root)
    acts_by = defaultdict(list)
    for a in actions:
        acts_by[a["symbol"]].append({**a, "status": "confirmed"})
    for p in pending:
        acts_by[p["symbol"]].append({**p, "status": "waiting for review"})

    e = site_env()
    tpl = e.get_template("stock.html.j2")
    out_dir = site / "stock"
    out_dir.mkdir(parents=True, exist_ok=True)
    done: list[str] = []
    for code in codes:
        sym = code + ".N0000"
        hist = prices[prices["symbol"] == sym].sort_values("date")
        if hist.empty:
            continue
        sector = sectors.get(sym) or "Unclassified"
        tri = tris.get(sym)
        stock_line = rebased(on_sessions(tri["tri"], win)) if tri is not None else []
        sec_code = SECTOR_INDEX.get(sector)
        sector_line = rebased(idx.get(sec_code)) if sec_code else []
        # markers on the chart: corporate actions and directors' dealings inside the window
        marks = []
        for a in acts_by.get(sym, []) + acts_by.get(code + ".X0000", []):
            ex = str(a.get("ex_date") or "")[:10]
            if ex and ex >= win[0]:
                label = {"cash_dividend": f"Dividend Rs {a.get('amount_per_share')}", "subdivision": "Share split",
                         "scrip": "Scrip issue", "rights": "Rights issue"}.get(a["type"], a["type"])
                marks.append({"date": ex, "kind": "action", "text": f"{label} ({a['status']})"})
        for d in dealings.get(code, []):
            if d["trade_date"] and d["trade_date"] >= win[0] and d["side"] in ("buy", "sell"):
                marks.append({"date": d["trade_date"], "kind": d["side"],
                              "text": f"{d['side']} {int(float(d['quantity'] or 0)):,} @ {d['price']} ({d['account_type']} account)"})
        last = hist.iloc[-1]
        prev_close = float(last["previous_close"]) if pd.notna(last.get("previous_close")) and last.get("previous_close") else None
        rep_rows = reports_by.get(code, [])
        lag = report_lag_days(rep_rows, uploaded)
        last_q = max((r["period_date"] for r in rep_rows), default="")
        expected = None
        if lag is not None and last_q:
            nq = next_quarter_end(last_q)
            expected = {"quarter": nq, "around": (dt.date.fromisoformat(nq) + dt.timedelta(days=lag)).isoformat(), "lag": lag}
        holders_meta, holders = holder_changes(holdings, code)
        s_row = scr_rows.get(sym, {})
        peers = sorted((r for r in scr["rows"] if r.get("sector") == sector and r.get("cls") == "N"),
                       key=lambda r: -(r.get("mcap") or 0))[:12]
        ctx = {
            "code": code, "symbol": sym, "name": names.get(sym, code), "sector": sector, "session": session,
            "watch": sym in watch, "excluded": sym in excluded,
            "price": float(last["close"]), "last_trade": str(last["date"]),
            "day_change": (float(last["close"]) / prev_close - 1) if prev_close and str(last["date"]) == session else None,
            "mcap": market.company_cap(code), "has_x": (code + ".X0000") in names,
            "s": s_row, "f": latest_f.get(code), "company": companies.get(code),
            "earnings": earnings_table(rep_rows, fye.get(code, "1")) if rep_rows else [],
            "expected": expected, "holders_meta": holders_meta, "holders": holders,
            "dealings": sorted(dealings.get(code, []), key=lambda d: d["announced"], reverse=True)[:15],
            "actions": sorted(acts_by.get(sym, []) + acts_by.get(code + ".X0000", []),
                              key=lambda a: str(a.get("ex_date") or "9999"), reverse=True)[:12],
            "news": sorted(news.get(code, []), key=lambda a: (a["date"], a["id"]), reverse=True)[:15],
            "peers": peers, "show_signals": show_signals, "sector_index": sec_code,
        }
        seen_marks, uniq = set(), []
        for m in marks:                                   # both share classes repeat a dividend
            if (m["date"], m["text"]) not in seen_marks:
                seen_marks.add((m["date"], m["text"])); uniq.append(m)
        marks = uniq
        chart = {"dates": win, "stock": stock_line, "aspi": aspi_line, "sector": sector_line,
                 "sector_label": f"{sector} (CSE index {sec_code})" if sec_code else "", "marks": marks}
        (out_dir / f"{code}.html").write_text(tpl.render(**ctx, base="../", active="", chart_json=script_json(chart)))
        done.append(code)
    return done


if __name__ == "__main__":
    from .site_nav import write_search_index
    pages = build_pages(ROOT, ROOT / "site")
    write_search_index(ROOT, ROOT / "site", pages)
    print(f"wrote {len(pages)} stock pages")
