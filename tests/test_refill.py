"""cse.refill: sessions the daily fetch missed, filled from the history endpoints.

All responses are real: the 2026-10-02 Step 0 captures, plus the S&P SL20 history captured on
2026-12-15 (tests/fixtures/2026-12-15/), which reaches back past 2026-10-02 and so overlaps them."""
import json
from pathlib import Path

import pytest

from cse import fetch, refill, storage
from cse.http import ApiError, Response
from cse.models import ms_to_date
from tests.conftest import FakeClient, load, snapshot_files

SL20_HISTORY = Path(__file__).parent / "fixtures" / "2026-12-15" / "chartData_40_p5.json"


class Client(FakeClient):
    def call(self, endpoint, **params):
        if endpoint == "chartData" and int(params["chartId"]) == 40 and endpoint not in self.overrides:
            self.calls += 1
            self.log.append((endpoint, params))
            raw = SL20_HISTORY.read_bytes()
            return Response(endpoint, params, 200, raw, json.loads(raw))
        return super().call(endpoint, **params)


def chart(name):
    return {ms_to_date(p["d"]).isoformat(): p["v"] for p in load(name)}


def by(rows, *key):
    return {tuple(r[k] for k in key): r for r in rows}


@pytest.fixture
def fetched(root):
    fetch.run(Client(), root)          # stores 2026-10-02 (daily) and dailyMarketSummery's 10-01 / 10-02 rows
    return root


def test_refills_every_missing_session_from_history(fetched):
    root, paths = fetched, fetch.Paths(fetched)
    plan, msg = refill.run(Client(), root, since="2026-09-24")
    sessions = ["2026-09-24", "2026-09-25", "2026-09-28", "2026-09-29", "2026-09-30", "2026-10-01"]
    assert plan.through == "2026-10-02" and plan.prices == sessions and plan.indices == sessions
    assert plan.market == [] and plan.lost_market == sessions[:-1]   # 10-01's market row came with the fetch
    assert msg.startswith("refilled " + ", ".join(sessions))

    prices = storage.read_rows(paths.prices)
    keys = [(r["date"], r["symbol"]) for r in prices]
    assert len(keys) == len(set(keys))
    lolc = {d: v for d, v in chart_bars("LOLC.N0000").items()}
    p = by(prices, "date", "symbol")
    for d in sessions:
        row = p[(d, "LOLC.N0000")]
        assert row["source"] == "backfill" and float(row["close"]) == lolc[d] and row["turnover"] == ""
    assert p[("2026-10-02", "LOLC.N0000")]["source"] == "daily"          # the daily row is untouched
    assert {r["source"] for r in prices if r["date"] == "2026-10-02"} == {"daily"}

    idx = by(storage.read_rows(paths.indices), "date", "index")
    asi = chart("chartData_1_p5.json")
    # ASPI: the official close where one is stored (10-01 via dailyMarketSummery), not the chart value,
    # which differs on that day (20877.65 vs 20880.9); the chart value elsewhere.
    assert idx[("2026-10-01", "ASI")]["value"] == "20880.9" and idx[("2026-10-01", "ASI")]["source"] == "daily"
    assert float(idx[("2026-09-30", "ASI")]["value"]) == asi["2026-09-30"]
    assert idx[("2026-09-30", "ASI")]["source"] == "backfill"
    assert float(idx[("2026-10-01", "ASI")]["change"]) == pytest.approx(20880.9 - asi["2026-09-30"])
    sl20 = json_dates(SL20_HISTORY)
    for d in sessions:
        assert float(idx[(d, "S&P SL20")]["value"]) == sl20[d]
    assert idx[("2026-10-02", "ASI")]["source"] == "daily"                # never restated

    assert [r["date"] for r in storage.read_rows(paths.market)] == ["2026-10-02", "2026-10-01"]
    assert (root / "data/raw/2026-10-02/refill/companyChartDataByStock/LOLC.N0000.json").exists()
    assert (root / "data/raw/2026-10-02/refill/chartData/1.json").exists()
    # the market summary behind the official ASPI closes, TRI rows and market totals is kept too
    assert (root / "data/raw/2026-10-02/refill/dailyMarketSummery.json").exists()
    assert storage.read_rows(paths.runs)[-1]["command"] == "refill"
    assert storage.read_rows(paths.runs)[-1]["status"] == "ok"


def chart_bars(symbol):
    return {ms_to_date(b["t"]).isoformat(): b["p"] for b in load(f"companyChartDataByStock/{symbol}.json")["chartData"]}


