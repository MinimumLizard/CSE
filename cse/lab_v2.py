"""Portfolio lab, method v2: `python -m cse.lab_v2` (after `cse.lab`; docs/METHODS.md §14, RESEARCH.md §7).

In plain words: A second, improved set of pretend-money baskets that runs next to the first one, so the
two can be compared on the same days. It measures risk from daily prices with a correction for stocks
that react a day late, charges each stock its own trading cost (fee plus the bid-ask spread), only
trades when the improvement is worth the cost, stays out of stocks with red flags (bad earnings,
insiders' companies selling, a sudden CEO change) and sells a holding when one appears. It drops the
"maximum Sharpe" basket, which ranked stocks by beta and did worst out of sample.

What changes from v1 (config/portfolio.yaml keeps running as series v1, untouched):

| | v1 | v2 |
|---|---|---|
| Risk model | weekly Ledoit-Wolf, 52 weeks | daily single-index with a one-day lag, lag-adjusted market variance |
| Expected returns | CAPM from beta (max Sharpe) | zero, minus the measured drift of weaker red flags |
| Costs | 1.12 % a side | 1.12 % + half the estimated spread, per stock; also in the optimiser |
| Rebalancing | re-optimise to target | maximise −λ·w'Σw + α'w − Σ c_i |Δw_i| (trades only if worth the cost) |
| Red flags | none | avoid at rebalances; sell a holding when a strong flag appears |
| Portfolios | min variance, risk parity, max Sharpe, equal weight | min variance (cost-aware), risk parity, equal weight |
| Benchmark | ASPI (price) | ASTRI (total return) once it covers the record |

The universe filters, caps, sector and group limits, schedule and drift bands are v1's, so the two series
differ only by method. Settings: config/portfolio_v2.yaml (overrides on top of config/portfolio.yaml).
Writes data/lab/v2/<session>.json and latest.json, and appends the record under its own series label.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path

import cvxpy as cp
import numpy as np
import pandas as pd
import yaml

from . import corpactions, metrics, optimize, record, storage
from .config import EQUITY_SUFFIXES, ROOT, load_universe
from .estimates import MARKET_INDEX, all_wednesdays, build_tris, select_universe, trading_sessions
from .fetch import Paths, log_run
from .lab import _jsonable, latest_securities, load_config, sector_map
from .ownership import groups as ownership_groups
from .screener import chl_spread, compute_flags, on_sessions

PORTFOLIOS = ("min_variance", "risk_parity", "equal_weight")
LABELS = {"min_variance": "Minimum variance (cost-aware)", "risk_parity": "Risk parity", "equal_weight": "Equal weight",
          "market": "Market", "my_book": "My book"}
STRONG = ("earnings_miss", "related_sell")          # avoid and exit (RESEARCH.md §3.1, §3.3: significant drift)


def load_v2_config(root: Path) -> dict:
    """v1's settings with the v2 overrides on top."""
    cfg = load_config(root)
    p = root / "config" / "portfolio_v2.yaml"
    over = yaml.safe_load(p.read_text()) if p.exists() else {}
    cfg.update(over or {})
    for k in ("series", "lookback_sessions", "risk_aversion", "horizon_sessions", "flag_drift", "default_spread"):
        if k not in cfg:
            raise ValueError(f"config/portfolio_v2.yaml is missing {k}")
    return cfg


# --- risk model ---------------------------------------------------------------------------------------

