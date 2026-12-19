"""Portfolio lab v2 (docs/METHODS.md §14): the single-index risk model, the cost-aware optimiser, the
record's per-stock costs and red-flag exits, and an end-to-end run next to v1 on the real fixtures."""
import numpy as np
import pandas as pd
import pytest
import yaml

from cse import lab_v2, optimize, record, storage
from tests.test_lab import setup_root
from tests.test_record import CFG, SESSIONS, S0, aspi, closes


def test_single_index_cov_recovers_beta_including_the_lag():
    rng = np.random.default_rng(1)
    m = pd.Series(rng.normal(0, 0.01, 2000))
    R = pd.DataFrame({"fast": 1.2 * m + rng.normal(0, 0.005, 2000),
                      "slow": 0.5 * m + 0.5 * m.shift(1).fillna(0) + rng.normal(0, 0.005, 2000)})
    cov, beta, resid = lab_v2.single_index_cov(R, m)
    assert beta["fast"] == pytest.approx(1.2, abs=0.05) and beta["slow"] == pytest.approx(1.0, abs=0.05)
    assert np.all(np.linalg.eigvalsh(cov) > 0) and resid["fast"] == pytest.approx(0.005 * np.sqrt(252), rel=0.1)


def _problem(n=6):
    rng = np.random.default_rng(2)
    A = rng.normal(0, 0.1, (n, n))
    cov = A @ A.T + np.eye(n) * 0.01
    return optimize.Problem([f"S{i}" for i in range(n)], ["a", "a", "b", "b", "c", "c"][:n], cov, np.zeros(n), 0.0,
                            np.full(n, 0.4), np.full(n, 1.0), 0.4, 0.6)


def test_cost_aware_optimiser_spans_min_variance_and_staying_put():
    p = _problem()
    w0 = np.full(6, 1 / 6)
    free = lab_v2.cost_aware_min_variance(p, np.zeros(6), np.zeros(6), w0, 8.0, 0.25)
    assert free == pytest.approx(optimize.min_variance(p), abs=1e-4)          # no cost: plain minimum variance
    stay = lab_v2.cost_aware_min_variance(p, np.zeros(6), np.full(6, 1.0), w0, 8.0, 0.25)
    assert stay == pytest.approx(w0, abs=1e-4)                                # prohibitive cost: no trade
    mid = lab_v2.cost_aware_min_variance(p, np.zeros(6), np.full(6, 0.01), w0, 8.0, 0.25)
    assert 0 < np.abs(mid - w0).sum() < np.abs(free - w0).sum()               # in between: trades less


def test_negative_alpha_lowers_the_weight():
    p = _problem()
    a = np.zeros(6); a[0] = -0.05
    base = lab_v2.cost_aware_min_variance(p, np.zeros(6), np.zeros(6), np.zeros(6), 8.0, 0.25)
    hit = lab_v2.cost_aware_min_variance(p, a, np.zeros(6), np.zeros(6), 8.0, 0.25)
    assert hit[0] < base[0]


def _run(root, session, targets, cfg, **kw):
    pricer = record.Pricer(closes(), [], session)
    up = record.update(root, "v2test", session, SESSIONS, targets, pricer, [], aspi(), cfg, **kw)
    record.commit(root, up)
    return up


def test_per_stock_costs_and_red_flag_exit_in_the_record(tmp_path):
    cfg = {**CFG, "cost_by_symbol": {"LOLC.N0000": 0.03, "COMB.N0000": 0.0112, "HAYL.N0000": 0.0112}}
    t = {"min_variance": {"LOLC.N0000": 0.4, "COMB.N0000": 0.3, "HAYL.N0000": 0.3}}
    up = _run(tmp_path, S0, t, cfg)
    lolc = next(x for x in up.trades if x["symbol"] == "LOLC.N0000")
    assert lolc["cost"] == pytest.approx(lolc["value"] * 0.03)
    nxt = SESSIONS[SESSIONS.index(S0) + 1]
    exit_t = {"min_variance": {"COMB.N0000": 0.5, "HAYL.N0000": 0.5}}
    up = _run(tmp_path, nxt, t, cfg, event_targets=exit_t, event_reason="red-flag exit: LOLC.N0000")
    sold = [x for x in up.trades if x["symbol"] == "LOLC.N0000"]
    assert sold and sold[0]["action"] == "sell" and sold[0]["reason"] == "red-flag exit: LOLC.N0000"
    nav = [r for r in storage.read_rows(record.RecordPaths(tmp_path).nav) if r["date"] == nxt and r["portfolio"] == "min_variance"]
    assert nav[0]["note"] == "red-flag exit: LOLC.N0000"
    held = {h["symbol"] for h in up.holdings if h["portfolio"] == "min_variance" and float(h["shares"]) > 0}
    assert "LOLC.N0000" not in held


def test_end_to_end_v2_runs_next_to_v1_and_is_idempotent(root, client):
    setup_root(root, client, max_weight=0.4, max_sector_weight=0.4)
    over = yaml.safe_load((lab_v2.ROOT / "config" / "portfolio_v2.yaml").read_text())
    over.update(min_history_weeks=51, benchmark_index="ASI")      # fixtures: 52 Wednesdays; ASTRI starts Oct 2026
    (root / "config" / "portfolio_v2.yaml").write_text(yaml.safe_dump(over))
    out = lab_v2.run(root)
    assert out["status"] == "ok", out["message"]
    assert set(out["portfolios"]) == {"min_variance", "risk_parity", "equal_weight"}
    for k, v in out["portfolios"].items():
        assert v["constraints"]["ok"], k
    rows = storage.read_rows(record.RecordPaths(root).nav)
    assert {r["series"] for r in rows} == {over["series"]}
    assert {r["portfolio"] for r in rows} == {"min_variance", "risk_parity", "equal_weight", "market"}
    trades = storage.read_rows(record.RecordPaths(root).trades)
    assert any(abs(float(t["cost"]) / float(t["value"]) - 0.0112) > 1e-6 for t in trades)   # spread included
    before = (root / "record" / "nav.csv").read_bytes()
    again = lab_v2.run(root)
    assert "nothing written" in again["record_status"] and (root / "record" / "nav.csv").read_bytes() == before
