"""One menu bar and stock search for every page of the site.

In plain words: The strip at the top of every page: links to the five pages and a box where you type a
stock's code or name to jump to its own page. The list of stocks for the box is written once, to
site/assets/search.js, so each page stays small and the box works offline too.
"""
from __future__ import annotations

import json
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .config import EQUITY_SUFFIXES, ROOT

PAGES = [("index.html", "Terminal"), ("screener.html", "Screener"), ("fundamentals.html", "Fundamentals"),
         ("ownership.html", "Ownership"), ("flows.html", "Money flows")]
TEMPLATES = Path(__file__).parent / "templates"


def stock_list(root: Path = ROOT) -> list[dict]:
    """Every company with a voting share in the latest security list: code and name, for the search box."""
    raw = root / "data" / "raw"
    if not raw.exists():
        return []
    files = sorted(raw.glob("*/allSecurityCode.json"))
    if not files:
        return []
    secs = json.loads(files[-1].read_bytes())
    secs = secs if isinstance(secs, list) else secs.get("root", [])
    out = {}
    for s in secs:
        sym = s.get("symbol", "")
        if sym.endswith(EQUITY_SUFFIXES[0]):
            out[sym.split(".")[0]] = s.get("name", "")
    return [{"c": c, "n": n} for c, n in sorted(out.items())]


def write_search_index(root: Path, site: Path, codes: list[str] | None = None) -> Path:
    """site/assets/search.js: `window.CSE_STOCKS = [{c, n}, ...]` (escaped for a <script> element); only the
    companies in `codes` (those with a page) when given."""
    from .build import script_json
    keep = set(codes) if codes is not None else None
    p = site / "assets" / "search.js"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("window.CSE_STOCKS=" + script_json([s for s in stock_list(root) if keep is None or s["c"] in keep]) + ";\n")
    return p


def env() -> Environment:
    """The Jinja environment every page uses, with the menu bar's settings as globals."""
    e = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(["html", "j2"]),
                    trim_blocks=True, lstrip_blocks=True)
    e.globals["nav_pages"] = PAGES
    return e
