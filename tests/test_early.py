"""Model A early estimate, post-April-2022 NII regime flag, subscription log, document enrichment, GMP firewall."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pytest

from ipo_engine import auto_docs, listing_gain as lg, nse_live, profiles, sub_log
from ipo_engine.cases import LALBABA
from ipo_engine.models import IST, SnapshotType
from ipo_engine.scoring_engine import stage1_signal

FX = Path(__file__).parent / "fixtures"
HIST = lg.load_history()


# ------------------------------------------------------------------ regime flag
def test_post_apr2022_regime_flag():
    flags = lg.post_apr2022_nii(HIST["listing_date"])
    assert flags[HIST["listing_date"] < "2022-01-01"].sum() == 0 and flags[HIST["listing_date"] > "2022-06-01"].all()
    est = lg.ListingGainEstimator(HIST)
    assert est._x.shape[1] == 4  # QIB, NII, retail + regime flag
    # live issues are matched as post-2022 issues: neighbours mostly from the lottery era
    e = est.estimate(20, 30, 10)
    assert sum(n["year"] >= 2022 for n in e.neighbours) >= 6


def test_regime_flag_improved_the_walk_forward_error():
    acc = json.loads(lg.ACCURACY_JSON.read_text())
    assert acc["mae_pct_points"] <= 16.7 and "post_apr2022_nii" in acc["method"]
    assert acc["feature_tests"]["post_apr2022_nii"]["fixed_rescale_17_over_38_mae"] > acc["mae_pct_points"]


# ------------------------------------------------------------------ Model A pieces
def test_macro_multiplier_matches_blueprint_examples():
    assert lg.macro_multiplier(13, 1.0, 0.80) == pytest.approx(1.055, abs=0.01)  # calm market
    assert lg.macro_multiplier(22, -4.0, 0.50) == pytest.approx(0.675, abs=0.015)  # FPI sell-off
    assert lg.macro_multiplier(None, None, None) is None
    assert 0.6 <= lg.macro_multiplier(60, -20, 0.0) <= lg.macro_multiplier(9, 5, 1.0) <= 1.06


def test_structure_adjustment():
    assert lg.structure_adjustment(8000, 500, 7500)[0] == -5  # mega OFS
    assert lg.structure_adjustment(3672.8, 0, 3672.8)[0] == -2  # 100% OFS
    assert lg.structure_adjustment(400, 350, 50)[0] == 2
    assert lg.structure_adjustment(400, 200, 200)[0] == 0 and lg.structure_adjustment(None, None, None) == (0.0, [])


def test_reg62_quota_normalisation():
    q, n, r = lg.to_reg61(2.0, 3.0, 3.5, "REG_6_2")
    assert (q, n, r) == pytest.approx((3.0, 3.0, 1.0))  # 3.5x on a 10% retail tranche ~ 1x on a 35% one


def test_base_rate_is_recency_weighted_and_uses_only_the_past():
    b = lg.base_rate(HIST, "2026-12-18")
    assert b["low_pct"] <= b["median_pct"] <= b["high_pct"] and b["n_eff"] > 50
    assert lg.base_rate(HIST, "2012-03-01") is None  # fewer than 20 earlier listings
    w = lg.recency_weights(HIST["listing_date"], "2026-12-18")
    assert w[-1] > w[0] and np.all((w > 0) & (w <= 1))


def test_bids_estimate_moves_with_demand_and_stage():
    hot = lg.bids_estimate(HIST, "2026-12-18", 0.5, 20, 8, progress=2.0)
    cold = lg.bids_estimate(HIST, "2026-12-18", 0.0, 0.24, 0.06, progress=2.0)
    assert hot["median_pct"] > 12 > cold["median_pct"]
    assert lg.bids_estimate(HIST, "2026-12-18", 0.0, 0.02, 0.05, progress=0.1) is None  # too early in Day 1
    # the same small numbers mean less at the end of Day 2 than at the end of Day 1
    d1 = lg.bids_estimate(HIST, "2026-12-18", 0.1, 0.6, 0.5, progress=1.0)
    d2 = lg.bids_estimate(HIST, "2026-12-18", 0.1, 0.6, 0.5, progress=2.0)
    assert d1["median_pct"] >= d2["median_pct"]


def test_model_a_always_returns_an_estimate():
    e = lg.model_a_estimate(HIST, "2026-12-18")
    assert e["basis"] == "BASE_RATE" and e["low_pct"] <= e["median_pct"] <= e["high_pct"] and not e["validated"]
    r = lg.model_a_estimate(HIST, "2026-12-18", quality=90, quality_pillars=3)
    assert r["basis"] == "RHP_QUALITY" and r["median_pct"] == pytest.approx(e["median_pct"] + 15, abs=0.01)
    b = lg.model_a_estimate(HIST, "2026-12-18", qib=10.7, nii=0.46, retail=0.79, progress=1.9, quality=90, quality_pillars=3)
    assert b["basis"] == "EARLY_BIDS" and b["components"]["quality_shift_pct"] == pytest.approx(7.5)  # half weight with bids
    assert "EARLY_QIB_STRONG" in b["flags"]


def test_growth_priors_file_is_used_only_with_enough_ipos(tmp_path):
    f = tmp_path / "p.json"
    f.write_text(json.dumps({"n_ipos": 5, "retail": [[1, 2, 1], [3, 1, 0.3]], "nii": [[1, 2, 1], [3, 1, 0.3]]}))
    assert lg.load_growth_priors(f)["source"] == "blueprint defaults"
    f.write_text(json.dumps({"n_ipos": 25, "retail": [[1, 2, 1], [3, 1, 0.3]], "nii": [[1, 2, 1], [3, 1, 0.3]]}))
    assert lg.load_growth_priors(f)["source"].startswith("fitted on 25")


# ------------------------------------------------------------------ subscription log + calibration
def test_subscription_log_and_fit(tmp_path):
    rng = np.random.default_rng(1)
    finals = {}
    for i in range(24):
        ipo = nse_live.LiveIPO(symbol=f"S{i}", company=f"Company {i} Limited", status="OPEN", open_date=date(2026, 12, 1),
                               close_date=date(2026, 12, 3), price_high=100)
        fin_r, fin_n = float(rng.uniform(2, 40)), float(rng.uniform(2, 80))
        finals[sub_log._key(ipo.company)] = {"retail_x": fin_r, "nii_x": fin_n}
        for p, share_r, share_n in ((1.0, 1 / 6, 1 / 12), (2.0, 1 / 3, 1 / 5)):
            ipo.retail_x, ipo.nii_x, ipo.qib_x, ipo.total_x = fin_r * share_r, fin_n * share_n, 0.1, 1.0
            ipo.subscription_as_of = datetime(2026, 12, int(p), 17, 0, tzinfo=IST)
            assert sub_log.record(ipo, p, tmp_path)
        assert not sub_log.record(ipo, 2.0, tmp_path)  # duplicate snapshot skipped
    fitted = sub_log.fit_growth_priors(sub_log.load_logs(tmp_path), finals)
    assert fitted["n_ipos"] == 24
    knots = {k[0]: k[1] for k in fitted["retail"]}
    assert knots[1.0] == pytest.approx(6.0, rel=0.01) and knots[2.0] == pytest.approx(3.0, rel=0.01)
    assert sub_log.fit_growth_priors(sub_log.load_logs(tmp_path), {}) is None


# ------------------------------------------------------------------ documents
def test_allowed_hosts_only():
    assert auto_docs.allowed_url("https://nsearchives.nseindia.com/content/ipo/RHP_X.zip")
    assert auto_docs.allowed_url("https://www.bseindia.com/downloads/UploadDocs/Notices/Attach/a.pdf")
    assert not auto_docs.allowed_url("https://www.investorgain.com/report/ipo-gmp-live/331/")
    assert not auto_docs.allowed_url("https://nseindia.com.evil.example/x.pdf") and not auto_docs.allowed_url("ftp://nseindia.com/a")


def test_classify_documents():
    docs = [{"title": "Red Herring Prospectus", "url": "https://nsearchives.nseindia.com/content/ipo/RHP_X.zip"},
            {"title": "Anchor Allocation", "url": "https://nsearchives.nseindia.com/content/ipo/Anchor_X.pdf"},
            {"title": "Anchor (mirror)", "url": "https://example.com/anchor.pdf"}]
    got = auto_docs.classify_documents(docs)
    assert got == {"rhp": docs[0]["url"], "anchor": docs[1]["url"]}


def test_anchor_parser_checks_amounts():
    book = auto_docs.parse_anchor_allocation((FX / "anchor_allocation.txt").read_text())
    assert book.anchor_price == 200 and len(book.entries) == 4 and sum(e.amount_cr for e in book.entries) == pytest.approx(60.0)
    bad = (FX / "anchor_allocation.txt").read_text().replace("20,00,00,000", "99,00,00,000")  # amount != shares x price
    assert len(auto_docs.parse_anchor_allocation(bad).entries) == 3


def test_rhp_parser_peers_financials_mcap():
    r = auto_docs.parse_rhp((FX / "rhp_excerpt.txt").read_text(), "Lalbaba Engineering Limited")
    assert [(p.name, p.pe) for p in r["valuation"].peers] == [("Alpha Forgings Limited", 31.4), ("Beta Gears Limited", 24.8)]
    ys = r["fundamentals"].years
    assert [y.label for y in ys] == ["FY24", "FY25", "FY26"] and ys[-1].pat_cr == pytest.approx(44.83)
    assert ys[0].revenue_cr == pytest.approx(290.0)  # Rs million -> crore
    assert r["post_issue_mcap_cr"] == 900.0


def _pdf(text: str) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    y = 800
    for line in text.splitlines():
        c.drawString(30, y, line)
        y -= 14
    c.save()
    return buf.getvalue()


def test_pdf_and_zip_text_extraction():
    pytest.importorskip("pypdf")
    pdf = _pdf((FX / "anchor_allocation.txt").read_text().replace("₹", "Rs."))
    assert "Allocation Price" in auto_docs.pdf_text(pdf)
    z = io.BytesIO()
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("RHP_X.pdf", pdf)
        zf.writestr("readme.txt", "x")
    book = auto_docs.parse_anchor_allocation(auto_docs.pdf_text(z.getvalue()))
    assert book is not None and len(book.entries) == 4


class DocClient:
    def __init__(self, files):
        self.files, self.calls = files, []

    def get_bytes(self, url):
        self.calls.append(url)
        return self.files.get(url)


def test_enrich_profile_end_to_end(tmp_path, monkeypatch):
    pytest.importorskip("pypdf")
    monkeypatch.setattr(profiles, "PROFILE_DIR", tmp_path)
    rhp_url, anchor_url = "https://nsearchives.nseindia.com/RHP_LAL.pdf", "https://nsearchives.nseindia.com/Anchor_LAL.pdf"
    client = DocClient({rhp_url: _pdf((FX / "rhp_excerpt.txt").read_text().replace("₹", "Rs.")),
                        anchor_url: _pdf((FX / "anchor_allocation.txt").read_text())})
    ipo = nse_live.LiveIPO(symbol="LALBABA", company="Lalbaba Engineering Limited", status="UPCOMING", price_high=200,
                           documents=[{"title": "Red Herring Prospectus", "url": rhp_url}, {"title": "Anchor Allocation", "url": anchor_url}])
    out = auto_docs.enrich_profile(ipo, client)
    prof = profiles.load_profile("LALBABA")
    assert out["saved"] and prof["rhp"]["source"] == "auto_parser"
    assert set(prof["auto"]["documents_status"]) == {"rhp", "anchor"} and prof["rhp"]["post_issue_mcap_cr"] == 900.0
    fundamentals, valuation, anchor, _ = profiles.engine_parts(prof)
    assert fundamentals and valuation and anchor and len(anchor.entries) == 4
    # parsed once per URL
    auto_docs.enrich_profile(ipo, client)
    assert len(client.calls) == 2
    # the parsed data gives a pre-open quality score with no typing at all
    inp = LALBABA.engine_input.model_copy(update={
        "fundamentals": fundamentals, "valuation": valuation, "anchor": anchor, "subscription": None,
        "snapshot_type": SnapshotType.PRELIM,
        "issue": LALBABA.engine_input.issue.model_copy(update={"post_issue_mcap_cr": 900.0, "post_issue_shares": None})})
    s1 = stage1_signal(inp)
    assert s1.intrinsic_quality_score is not None and s1.company_pillars_n == 3


def test_owner_data_is_never_overwritten(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, "PROFILE_DIR", tmp_path)
    li = LALBABA.engine_input
    profiles.save_rhp("LALBABA", "Lalbaba", li.fundamentals, li.valuation, li.anchor, "manual", 2000)
    ipo = nse_live.LiveIPO(symbol="LALBABA", company="Lalbaba", status="UPCOMING", price_high=200,
                           documents=[{"title": "Red Herring Prospectus", "url": "https://nsearchives.nseindia.com/RHP.pdf"}])
    client = DocClient({})
    assert auto_docs.enrich_profile(ipo, client)["saved"] is False and client.calls == []
    profiles.save_rhp("LALBABA", "Lalbaba", None, None, None, "auto_parser")
    assert profiles.load_profile("LALBABA")["rhp"]["source"] == "manual"


# ------------------------------------------------------------------ GMP firewall
@pytest.mark.parametrize("bad", [{"gmp": 50}, {"auto": {"grey_market_premium": 1}}, {"note": "Kostak rate 900"},
                                 {"x": ["subject to sauda 500"]}, {"GMP_today": 3}])
def test_gmp_firewall_blocks(bad, tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, "PROFILE_DIR", tmp_path)
    with pytest.raises(profiles.FirewallError):
        profiles.firewall_check(bad)
    with pytest.raises(profiles.FirewallError):
        profiles._write("X", dict(bad))
    assert not (tmp_path / "X.json").exists()


def test_firewall_allows_normal_profiles():
    profiles.firewall_check({"auto": {"industry": "Engineering", "documents": [{"title": "Red Herring Prospectus"}]},
                             "rhp": {"anchor": {"entries": [{"name": "SBI Mutual Fund"}]}}})
