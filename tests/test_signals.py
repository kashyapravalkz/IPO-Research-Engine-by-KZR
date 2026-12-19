"""Two-stage signal, unified action badge and listing-gain tiers (model v1.3)."""

from __future__ import annotations

import json
import threading
import urllib.request
from datetime import datetime

import pytest

import app
from ipo_engine import live_board, nse_live, profiles
from ipo_engine.cases import AMAGI, LALBABA, SKYWAYS
from ipo_engine.listing_gain import ACCURACY_JSON, gain_tier, listing_outlook, load_history, model_a_estimate, quality_shift, typical_gain
from ipo_engine.models import IST, SnapshotType
from ipo_engine.scoring_engine import action_signal, score_ipo, stage1_signal


@pytest.mark.parametrize("pct, code", [
    (35.0, "STRONG_APPLY"), (20.0, "STRONG_APPLY"), (19.99, "APPLY_GOOD"), (10.0, "APPLY_GOOD"),
    (9.99, "WATCH_MODERATE"), (3.0, "WATCH_MODERATE"), (2.99, "AVOID"), (-12.0, "AVOID"),
])
def test_gain_tier_boundaries(pct, code):
    assert gain_tier(pct)[0] == code


def test_tier_accuracy_is_published_and_ordered():
    tiers = json.loads(ACCURACY_JSON.read_text())["tiers"]
    assert [t["code"] for t in tiers] == ["STRONG_APPLY", "APPLY_GOOD", "WATCH_MODERATE", "AVOID"]
    assert all(t["n"] > 0 for t in tiers)
    shares = [t["share"] for t in tiers]
    avgs = [t["avg_actual_pct"] for t in tiers]
    assert shares == sorted(shares, reverse=True) and avgs == sorted(avgs, reverse=True)  # each tier really is better
    assert tiers[-1]["avg_actual_pct"] < 3  # AVOID really is near zero on average


def test_listing_outlook_price_and_profit():
    o = listing_outlook(425.0, 35, 20.0, 10.0, 30.0)
    assert (o["est_listing_price"], o["est_listing_low"], o["est_listing_high"]) == (510.0, 467.5, 552.5)
    assert (o["profit_per_lot"], o["profit_low"], o["profit_high"], o["lot_value"]) == (2975, 1488, 4462, 14875)
    assert listing_outlook(425.0, None, 20.0)["profit_per_lot"] is None
    assert listing_outlook(None, 35, 20.0)["est_listing_price"] is None


def test_quality_shift_is_capped():
    assert quality_shift(100) == 15 and quality_shift(0) == -15 and quality_shift(60) == 0


def test_typical_gain_uses_only_earlier_listings():
    h = load_history()
    early_val = typical_gain(h, "2015-01-01")
    assert early_val is not None and typical_gain(h, "2000-01-01") is None
    assert typical_gain(h, "2015-01-01") == typical_gain(h[h["listing_date"] < "2015-01-01"], "2015-01-01")


def _pre_open(case):
    return case.engine_input.model_copy(update={"subscription": None, "snapshot_type": SnapshotType.PRELIM})


def test_stage1_high_quality_pre_open():
    s1 = stage1_signal(_pre_open(LALBABA))
    assert s1.badge == "HIGH_QUALITY_PRE_OPEN" and s1.intrinsic_quality_score >= 80
    assert set(s1.pillars_used) == {"valuation", "anchor", "fundamentals", "macro"}
    assert any("V01" in p for p in s1.pending_day3_checks) and s1.validated is False


def test_stage1_hard_non_demand_veto_fires_before_open():
    s1 = stage1_signal(_pre_open(SKYWAYS))
    assert s1.badge == "HARD_VETO_AVOID" and [v.code for v in s1.hard_vetoes] == ["V06"]
    assert stage1_signal(_pre_open(AMAGI)).badge == "HARD_VETO_AVOID"


def test_stage1_governance_flag_is_immediate():
    f = LALBABA.engine_input.fundamentals.model_copy(update={"wilful_defaulter": True})
    s1 = stage1_signal(_pre_open(LALBABA).model_copy(update={"fundamentals": f}))
    assert s1.badge == "HARD_VETO_AVOID" and "V10" in [v.code for v in s1.hard_vetoes]


def test_stage1_ignores_demand_and_needs_company_data():
    inp = _pre_open(LALBABA).model_copy(update={"valuation": None, "fundamentals": None})  # anchor + macro only
    s1 = stage1_signal(inp)
    assert s1.badge == "NO_PRE_OPEN_DATA" and s1.intrinsic_quality_score is None
    weak_sub = LALBABA.engine_input.subscription.model_copy(update={"qib_x": 0.1, "total_x": 0.4})
    s1b = stage1_signal(LALBABA.engine_input.model_copy(update={"subscription": weak_sub, "snapshot_type": SnapshotType.PRELIM}))
    assert s1b.badge == "HIGH_QUALITY_PRE_OPEN"  # V01 never overrides Stage 1


