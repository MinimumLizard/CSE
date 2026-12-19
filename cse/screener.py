"""Whole-market screener and sector view: `python -m cse.screener` (docs/METHODS.md §13).

In plain words: One big table of every ordinary share on the CSE, with how much it returned over
several periods (dividends included), how bumpy it is, how easy and how expensive it is to trade, and
what it is valued at. You can sort it and filter it in the browser. A second table adds the stocks up
by industry family, so you can see which parts of the market are moving.

Reads only repo files (prices, indices, corporate actions, fundamentals, dealings, announcements) and
writes data/screener/latest.json, which `cse.build` turns into site/screener.html. No network.

Everything here is description, not advice. Optional "signals" (red flags from docs/RESEARCH.md §7 and
the rights-entitlement monitor of §4.1) are computed into the JSON but shown on the public page only
when `config/screener.yaml` says `show_signals: true` (RESEARCH.md §9, decision 3, is yours).
"""
from __future__ import annotations

import datetime as dt
import json
import math
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from . import corpactions, metrics, storage
from .config import EQUITY_SUFFIXES, ROOT, load_universe
from .estimates import MARKET_INDEX, build_tris, trading_sessions
from .fetch import Paths, log_run

WINDOWS = {"r1w": 5, "r1m": 21, "r3m": 63, "r6m": 126, "r1y": 252}   # market sessions (ASPI calendar)
VOL_SESSIONS = 126
BETA_SESSIONS = 252
LIQ_SESSIONS = 60
SPREAD_SESSIONS = 120
LIMIT_UP = 0.245                     # the CSE's daily cap is +25 %; tick sizes make it land a little under
FLAG_WINDOWS = {"related_sell": 40, "earnings_miss": 40, "leadership": 20}   # sessions (RESEARCH.md §3, §7)
# The CSE's own S&P/CSE industry-group price indices (data/history/indices.csv), by group name
SECTOR_INDEX = {"Energy": "EGY", "Materials": "MAT", "Capital Goods": "CG", "Commercial & Professional Services": "CPS",
                "Transportation": "TRP", "Automobiles & Components": "A&C", "Consumer Durables & Apparel": "CDA",
                "Consumer Services": "CS", "Retailing": "RET", "Food & Staples Retailing": "FSR",
                "Food, Beverage & Tobacco": "FBT", "Household & Personal Products": "HPP",
                "Health Care Equipment & Services": "HES", "Banks": "BNK", "Diversified Financials": "DF",
                "Insurance": "INS", "Software & Services": "S&S", "Telecommunication Services": "TEL",
                "Utilities": "UTI", "Real Estate Management & Development": "RE"}
LEADERSHIP = ("APPOINTMENT OF CHIEF EXECUTIVE OFFICER", "RETIREMENT OF A DIRECTOR", "RETIREMENT OF THE CHIEF EXECUTIVE OFFICER")


def load_settings(root: Path) -> dict:
    p = root / "config" / "screener.yaml"
    cfg = yaml.safe_load(p.read_text()) if p.exists() else {}
    return {"show_signals": bool((cfg or {}).get("show_signals", False))}


# --- per-stock measures ---------------------------------------------------------------------------

def on_sessions(level: pd.Series, sessions: list[str]) -> pd.Series:
    """A traded-days series carried forward onto every market session (NaN before its first trade)."""
    s = level.sort_index()
    return s.reindex(sorted(set(s.index) | set(sessions))).ffill().reindex(sessions)


def window_return(lvl: pd.Series, n: int) -> float | None:
    """Return over the last n sessions of a session-aligned level series; None if it starts too late."""
    if len(lvl) <= n or pd.isna(lvl.iloc[-1 - n]) or pd.isna(lvl.iloc[-1]):
        return None
    return float(lvl.iloc[-1] / lvl.iloc[-1 - n] - 1)


