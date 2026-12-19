"""Render the static site: `python -m cse.build` -> site/index.html.

In plain words: The page painter. It turns all the numbers into the Terminal web page, then asks the
other painters to make the Ownership, Money flows and Fundamentals pages.

Everything is computed here from data/history/*.csv and the latest data/raw/<session>/
directory and embedded in the page at build time. The browser makes no API calls.
"""
from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path

import pandas as pd
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import metrics, storage
from .config import ROOT, load_universe
from .fetch import Paths
from .models import SLT
from .tags import tag

ANNOUNCEMENT_DAYS = 90
STATS_MIN_WEEKS = 26
METHODS_URL = "https://github.com/MinimumLizard/CSE/blob/main/docs/METHODS.md"
SERIES_ORDER = ["min_variance", "risk_parity", "max_sharpe", "equal_weight", "market", "my_book"]


# --- formatting (Jinja filters) ---------------------------------------------------------------

MINUS = "−"


def _bad(v) -> bool:
    return v is None or (isinstance(v, float) and math.isnan(v))


def f_rs(v) -> str:
    """LKR as Rs mn / Rs bn."""
    if _bad(v):
        return "—"
    v = float(v)
    sign = MINUS if v < 0 else ""
    a = abs(v)
    if a >= 1e9:
        return f"{sign}Rs {a / 1e9:,.2f} bn"
    return f"{sign}Rs {a / 1e6:,.1f} mn" if a >= 1e7 else f"{sign}Rs {a / 1e6:,.2f} mn"


def f_num(v, dp: int = 2) -> str:
    if _bad(v):
        return "—"
    s = f"{abs(float(v)):,.{dp}f}"
    return (MINUS + s) if float(v) < 0 else s


def f_signed(v, dp: int = 2) -> str:
    if _bad(v):
        return "—"
    v = float(v)
    s = f"{abs(v):,.{dp}f}"
    return ("+" if v > 0 else MINUS if v < 0 else "±") + s


def f_spct(v, dp: int = 2) -> str:
    """Signed percentage from a fraction (0.0123 -> +1.23%)."""
    return "—" if _bad(v) else f_signed(float(v) * 100, dp) + "%"


def f_cls(v) -> str:
    if _bad(v) or float(v) == 0:
        return "flat"
    return "up" if float(v) > 0 else "dn"


def f_vol(v) -> str:
    if _bad(v):
        return "—"
    v = float(v)
    if v >= 1e6:
        return f"{v / 1e6:,.2f} mn"
    if v >= 1e3:
        return f"{v / 1e3:,.1f} k"
    return f"{v:,.0f}"


# --- context ---------------------------------------------------------------------------------

