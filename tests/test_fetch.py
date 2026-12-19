import pytest

from cse import fetch, storage
from cse.config import SymbolResolutionError
from tests.conftest import FakeClient, load, snapshot_files


def test_first_run_writes_history(root, client):
    out = fetch.run(client, root)
    assert out.status == "ok" and out.message.startswith("session 2026-10-02")
    p = fetch.Paths(root)
    prices = storage.read_rows(p.prices)
    lolc = next(r for r in prices if r["symbol"] == "LOLC.N0000")
    assert lolc == {"date": "2026-10-02", "symbol": "LOLC.N0000", "close": "439.25", "previous_close": "443",
                    "high": "445", "low": "435", "volume": "5539", "turnover": "2412993", "turnover_est": "",
                    "source": "daily"}
    assert len(prices) == len(load("tradeSummary.json")["reqTradeSummery"])
    idx = {(r["date"], r["index"]): r for r in storage.read_rows(p.indices)}
    assert idx[("2026-10-02", "ASI")]["value"] == "20812.64"
    assert idx[("2026-10-02", "ASTRI")]["value"] == "32783.92"
    assert idx[("2026-10-01", "ASTRI")]["change"] == ""        # no earlier session to diff against
    assert float(idx[("2026-10-02", "ASTRI")]["change"]) == pytest.approx(32783.92 - 32891.44)
    market = storage.read_rows(p.market)
    assert [m["date"] for m in market] == ["2026-10-02", "2026-10-01"]
    assert (root / "data/raw/2026-10-02/tradeSummary.json").read_bytes() == \
        (FakeClient().fixtures / "tradeSummary.json").read_bytes()  # untouched


def test_announcements_symbol_url_and_dedupe(root, client):
    fetch.run(client, root)
    rows = {r["id"]: r for r in storage.read_rows(fetch.Paths(root).announcements)}
    rights = rows["39511"]
    assert rights["symbol"] == "WAPO" and rights["category"] == "RIGHTS ISSUE"
    assert rights["url"].startswith("https://cdn.cse.lk/cmt/announcement_portal_prod/Disclosure_Rights%20Issue")
    no_detail = rows["39516"]                     # detail returned 204: no PDF, symbol from company name
    assert no_detail["url"] == "" and no_detail["symbol"] == "FCT"
    assert any(i.startswith("F") for i in rows)   # financial reports included
    assert len(rows) == len(set(rows))


def test_rerun_same_session_appends_nothing(root, client):
    fetch.run(client, root)
    before = snapshot_files(root)
    calls_before = client.calls
    out = fetch.run(client, root)
    assert out.status == "no_new_session" and out.message.startswith("no new session")
    assert snapshot_files(root) == before
    assert client.calls - calls_before == 3        # status, security list, market summary; then stops
    assert storage.read_rows(fetch.Paths(root).runs)[-1]["status"] == "no_new_session"


def test_validation_failure_writes_nothing(root):
    bad = load("tradeSummary.json")
    del bad["reqTradeSummery"][3]["turnover"]
    with pytest.raises(ValueError, match="validation failed for tradeSummary"):
        fetch.run(FakeClient(overrides={"tradeSummary": bad}), root)
    assert snapshot_files(root) == {}
    assert storage.read_rows(fetch.Paths(root).runs)[-1]["status"] == "failed"


def test_validation_failure_keeps_previous_good_data(root, client):
    fetch.run(client, root)
    good = snapshot_files(root)
    bad = load("allSecurityCode.json")[:50]         # truncated security list fails validation
    with pytest.raises(ValueError, match="allSecurityCode"):
        fetch.run(FakeClient(overrides={"allSecurityCode": bad}), root)
    assert snapshot_files(root) == good


def test_missing_headline_index_fails(root):
    bad = load("allSectors.json")[:5]               # ASI / S&P SL20 rows missing
    with pytest.raises(ValueError, match="allSectors"):
        fetch.run(FakeClient(overrides={"allSectors": bad}), root)
    assert snapshot_files(root) == {}


def test_unknown_symbol_stops_and_names_it(root, client):
    (root / "config/universe.yaml").write_text("watchlist:\n  - LOLC.N0000\n  - LOLC.N000\nexcluded: []\n")
    with pytest.raises(SymbolResolutionError, match=r"LOLC\.N000\b"):
        fetch.run(client, root)
    assert snapshot_files(root) == {}


