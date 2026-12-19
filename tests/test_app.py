"""Tests for the local web app: form round-trip, listing-gain estimator, HTTP endpoints."""

from __future__ import annotations

import json
import threading
import urllib.request

import pytest

import app
from ipo_engine.cases import CASES, SKYWAYS
from ipo_engine.listing_gain import ListingGainEstimator
from ipo_engine.scoring_engine import score_ipo
from ipo_engine.webform import FormError, build_input, form_from_input


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_form_round_trip_gives_identical_scores(case):
    inp, cfg, _ = build_input(form_from_input(case.engine_input, "FULL"))
    a, b = score_ipo(case.engine_input), score_ipo(inp, config=cfg)
    assert (a.total_score, a.verdict, [v.code for v in a.vetoes]) == (b.total_score, b.verdict, [v.code for v in b.vetoes])


def test_quick_mode_ignores_rhp_sections():
    form = form_from_input(SKYWAYS.engine_input, "QUICK")
    inp, cfg, notes = build_input(form)
    assert inp.valuation is None and inp.fundamentals is None and inp.anchor is None
    assert cfg.missing_pillar_policy == "RENORMALIZE"
    assert any("Quick mode ignores" in m for m in notes["messages"])


def test_final_eod_numbers_are_scaled_to_1515():
    form = {"issue": {"company": "X", "cap_price": 100}, "snapshot_type": "FINAL_D3_1515",
            "subscription": {"qib_x": 100, "nii_x": 50, "retail_x": 10, "total_x": 45, "numbers_basis": "FINAL_EOD"}}
    inp, _, notes = build_input(form)
    assert inp.subscription.qib_x == pytest.approx(80.0) and notes["final_numbers"] is True


def test_form_errors_are_readable():
    with pytest.raises(FormError, match="price"):
        build_input({"issue": {"company": "X"}})
    with pytest.raises(FormError, match="anchor line 1"):
        build_input({"mode": "FULL", "issue": {"company": "X", "cap_price": 10}, "anchor": {"entries_text": "no amount here"}})


def test_anchor_lines_parse_names_with_dashes():
    form = {"mode": "FULL", "issue": {"company": "X", "cap_price": 10},
            "anchor": {"entries_text": "HDFC Mutual Fund - HDFC Mid-Cap Opportunities, 15\nLife Insurance Corporation of India\t6"}}
    inp, _, _ = build_input(form)
    assert [(e.name, e.amount_cr) for e in inp.anchor.entries] == [
        ("HDFC Mutual Fund - HDFC Mid-Cap Opportunities", 15.0), ("Life Insurance Corporation of India", 6.0)]


def test_estimator_rises_with_demand_and_is_deterministic():
    est = ListingGainEstimator()
    weak, strong = est.estimate(2, 2, 1.5), est.estimate(150, 200, 40)
    assert strong.median_pct > weak.median_pct
    assert est.estimate(150, 200, 40).to_dict() == strong.to_dict()
    assert strong.p10_pct <= strong.median_pct <= strong.p90_pct


def test_http_endpoints(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "HISTORY_DIR", tmp_path / "history")
    httpd = app.make_server(8700)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    try:
        assert b"Model Research Score" in urllib.request.urlopen(base + "/").read()
        meta = json.loads(urllib.request.urlopen(base + "/api/meta").read())
        assert "Skyways Air Services" in meta["examples"]
        ex = json.loads(urllib.request.urlopen(base + "/api/example?name=Skyways%20Air%20Services").read())
        req = urllib.request.Request(base + "/api/score", data=json.dumps(ex["form"]).encode(),
                                     headers={"Content-Type": "application/json"})
        res = json.loads(urllib.request.urlopen(req).read())
        assert res["ok"] and res["verdicts"]["DEFAULT"]["verdict"] == "AVOID"
        assert res["gain"]["available"] and "money" in res["gain"]
        assert (tmp_path / "history" / res["saved_as"]).exists()
        saved = json.loads(urllib.request.urlopen(base + "/api/saved?file=" + res["saved_as"]).read())
        assert saved["ok"] and saved["form"]["issue"]["company"] == SKYWAYS.engine_input.issue.company
        bad = urllib.request.Request(base + "/api/score", data=b'{"issue": {"company": "X"}}',
                                     headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(bad)
        assert err.value.code == 400
    finally:
        httpd.shutdown()
        httpd.server_close()