def script_json(obj) -> str:
    """JSON for a <script> element: '<', '>' and '&' escaped, so text from a filing (a holder's name, a
    title) can never close the element."""
    return (json.dumps(obj, separators=(",", ":"))
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


def _series(indices: pd.DataFrame, name: str) -> dict:
    s = indices[indices["index"] == name].sort_values("date")
    return {"dates": s["date"].tolist(), "values": [round(float(v), 2) for v in s["value"]]}


def _run_status(paths: Paths) -> dict:
    runs = [r for r in storage.read_rows(paths.runs) if r["command"] == "fetch"]
    last = runs[-1] if runs else None
    last_ok = next((r for r in reversed(runs) if r["status"] in ("ok", "no_new_session")), None)
    failed = bool(last and last["status"] == "failed")
    return {"last": last, "last_ok": last_ok, "failed": failed}


def build_context(root: Path = ROOT) -> dict:
    paths = Paths(root)
    universe = load_universe(root / "config" / "universe.yaml")
    sessions = sorted(p.name for p in (root / "data" / "raw").iterdir()
                      if p.is_dir() and (p / "tradeSummary.json").exists() and (p / "allSectors.json").exists())
    if not sessions:
        raise SystemExit("no data/raw/<session>/ with tradeSummary.json; run `python -m cse.fetch` first")
    stored = storage.last_daily_session(paths.prices)
    session_name = stored if stored in sessions else sessions[-1]
    sess = metrics.load_session(paths.raw(session_name))

    prices = metrics.load_prices(paths.prices)
    indices = metrics.load_indices(paths.indices)
    market = metrics.load_market(paths.market)
    calendar = metrics.session_calendar(indices)
    aspi_series = indices[indices["index"] == metrics.ASPI].set_index("date")["value"].sort_index()

    excluded = set(universe.excluded)
    excluded_codes = {s.split(".")[0] for s in excluded}
    watch_codes = {s.split(".")[0] for s in universe.watchlist}
    trade_rows = sess.trade.reqTradeSummery
    by_sym = {r.symbol: r for r in trade_rows}

    # Panel A ---------------------------------------------------------------------------------
    sec_by_id = {s.sectorId: s for s in sess.sectors.root}
    tri = {name: indices[(indices["index"] == name) & (indices["date"] == sess.date)]
           for name in ("ASTRI", "S&P SL20 TRI")}
    headline = []
    for sid, label in ((1, "ASPI"), (40, "S&P SL20")):
        s = sec_by_id[sid]
        headline.append({"label": label, "value": s.indexValue, "change": s.change, "pct": s.percentage / 100,
                         "series": _series(indices, s.symbol)})
    for name, df in tri.items():
        if not df.empty:
            r = df.iloc[-1]
            ch = None if pd.isna(r["change"]) else float(r["change"])
            prev = float(r["value"]) - ch if ch is not None else None
            headline.append({"label": "ASPI TRI" if name == "ASTRI" else name, "value": float(r["value"]),
                             "change": ch, "pct": (ch / prev) if ch is not None and prev else None, "series": None})

    stats = {k: metrics.market_vs_average(market, k) for k in ("turnover", "volume", "trades")}
    mrow = market[market["date"] == sess.date].iloc[-1].to_dict() if not market.empty and (market["date"] == sess.date).any() else {}
    foreign = {"buy": mrow.get("foreign_buy"), "sell": mrow.get("foreign_sell"),
               "net": (mrow["foreign_buy"] - mrow["foreign_sell"]) if mrow else None}
    valuation = {k: mrow.get(k) for k in ("per", "pbv", "dy", "market_cap")}

    equities = [r for r in trade_rows if r.symbol.endswith((".N0000", ".X0000"))]
    breadth = {"up": sum(r.change > 0 for r in equities), "down": sum(r.change < 0 for r in equities),
               "flat": sum(r.change == 0 for r in equities), "traded": len(equities),
               "listed": mrow.get("listed"), "traded_all": mrow.get("traded")}

    sectors = [{"name": s.name, "symbol": s.symbol, "value": s.indexValue, "change": s.change,
                "pct": s.percentage / 100, "turnover": s.sectorTurnoverToday}
               for s in sess.sectors.root if s.sectorId not in (1, 40)]
    sectors.sort(key=lambda r: -(r["turnover"] or 0))

    def trow(r):
        return {"symbol": r.symbol, "name": r.name, "price": r.closingPrice, "change": r.change,
                "pct": r.percentageChange / 100, "turnover": r.turnover, "volume": r.sharevolume,
                "excluded": r.symbol in excluded, "mine": r.symbol in universe.watchlist}

    floor = universe.gainers_losers_min_turnover_lkr
    liquid = [r for r in trade_rows if r.turnover >= floor]
    top_turnover = [trow(r) for r in sorted(trade_rows, key=lambda r: -r.turnover)[:10]]
    gainers = [trow(r) for r in sorted((r for r in liquid if r.percentageChange > 0), key=lambda r: -r.percentageChange)[:10]]
    losers = [trow(r) for r in sorted((r for r in liquid if r.percentageChange < 0), key=lambda r: r.percentageChange)[:10]]

    # Panel B ---------------------------------------------------------------------------------
    fund = {r["code"]: r for r in storage.read_rows(root / "data" / "fundamentals" / "latest.csv")}

    def stock_valuation(sym: str, price) -> dict:
        """P/E, P/B and dividend yield at this row's price (docs/METHODS.md §12); EPS and NAV are per
        company, so a non-voting share is valued at its own price."""
        fr = fund.get(sym.split(".")[0])
        if not fr or not price:
            return {}
        eps, nav, div = (float(fr[k]) if fr.get(k) not in (None, "") else None for k in ("ttm_eps", "nav", "div_ttm"))
        return {"pe": price / eps if eps and eps / price > 0.002 else None, "loss": eps is not None and eps <= 0,
                "pb": price / nav if nav and nav > 0 else None, "dy": div / price if div is not None else None,
                "ttm_to": fr.get("ttm_to"), "nav_period": fr.get("nav_period")}

    book = []
    year_ago = calendar[-min(len(calendar), 240)] if calendar else sess.date
    for group, syms in universe.groups.items():
        rows = []
        for sym in syms:
            info = sess.infos.get(sym)
            si = info.reqSymbolInfo if info else None
            t = by_sym.get(sym)
            hist = prices[prices["symbol"] == sym].set_index("date").sort_index()
            closes = hist["close"].astype(float) if not hist.empty else pd.Series(dtype=float)
            volumes = hist["volume"].astype(float) if not hist.empty else pd.Series(dtype=float)
            price = t.closingPrice if t else (si.lastTradedPrice if si else None)
            lo, hi = (si.p12LowPrice, si.p12HiPrice) if si else (None, None)
            rows.append({
                "symbol": sym, "name": t.name if t else (si.name if si else sym), "excluded": sym in excluded,
                "traded": t is not None, "price": price,
                "change": t.change if t else None, "pct": (t.percentageChange / 100) if t else None,
                "lo": lo, "hi": hi, "pos": metrics.range_position(price, lo, hi),
                "range_flag": metrics.has_jump(closes, year_ago),
                "vol": metrics.volume_vs_average(volumes, calendar, t.sharevolume if t else 0),
                "rel": metrics.relative_returns(closes, aspi_series, calendar),
                "mcap": (t.marketCap if t and t.marketCap else (si.marketCap if si else None)),
                "beta": info.reqSymbolBetaInfo.triASIBetaValue if info and info.reqSymbolBetaInfo else None,
                "turnover": t.turnover if t else None,
                "val": stock_valuation(sym, price),
            })
        book.append({"group": group, "rows": rows})

    # Panel C ---------------------------------------------------------------------------------
    cutoff = (dt.date.fromisoformat(sess.date) - dt.timedelta(days=ANNOUNCEMENT_DAYS)).isoformat()
    anns = [r for r in storage.read_rows(paths.announcements) if r["date"] >= cutoff]
    anns.sort(key=lambda r: (r["date"], r["id"].lstrip("F").zfill(12)), reverse=True)
    announcements = [{**r, "tag": tag(r["category"], r["title"]),
                      "mine": r["symbol"] in watch_codes, "excluded": r["symbol"] in excluded_codes}
                     for r in anns]

    now = dt.datetime.now(SLT)
    return {
        "session": sess.date,
        "built_slt": now.strftime("%Y-%m-%d %H:%M"),
        "built_iso": now.isoformat(timespec="seconds"),
        "run": _run_status(paths),
        "headline": headline, "stats": stats, "foreign": foreign, "valuation": valuation,
        "breadth": breadth, "sectors": sectors, "top_turnover": top_turnover,
        "gainers": gainers, "losers": losers, "floor": floor,
        "book": book, "windows": list(metrics.WINDOWS), "avg_sessions": metrics.AVG_SESSIONS,
        "announcements": announcements, "announcement_days": ANNOUNCEMENT_DAYS,
        "calendar_len": len(calendar), "calendar_start": calendar[0] if calendar else None,
        "tags": ["board", "dealings", "dividend", "capital", "results", "other"],
        "labx": lab_context(root),
        "labv2": lab_v2_context(root),
    }


def record_stats(nav: pd.Series) -> dict:
    """Return, annualised volatility (weekly, Wednesday closes) and maximum drawdown of a NAV series.
    Shown only once STATS_MIN_WEEKS weeks have passed since inception."""
    nav = nav.sort_index()
    if nav.empty:
        return {"weeks": 0}
    start, end = dt.date.fromisoformat(nav.index[0]), dt.date.fromisoformat(nav.index[-1])
    weeks = (end - start).days // 7
    out = {"weeks": weeks, "return": float(nav.iloc[-1] / nav.iloc[0] - 1)}
    if weeks < STATS_MIN_WEEKS:
        return out
    from .returns import weekly_returns, wednesdays
    wr = weekly_returns(nav, wednesdays(nav.index[0], nav.index[-1])).dropna()
    out["vol"] = float(wr.std(ddof=1) * (52 ** 0.5)) if len(wr) > 1 else None
    out["max_drawdown"] = float((nav / nav.cummax() - 1).min())
    return out


def lab_context(root: Path) -> dict | None:
    path = root / "data" / "lab" / "latest.json"
    if not path.exists():
        return None
    lab = json.loads(path.read_text())
    navs = [r for r in storage.read_rows(root / "record" / "nav.csv") if r["series"] == lab["series"]]
    series = {}
    for r in navs:
        series.setdefault(r["portfolio"], {})[r["date"]] = float(r["nav"])
    record = []
    for k in SERIES_ORDER:
        if k in series:
            s = pd.Series(series[k])
            record.append({"key": k, "label": lab["labels"].get(k, k), "stats": record_stats(s),
                           "nav": float(s.sort_index().iloc[-1])})
    chart = {k: {"dates": sorted(v), "values": [round(v[d] / v[sorted(v)[0]] * 100, 3) for d in sorted(v)]}
             for k, v in series.items()}
    # Risk/return scatter data
    rr = None
    if lab.get("stocks"):
        rr = {"stocks": [{"x": s["vol"], "y": s["er"], "label": s["symbol"].split(".")[0]} for s in lab["stocks"]],
              "frontier": [{"x": f["vol"], "y": f["er"]} for f in lab.get("frontier", [])],
              "portfolios": [{"x": p["vol"], "y": p["er"], "label": p["name"], "key": k}
                             for k, p in (lab.get("portfolios") or {}).items()]}
    flags = {}
    for k, tl in (lab.get("trade_lists") or {}).items():
        flags[k] = tl
    inception = min((r["date"] for r in navs), default=None)
    runs = [r for r in storage.read_rows(root / "data" / "runs.csv") if r["command"] == "lab"]
    failed = runs[-1] if runs and runs[-1]["status"] == "failed" else None
    return {"lab": lab, "record": record, "record_chart": chart, "rr": rr, "flags": flags,
            "inception": inception, "failed": failed, "stats_min_weeks": STATS_MIN_WEEKS, "methods_url": METHODS_URL,
            "series_order": [k for k in SERIES_ORDER if k in chart]}


def lab_v2_context(root: Path) -> dict | None:
    """The v2 lab's own record (METHODS.md §14), side by side with v1: value, return, volatility, drawdown
    and trading costs paid, per portfolio, since its inception."""
    path = root / "data" / "lab" / "v2" / "latest.json"
    if not path.exists():
        return None
    lab = json.loads(path.read_text())
    series_v2 = lab["series"]
    navs = [r for r in storage.read_rows(root / "record" / "nav.csv") if r["series"] == series_v2]
    trades = [t for t in storage.read_rows(root / "record" / "trades.csv") if t["series"] == series_v2]
    by: dict[str, dict[str, float]] = {}
    for r in navs:
        by.setdefault(r["portfolio"], {})[r["date"]] = float(r["nav"])
    costs: dict[str, float] = {}
    for t in trades:
        costs[t["portfolio"]] = costs.get(t["portfolio"], 0.0) + float(t["cost"] or 0)
    rows = []
    for k in SERIES_ORDER:
        if k in by:
            s = pd.Series(by[k])
            first = float(s.sort_index().iloc[0])
            rows.append({"key": k, "label": lab["labels"].get(k, k), "stats": record_stats(s),
                         "nav": float(s.sort_index().iloc[-1]), "costs": costs.get(k, 0.0) / first if first else None})
    return {"lab": lab, "record": rows, "inception": min((r["date"] for r in navs), default=None),
            "stats_min_weeks": STATS_MIN_WEEKS}


def render(context: dict, out: Path) -> None:
    env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"),
                      autoescape=select_autoescape(["html", "j2"]), trim_blocks=True, lstrip_blocks=True)
    env.filters.update(rs=f_rs, num=f_num, signed=f_signed, spct=f_spct, cls=f_cls, vol=f_vol)
    charts = {h["label"]: h["series"] for h in context["headline"] if h["series"]}
    lab = context.get("labx")
    lab_json = script_json({"rr": lab["rr"], "record": lab["record_chart"], "order": lab["series_order"],
                            "labels": lab["lab"]["labels"]} if lab else {})
    html = env.get_template("index.html.j2").render(
        **context, charts_json=script_json(charts), lab_json=lab_json,
        meta_json=script_json({"session": context["session"], "built": context["built_iso"]}))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html)