def since_return(lvl: pd.Series, start: str) -> float | None:
    """Return from the last session on or before `start` to the latest session."""
    before = lvl[lvl.index <= start]
    if before.empty or pd.isna(before.iloc[-1]) or pd.isna(lvl.iloc[-1]):
        return None
    return float(lvl.iloc[-1] / before.iloc[-1] - 1)


def lagged_beta(stock: pd.Series, market: pd.Series) -> float | None:
    """Single-index beta with a one-session lag term (Dimson): b0 + b1 from r_i,t = a + b0 r_m,t + b1 r_m,t-1.
    The lag term catches thinly traded stocks whose closes react a day late (RESEARCH.md §6)."""
    df = pd.DataFrame({"y": stock, "m0": market, "m1": market.shift(1)}).dropna()
    if len(df) < 120:
        return None
    X = np.column_stack([np.ones(len(df)), df["m0"], df["m1"]])
    coef, *_ = np.linalg.lstsq(X, df["y"].to_numpy(), rcond=None)
    return float(coef[1] + coef[2])


def chl_spread(hist: pd.DataFrame) -> float | None:
    """Abdi-Ranaldo (2017) close-high-low effective spread, from pairs of consecutive traded sessions
    (the same estimator as research/panel.py). None with fewer than 20 usable pairs."""
    h = hist.dropna(subset=["high", "low", "close"])
    h = h[(h["high"] > 0) & (h["low"] > 0) & (h["close"] > 0)]
    if len(h) < 21:
        return None
    c, eta = np.log(h["close"].to_numpy()), (np.log(h["high"].to_numpy()) + np.log(h["low"].to_numpy())) / 2
    prod = (c[:-1] - eta[:-1]) * (c[:-1] - eta[1:])
    consecutive = h["consecutive"].to_numpy()[1:]
    prod = prod[consecutive]
    if len(prod) < 20:
        return None
    return float(math.sqrt(max(4 * prod.mean(), 0.0)))


# --- signals (shown only when enabled) ---------------------------------------------------------------

def earnings_surprises(root: Path, caps: dict[str, float], fye: dict[str, str]) -> dict[str, dict]:
    """Latest quarter's profit minus the same quarter a year earlier, as a share of market value, for each
    company, with the date its report was published (RESEARCH.md §3.1 uses EPS minus the prior-year
    comparative over price; profit over market value is the same ratio on today's share count)."""
    from . import fundamentals
    path = root / "data" / "fundamentals" / "reports.csv"
    if not path.exists():
        return {}
    uploaded = {r["id"]: r["uploaded_utc"][:10] for r in storage.read_rows(root / "data" / "raw" / "ownership" / "reports.csv")}
    by_code: dict[str, list[dict]] = defaultdict(list)
    for r in storage.read_rows(path):
        by_code[r["code"]].append(r)
    out = {}
    for code, rows in by_code.items():
        cap = caps.get(code)
        if not cap:
            continue
        q, rep = fundamentals.quarters(rows, fye.get(code, "1"))
        if not q:
            continue
        (fy, n) = max(q)
        if (fy - 1, n) not in q:
            continue
        out[code] = {"surprise": (q[(fy, n)] - q[(fy - 1, n)]) / cap, "published": uploaded.get(rep[(fy, n)]["report_id"], ""),
                     "quarter": rep[(fy, n)]["period_date"]}
    return out