def single_index_cov(R: pd.DataFrame, market: pd.Series) -> tuple[np.ndarray, pd.Series, pd.Series]:
    """Daily single-index model with a one-day lag (Dimson), as tested in RESEARCH.md §6:
        r_i,t = a_i + b0_i m_t + b1_i m_t−1 + e_i,t,   beta_i = b0_i + b1_i
        Σ = beta beta' × var_m × 252 × (1 + 2 ρ1) + diag(var(e_i) × 252)
    where ρ1 is the market's own first-order autocorrelation (stale prices make daily index variance
    understate the true variance over longer horizons). Returns (annualised Σ, beta, residual vol)."""
    m = market.fillna(0.0).to_numpy()
    X = np.column_stack([np.ones(len(m)), m, np.r_[0.0, m[:-1]]])
    Y = R.fillna(0.0).to_numpy()
    coef, *_ = np.linalg.lstsq(X, Y, rcond=None)
    beta = coef[1] + coef[2]
    resid = Y - X @ coef
    rho = float(pd.Series(m).autocorr(1)) if len(m) > 2 else 0.0
    var_m = float(np.var(m, ddof=1)) * 252 * max(1 + 2 * (rho if np.isfinite(rho) else 0.0), 0.5)
    d = resid.var(axis=0, ddof=1) * 252
    cov = np.outer(beta, beta) * var_m + np.diag(d)
    return cov, pd.Series(beta, index=R.columns), pd.Series(np.sqrt(d), index=R.columns)


# --- optimiser ------------------------------------------------------------------------------------------

def cost_aware_min_variance(p: optimize.Problem, alpha: np.ndarray, costs: np.ndarray, w0: np.ndarray,
                            risk_aversion: float, horizon: float) -> np.ndarray:
    """max α'w − λ · w'(Σ × horizon)w − Σ c_i |w_i − w0_i| under the lab's caps (RESEARCH.md §7.6).
    `costs` are per side (fee + half spread); `horizon` is the holding period in years (Σ is annual)."""
    n = len(p.symbols)
    w = cp.Variable(n)
    obj = alpha @ w - risk_aversion * cp.quad_form(w, cp.psd_wrap(p.cov * horizon)) - costs @ cp.abs(w - w0)
    prob = cp.Problem(cp.Maximize(obj), optimize._constraints(p, w) + [cp.sum(w) == 1])
    optimize._solve(prob, "cost-aware minimum variance")
    return optimize._clean(w.value)


def problem(symbols, sectors, cov, cfg, med_turnover, groups, avoid: set[str]) -> optimize.Problem:
    liq = cfg["participation"] * med_turnover * cfg["days_to_build"] / cfg["portfolio_size_lkr"]
    caps = np.minimum(cfg["max_weight"], liq)
    caps = np.where([s in avoid for s in symbols], 0.0, caps)
    return optimize.Problem(symbols=list(symbols), sectors=list(sectors), cov=cov, er=np.zeros(len(symbols)), rf=0.0,
                            caps=caps, liq_caps=liq, max_weight=cfg["max_weight"],
                            max_sector_weight=cfg["max_sector_weight"],
                            groups=[groups.get(s, s) for s in symbols] if groups and cfg.get("max_group_weight") else None,
                            max_group_weight=cfg.get("max_group_weight") if groups else None)


def targets_for(p: optimize.Problem, alpha, costs, w0, cfg) -> dict[str, np.ndarray]:
    horizon = cfg["horizon_sessions"] / 252
    live = p.caps > 0
    w = {"min_variance": cost_aware_min_variance(p, alpha, costs, w0, cfg["risk_aversion"], horizon)}
    # risk parity can't give a zero-capped name a positive weight, so it is solved on the names it may hold
    sub = optimize.Problem([s for s, k in zip(p.symbols, live) if k], [s for s, k in zip(p.sectors, live) if k],
                           p.cov[np.ix_(live, live)], p.er[live], 0.0, p.caps[live], p.liq_caps[live], p.max_weight,
                           p.max_sector_weight, [g for g, k in zip(p.groups, live) if k] if p.groups else None,
                           p.max_group_weight)
    rp = np.zeros(len(p.symbols))
    rp[live] = optimize.risk_parity(sub)
    w["risk_parity"] = rp
    ew = live / live.sum()
    w["equal_weight"] = ew
    return w


# --- job ------------------------------------------------------------------------------------------------