def json_dates(path):
    return {ms_to_date(p["d"]).isoformat(): p["v"] for p in json.loads(path.read_bytes())}


def test_refill_is_idempotent(fetched):
    refill.run(Client(), fetched, since="2026-09-24")
    before = snapshot_files(fetched)
    runs = len(storage.read_rows(fetch.Paths(fetched).runs))
    plan, msg = refill.run(Client(), fetched, since="2026-09-24")
    assert msg == "nothing to refill" and plan.sessions == []
    assert snapshot_files(fetched) == before
    assert len(storage.read_rows(fetch.Paths(fetched).runs)) == runs     # no-op runs log nothing


def test_default_window_starts_at_the_first_daily_session(fetched):
    client = Client()
    plan, msg = refill.run(client, fetched)
    assert plan.since == "2026-10-02" and msg == "nothing to refill"
    assert [e for e, _ in client.log] == ["marketStatus", "dailyMarketSummery", "chartData"]   # cheap when complete


def test_newest_session_is_left_to_the_daily_fetch_while_it_can_still_collect_it(root):
    plan, _ = refill.run(Client(), root, since="2026-09-29", dry_run=True)
    assert plan.latest == "2026-10-02" and plan.through == "2026-10-01"
    assert "left to the daily fetch" in plan.note
    assert plan.prices == ["2026-09-29", "2026-09-30", "2026-10-01"]
    assert snapshot_files(root) == {}                                     # dry run writes nothing


def test_a_session_the_fetch_can_no_longer_collect_is_included(root):
    """Mid-session (or before the end-of-day update) the API is still on the previous session but
    tradeSummary has moved on, so the daily fetch can never collect that session: refill it."""
    dms = load("dailyMarketSummery.json")[1:]                             # still on 2026-10-01
    client = Client(overrides={"dailyMarketSummery": dms, "marketStatus": {"status": "Regular Trading"}})
    plan, _ = refill.run(client, root, since="2026-10-01", dry_run=True)
    assert plan.through == "2026-10-01" and "can no longer be collected" in plan.note
    assert plan.prices == ["2026-10-01"] and plan.market == ["2026-10-01"]


def test_market_totals_are_refilled_while_still_served(fetched):
    """The 14 Dec 2026 case: a missed session that dailyMarketSummery still serves as its previous one."""
    paths = fetch.Paths(fetched)
    for path, cols in ((paths.market, storage.MARKET_COLS), (paths.indices, storage.INDEX_COLS)):
        keep = [r for r in storage.read_rows(path) if r["date"] != "2026-10-01"]
        storage.atomic_write_bytes(path, (",".join(cols) + "\n").encode())
        storage.append(path, cols, keep, key=cols)
    plan, msg = refill.run(Client(), fetched, since="2026-09-30")
    assert plan.market == ["2026-10-01"] and plan.lost_market == ["2026-09-30"]
    assert "market totals and TRI no longer served for 2026-09-30" in msg
    market = by(storage.read_rows(paths.market), "date")
    assert market[("2026-10-01",)]["aspi"] == "20880.9" and market[("2026-10-01",)]["source"] == "daily"
    idx = by(storage.read_rows(paths.indices), "date", "index")
    assert idx[("2026-10-01", "ASTRI")]["value"] == "32891.44"
    assert idx[("2026-10-01", "ASI")]["value"] == "20880.9"                # official, from dailyMarketSummery
    assert ("2026-09-30", "ASTRI") not in idx                             # never invented


def test_nothing_is_written_when_no_stored_day_can_vouch_for_the_history(root):
    with pytest.raises(ApiError, match="no day overlaps with stored daily data"):
        refill.run(Client(), root, since="2026-09-29")
    assert snapshot_files(root) == {}


def test_history_that_disagrees_with_stored_closes_writes_nothing(fetched):
    bad = load("companyChartDataByStock/LOLC.N0000.json")                # served for every stock: wrong prices
    before = snapshot_files(fetched)
    with pytest.raises(ApiError, match="history values equal the stored daily ones"):
        refill.run(Client(overrides={"companyChartDataByStock": bad}), fetched, since="2026-09-24")
    assert snapshot_files(fetched) == before
    assert storage.read_rows(fetch.Paths(fetched).runs)[-1]["status"] == "failed"


@pytest.mark.parametrize("first_missing,period", [("2026-09-30", 2), ("2026-09-15", 3), ("2026-08-20", 4), ("2026-01-05", 5)])
def test_history_period_is_the_smallest_that_reaches_back(first_missing, period):
    calendar = sorted(chart("chartData_1_p5.json"))
    assert refill._period(calendar, first_missing) == period