def rights_monitor(prices: pd.DataFrame, session: str, ca_rows: list[dict], cost_per_side: float) -> list[dict]:
    """Rights entitlements that traded in the latest session (RESEARCH.md §4.1). One right subscribes one new
    share at the subscription price, so it is worth at least (share price − subscription price). Terms come
    from the corporate-action file; unreviewed terms are marked."""
    today = prices[prices["date"] == session]
    closes = today.set_index("symbol")["close"].astype(float).to_dict()
    terms: dict[str, dict] = {}
    for r in sorted(ca_rows, key=lambda r: str(r["ex_date"] or "")):
        if r["type"] == "rights" and r.get("subscription_price") not in (None, ""):
            terms[r["symbol"].split(".")[0]] = r
    out = []
    for sym, right_px in sorted(closes.items()):
        if ".R" not in sym:
            continue
        code = sym.split(".")[0]
        share_px = closes.get(code + ".N0000")
        t = terms.get(code)
        sub = float(t["subscription_price"]) if t else None
        value = max(share_px - sub, 0.0) if share_px and sub is not None else None
        gap = (value - right_px) if value is not None else None
        out.append({"right": sym, "share": code + ".N0000", "right_price": right_px, "share_price": share_px,
                    "subscription": sub, "value": value, "gap": gap,
                    "gap_pct_share": gap / share_px if gap is not None and share_px else None,
                    "after_cost": (gap / share_px - cost_per_side) if gap is not None and share_px else None,
                    "terms_status": (t["status"] if t else "no terms found"), "ex_date": t["ex_date"] if t else ""})
    return out


def compute_flags(root: Path, sessions: list[str], prices: pd.DataFrame, pending: list[dict],
                  caps: dict[str, float]) -> dict[str, list[dict]]:
    """code -> red flags as of the latest session (METHODS.md §13.3; RESEARCH.md §7). Each flag carries
    `kind`, `text` and, where it has one, `date` (when it became known)."""
    paths = Paths(root)

    def sessions_back(n: int) -> str:
        return sessions[-n] if len(sessions) >= n else sessions[0]

    flags: dict[str, list[dict]] = defaultdict(list)
    dealings_path = root / "data" / "dealings" / "dealings.csv"
    if dealings_path.exists():
        since = sessions_back(FLAG_WINDOWS["related_sell"])
        sells: dict[str, float] = defaultdict(float)
        first: dict[str, str] = {}
        for d in storage.read_rows(dealings_path):
            if d["account_type"] == "related" and d["side"] == "sell" and d["announced"] >= since:
                sells[d["symbol"]] += float(d["value"] or 0)
                first[d["symbol"]] = min(first.get(d["symbol"], d["announced"]), d["announced"])
        for code, value in sells.items():
            flags[code].append({"kind": "related_sell", "date": first[code],
                                "text": f"related-account director selling, Rs {value / 1e6:,.1f} mn "
                                        f"in {FLAG_WINDOWS['related_sell']} sessions"})
    since = sessions_back(FLAG_WINDOWS["leadership"])
    for a in storage.read_rows(paths.history / "announcements.csv"):
        if a["date"] >= since and a["category"].strip().upper() in LEADERSHIP:
            flags[a["symbol"]].append({"kind": "leadership", "date": a["date"],
                                       "text": f"{a['category'].strip().lower()} on {a['date']}"})
    from .fundamentals import fyes
    session = sessions[-1]
    surprises = earnings_surprises(root, caps, fyes(root))
    year_ago = (dt.date.fromisoformat(session) - dt.timedelta(days=365)).isoformat()
    pool = [s["surprise"] for s in surprises.values() if s["published"] >= year_ago]
    if len(pool) >= 30:
        cut = float(np.quantile(pool, 1 / 3))
        since = sessions_back(FLAG_WINDOWS["earnings_miss"])
        for code, s in surprises.items():
            if s["published"] >= since and s["surprise"] <= cut:
                flags[code].append({"kind": "earnings_miss", "date": s["published"],
                                    "text": f"profit for the quarter to {s['quarter']} fell vs a year earlier by "
                                            f"{-s['surprise'] * 100:.1f}% of market value (worst third), published {s['published']}"})
    closes = prices.pivot_table(index="date", columns="symbol", values="close").reindex(sessions[-3:])
    if len(closes) == 3:
        up1 = closes.iloc[2] / closes.iloc[1] - 1
        up0 = closes.iloc[1] / closes.iloc[0] - 1
        for sym in closes.columns:
            if sym.endswith(EQUITY_SUFFIXES) and up1.get(sym, 0) >= LIMIT_UP and up0.get(sym, 0) >= LIMIT_UP:
                flags[sym.split(".")[0]].append({"kind": "limit_up_run", "date": session,
                                                 "text": "second or later day of a limit-up run"})
    for p in pending:
        if p["type"] in ("rights", "scrip", "subdivision") and (not p["ex_date"] or p["ex_date"] >= sessions_back(20)):
            flags[p["symbol"].split(".")[0]].append({"kind": "pending_action", "date": p["ex_date"] or "",
                                                     "text": f"{p['type']} waiting for review" + (f", ex {p['ex_date']}" if p["ex_date"] else "")})
    return flags


