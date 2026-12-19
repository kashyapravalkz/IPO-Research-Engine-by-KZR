"""Auto-fetch tests with a fake NSE client fed by response-shaped fixtures (no network)."""

from __future__ import annotations

import json
import threading
import urllib.request
from datetime import date, datetime
from pathlib import Path

import pytest

import app
from ipo_engine import live_board, nse_live
from ipo_engine.models import IST

FX = Path(__file__).parent / "fixtures"


def _j(name: str):
    return json.loads((FX / name).read_text(encoding="utf-8"))


class FakeClient:
    backend = "fake"
    pause = 0.0

    def __init__(self, fail: set[str] | None = None):
        self.fail = fail or set()
        self.calls: list[str] = []

    def get_json(self, path: str):
        self.calls.append(path)
        if any(f in path for f in self.fail):
            raise nse_live.NSEError(f"{path}: HTTP 403")
        if path.startswith("/api/ipo-current-issue"):
            return _j("nse_current.json")
        if path.startswith("/api/all-upcoming-issues"):
            return _j("nse_upcoming.json")
        if path.startswith("/api/ipo-detail?symbol=MATANGI"):
            return _j("nse_detail_matangi.json")
        if path.startswith("/api/ipo-detail?symbol=MAHACOAL"):
            d = _j("nse_detail_matangi.json")
            d["activeCat"]["updateTime"] = "Updated as on 19-Nov-2026 19:00:00"
            return d
        if path.startswith("/api/ipo-detail"):
            return {"issueInfo": {"dataList": [{"title": "Price Range", "value": "Rs.450 to Rs.473"}]}, "activeCat": {"dataList": []}}
        if path.startswith("/api/public-past-issues"):
            return _j("nse_past.json")
        if path.startswith("/api/allIndices"):
            return _j("nse_indices.json")
        raise nse_live.NSEError(f"{path}: HTTP 404")

    def get_text(self, url: str):
        return (FX / "nse_bhavcopy_24112026.csv").read_text() if "24112026" in url else None


