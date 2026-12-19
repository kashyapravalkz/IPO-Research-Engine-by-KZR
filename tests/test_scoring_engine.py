"""Stress tests for the v1.0 scoring engine.

Case inputs are partly ILLUSTRATIVE (see ipo_engine/cases.py provenance notes). These tests
lock the engine's *behaviour* on those inputs; they are not evidence of predictive power.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import ValidationError

from ipo_engine.anchor_tiers import classify_anchor
from ipo_engine.cases import AMAGI, CASES, LALBABA, NSE_INDIA, SHREE_RAM, SKYWAYS, VERITAS
from ipo_engine.config import BACKTEST_CONFIG, LOCKED_CONFIG, EngineConfig
from ipo_engine.models import (
    AnchorBook,
    AnchorCategory,
    AnchorTier,
    EngineInput,
    FinancialYear,
    IssueInfo,
    Mode,
    Peer,
    ScoreResult,
    SectorClass,
    SnapshotType,
    Valuation,
    Verdict,
)
from ipo_engine.scoring_engine import compute_derived, result_hash, score_all_modes, score_ipo, verify_result

APPLY, NEUTRAL, AVOID = Verdict.HIGH_CONFIDENCE_APPLY, Verdict.NEUTRAL_SKIP, Verdict.AVOID


def _with(inp: EngineInput, **update) -> EngineInput:
    return inp.model_copy(update=update)


# ----------------------------------------------------------------- documented cases


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
@pytest.mark.parametrize("mode", list(Mode))
def test_case_verdicts(case, mode):
    result = score_ipo(case.engine_input, mode)
    assert result.verdict == case.expected[mode], result.explanations


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_case_expected_vetoes_and_gates(case):
    result = score_ipo(case.engine_input)
    fired = {v.code for v in result.vetoes}
    assert case.expected_vetoes <= fired, f"expected {case.expected_vetoes}, got {fired}"
    for g in case.expected_gates:
        assert any(x.startswith(g) for x in result.gates_failed), (g, result.gates_failed)


def test_no_apply_on_a_documented_loser_and_every_apply_listed_up():
    for case in CASES:
        if case.actual_open_pct is None:
            continue
        verdict = score_ipo(case.engine_input).verdict
        if verdict == APPLY:
            assert case.actual_open_pct >= 0, case.name
        if case.actual_open_pct < 0:
            assert verdict != APPLY, case.name


def test_skyways_v06_is_the_decisive_block():
    """With illustrative fill-ins Skyways clears 75: only the leveraged-bailout veto stops it."""
    no_vetoes = EngineConfig(vetoes_enabled=False)
    assert score_ipo(SKYWAYS.engine_input, config=no_vetoes).verdict == APPLY
    only_v06_off = EngineConfig(disabled_vetoes=frozenset({"V06"}))
    assert score_ipo(SKYWAYS.engine_input, config=only_v06_off).verdict == APPLY
    assert score_ipo(SKYWAYS.engine_input).verdict == AVOID


def test_skyways_winsorized_median_defeats_outlier_peer():
    peers = SKYWAYS.engine_input.valuation.peers
    raw_avg = sum(p.pe for p in peers) / len(peers)
    assert raw_avg == pytest.approx(491.5, abs=0.01)  # documented distorted average
    v = score_ipo(SKYWAYS.engine_input).pillars["valuation"].metrics
    assert v["peer_median_pe"] == pytest.approx(41.5)  # caps 1853 -> 120, median(30, 38, 45, 120)
    assert v["pe_ipo"] == pytest.approx(48.94, abs=0.01)
    assert v["vsm_pe_pct"] < 0  # expensive, not 'cheap' as the raw average suggested


def test_shree_ram_divergence_and_reg62():
    r = score_ipo(SHREE_RAM.engine_input)
    assert {"V02", "V03"} <= {v.code for v in r.vetoes}
    assert r.divergence_penalty == pytest.approx(6.0)
    assert r.pillars["subscription"].metrics["nii_x"] == pytest.approx(220.29, abs=0.01)


# ------------------------------------------------------------------- hashing / freeze


def test_hash_is_deterministic_and_verifiable():
    a = score_ipo(LALBABA.engine_input)
    b = score_ipo(LALBABA.engine_input)
    assert a.sha256_hash == b.sha256_hash and len(a.sha256_hash) == 64
    assert verify_result(a, LALBABA.engine_input)


def test_hash_changes_with_any_input_change():
    base = score_ipo(LALBABA.engine_input)
    sub = LALBABA.engine_input.subscription.model_copy(update={"qib_x": 141.2})
    changed = score_ipo(_with(LALBABA.engine_input, subscription=sub))
    assert changed.input_hash != base.input_hash
    assert changed.sha256_hash != base.sha256_hash


def test_tampered_result_fails_verification():
    r = score_ipo(SKYWAYS.engine_input)
    tampered = r.model_copy(update={"verdict": APPLY})
    assert not verify_result(tampered)


def test_json_roundtrip_preserves_hash():
    r = score_ipo(AMAGI.engine_input)
    back = ScoreResult.model_validate_json(r.model_dump_json())
    assert result_hash(back) == r.sha256_hash


def test_config_change_changes_hash():
    a = score_ipo(LALBABA.engine_input)
    b = score_ipo(LALBABA.engine_input, config=EngineConfig(apply_threshold=76))
    assert a.config_hash != b.config_hash and a.sha256_hash != b.sha256_hash


# -------------------------------------------------------------------- snapshots / modes


def test_prelim_can_never_apply():
    r = score_ipo(_with(LALBABA.engine_input, snapshot_type=SnapshotType.PRELIM))
    assert r.verdict != APPLY
    assert "G1_PRELIM_SNAPSHOT_CANNOT_APPLY" in r.gates_failed


def test_prelim_without_subscription_is_a_prebook_read():
    r = score_ipo(_with(LALBABA.engine_input, snapshot_type=SnapshotType.PRELIM, subscription=None))
    assert r.pillars["subscription"].counted_in_total is False
    assert "V13" not in {v.code for v in r.vetoes}
    assert r.verdict == NEUTRAL


def test_final_without_subscription_is_vetoed():
    r = score_ipo(_with(LALBABA.engine_input, subscription=None))
    assert r.verdict == AVOID and "V13" in {v.code for v in r.vetoes}


@pytest.mark.parametrize("minutes_before, fires", [(10, False), (45, False), (46, True), (-10, True)])
def test_stale_and_future_dated_subscription(minutes_before, fires):
    inp = LALBABA.engine_input
    sub = inp.subscription.model_copy(update={"captured_at": inp.decision_at - timedelta(minutes=minutes_before)})
    r = score_ipo(_with(inp, subscription=sub))
    assert ("V13" in {v.code for v in r.vetoes}) is fires


def test_sniper_requires_qib_100x():
    sub = LALBABA.engine_input.subscription.model_copy(update={"qib_x": 60.0})
    inp = _with(LALBABA.engine_input, subscription=sub)
    results = score_all_modes(inp)
    assert results[Mode.DEFAULT].verdict == APPLY
    assert results[Mode.SNIPER].verdict == NEUTRAL
    assert any(g.startswith("G2_SNIPER") for g in results[Mode.SNIPER].gates_failed)


def test_mega_issue_gate_blocks_apply_not_avoid():
    r = score_ipo(NSE_INDIA.engine_input)
    assert r.verdict == NEUTRAL and not r.vetoes
    assert "G3_MEGA_ISSUE_NEEDS_QIB25_AND_NONNEGATIVE_VSM" in r.gates_failed


# ------------------------------------------------------------------------- edge cases


def test_bfsi_routing_and_cfo_exemption():
    r = score_ipo(VERITAS.engine_input)
    assert r.pillars["valuation"].metrics["route"] == "BFSI"
    assert r.pillars["valuation"].metrics["vsm_pb_roe_pct"] is not None
    assert "V09" not in {v.code for v in r.vetoes}  # negative CFO is normal for a lender
    non_fin_issue = VERITAS.engine_input.issue.model_copy(update={"sector_class": SectorClass.NON_FINANCIAL})
    r2 = score_ipo(_with(VERITAS.engine_input, issue=non_fin_issue))
    assert "V09" in {v.code for v in r2.vetoes}


def test_loss_making_route_caps_valuation():
    r = score_ipo(AMAGI.engine_input)
    val = r.pillars["valuation"]
    assert val.metrics["route"] == "LOSS_MAKING"
    assert val.points <= 0.40 * 22 + 1e-9
    assert "NO_PEER_ANCHOR" in val.flags


def test_stub_period_profit_is_never_annualised():
    d = compute_derived(AMAGI.engine_input, LOCKED_CONFIG)
    assert d.pat_last == pytest.approx(-68.71)  # last FULL year, despite a profitable H1 stub
    assert d.pe_ipo is None


def test_near_zero_earnings_routes_to_loss_model():
    fy = list(LALBABA.engine_input.fundamentals.years)
    fy[-1] = FinancialYear(label="FY26", revenue_cr=900, ebitda_cr=40, pat_cr=10, cfo_cr=20)  # P/E 200
    f = LALBABA.engine_input.fundamentals.model_copy(update={"years": fy})
    r = score_ipo(_with(LALBABA.engine_input, fundamentals=f))
    assert r.pillars["valuation"].metrics["route"] == "LOSS_MAKING"
    assert "NEAR_ZERO_EARNINGS_PE" in r.flags


def test_missing_peers_caps_valuation_and_skips_v05():
    r = score_ipo(_with(LALBABA.engine_input, valuation=Valuation(peers=[])))
    assert r.pillars["valuation"].points <= 8.8 + 1e-9
    assert "V05" in r.vetoes_unevaluable


def test_all_loss_making_peers_count_as_no_peers():
    peers = [Peer(name="L1", pe=-12), Peer(name="L2", pe=None, ev_ebitda=-3)]
    r = score_ipo(_with(LALBABA.engine_input, valuation=Valuation(peers=peers)))
    assert "NO_PEER_ANCHOR" in r.pillars["valuation"].flags


def test_peer_pe_computed_from_raw_ltp_and_eps():
    peers = [Peer(name="raw", ltp=300, eps=10), Peer(name="raw2", ltp=280, eps=10), Peer(name="raw3", ltp=320, eps=10)]
    r = score_ipo(_with(LALBABA.engine_input, valuation=Valuation(peers=peers)))
    assert r.pillars["valuation"].metrics["peer_median_pe"] == pytest.approx(30.0)


def test_zero_anchor_issue():
    r = score_ipo(_with(LALBABA.engine_input, anchor=AnchorBook(has_anchor_portion=False)))
    assert r.pillars["anchor"].points == pytest.approx(4.5)
    assert "NO_ANCHOR_BOOK" in r.pillars["anchor"].flags
    assert "V07" not in {v.code for v in r.vetoes}


def test_anchor_below_upper_band_fires_v07():
    book = LALBABA.engine_input.anchor.model_copy(update={"anchor_price": 190.0})
    r = score_ipo(_with(LALBABA.engine_input, anchor=book))
    assert "V07" in {v.code for v in r.vetoes}


def test_missing_pillar_policies():
    inp = _with(LALBABA.engine_input, fundamentals=None)
    live = score_ipo(inp)  # CONSERVATIVE + G4 core-data gate
    assert live.pillars["fundamentals"].points == pytest.approx(0.40 * 19)
    assert "G4_CORE_RHP_DATA_INCOMPLETE" in live.gates_failed and live.verdict != APPLY
    bt = score_ipo(inp, config=BACKTEST_CONFIG)  # RENORMALIZE, no G4
    assert bt.pillars["fundamentals"].counted_in_total is False
    assert "G4_CORE_RHP_DATA_INCOMPLETE" not in bt.gates_failed


def test_negative_post_issue_net_worth_fires_v12():
    f = LALBABA.engine_input.fundamentals.model_copy(update={"net_worth_pre_cr": -400.0})
    r = score_ipo(_with(LALBABA.engine_input, fundamentals=f))
    assert "V12" in {v.code for v in r.vetoes}


def test_turnaround_has_no_pat_cagr():
    fy = list(LALBABA.engine_input.fundamentals.years)
    fy[0] = FinancialYear(label="FY24", revenue_cr=600, ebitda_cr=10, pat_cr=-20, cfo_cr=5)
    f = LALBABA.engine_input.fundamentals.model_copy(update={"years": fy})
    d = compute_derived(_with(LALBABA.engine_input, fundamentals=f), LOCKED_CONFIG)
    assert d.pat_cagr is None and "TURNAROUND_PAT" in d.flags


def test_pure_ofs_at_premium_fires_v04():
    cheap_peers = Valuation(peers=[Peer(name="a", pe=25), Peer(name="b", pe=24), Peer(name="c", pe=26)])
    r = score_ipo(_with(NSE_INDIA.engine_input, valuation=cheap_peers))
    assert "V04" in {v.code for v in r.vetoes}


def test_hni_breakeven_formula():
    d = compute_derived(SKYWAYS.engine_input, LOCKED_CONFIG)
    expected = 87.24 * 0.90 * 0.11 * 7 / 365 * 100 + 0.10
    assert d.hni_breakeven_pct == pytest.approx(expected)


# ------------------------------------------------------------------- input validation


def test_sme_is_rejected():
    with pytest.raises(ValidationError, match="SME IPOs are out of scope"):
        IssueInfo(ipo_id="x", company="x", segment="SME", cap_price=10, issue_size_cr=10)


def test_fresh_plus_ofs_must_reconcile():
    with pytest.raises(ValidationError, match="does not reconcile"):
        IssueInfo(ipo_id="x", company="x", cap_price=10, issue_size_cr=100, fresh_cr=50, ofs_cr=20)


def test_naive_datetimes_are_rejected():
    naive = LALBABA.engine_input.decision_at.replace(tzinfo=None)
    with pytest.raises(ValidationError, match="timezone-aware"):
        EngineInput.model_validate({**LALBABA.engine_input.model_dump(), "decision_at": naive})


# --------------------------------------------------------------------- anchor tiers


@pytest.mark.parametrize(
    "name, tier, category",
    [
        ("SBI Mutual Fund A/C SBI Small Cap Fund", AnchorTier.T1, AnchorCategory.MF),
        ("Life Insurance Corporation of India", AnchorTier.T1, AnchorCategory.INSURER),
        ("Tata Mutual Fund - Tata Small Cap", AnchorTier.T2, AnchorCategory.MF),
        ("Some Regional Mutual Fund Trustee", AnchorTier.T2, AnchorCategory.MF),
        ("Alpha Opportunities Fund PCC", AnchorTier.T3, AnchorCategory.FPI),
        ("Zeta Cat III AIF Scheme", AnchorTier.T3, AnchorCategory.AIF),
        ("Unmatched Person", AnchorTier.UNKNOWN, AnchorCategory.OTHER),
    ],
)
def test_anchor_classifier(name, tier, category):
    cls = classify_anchor(name)
    assert (cls.tier, cls.category) == (tier, category)


def test_macro_dated_on_decision_day_is_ignored():
    inp = LALBABA.engine_input
    same_day = inp.macro.model_copy(update={"as_of": inp.decision_at.date()})
    r = score_ipo(_with(inp, macro=same_day))
    assert "MACRO_DATED_ON_OR_AFTER_DECISION_IGNORED" in r.flags
    assert r.pillars["macro"].available is False and "V08" in r.vetoes_unevaluable


def test_v11_prelim_day1_low_qib_is_not_avoid():
    """Day 1-2: QIBs have barely bid. v1.1 must say 'wait', never AVOID, on demand alone."""
    sub = LALBABA.engine_input.subscription.model_copy(update={"qib_x": 0.4, "nii_x": 1.2, "retail_x": 2.1, "total_x": 1.3})
    r = score_ipo(_with(LALBABA.engine_input, subscription=sub, snapshot_type=SnapshotType.PRELIM))
    assert r.verdict == NEUTRAL and not r.vetoes
    assert "G1_PRELIM_SNAPSHOT_CANNOT_APPLY" in r.gates_failed


def test_v11_low_score_alone_is_skip_but_old_rule_can_be_restored():
    sub = LALBABA.engine_input.subscription.model_copy(update={"qib_x": 4.0, "nii_x": 2.5, "retail_x": 2.0, "total_x": 3.0})
    inp = _with(LALBABA.engine_input, subscription=sub, fundamentals=None, valuation=None, anchor=None, macro=None)
    assert score_ipo(inp, config=BACKTEST_CONFIG).verdict == NEUTRAL
    old_rule = BACKTEST_CONFIG.model_copy(update={"avoid_threshold": 55.0})
    assert score_ipo(inp, config=old_rule).verdict == AVOID


def test_v11_weak_final_demand_is_a_gate_not_a_veto():
    r = score_ipo(VERITAS.engine_input)
    assert r.verdict == NEUTRAL and not r.vetoes
    assert any(g.startswith("G5_WEAK_DEMAND") for g in r.gates_failed)