# --- build ------------------------------------------------------------------------------------------

def build(root: Path = ROOT) -> dict:
    from .lab import latest_securities, load_config, sector_map
    from .ownership import groups as ownership_groups
    from .ownership.analyse import load_market

    paths = Paths(root)
    cfg = load_config(root)
    prices = metrics.load_prices(paths.prices)
    indices = metrics.load_indices(paths.indices)
    sessions = trading_sessions(indices)
    session = sessions[-1]
    securities = latest_securities(paths)
    equities = sorted(s.symbol for s in securities if s.symbol.endswith(EQUITY_SUFFIXES))
    names = {s.symbol: s.name for s in securities}
    sectors, _ = sector_map(paths, equities)
    group_map, group_labels = ownership_groups.for_symbols(root, equities)
    market = load_market(root)
    try:
        uni = load_universe(root / "config" / "universe.yaml")
        watch, excluded = set(uni.watchlist), set(uni.excluded)
    except Exception:  # noqa: BLE001  (an unreadable watchlist shouldn't stop the screener)
        watch, excluded = set(), set()

    ca_rows = storage.read_rows(paths.history / "corporate_actions.csv")
    reviews = corpactions.load_reviews(root / "config" / "corporate_actions_review.yaml")
    actions = corpactions.effective(ca_rows, reviews)
    pending = corpactions.pending_review(ca_rows, reviews)
    tris = build_tris(prices, actions, equities, cfg["dividend_withholding"], cfg["history_adjusted"], pending)

    aspi = indices[indices["index"] == MARKET_INDEX].set_index("date")["value"].astype(float).sort_index()
    aspi = aspi.reindex(sessions)
    mret = aspi.pct_change()
    prev_year_end = f"{int(session[:4]) - 1}-12-31"
    fund = {r["code"]: r for r in storage.read_rows(root / "data" / "fundamentals" / "latest.csv")} \
        if (root / "data" / "fundamentals" / "latest.csv").exists() else {}
    num = lambda v: float(v) if v not in (None, "") else None   # noqa: E731

    liq_win = set(sessions[-LIQ_SESSIONS:])
    spread_win = sessions[-SPREAD_SESSIONS:]
    rows = []
    by_sym = {s: g.sort_values("date") for s, g in prices.groupby("symbol")}
    for sym in equities:
        hist = by_sym.get(sym)
        if hist is None or hist.empty:
            continue
        code = sym.split(".")[0]
        last = hist.iloc[-1]
        tri = tris.get(sym)
        lvl = on_sessions(tri["tri"], sessions) if tri is not None else None
        r = {"symbol": sym, "code": code, "cls": sym.split(".")[1][0], "name": names.get(sym, code),
             "sector": sectors.get(sym) or "Unclassified",
             "group": group_labels.get(group_map.get(sym, ""), "") if group_map.get(sym, "").startswith("GROUP") else "",
             "watch": sym in watch, "excluded": sym in excluded,
             "price": float(last["close"]), "last_trade": str(last["date"]),
             "stale_sessions": len([s for s in sessions if s > str(last["date"])]),
             "mcap": market.mcap.get(sym)}
        for k, n in WINDOWS.items():
            r[k] = window_return(lvl, n) if lvl is not None else None
        r["ytd"] = since_return(lvl, prev_year_end) if lvl is not None else None
        # 52-week range from unadjusted closes, only when no share-count event in the window distorts it
        yr = hist[hist["date"] > sessions[-min(252, len(sessions))]]
        events = [a for a in actions if a["symbol"] == sym and a["type"] in ("subdivision", "scrip", "rights")
                  and a["ex_date"] > str(yr["date"].min() if not yr.empty else session)]
        if not yr.empty and not events:
            hi, lo = float(yr["close"].max()), float(yr["close"].min())
            r["off_high"] = r["price"] / hi - 1 if hi else None
            r["above_low"] = r["price"] / lo - 1 if lo else None
        else:
            r["off_high"] = r["above_low"] = None
        # liquidity over the last 60 sessions: no trade counts as zero turnover
        recent = hist[hist["date"].isin(liq_win)]
        turnover = pd.to_numeric(recent["turnover"], errors="coerce").fillna(
            pd.to_numeric(recent["turnover_est"], errors="coerce")).fillna(0.0)
        traded = int((pd.to_numeric(recent["volume"], errors="coerce").fillna(0) > 0).sum())
        med = float(np.median(list(turnover) + [0.0] * (LIQ_SESSIONS - len(recent)))) if sessions else 0.0
        r["median_turnover"] = med
        r["traded_share"] = traded / min(LIQ_SESSIONS, len(sessions))
        r["days_to_trade"] = cfg["portfolio_size_lkr"] / (cfg["participation"] * med) if med > 0 else None
        # spread and round-trip cost
        sw = hist[hist["date"].isin(set(spread_win))][["date", "close", "high", "low", "volume"]].copy()
        sw = sw[pd.to_numeric(sw["volume"], errors="coerce").fillna(0) > 0]
        pos = {s: i for i, s in enumerate(sessions)}
        idx = sw["date"].map(pos)
        sw["consecutive"] = (idx - idx.shift(1)) == 1
        spread = chl_spread(sw)
        r["spread"] = spread
        r["round_trip"] = 2 * cfg["cost_per_side"] + spread if spread is not None else None
        # risk, only for names that trade on at least half the sessions (stale closes understate risk)
        if lvl is not None and r["traded_share"] >= 0.5:
            d = lvl.pct_change()
            v = d.iloc[-VOL_SESSIONS:].dropna()
            r["vol"] = float(v.std(ddof=1) * math.sqrt(252)) if len(v) >= 60 else None
            r["beta"] = lagged_beta(d.iloc[-BETA_SESSIONS:], mret.iloc[-BETA_SESSIONS:])
        else:
            r["vol"] = r["beta"] = None
        f = fund.get(code) if r["cls"] == "N" else None       # fundamentals are per company, on the voting line
        for k in ("pe", "pb", "roe", "dy", "earnings_yield"):
            r[k] = num(f.get(k)) if f else None
        r["loss"] = bool(f and num(f.get("ttm_eps")) is not None and num(f.get("ttm_eps")) <= 0)
        rows.append(r)

    caps: dict[str, float] = {}
    for r in rows:
        if r["mcap"]:
            caps[r["code"]] = caps.get(r["code"], 0.0) + r["mcap"]
    flags = compute_flags(root, sessions, prices, pending, caps)
    for r in rows:
        seen: dict[str, dict] = {}
        for f in flags.get(r["code"], []):                 # one line per kind (both share classes, repeat notices)
            if f["kind"] in seen:
                if f["text"] not in seen[f["kind"]]["text"]:
                    seen[f["kind"]]["text"] += "; " + f["text"]
            else:
                seen[f["kind"]] = dict(f)
        r["flags"] = list(seen.values())

    sectors_out = sector_table(rows)
    for sec_row in sectors_out:                 # the CSE's own sector index next to ours (price only, as a check)
        code = SECTOR_INDEX.get(sec_row["sector"])
        lvl = indices[indices["index"] == code].set_index("date")["value"].astype(float).reindex(sessions) if code else None
        sec_row["index"] = code
        sec_row["index_r1m"] = window_return(lvl, WINDOWS["r1m"]) if lvl is not None else None
        sec_row["index_r1y"] = window_return(lvl, WINDOWS["r1y"]) if lvl is not None else None
    return {"session": session, "generated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "aspi": {k: window_return(aspi, n) for k, n in WINDOWS.items()} | {"ytd": since_return(aspi, prev_year_end)},
            "rows": rows, "sectors": sectors_out,
            "rights": rights_monitor(prices, session, ca_rows, cfg["cost_per_side"]),
            "settings": load_settings(root), "cost_per_side": cfg["cost_per_side"],
            "portfolio_size_lkr": cfg["portfolio_size_lkr"], "participation": cfg["participation"]}


