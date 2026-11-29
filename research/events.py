"""Event tables with exact publication times.

In plain words: makes lists of "news moments" (results, dividends, directors' trades and every
other company announcement), each with the minute it was published, so we can check how prices
reacted before and after.

Sources, all in the repo:
- data/raw/announcements/byCompany/*.json: every announcement per company, 2025-06-01 to 2026-10-04,
  with `createdDate` (publication time, ms). Collected by cse.corpactions.
- data/raw/<session>/approvedAnnouncement.json: the rolling feed saved by every daily run (from
  2026-10-02), same row shape; symbols from data/history/announcements.csv (detail records).
- data/raw/ownership/reports.csv: interim-report uploads (`uploaded_utc`) and
  data/fundamentals/reports.csv: the reconciled EPS per report.
- typed announcement details (cash dividends: amount per share) under data/raw/announcements/
  getAnnouncementById/ and data/raw/<session>/getAnnouncementById/.
- data/dealings/dealings.csv: directors' dealings.
"""
from __future__ import annotations

import datetime as dt
import glob
import json
from collections import defaultdict
from pathlib import Path

import pandas as pd

from cse import storage
from cse.config import ROOT
from cse.fundamentals import numbers

SLT = dt.timezone(dt.timedelta(hours=5, minutes=30))
OPEN, CLOSE = dt.time(9, 30), dt.time(14, 30)


def _ts(ms) -> dt.datetime | None:
    try:
        return dt.datetime.fromtimestamp(int(ms) / 1000, SLT)
    except (TypeError, ValueError):
        return None


def announcements(root: Path = ROOT) -> pd.DataFrame:
    """One row per announcement: aid, code, symbol, category, ts (SLT)."""
    rows: dict[str, dict] = {}
    for f in sorted(glob.glob(str(root / "data/raw/announcements/byCompany/*.json"))):
        sym = Path(f).name.split("_")[0]
        body = Path(f).read_bytes()
        for a in (json.loads(body) if body.strip() else {}).get("reqCompanyAnnouncement") or []:
            t = _ts(a.get("createdDate"))
            if t:
                rows[str(a["announcementId"])] = {"aid": str(a["announcementId"]), "symbol": sym,
                                                  "code": sym.split(".")[0], "category": a["announcementCategory"].strip(),
                                                  "ts": t, "title": (a.get("remarks") or "").strip()}
    # the daily feed (symbols from the detail records the daily job saved)
    sym_of = {r["id"]: r["symbol"] for r in storage.read_rows(root / "data/history/announcements.csv")}
    for f in sorted(glob.glob(str(root / "data/raw/20*/approvedAnnouncement.json"))):
        for a in json.loads(Path(f).read_bytes()).get("approvedAnnouncements") or []:
            aid = str(a["announcementId"])
            code = sym_of.get(aid)
            t = _ts(a.get("createdDate"))
            if aid in rows or not code or not t:
                continue
            rows[aid] = {"aid": aid, "symbol": code + ".N0000", "code": code, "category": a["announcementCategory"].strip(),
                         "ts": t, "title": (a.get("remarks") or "").strip()}
    df = pd.DataFrame(rows.values())
    return df.sort_values("ts").reset_index(drop=True)


def timing(ts: dt.datetime, sessions: set[str]) -> str:
    d = ts.date().isoformat()
    if d not in sessions:
        return "closed day"
    if ts.time() < OPEN:
        return "pre-open"
    if ts.time() < CLOSE:
        return "intraday"
    return "after close"


def day0(ts: dt.datetime, sessions: list[str]) -> str | None:
    """First session whose close comes after the announcement."""
    d = ts.date().isoformat()
    if d in set(sessions) and ts.time() < CLOSE:
        return d
    nxt = [s for s in sessions if s > d]
    return nxt[0] if nxt else None