def main() -> None:
    from .ownership import site as ownership_site
    out = ROOT / "site" / "index.html"
    ctx = build_context(ROOT)
    own = ownership_site.context(ROOT)
    ctx["ownership_page"] = own is not None
    ctx["flows_page"] = (ROOT / "data" / "flows" / "latest.json").exists()
    ctx["fundamentals_page"] = (ROOT / "data" / "fundamentals" / "latest.csv").exists()
    ctx["screener_page"] = (ROOT / "data" / "screener" / "latest.json").exists()
    render(ctx, out)
    print(f"wrote {out.relative_to(ROOT)}")
    if own is not None:
        ownership_site.render(own, ROOT / "site" / "ownership.html")
        print("wrote site/ownership.html")
    from . import flows
    if flows.render(ROOT, ROOT / "site" / "flows.html"):
        print("wrote site/flows.html")
    from . import screener
    if screener.render(ROOT, ROOT / "site" / "screener.html"):
        print("wrote site/screener.html")
    from . import fundamentals
    fc = fundamentals.page_context(ROOT)
    if fc:
        env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"),
                          autoescape=select_autoescape(["html", "j2"]), trim_blocks=True, lstrip_blocks=True)
        (ROOT / "site" / "fundamentals.html").write_text(env.get_template("fundamentals.html.j2").render(
            rows=fc["rows"], c=fc["check"], n_pe=fc["n_pe"], n_pb=fc["n_pb"], n=fc["n"],
            methods_url=METHODS_URL + "#12-fundamentals"))
        print("wrote site/fundamentals.html")


if __name__ == "__main__":
    main()