def run(root: Path = ROOT, dry_run: bool = False, out_dir: Path | None = None) -> dict:
    paths = Paths(root)
    cfg = load_v2_config(root)
    uni_cfg = load_universe(root / "config" / "universe.yaml")
    prices = metrics.load_prices(paths.prices)
    indices = metrics.load_indices(paths.indices)
    sessions = trading_sessions(indices)
    session = storage.last_daily_session(paths.prices) or sessions[-1]
    sessions = [s for s in sessions if s <= session]
    securities = latest_securities(paths)
    equities = [s.symbol for s in securities if s.symbol.endswith(EQUITY_SUFFIXES)]
    ca_rows = storage.read_rows(paths.history / "corporate_actions.csv")
    reviews = corpactions.load_reviews(root / "config" / "corporate_actions_review.yaml")
    actions = corpactions.effective(ca_rows, reviews)
    pending = corpactions.pending_review(ca_rows, reviews)
    sectors, _ = sector_map(paths, equities)
    group_map, group_labels = ownership_groups.for_symbols(root, equities)
    tris = build_tris(prices, actions, equities, cfg["dividend_withholding"], cfg["history_adjusted"], pending)
    weeks_all = all_wednesdays(sessions, session)
    universe = select_universe(securities, prices, sessions, tris, sectors, set(uni_cfg.excluded), cfg, session, weeks_all)
    series = cfg["series"] + ("-dryrun" if dry_run else "")
    out = {"session": session, "series": series, "method": "v2",
           "generated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "config": {k: v for k, v in cfg.items() if k not in ("my_book", "cost_by_symbol")}, "labels": LABELS,
           "universe": universe.symbols}

    def finish(status: str, message: str) -> dict:
        out.update(status=status, message=message)
        if not dry_run or out_dir:
            d = out_dir or (root / "data" / "lab" / "v2")
            d.mkdir(parents=True, exist_ok=True)
            body = json.dumps(_jsonable(out), indent=1).encode()
            storage.atomic_write_bytes(d / f"{session}.json", body)
            storage.atomic_write_bytes(d / "latest.json", body)
        if not dry_run:
            log_run(paths, "lab-v2", status, session, message)
        return out

    syms = universe.symbols
    if len(syms) < 2:
        return finish("waiting", f"universe has {len(syms)} stocks; v2 uses v1's filters")

    # daily total returns on the session calendar, last `lookback_sessions`
    L = int(cfg["lookback_sessions"])
    win = sessions[-(L + 1):]
    R = pd.DataFrame({s: on_sessions(tris[s]["tri"], win).pct_change() for s in syms}).iloc[1:]
    market = R.mean(axis=1)                 # equal-weighted universe, as in the tested model
    cov, beta, resid_vol = single_index_cov(R, market)

    # per-stock costs: fee + half the estimated spread
    spreads = {}
    pos = {s: i for i, s in enumerate(sessions)}
    for s in syms:
        h = prices[(prices["symbol"] == s) & prices["date"].isin(set(sessions[-120:]))].sort_values("date")
        h = h[pd.to_numeric(h["volume"], errors="coerce").fillna(0) > 0][["date", "close", "high", "low"]].copy()
        idx = h["date"].map(pos)
        h["consecutive"] = (idx - idx.shift(1)) == 1
        spreads[s] = chl_spread(h)
    known = [v for v in spreads.values() if v is not None]
    fallback = float(np.median(known)) if known else float(cfg["default_spread"])
    spread = pd.Series({s: (v if v is not None else fallback) for s, v in spreads.items()})
    cost = cfg["cost_per_side"] + spread / 2
    cfg_rec = {**cfg, "cost_by_symbol": cost.to_dict()}

    # red flags: strong ones are avoided (cap 0) and exited; weaker ones lower expected return by their drift
    caps_lkr: dict[str, float] = {}
    from .ownership.analyse import load_market
    mk = load_market(root)
    for s in equities:
        if mk.mcap.get(s):
            caps_lkr[s.split(".")[0]] = caps_lkr.get(s.split(".")[0], 0.0) + mk.mcap[s]
    flags = compute_flags(root, sessions, prices, pending, caps_lkr)
    flag_kinds = {s: {f["kind"] for f in flags.get(s.split(".")[0], [])} for s in syms}
    avoid = {s for s, k in flag_kinds.items() if k & set(STRONG)}
    drift = cfg["flag_drift"]
    alpha = np.array([sum(drift.get(k, 0.0) for k in flag_kinds[s] if k not in STRONG) for s in syms])

    med = universe.stats.loc[syms, "median_turnover"].to_numpy(dtype=float)
    p = problem(syms, [sectors[s] for s in syms], cov, cfg, med, group_map, avoid)
    try:
        optimize.check_feasible(p)
    except optimize.Infeasible as exc:
        return finish("infeasible", str(exc))

    pre = record.last_weights(root, series)
    w0 = np.array([pre.get("min_variance", {}).get(s, 0.0) for s in syms])
    w = targets_for(p, alpha, cost.reindex(syms).to_numpy(), w0, cfg)
    targets = {k: {s: float(x) for s, x in zip(syms, v) if x > 1e-6} for k, v in w.items()}

    # red-flag exits between rebalances: a holding with a strong flag is sold and the rest re-solved
    last, states, _ = record.last_state(record.RecordPaths(root), series)
    held_flagged = {k: sorted(s for s in st.shares if s in avoid) for k, st in states.items() if k in PORTFOLIOS}
    event_targets = {}
    for k, v in held_flagged.items():
        if not v:
            continue
        if k == "min_variance":                   # cost-aware re-solve from today's weights: trades little else
            event_targets[k] = targets[k]
        else:                                     # drop the flagged names and scale the rest up
            keep = {s: x for s, x in states[k].targets.items() if s not in avoid}
            tot = sum(keep.values())
            event_targets[k] = {s: x / tot for s, x in keep.items()} if tot > 0 else targets[k]
    reason = "red-flag exit: " + ", ".join(sorted({s for v in held_flagged.values() for s in v})) if event_targets else ""

    bench_name = cfg.get("benchmark_index", MARKET_INDEX)
    bench = indices[indices["index"] == bench_name].set_index("date")["value"].astype(float).to_dict()
    if session not in bench:
        return finish("waiting", f"benchmark {bench_name} has no value for {session}")
    closes = {s: g.set_index("date")["close"].astype(float).to_dict() for s, g in prices.groupby("symbol")}
    pricer = record.Pricer(closes, actions, session)
    up = record.update(root, series, session, sessions, targets, pricer, actions, bench, cfg_rec,
                       cfg.get("my_book"), event_targets=event_targets or None, event_reason=reason)
    if not dry_run:
        out["record_written"] = record.commit(root, up)
    out["record_status"] = up.status

    port = {}
    for k, v in w.items():
        s_ = optimize.summary(LABELS[k], v, p)
        s_["round_trip_cost"] = float(2 * cost.reindex(syms).to_numpy() @ v)
        s_["turnover_vs_held"] = float(np.abs(v - np.array([pre.get(k, {}).get(s, 0.0) for s in syms])).sum() / 2) if pre else None
        s_["constraints"] = optimize.constraint_report(v, p)
        port[k] = s_
    out.update(portfolios=port, n_sessions=len(R), market_proxy="equal-weighted universe (risk model)",
               benchmark=bench_name, avoided=sorted(avoid),
               flags={s: sorted(k) for s, k in flag_kinds.items() if k},
               stocks=[{"symbol": s, "sector": sectors[s], "beta": float(beta[s]), "resid_vol": float(resid_vol[s]),
                        "vol": float(np.sqrt(cov[i, i])), "spread": float(spread[s]), "spread_estimated": spreads[s] is not None,
                        "cost_per_side": float(cost[s]), "cap": float(p.caps[i]), "alpha": float(alpha[i])}
                       for i, s in enumerate(syms)],
               event=reason or None)
    return finish("ok", f"{len(syms)} stocks, {len(R)} daily returns, {len(avoid)} avoided for red flags; {up.status}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="compute everything, write nothing to record/ or data/lab/")
    ap.add_argument("--out", type=Path, help="with --dry-run: write the JSON here instead")
    a = ap.parse_args()
    try:
        res = run(dry_run=a.dry_run, out_dir=a.out)
    except Exception as exc:
        if not a.dry_run:
            log_run(Paths(ROOT), "lab-v2", "failed", None, f"{type(exc).__name__}: {exc}")
        raise
    print(f"{res['status']}: {res['message']}")


if __name__ == "__main__":
    main()