def sector_table(rows: list[dict]) -> list[dict]:
    """Market-value-weighted returns per industry group, breadth, and median valuations."""
    by: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by[r["sector"]].append(r)
    total_cap = sum(r["mcap"] or 0 for r in rows)
    total_turn = sum(r["median_turnover"] for r in rows)
    out = []
    for sector, rs in by.items():
        cap = sum(r["mcap"] or 0 for r in rs)
        s = {"sector": sector, "n": len(rs), "mcap": cap, "cap_share": cap / total_cap if total_cap else None,
             "turnover_share": sum(r["median_turnover"] for r in rs) / total_turn if total_turn else None}
        for k in list(WINDOWS) + ["ytd"]:
            sel = [r for r in rs if r[k] is not None and r["mcap"]]
            w = sum(r["mcap"] for r in sel)
            s[k] = sum(r[k] * r["mcap"] for r in sel) / w if w else None
        m = [r["r1m"] for r in rs if r["r1m"] is not None]
        s["breadth_1m"] = sum(x > 0 for x in m) / len(m) if m else None
        for k in ("pe", "pb", "dy"):
            v = [r[k] for r in rs if r[k] is not None]
            s[k] = float(np.median(v)) if v else None
        out.append(s)
    return sorted(out, key=lambda s: -(s["mcap"] or 0))