def test_action_pre_open_without_data_is_watch_not_avoid():
    a = action_signal("PRE_OPEN", stage1_signal(_pre_open(LALBABA).model_copy(update={"valuation": None, "fundamentals": None})))
    assert a.badge == "WATCH_MODERATE" and a.provisional and a.avoid_kind is None


def test_action_pre_open_rhp_quality_is_capped_at_apply_good():
    s1 = stage1_signal(_pre_open(LALBABA))
    hist = load_history()
    early = model_a_estimate(hist, "2026-12-01", quality=99.0, quality_pillars=3)
    a = action_signal("PRE_OPEN", s1, early=early)
    assert early["basis"] == "RHP_QUALITY" and a.basis == "RHP_QUALITY" and a.provisional
    assert a.badge == "APPLY_GOOD"  # high RHP quality, but not validated: never STRONG APPLY before bids
    weak = action_signal("PRE_OPEN", s1, early=model_a_estimate(hist, "2026-12-01", quality=20.0, quality_pillars=3))
    assert weak.badge == "WATCH_MODERATE"  # a low early estimate from RHP data alone never becomes AVOID


def test_action_pre_open_base_rate_stays_watch():
    early = model_a_estimate(load_history(), "2026-12-01")
    a = action_signal("PRE_OPEN", stage1_signal(_pre_open(LALBABA).model_copy(update={"valuation": None, "fundamentals": None})),
                      early=early)
    assert early["basis"] == "BASE_RATE" and a.badge == "WATCH_MODERATE" and "typical recent listing" in a.reason


def test_action_pre_open_hard_veto_is_avoid():
    a = action_signal("PRE_OPEN", stage1_signal(_pre_open(SKYWAYS)))
    assert a.badge == "AVOID" and a.avoid_kind == "HARD_VETO" and a.hard_veto_codes == ["V06"] and not a.provisional
    assert a.reason.startswith("Hard veto V06")


@pytest.mark.parametrize("gain, badge, kind", [(26.0, "STRONG_APPLY", None), (17.0, "APPLY_GOOD", None),
                                               (6.0, "WATCH_MODERATE", None), (1.0, "AVOID", "LOW_GAIN"), (-8.0, "AVOID", "LOW_GAIN")])
def test_action_day3_follows_gain_tiers(gain, badge, kind):
    inp = LALBABA.engine_input
    a = action_signal("DAY3_ACTIONABLE", stage1_signal(inp), score_ipo(inp), gain)
    assert a.badge == badge and a.avoid_kind == kind and not a.provisional and a.basis == "DAY3_SUBSCRIPTION"
    assert a.label == {"STRONG_APPLY": "STRONG APPLY", "APPLY_GOOD": "APPLY / GOOD", "WATCH_MODERATE": "WATCH / MODERATE",
                       "AVOID": "AVOID"}[badge]


def test_action_reason_is_one_line_with_neighbours():
    inp = LALBABA.engine_input
    a = action_signal("FINAL", stage1_signal(inp), score_ipo(inp), {"median_pct": 26.8, "share_opened_at_or_above_issue": 0.96,
                                                                       "n_neighbours": 25})
    assert a.reason == "Est. open +26.8% (24 of 25 similar IPOs opened at or above issue)." and "\n" not in a.reason


def test_action_hard_veto_beats_high_gain():
    inp = SKYWAYS.engine_input
    a = action_signal("DAY3_ACTIONABLE", stage1_signal(inp), score_ipo(inp), 36.6)
    assert a.badge == "AVOID" and a.avoid_kind == "HARD_VETO" and a.hard_veto_codes == ["V06"]


def test_action_steps_down_for_market_stress():
    inp = LALBABA.engine_input
    stressed = inp.macro.model_copy(update={"india_vix": 24.0})
    res = score_ipo(inp.model_copy(update={"macro": stressed}))
    assert any(g.startswith("G6_") for g in res.gates_failed)
    a = action_signal("FINAL", stage1_signal(inp), res, 26.0)
    assert a.badge == "APPLY_GOOD" and a.gain_tier == "STRONG_APPLY" and "market stress" in a.reason
    assert action_signal("FINAL", stage1_signal(inp), res, 6.0).badge == "WATCH_MODERATE"  # never stepped into AVOID


def test_day3_before_cutoff_is_provisional_and_never_low_gain_avoid():
    inp = LALBABA.engine_input
    a = action_signal("DAY3_LIVE", stage1_signal(inp), score_ipo(inp), 26.0)
    assert a.badge == "STRONG_APPLY" and a.provisional
    low = action_signal("DAY3_LIVE", stage1_signal(inp), score_ipo(inp), 0.5)
    assert low.badge == "WATCH_MODERATE" and low.provisional