def test_end_of_day_not_yet_published_is_not_ready(root):
    """2 Dec 2026, 14:38 SLT: market closed, tradeSummary already on the new session but
    dailyMarketSummery not yet rolled over. Used to fail the job; now a later run retries."""
    dms = load("dailyMarketSummery.json")[1:]       # still on the previous session
    out = fetch.run(FakeClient(overrides={"dailyMarketSummery": dms}), root)
    assert out.status == "not_ready"
    assert "tradeSummary already shows 2026-10-02 but dailyMarketSummery is still on 2026-10-01" in out.message
    assert snapshot_files(root) == {}
    assert storage.read_rows(fetch.Paths(root).runs)[-1]["status"] == "not_ready"


def test_session_in_progress_is_not_ready_whatever_the_status_says(root):
    """11 and 15 Dec 2026: runs started mid-session, every closingPrice was 0 and the old
    "OPEN in status" guard let them through. The data check alone must catch it."""
    trade = load("tradeSummary.json")
    for r in trade["reqTradeSummery"]:
        r["closingPrice"] = 0.0                     # as in the failed runs' logs
    dms = load("dailyMarketSummery.json")[1:]       # mid-session it is still on the previous session
    client = FakeClient(overrides={"tradeSummary": trade, "dailyMarketSummery": dms})
    out = fetch.run(client, root)
    assert out.status == "not_ready" and snapshot_files(root) == {}
    # Same session on both endpoints but no closing prices yet: also not ready, not a validation failure.
    out = fetch.run(FakeClient(overrides={"tradeSummary": trade}), root)
    assert out.status == "not_ready" and "closingPrice is 0" in out.message
    assert snapshot_files(root) == {}


@pytest.mark.parametrize("status", ["Regular Trading", "Pre-Open", "Market Open", "", "Closing Auction"])
def test_any_status_but_market_closed_is_not_ready(root, status):
    out = fetch.run(FakeClient(overrides={"marketStatus": {"status": status}}), root)
    assert out.status == "not_ready" and snapshot_files(root) == {}


def test_market_closed_wording_is_matched_loosely():
    assert fetch.market_closed("Market Closed") and fetch.market_closed("  MARKET  closed ")
    assert not fetch.market_closed("Market Open") and not fetch.market_closed("Pre-Close")


def test_some_zero_closing_prices_still_fail_validation(root):
    trade = load("tradeSummary.json")
    trade["reqTradeSummery"][0]["closingPrice"] = 0.0   # one bad row after the close is a real error
    with pytest.raises(ValueError, match="validation failed for tradeSummary"):
        fetch.run(FakeClient(overrides={"tradeSummary": trade}), root)
    assert snapshot_files(root) == {}


def test_trade_summary_older_than_market_summary_still_fails(root):
    trade = load("tradeSummary.json")
    for r in trade["reqTradeSummery"]:
        r["lastTradedTime"] -= 86_400_000              # a day behind dailyMarketSummery: inconsistent, not "early"
    with pytest.raises(Exception, match="tradeSummary is for 2026-10-01 but dailyMarketSummery says 2026-10-02"):
        fetch.run(FakeClient(overrides={"tradeSummary": trade}), root)


def test_main_reports_outcome_to_github(root, monkeypatch, tmp_path):
    out_file = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    monkeypatch.setattr(fetch, "run", lambda: fetch.Outcome("not_ready", "not ready, nothing written: x"))
    fetch.main()                                     # exits 0
    assert out_file.read_text() == "status=not_ready\n"


def test_announcement_detail_falls_back_to_general_endpoint(client):
    detail, endpoint, raw = fetch.announcement_detail(client, 33380)   # CIC sub-division (dates)
    assert endpoint == "getGeneralAnnouncementById"
    assert detail.reqBaseAnnouncement.symbol == "CIC"
    assert fetch.doc_url(detail).startswith("https://cdn.cse.lk/cmt/announcement_portal_prod/")
    assert [e for e, _ in client.log] == ["getAnnouncementById", "getGeneralAnnouncementById"]


def test_typed_detail_is_used_when_available(client):
    detail, endpoint, _ = fetch.announcement_detail(client, 39511)
    assert endpoint == "getAnnouncementById" and detail.reqBaseAnnouncement.dType == "RightsIssue"


def test_new_listing_with_zero_previous_close_does_not_fail_the_run(root):
    data = load("tradeSummary.json")
    data["reqTradeSummery"][0]["previousClose"] = 0.0   # how a first-day listing is reported
    fetch.run(FakeClient(overrides={"tradeSummary": data}), root)
    row = storage.read_rows(fetch.Paths(root).prices)[0]
    assert row["previous_close"] == ""


def test_pdf_links_are_always_https():
    from cse.models import AnnouncementDetail
    d = load("getAnnouncementById/39511.json")
    d["reqAnnouncementDocs"][0]["baseUrl"] = "javascript:alert(1)//"
    url = fetch.doc_url(AnnouncementDetail.model_validate(d))
    assert url.startswith("https://cdn.cse.lk/")
