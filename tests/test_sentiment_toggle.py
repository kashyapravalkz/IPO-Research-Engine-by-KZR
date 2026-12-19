"""External sentiment ON/OFF switch (model v2.5): settings API, overlay maths, live board and detail, badge rules.

No network: NSE comes from response-shaped fixtures and the crowd read is a fixed fake."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from datetime import datetime

import pytest

import app
import sentiment_tracker as st
from ipo_engine import live_board, nse_live, profiles, sub_log
from ipo_engine.cases import LALBABA
from ipo_engine.config import PILLAR_MAX
from ipo_engine.models import IST, VetoHit
from ipo_engine.scoring_engine import action_signal
from ipo_engine.webform import form_from_input
from test_live import FakeClient, _matangi, _with


def crowd(rating: float, buzz: int = 12, available: bool = True):
    label = "BULLISH" if rating >= 3.6 else "BEARISH" if rating <= 2.4 else "MIXED"
    if buzz < st.MIN_BUZZ:
        label, rating = "NEUTRAL / LOW BUZZ", 3.0
    bull = round(buzz * 0.8) if label == "BULLISH" else 1
    bear = round(buzz * 0.8) if label == "BEARISH" else 1
    return {"available": available, "crowd_rating_5": rating, "sentiment_label": label, "buzz_count": buzz,
            "bullish_count": bull, "bearish_count": bear, "neutral_count": max(0, buzz - bull - bear),
            "gmp_noise_filtered": 2, "divergence": "CONSENSUS", "divergence_note": "", "sample_mentions": [], "errors": [],
            "sources": ["fake"], "weight_in_score": 0.0, "from_cache": False}


BULL, BEAR, QUIET = crowd(4.6), crowd(1.4), crowd(4.6, buzz=2)


@pytest.fixture(autouse=True)
def _tmp_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(nse_live, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(app, "HISTORY_DIR", tmp_path / "history")
    monkeypatch.setattr(profiles, "PROFILE_DIR", tmp_path / "profiles")
    monkeypatch.setattr(sub_log, "LOG_DIR", tmp_path / "sublog")
    app._state.update({"live": None, "live_evals": {}, "past": {}, "hist": None, "live_est": None})


@pytest.fixture()
def server(monkeypatch):
    monkeypatch.setattr(nse_live, "NSEClient", FakeClient)
    httpd = app.make_server(8790)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def get(base, path):
    return json.loads(urllib.request.urlopen(base + path).read())


def post(base, path, body):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


# ----------------------------------------------------------------------------- weight and maths

@pytest.mark.parametrize("given, expect", [(5, 0.05), (0.05, 0.05), (10, 0.10), ("15", 0.15), (0.2, 0.20), (20, 0.20)])
def test_weight_accepts_percent_or_fraction(given, expect):
    assert st.normalise_weight(given) == pytest.approx(expect)


@pytest.mark.parametrize("bad", [0, -5, 21, 50, 0.25, "abc", None, float("nan")])
def test_weight_outside_0_to_20_percent_is_refused(bad):
    with pytest.raises(ValueError):
        st.normalise_weight(bad)


def test_blend_and_estimate_stay_inside_the_models_range():
    assert st.crowd_score_100(1) == 0 and st.crowd_score_100(3) == 50 and st.crowd_score_100(5) == 100
    assert st.blend_score(70.0, 5.0, 0.05) == pytest.approx(71.5)
    assert st.blend_score(70.0, 1.0, 0.05) == pytest.approx(66.5)
    up = st.adjust_estimate(12.0, 4.0, 24.0, 5.0, 0.20)    # crowd point = top of the range (24)
    down = st.adjust_estimate(12.0, 4.0, 24.0, 1.0, 0.20)  # crowd point = bottom of the range (4)
    assert up["median_pct"] == pytest.approx(14.4) and down["median_pct"] == pytest.approx(10.4)
    for adj in (up, down):  # the range moves with the estimate and keeps its width
        assert adj["high_pct"] - adj["low_pct"] == pytest.approx(20.0)
        assert 4.0 <= adj["median_pct"] <= 24.0
    assert st.adjust_estimate(12.0, None, None, 5.0, 0.2)["median_pct"] == 12.0  # no range: no shift


def _core(**kw):
    base = {"score": 72.0, "verdict": "NEUTRAL_SKIP", "vetoes": [], "gates": [], "apply_threshold": 75.0,
            "avoid_threshold": None, "prelim": False,
            "estimate": {"median_pct": 12.0, "low_pct": 4.0, "high_pct": 24.0}, "action": {"badge": "APPLY_GOOD"}}
    return {**base, **kw}


def test_overlay_counts_only_with_enough_buzz_and_never_edits_the_input():
    core = _core()
    snapshot = json.dumps(core, sort_keys=True)
    on = st.apply_overlay(core, BULL, 0.10)
    assert on["counted"] and on["weight_pct"] == 10 and on["label"] == "incl. crowd 10%"
    assert on["score"] == pytest.approx(0.9 * 72 + 0.1 * 90) and on["estimate"]["median_pct"] > 12.0
    assert json.dumps(core, sort_keys=True) == snapshot
    for sent, why in ((QUIET, "low buzz"), (crowd(4.6, available=False), "could not be reached"), (None, "no sentiment")):
        off = st.apply_overlay(core, sent, 0.10)
        assert not off["counted"] and why in off["why_not"]
        assert off["score"] == 72.0 and off["estimate"] == core["estimate"] and off["changed"] is False


def test_verdict_rule_runs_on_the_blended_score_but_vetoes_and_gates_win():
    assert st.apply_overlay(_core(score=73.0), BULL, 0.20)["verdict"] == "HIGH_CONFIDENCE_APPLY"  # 0.8*73 + 0.2*90 = 76.4
    assert st.apply_overlay(_core(score=76.0, verdict="HIGH_CONFIDENCE_APPLY"), BEAR, 0.20)["verdict"] == "NEUTRAL_SKIP"
    assert st.apply_overlay(_core(score=73.0, gates=["G4_CORE_RHP_DATA_INCOMPLETE"]), BULL, 0.20)["verdict"] == "NEUTRAL_SKIP"
    vetoed = _core(score=80.0, verdict="AVOID", vetoes=[{"code": "V05"}])
    assert st.apply_overlay(vetoed, BULL, 0.20)["verdict"] == "AVOID"


# ----------------------------------------------------------------------------- badge re-derived with the same rules

def _day2(q=1.5, n=2.0, r=3.0, t=2.0):
    when = datetime(2026, 12, 2, 15, 30, tzinfo=IST)
    return live_board.evaluate_live(_with(_matangi(), q, n, r, t, when), {}, 0.8, when)


def _forced(ev, **early_kw):
    parts = dict(ev.parts)
    parts["early"] = {**parts["early"], **early_kw}
    a = action_signal(parts["stage"], parts["s1"], parts["result"], None, parts["early"]).model_dump()
    e = parts["early"]
    core = {**app._core_of_live(ev), "action": a,
            "estimate": {"median_pct": e["median_pct"], "low_pct": e["low_pct"], "high_pct": e["high_pct"], "basis": e["basis"]}}
    return core, parts


def test_bullish_crowd_can_lift_the_badge_one_tier():
    core, parts = _forced(_day2(), median_pct=9.5, low_pct=2.0, high_pct=30.0, basis="EARLY_BIDS", flags=[])
    assert core["action"]["badge"] == "WATCH_MODERATE"
    adj = app.overlay_for(core, parts, BULL, 0.20)
    assert adj["counted"] and adj["estimate"]["median_pct"] >= 10 and adj["action"]["badge"] == "APPLY_GOOD"
    assert adj["badge_changed"] and adj["estimate"]["est_listing_price"] == pytest.approx(172 * (1 + adj["estimate"]["median_pct"] / 100), abs=0.01)
    assert adj["estimate"]["profit_per_lot"] == round(172 * 87 * adj["estimate"]["median_pct"] / 100)


def test_bearish_crowd_never_creates_an_early_avoid():
    core, parts = _forced(_day2(), median_pct=4.0, low_pct=-6.0, high_pct=20.0, basis="EARLY_BIDS", flags=[])
    adj = app.overlay_for(core, parts, BEAR, 0.20)
    assert adj["estimate"]["median_pct"] < 3 and adj["action"]["badge"] == "WATCH_MODERATE"  # early AVOID needs WEAK_EARLY_DEMAND


def test_rhp_quality_cap_still_applies_with_the_crowd():
    core, parts = _forced(_day2(), median_pct=19.0, low_pct=5.0, high_pct=60.0, basis="RHP_QUALITY", flags=[], quality=80)
    adj = app.overlay_for(core, parts, BULL, 0.20)
    assert adj["estimate"]["median_pct"] > 20 and adj["action"]["badge"] == "APPLY_GOOD"  # capped below STRONG APPLY


def test_hard_veto_stays_avoid_with_the_crowd_on():
    ev = _day2()
    parts = dict(ev.parts)
    parts["s1"] = parts["s1"].model_copy(update={"hard_vetoes": [VetoHit(code="V05", name="VALUATION_STRETCH", detail="test")]})
    a = action_signal(parts["stage"], parts["s1"], parts["result"], None, parts["early"]).model_dump()
    core = {**app._core_of_live(ev), "action": a}
    adj = app.overlay_for(core, parts, BULL, 0.20)
    assert a["badge"] == "AVOID" and adj["action"]["badge"] == "AVOID" and adj["action"]["avoid_kind"] == "HARD_VETO"
    assert not adj["badge_changed"]


def test_pending_stays_pending_with_the_crowd_on():
    ipo = _matangi()
    for k in ("qib_x", "nii_x", "bnii_x", "snii_x", "retail_x", "total_x", "subscription_as_of"):
        setattr(ipo, k, None)
    ev = live_board.evaluate_live(ipo, {}, 0.8, datetime(2026, 12, 5, 10, 0, tzinfo=IST))
    assert ev.row["action"]["badge"] == "PENDING"
    adj = app.overlay_for(app._core_of_live(ev), ev.parts, BULL, 0.20)
    assert adj["action"]["badge"] == "PENDING" and adj["estimate"] is None and adj["score"] is None


# ----------------------------------------------------------------------------- settings API

def test_settings_api_defaults_validates_and_persists(server):
    s = get(server, "/api/settings")["sentiment"]
    assert s["enabled"] is False and s["weight_pct"] == 5 and s["applied_weight_pct"] == 0 and s["choices_pct"] == [5, 10, 15, 20]
    code, d = post(server, "/api/settings/sentiment", {"enabled": True, "weight": 10})
    assert code == 200 and d["sentiment"]["enabled"] and d["sentiment"]["weight_pct"] == 10 and d["sentiment"]["applied_weight_pct"] == 10
    saved = json.loads(app.SETTINGS_PATH.read_text())
    assert saved["sentiment_enabled"] is True and saved["sentiment_weight"] == pytest.approx(0.10)
    assert get(server, "/api/settings")["sentiment"]["enabled"] is True
    for bad in ({"enabled": True, "weight": 50}, {"weight": 10}, {"enabled": "maybe"}, {"enabled": 3}, b"not json"):
        code, d = post(server, "/api/settings/sentiment", bad)
        assert code == 400 and not d["ok"] and d["error"]
    assert json.loads(app.SETTINGS_PATH.read_text())["sentiment_weight"] == pytest.approx(0.10)  # bad requests saved nothing
    code, d = post(server, "/api/settings/sentiment", {"enabled": False})
    assert code == 200 and d["sentiment"]["enabled"] is False and d["sentiment"]["weight_pct"] == 10  # weight kept for next time
    assert d["sentiment"]["applied_weight_pct"] == 0
    assert get(server, "/api/meta")["sentiment"]["enabled"] is False


def test_switch_recalculates_the_live_board_and_off_restores_the_core(server, monkeypatch):
    calls = []
    monkeypatch.setattr(st, "analyse", lambda company, badge=None, verdict=None, **kw: calls.append(company) or BULL)
    off1 = get(server, "/api/live?refresh=1")
    assert off1["ok"] and off1["sentiment"]["enabled"] is False and not calls
    assert all("adjusted" not in r for r in off1["rows"])

    post(server, "/api/settings/sentiment", {"enabled": True, "weight": 20})
    on = get(server, "/api/live")
    assert on["sentiment"]["enabled"] and on["sentiment"]["applied_weight_pct"] == 20 and calls
    rows_off = {r["symbol"]: r for r in off1["rows"]}
    rows_on = {r["symbol"]: r for r in on["rows"]}
    m_on, m_off = rows_on["MATANGI"], rows_off["MATANGI"]
    adj = m_on["adjusted"]
    assert adj["counted"] and adj["weight_pct"] == 20
    assert m_on["estimate"] == m_off["estimate"] and m_on["action"] == m_off["action"] and m_on["score"] == m_off["score"]
    assert adj["estimate"]["median_pct"] != m_off["estimate"]["median_pct"]
    assert adj["estimate"]["est_listing_price"] != m_off["estimate"]["est_listing_price"]
    assert adj["score"] == pytest.approx(round(0.8 * m_off["score"] + 0.2 * st.crowd_score_100(4.6), 2))
    assert "adjusted" not in rows_on["INTEGRIS"]  # closed with no numbers: nothing to adjust, stays PENDING
    assert on["sentiment"]["counted"] >= 1

    det = get(server, "/api/live/detail?symbol=MATANGI")
    assert det["adjusted"]["counted"] and det["row"]["estimate"] == m_off["estimate"] and det["external_sentiment"]

    post(server, "/api/settings/sentiment", {"enabled": False})
    off2 = get(server, "/api/live")
    assert all("adjusted" not in r for r in off2["rows"])
    for r in off2["rows"]:
        before = rows_off[r["symbol"]]
        assert (r["estimate"], r["action"], r["score"], r["verdict"]) == (before["estimate"], before["action"], before["score"], before["verdict"])
    assert "adjusted" not in get(server, "/api/live/detail?symbol=MATANGI")


def test_manual_scoring_with_the_switch_on_keeps_the_frozen_result(monkeypatch):
    monkeypatch.setattr(st, "analyse", lambda company, badge=None, verdict=None, **kw: BULL)
    form = form_from_input(LALBABA.engine_input, "FULL")
    plain = app.score_form(form, save=False)
    assert "adjusted" not in plain and plain["sentiment_settings"]["enabled"] is False
    app.save_sentiment_settings({"enabled": True, "weight": 15})
    on = app.score_form(form, save=False)
    for k in ("verdicts", "gain", "action", "estimate"):
        assert on[k] == plain[k]  # core results and the frozen hash are untouched
    assert on["verdicts"]["DEFAULT"]["sha256"] == plain["verdicts"]["DEFAULT"]["sha256"]
    assert on["adjusted"]["counted"] and on["adjusted"]["weight_pct"] == 15
    assert on["adjusted"]["score"] == pytest.approx(round(0.85 * plain["verdicts"]["DEFAULT"]["score"] + 0.15 * st.crowd_score_100(4.6), 2))
    assert PILLAR_MAX == {"subscription": 34.0, "valuation": 22.0, "anchor": 15.0, "fundamentals": 19.0, "macro": 10.0}


def test_page_has_the_switch_and_weight_selector():
    html = (app.WEB_DIR / "index.html").read_text(encoding="utf-8")
    for needle in ('role="switch"', 'id="sent-switch"', 'id="sent-weight"', "/api/settings/sentiment", "incl. crowd",
                   'id="sent-pill"', "Weight Impact)", "5 pillars 100%, crowd 0%"):
        assert needle in html
    assert "External sentiment:</b> <span class=\"on\">on</span>, 0% weight" not in html  # the old static text is gone