@pytest.fixture(autouse=True)
def _tmp_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(nse_live, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(app, "HISTORY_DIR", tmp_path / "history")
    app._state.update({"live": None, "live_evals": {}, "past": {}, "hist": None, "live_est": None})
    from ipo_engine import profiles, sub_log
    monkeypatch.setattr(profiles, "PROFILE_DIR", tmp_path / "profiles")
    monkeypatch.setattr(sub_log, "LOG_DIR", tmp_path / "sublog")


def test_parsers_on_real_response_shapes():
    cur = nse_live.parse_issue_list(_j("nse_current.json"), "OPEN")
    assert [i.symbol for i in cur] == ["MATANGI"]  # SME row dropped
    ipo = nse_live.parse_detail(_j("nse_detail_matangi.json"), cur[0])
    assert (ipo.lot_size, ipo.price_low, ipo.price_high) == (87, 163.0, 172.0)
    assert (ipo.fresh_cr, ipo.ofs_cr, ipo.issue_size_cr) == (87.0, 38.0, 125.0)
    assert (ipo.qib_x, ipo.nii_x, ipo.bnii_x, ipo.snii_x, ipo.retail_x, ipo.total_x) == (86.9, 201.55, 219.87, 164.9, 117.79, 127.94)
    assert ipo.subscription_as_of == datetime(2026, 12, 3, 18, 57, tzinfo=IST)
    assert ipo.route_inferred == "REG_6_1" and ipo.rhp_url.endswith("RHP_MATANGI.pdf")
    past = nse_live.parse_issue_list(_j("nse_past.json"), "LISTED")
    assert [(p.symbol, p.issue_price) for p in past] == [("MAHACOAL", 105.0)]  # SME and REIT dropped
    m = nse_live.parse_indices(_j("nse_indices.json"))
    assert m["india_vix"] == 12.8 and m["nifty_5d_ret_pct"] == pytest.approx(0.774, abs=1e-3)


def test_all_zero_table_means_not_started():
    d = _j("nse_detail_matangi.json")
    for r in d["activeCat"]["dataList"][1:]:
        r["noOfTotalMeant"] = "0"
    ipo = nse_live.parse_detail(d, nse_live.LiveIPO(symbol="X", company="X", status="OPEN"))
    assert ipo.qib_x is None and ipo.total_x is None


def test_fetch_live_and_cache():
    c = FakeClient()
    data = nse_live.fetch_live(c, max_age_s=0)
    syms = {i["symbol"]: i for i in data["ipos"]}
    assert set(syms) == {"MATANGI", "INTEGRIS"}
    assert syms["MATANGI"]["qib_x"] == 86.9 and data["macro"]["india_vix"] == 12.8
    again = nse_live.fetch_live(FakeClient(fail={"/api/"}), max_age_s=300)
    assert again["from_cache"] is True and len(again["ipos"]) == 2


def test_fetch_live_reports_blocking():
    data = nse_live.fetch_live(FakeClient(fail={"/api/"}), max_age_s=0)
    assert data["ipos"] == [] and any("403" in e for e in data["errors"])


def test_recent_listed_gets_open_from_bhavcopy():
    got = nse_live.fetch_recent_listed(after=date(2026, 5, 14), client=FakeClient(), max_age_s=0)
    row = got["ipos"][0]
    assert row["symbol"] == "MAHACOAL" and row["listing_open"] == 121.5 and row["qib_x"] == 86.9


def _matangi():
    return nse_live.parse_detail(_j("nse_detail_matangi.json"), nse_live.parse_issue_list(_j("nse_current.json"), "OPEN")[0])


@pytest.mark.parametrize("now, status, stage", [
    (datetime(2026, 11, 30, 10, 0, tzinfo=IST), "UPCOMING", "PRE_OPEN"),
    (datetime(2026, 12, 2, 11, 0, tzinfo=IST), "OPEN", "PRE_OPEN"),
    (datetime(2026, 12, 3, 11, 0, tzinfo=IST), "CLOSING_TODAY", "DAY3_LIVE"),
    (datetime(2026, 12, 3, 14, 45, tzinfo=IST), "CLOSING_TODAY", "DAY3_ACTIONABLE"),
    (datetime(2026, 12, 3, 17, 30, tzinfo=IST), "CLOSING_TODAY", "FINAL"),
    (datetime(2026, 12, 5, 10, 0, tzinfo=IST), "CLOSED", "FINAL"),
])
def test_status_and_stage_from_the_clock(now, status, stage):
    ev = live_board.evaluate_live(_matangi(), {}, 0.8, now)
    assert (ev.row["status"], ev.row["stage"]) == (status, stage)
    assert ev.row["action"]["stage"] == stage


def _with(ipo, q, n, r, t, as_of):
    ipo.qib_x, ipo.nii_x, ipo.bnii_x, ipo.snii_x, ipo.retail_x, ipo.total_x = q, n, None, None, r, t
    ipo.subscription_as_of = as_of
    return ipo


def test_day1_low_qib_is_never_avoid_and_still_has_an_estimate():
    when = datetime(2026, 12, 1, 15, 0, tzinfo=IST)
    ev = live_board.evaluate_live(_with(_matangi(), 0.2, 0.9, 1.5, 0.9, when), {}, 0.8, when)
    a, e = ev.row["action"], ev.row["estimate"]
    assert a["badge"] != "AVOID" and a["provisional"] and e is not None and e["validated"] is False
    assert e["basis"] == "EARLY_BIDS" and e["est_listing_price"] and e["profit_per_lot"] is not None
    assert "V01" in " ".join(ev.row["stage1"]["pending_day3_checks"])


@pytest.mark.parametrize("q, n, r, t, expect", [
    (10.7, 0.46, 0.79, 3.55, {"APPLY_GOOD", "STRONG_APPLY"}),  # APPL Containers-like: institutions already in on Day 2
    (0.0, 0.24, 0.06, 0.08, {"AVOID"}),                        # Hotel Polo-like: almost no demand by Day 2
])
def test_day2_strong_early_qib_is_separated_from_near_zero_demand(q, n, r, t, expect):
    when = datetime(2026, 12, 2, 15, 30, tzinfo=IST)
    ev = live_board.evaluate_live(_with(_matangi(), q, n, r, t, when), {}, 0.8, when)
    a, e = ev.row["action"], ev.row["estimate"]
    assert a["badge"] in expect and a["provisional"] and e["basis"] == "EARLY_BIDS"
    if q > 1:
        assert "EARLY_QIB_STRONG" in e["flags"] and "EARLY_QIB_STRONG" in a["flags"] and e["median_pct"] >= 10
    else:
        assert "WEAK_EARLY_DEMAND" in e["flags"] and a["avoid_kind"] == "LOW_GAIN" and e["median_pct"] < 3
    assert e["est_listing_price"] == pytest.approx(172 * (1 + e["median_pct"] / 100), abs=0.01)
    assert e["profit_per_lot"] == round(172 * 87 * e["median_pct"] / 100)


def test_upcoming_without_bids_shows_base_rate_estimate():
    ipo = _matangi()
    for k in ("qib_x", "nii_x", "bnii_x", "snii_x", "retail_x", "total_x", "subscription_as_of"):
        setattr(ipo, k, None)
    ev = live_board.evaluate_live(ipo, {"india_vix": 12.8, "nifty_5d_ret_pct": 0.8}, 0.6, datetime(2026, 11, 28, 10, 0, tzinfo=IST))
    e = ev.row["estimate"]
    assert ev.row["status"] == "UPCOMING" and e["basis"] == "BASE_RATE" and ev.row["action"]["badge"] == "WATCH_MODERATE"
    assert e["est_listing_price"] and e["est_listing_low"] <= e["est_listing_price"] <= e["est_listing_high"]
    assert e["components"]["macro_multiplier"] is not None


@pytest.mark.parametrize("as_of, expected", [
    (datetime(2026, 11, 30, 12, 0, tzinfo=IST), 0.0),   # before opening
    (datetime(2026, 12, 1, 17, 0, tzinfo=IST), 1.0),    # end of Day 1
    (datetime(2026, 12, 2, 13, 30, tzinfo=IST), 1.5),   # middle of Day 2
    (datetime(2026, 12, 2, 18, 0, tzinfo=IST), 2.0),    # end of Day 2
    (datetime(2026, 12, 5, 10, 0, tzinfo=IST), 3.0),    # after the close
])
def test_bidding_progress(as_of, expected):
    assert live_board.bidding_progress(date(2026, 12, 1), date(2026, 12, 3), as_of) == pytest.approx(expected, abs=0.01)


def test_day3_strong_demand_gives_gain_badge():
    ev = live_board.evaluate_live(_matangi(), {}, 0.8, datetime(2026, 12, 4, 10, 0, tzinfo=IST))
    assert ev.row["gain"]["median_pct"] >= 20
    assert ev.row["action"]["badge"] == "STRONG_APPLY"


def test_upcoming_without_band_still_shows_a_gain_estimate():
    up = nse_live.LiveIPO(symbol="U", company="U", status="UPCOMING", open_date=date(2026, 12, 20))
    ev = live_board.evaluate_live(up, {}, None, datetime(2026, 12, 18, 10, 0, tzinfo=IST))
    assert ev.row["status"] == "UPCOMING" and ev.inp is None
    assert ev.row["estimate"]["median_pct"] is not None and ev.row["estimate"]["est_listing_price"] is None
    assert ev.row["action"]["badge"] == "WATCH_MODERATE"


def test_app_live_and_past_endpoints(monkeypatch):
    monkeypatch.setattr(nse_live, "NSEClient", FakeClient)
    httpd = app.make_server(8720)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        live = json.loads(urllib.request.urlopen(base + "/api/live?refresh=1").read())
        assert live["ok"]
        rows = {r["symbol"]: r for r in live["rows"]}
        assert rows["MATANGI"]["status"] == "CLOSED" and rows["MATANGI"]["action"]["badge"] == "STRONG_APPLY"
        assert rows["MATANGI"]["gain"]["median_pct"] is not None
        est = rows["MATANGI"]["estimate"]
        assert est["validated"] and est["est_listing_price"] > 172 and est["profit_per_lot"] > 0 and est["lot_value"] == 87 * 172
        assert rows["INTEGRIS"]["action"]["badge"] == "PENDING" and rows["INTEGRIS"]["estimate"] is None
        assert live["typical_gain_pct"] is not None
        assert all(r["estimate"] and r["estimate"]["median_pct"] is not None for r in live["rows"]
                   if r["status"] in ("OPEN", "UPCOMING", "CLOSING_TODAY"))
        assert live["tiers"] and live["recent_listed"]
        det = json.loads(urllib.request.urlopen(base + "/api/live/detail?symbol=MATANGI").read())
        assert det["ok"] and det["form"]["issue"]["lot_size"] == 87 and det["action"]["badge"] == "STRONG_APPLY"
        past = json.loads(urllib.request.urlopen(base + "/api/past?refresh=1").read())
        assert past["ok"] and past["n"] > 300 and past["recent_from_nse"] == 1
        assert past["rows"][0]["company"] == "Maha Coal Limited"
        assert {r["action"] for r in past["rows"]} <= {"STRONG_APPLY", "APPLY_GOOD", "WATCH_MODERATE", "AVOID"}
        assert all(r["avoid_kind"] for r in past["rows"] if r["action"] == "AVOID")
        assert sum(v["n"] for v in past["by_signal"].values()) == past["n"]
    finally:
        httpd.shutdown()
        httpd.server_close()