def earnings(root: Path = ROOT) -> pd.DataFrame:
    """Interim reports with a reconciled EPS: upload time, EPS (first column) and the same report's
    comparative (the next number on the EPS line: the prior-year period, restated for splits)."""
    up = {r["id"]: r for r in storage.read_rows(root / "data/raw/ownership/reports.csv")}
    out = []
    for r in storage.read_rows(root / "data/fundamentals/reports.csv"):
        if r["eps_status"] != "verified" or r["report_id"] not in up:
            continue
        u = up[r["report_id"]]
        if not u["uploaded_utc"]:
            continue
        ts = dt.datetime.strptime(u["uploaded_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).astimezone(SLT)
        eps = float(r["eps"])
        nums = [x for x in numbers(r["eps_line"]) if not (x.is_integer() and 1990 <= x <= 2040)]
        k = [i for i, x in enumerate(nums) if abs(x - eps) < 1e-9]
        comp = nums[k[0] + 1] if k and len(nums) > k[0] + 1 else None
        out.append({"report_id": r["report_id"], "code": r["code"], "symbol": u["symbol"], "period": r["period_date"],
                    "eps_class": r["eps_class"], "eps": eps, "comp": comp, "ts": ts})
    return pd.DataFrame(out).sort_values("ts").reset_index(drop=True)


def _details(root: Path) -> dict[str, dict]:
    """announcement id -> typed detail record (reqBaseAnnouncement), from every cache."""
    out = {}
    for pat in ("data/raw/announcements/getAnnouncementById/*.json", "data/raw/20*/getAnnouncementById/*.json"):
        for f in sorted(glob.glob(str(root / pat))):
            body = Path(f).read_bytes()
            if not body.strip():
                continue
            j = json.loads(body)
            if j and j.get("reqBaseAnnouncement"):
                out[Path(f).stem] = j["reqBaseAnnouncement"]
    return out


def dividends(root: Path = ROOT, ann: pd.DataFrame | None = None) -> pd.DataFrame:
    """Cash-dividend announcements with the amount per voting share and publication time."""
    ann = announcements(root) if ann is None else ann
    det = _details(root)
    out = []
    for _, a in ann[ann["category"].str.startswith("CASH DIVIDEND")].iterrows():
        d = det.get(a["aid"]) or {}
        if d.get("dType") not in ("CashDividendWithDates", "CashDividendDatesToBeNotified"):
            continue
        amt = d.get("votingDivPerShare") or d.get("divPerShare")
        try:
            amt = float(amt)
        except (TypeError, ValueError):
            continue
        if amt > 0:
            out.append({"aid": a["aid"], "symbol": a["symbol"], "code": a["code"], "ts": a["ts"], "dps": amt,
                        "dtype": d.get("dType")})
    return pd.DataFrame(out)


def dealings(root: Path = ROOT, ann: pd.DataFrame | None = None) -> pd.DataFrame:
    """Directors' dealings per notice: net value bought (buys minus sells, Rs), the publication time
    (from the announcement listing when available, else after the close of the announcement date)."""
    ann = announcements(root) if ann is None else ann
    ts_of = dict(zip(ann["aid"], ann["ts"]))
    agg: dict[str, dict] = defaultdict(lambda: {"buy": 0.0, "sell": 0.0})
    for r in storage.read_rows(root / "data/dealings/dealings.csv"):
        x = agg[r["announcement_id"]]
        x.update(symbol=r["symbol"] + ".N0000", code=r["symbol"], announced=r["announced"],
                 related=r["account_type"] == "related")
        if r["side"] in ("buy", "sell") and r["value"]:
            x[r["side"]] += float(r["value"])
    out = []
    for aid, x in agg.items():
        ts = ts_of.get(aid)
        exact = ts is not None
        if ts is None and x.get("announced"):
            ts = dt.datetime.combine(dt.date.fromisoformat(x["announced"]), dt.time(17, 0), SLT)
        if ts is None:
            continue
        out.append({"aid": aid, "symbol": x["symbol"], "code": x["code"], "ts": ts, "exact_time": exact,
                    "buy": x["buy"], "sell": x["sell"], "net": x["buy"] - x["sell"], "related": x["related"]})
    return pd.DataFrame(out).sort_values("ts").reset_index(drop=True)