def test_closed_without_subscription_is_pending():
    a = action_signal("FINAL", stage1_signal(_pre_open(LALBABA)), None, None)
    assert a.badge == "PENDING" and a.provisional


def test_profile_enricher_merges_rhp_data(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, "PROFILE_DIR", tmp_path)
    li = LALBABA.engine_input
    profiles.update_auto("LALBABA", "Lalbaba Engineering Ltd", {"industry": "Engineering", "lot_size": 75})
    profiles.save_rhp("LALBABA", "Lalbaba Engineering Ltd", li.fundamentals, li.valuation, li.anchor, "manual", li.issue.mcap_cr)
    profiles.update_auto("LALBABA", "Lalbaba Engineering Ltd", {"industry": "Engineering"})  # auto refresh keeps rhp
    prof = profiles.load_profile("LALBABA")
    assert prof["rhp"]["source"] == "manual" and prof["auto"]["industry"] == "Engineering"
    ipo = nse_live.LiveIPO(symbol="LALBABA", company="Lalbaba Engineering Ltd", status="UPCOMING",
                           open_date=li.issue.close_date, close_date=li.issue.close_date, price_low=190, price_high=200, lot_size=75)
    ev = live_board.evaluate_live(ipo, {}, 0.8, datetime(2026, 12, 4, 10, 0, tzinfo=IST), profile=prof)
    assert ev.row["mode"] == "FULL" and ev.row["stage1"]["badge"] == "HIGH_QUALITY_PRE_OPEN"
    assert ev.row["action"]["badge"] == "APPLY_GOOD" and ev.row["action"]["basis"] == "RHP_QUALITY"
    assert ev.row["estimate"]["basis"] == "RHP_QUALITY" and ev.row["estimate"]["est_listing_price"] > 200
    assert ev.row["estimate"]["profit_per_lot"] == round(200 * 75 * ev.row["estimate"]["median_pct"] / 100)
    assert ev.row["profile"]["has_fundamentals"] and ev.row["stage1"]["intrinsic_quality_score"] >= 80


def test_profile_save_endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, "PROFILE_DIR", tmp_path)
    monkeypatch.setattr(app, "HISTORY_DIR", tmp_path / "h")
    from ipo_engine.webform import form_from_input
    form = form_from_input(LALBABA.engine_input, "FULL")
    form["profile_symbol"] = "lalbaba"
    httpd = app.make_server(8740)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}/api/profile", data=json.dumps(form).encode(),
                                     headers={"Content-Type": "application/json"})
        res = json.loads(urllib.request.urlopen(req).read())
        assert res["ok"] and profiles.load_profile("LALBABA")["rhp"]["post_issue_mcap_cr"] == pytest.approx(2000.0)
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_manual_scoring_returns_the_same_single_badge(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "HISTORY_DIR", tmp_path)
    from ipo_engine.webform import form_from_input
    good = app.score_form(form_from_input(LALBABA.engine_input, "FULL"), save=False)
    assert good["action"]["badge"] == "STRONG_APPLY" and good["estimate"]["validated"]
    assert good["estimate"]["est_listing_price"] == pytest.approx(200 * (1 + good["gain"]["median_pct"] / 100), abs=0.01)
    bad = app.score_form(form_from_input(SKYWAYS.engine_input, "FULL"), save=False)
    assert bad["action"]["badge"] == "AVOID" and bad["action"]["avoid_kind"] == "HARD_VETO"
    early_form = form_from_input(LALBABA.engine_input, "FULL")
    early_form["snapshot_type"] = "PRELIM"
    early_form["subscription"].update({"qib_x": 0.2, "nii_x": 0.5, "bnii_x": None, "snii_x": None, "retail_x": 0.9, "total_x": 0.5})
    early = app.score_form(early_form, save=False)
    assert early["action"]["badge"] in ("APPLY_GOOD", "WATCH_MODERATE") and early["action"]["provisional"]
    assert early["action"]["badge"] != "AVOID"  # weak Day-1 numbers never give AVOID


def test_page_has_one_signal_column_and_the_new_columns():
    html = (app.WEB_DIR / "index.html").read_text(encoding="utf-8")
    for col in ("IPO and status", "Dates", "Issue price and lot", "Live subscription", "Est. listing price", "Est. profit per lot", "Signal"):
        assert f">{col}</th>" in html
    assert "Model score said" not in html and "NEUTRAL · SKIP" not in html
    # the only GMP wording allowed on the page: the count of grey-market items the sentiment module drops
    assert "gmp" not in html.lower().replace("no grey-market premium", "").replace("no gmp data", "").replace("gmp noise filtered", "").replace("gmp_noise_filtered", "")