def _clean(x):
    if isinstance(x, float):
        return None if not math.isfinite(x) else round(x, 6)
    if isinstance(x, (np.floating,)):
        return _clean(float(x))
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, dict):
        return {k: _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    return x


def write(result: dict, root: Path = ROOT) -> str:
    d = root / "data" / "screener"
    d.mkdir(parents=True, exist_ok=True)
    storage.atomic_write_bytes(d / "latest.json", json.dumps(_clean(result), separators=(",", ":")).encode())
    n_flag = sum(1 for r in result["rows"] if r["flags"])
    msg = (f"screener: {len(result['rows'])} shares, {len(result['sectors'])} sectors, {len(result['rights'])} rights traded, "
           f"{n_flag} with a signal (shown on the page: {result['settings']['show_signals']})")
    log_run(Paths(root), "screener", "ok", result["session"], msg)
    return msg


def render(root: Path, out: Path) -> bool:
    """site/screener.html from data/screener/latest.json; False when there's nothing to show yet."""
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    from .build import METHODS_URL, script_json
    path = root / "data" / "screener" / "latest.json"
    if not path.exists():
        return False
    s = json.loads(path.read_bytes())
    s["settings"] = load_settings(root)          # the page follows today's setting, not the one at build time
    m = [r["r1m"] for r in s["rows"] if r.get("r1m") is not None]
    env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"),
                      autoescape=select_autoescape(["html", "j2"]), trim_blocks=True, lstrip_blocks=True)
    page = {k: v for k, v in s.items() if k != "rows"}
    data = {"session": s["session"], "rows": s["rows"] if s["settings"]["show_signals"]
            else [{**r, "flags": []} for r in s["rows"]], "sectors": s["sectors"], "settings": s["settings"]}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(env.get_template("screener.html.j2").render(
        s={**page, "rows": s["rows"]}, data_json=script_json(data),
        breadth=sum(x > 0 for x in m) / len(m) if m else None,
        methods_url=METHODS_URL + "#13-screener-and-sectors",
        research_url=METHODS_URL.replace("METHODS.md", "RESEARCH.md")))
    return True


if __name__ == "__main__":
    print(write(build(ROOT), ROOT))
