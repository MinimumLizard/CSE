"""The research statistics (research/stats.py) and event timing (research/events.py).
No market data here: these check the arithmetic and the session rules only."""
import datetime as dt

import pandas as pd

from research import events, stats

SESSIONS = ["2026-11-11", "2026-11-12", "2026-11-13", "2026-11-16"]   # a Friday then the Monday
SLT = events.SLT


def test_benjamini_hochberg():
    assert stats.bh_fdr([0.001, 0.01, 0.04, 0.5], q=0.10) == [True, True, True, False]
    assert stats.bh_fdr([0.2, 0.3], q=0.10) == [False, False]


def test_clustered_mean_counts_correlated_events_once():
    mu, t, n = stats.clustered_mean(pd.Series([1.0, 1.0, -1.0, -1.0]), pd.Series(["a", "a", "b", "b"]))
    assert (mu, n) == (0.0, 4) and t == 0.0
    mu, t, n = stats.clustered_mean(pd.Series([1.0, 1.1, 0.9, 1.0, 1.05, 0.95]), pd.Series(list("abcdef")))
    assert round(mu, 6) == 1.0 and t > 10


def test_day0_is_the_first_close_after_publication():
    at = lambda d, h, m: dt.datetime(*map(int, d.split("-")), h, m, tzinfo=SLT)
    assert events.day0(at("2026-11-12", 10, 15), SESSIONS) == "2026-11-12"     # intraday: same day
    assert events.day0(at("2026-11-12", 8, 50), SESSIONS) == "2026-11-12"      # pre-open: same day
    assert events.day0(at("2026-11-12", 17, 0), SESSIONS) == "2026-11-13"      # after the 14:30 close: next session
    assert events.day0(at("2026-11-14", 11, 0), SESSIONS) == "2026-11-16"      # Saturday: next session
    assert events.timing(at("2026-11-12", 14, 29), set(SESSIONS)) == "intraday"
    assert events.timing(at("2026-11-14", 11, 0), set(SESSIONS)) == "closed day"


def test_newey_west_matches_plain_t_without_lags():
    x = pd.Series([0.01, -0.02, 0.03, 0.0, 0.015])
    mu, t = stats.newey_west_t(x, 0)
    plain = x.mean() / (x.std(ddof=0) / len(x) ** 0.5)
    assert abs(t - plain) < 1e-9
