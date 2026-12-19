"""Deterministic Mainboard IPO scoring engine (model_v1.0).

Pipeline:  EngineInput -> compute_derived() -> 5 pillars -> divergence penalty
           -> hard veto gate -> APPLY gates -> verdict -> SHA-256 freeze.

Design rules
------------
* The engine is pure: same EngineInput + EngineConfig -> byte-identical ScoreResult.
* Every ratio is computed here from raw numbers. No LLM ever computes a ratio.
* A veto is a zero-override downgrade to AVOID. A gate only blocks APPLY.
* Missing data never makes a verdict better (CONSERVATIVE policy in live use).

CLI:
    python -m ipo_engine.scoring_engine examples/skyways_air_input.json --mode DEFAULT
    python -m ipo_engine.scoring_engine --selftest
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from .anchor_tiers import classify_anchor
from .config import (
    DISCLAIMER,
    LOCKED_CONFIG,
    MODEL_VERSION,
    OUTPUT_LABEL,
    PILLAR_MAX,
    PILLAR_ORDER,
    SCHEMA_VERSION,
    TIER_WEIGHTS,
    EngineConfig,
)
from .models import (
    IST,
    ActionSignal,
    AnchorCategory,
    AnchorTier,
    EngineInput,
    Mode,
    PillarResult,
    Route,
    ScoreResult,
    SectorClass,
    SnapshotType,
    Stage1Signal,
    Verdict,
    VetoHit,
)

ValuationRoute = Literal["STANDARD", "BFSI", "LOSS_MAKING"]

VETO_NAMES: dict[str, str] = {
    "V01": "DEMAND_FLOOR",  # v1.1: reported as gate G5 (blocks APPLY) instead of forcing AVOID
    "V02": "REG62_WEAK_QIB",
    "V03": "NII_QIB_DIVERGENCE",
    "V04": "EXIT_AT_PREMIUM",
    "V05": "EXTREME_PEER_PREMIUM",
    "V06": "LEVERAGED_DEBT_BAILOUT",
    "V07": "HOLLOW_ANCHOR_BOOK",
    "V08": "MACRO_CIRCUIT_BREAKER",  # v1.1: reported as gate G6
    "V09": "CASHFLOW_PROFIT_DIVERGENCE",
    "V10": "GOVERNANCE_RED_FLAG",
    "V11": "INSIDER_PRICING",
    "V12": "LITIGATION_OVERHANG",
    "V13": "STALE_OR_MISSING_SUBSCRIPTION",
}

# ----------------------------------------------------------------------------- helpers


def _clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def f_log(x: float, cap: float) -> float:
    """Log-scaled saturation in [0, 1]: log10(1+x)/log10(1+cap), capped at 1."""
    if x <= 0:
        return 0.0
    return min(1.0, math.log10(1.0 + x) / math.log10(1.0 + cap))


def interp(x: float, knots: list[tuple[float, float]]) -> float:
    """Piecewise-linear interpolation with flat extrapolation (no cliff effects)."""
    if x <= knots[0][0]:
        return knots[0][1]
    for (x0, y0), (x1, y1) in zip(knots, knots[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return knots[-1][1]


def tier_points(x: float | None, tiers: list[tuple[float, float]], default: float = 0.0) -> float:
    """tiers = [(min_value, points), ...] sorted descending by min_value; first match wins."""
    if x is None:
        return default
    for threshold, pts in tiers:
        if x >= threshold:
            return pts
    return default


def tier_points_le(x: float | None, tiers: list[tuple[float, float]], default: float = 0.0) -> float:
    """tiers = [(max_value, points), ...] sorted ascending by max_value; first match wins."""
    if x is None:
        return default
    for threshold, pts in tiers:
        if x <= threshold:
            return pts
    return default


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _round_floats(obj: Any, dp: int) -> Any:
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            raise ValueError("NaN/Inf cannot be hashed")
        r = round(obj, dp)
        return 0.0 if r == 0 else r  # normalise -0.0
    if isinstance(obj, dict):
        return {k: _round_floats(v, dp) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_round_floats(v, dp) for v in obj]
    return obj


def canonical_json(obj: Any, dp: int = 6) -> str:
    """Deterministic JSON: sorted keys, no whitespace, floats rounded, UTF-8."""
    return json.dumps(_round_floats(obj, dp), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def config_hash(config: EngineConfig) -> str:
    payload = config.model_dump(mode="json")
    payload["disabled_pillars"] = sorted(payload["disabled_pillars"])
    payload["disabled_vetoes"] = sorted(payload["disabled_vetoes"])
    payload["model_version"] = MODEL_VERSION
    payload["pillar_max"] = PILLAR_MAX
    return sha256_hex(canonical_json(payload, config.hash_round_dp))


def input_hash(inp: EngineInput, dp: int = 6) -> str:
    return sha256_hex(canonical_json(inp.model_dump(mode="json"), dp))


# ------------------------------------------------------------------------ derived data


@dataclass
class Derived:
    """Every deterministic intermediate the pillars and vetoes need."""

    flags: list[str] = field(default_factory=list)
    needs_review: list[str] = field(default_factory=list)

    # market value
    mcap_cr: float | None = None
    fresh_cr: float = 0.0
    fresh_share: float | None = None
    ofs_share: float | None = None

    # financials
    pat_last: float | None = None
    rev_last: float | None = None
    ebitda_last: float | None = None
    rev_cagr: float | None = None
    pat_cagr: float | None = None
    pat_margin_pct: float | None = None
    ebitda_margin_pct: float | None = None
    roe_pct: float | None = None
    roa_pct: float | None = None
    cum_cfo: float | None = None
    cum_pat: float | None = None
    cum_ebitda: float | None = None
    cash_conversion: float | None = None
    profit_spike: float | None = None
    hockey_stick: bool = False
    de_pre: float | None = None
    net_debt_pre: float | None = None
    net_worth_post: float | None = None
    net_debt_to_equity_post: float | None = None
    debt_repay_share: float | None = None
    productive_share: float | None = None
    gcp_acq_share: float | None = None
    waca_ratio: float | None = None
    waca_na: bool = False
    litigation_ratio: float | None = None

    # valuation
    valuation_route: ValuationRoute = "STANDARD"
    pe_ipo: float | None = None
    ev_cr: float | None = None
    ev_ebitda_ipo: float | None = None
    ev_sales_ipo: float | None = None
    pb_ipo: float | None = None
    peer_n_valid: int = 0
    peer_median_pe: float | None = None
    peer_median_ev_ebitda: float | None = None
    peer_median_ev_sales: float | None = None
    peer_median_pb_roe: float | None = None
    vsm_pe: float | None = None
    vsm_ev: float | None = None
    vsm_pb_roe: float | None = None
    vsm_ev_sales: float | None = None
    vsm: float | None = None  # blended Valuation Safety Margin, %
    peg: float | None = None
    rule_of_40: float | None = None

    # subscription
    qib: float | None = None
    bnii: float | None = None
    snii: float | None = None
    nii: float | None = None
    retail: float | None = None
    total: float | None = None
    velocity: float | None = None
    hni_breakeven_pct: float | None = None
    data_age_min: float | None = None

    # anchor
    anchor_available: bool = False
    anchor_present: bool = False
    anchor_total_cr: float | None = None
    dii_share: float | None = None
    insurer_pension_share: float | None = None
    t1_share: float | None = None
    t1_families: int = 0
    top1_share: float | None = None
    obscure_share: float | None = None
    tier_quality: float | None = None
    anchor_price_ok: bool | None = None


def _cagr(first: float, last: float, periods: int) -> float | None:
    if periods < 1 or first <= 0 or last <= 0:
        return None
    return (last / first) ** (1.0 / periods) - 1.0


def _winsorized(values: list[float | None], cap: float) -> list[float]:
    """Drop None / non-positive (loss-making) multiples, then cap outliers."""
    return [min(v, cap) for v in values if v is not None and v > 0]


def compute_derived(inp: EngineInput, cfg: EngineConfig) -> Derived:
    d = Derived()
    iss = inp.issue
    d.mcap_cr = iss.mcap_cr
    d.fresh_cr = iss.fresh_cr or 0.0
    d.fresh_share = iss.fresh_share
    d.ofs_share = None if d.fresh_share is None else 1.0 - d.fresh_share
    if d.mcap_cr is None:
        d.flags.append("MCAP_UNKNOWN")
    bfsi = iss.sector_class == SectorClass.BFSI

    # ---------------- fundamentals
    f = inp.fundamentals
    if f is not None:
        years = f.years
        last, first = years[-1], years[0]
        periods = len(years) - 1
        d.pat_last, d.rev_last, d.ebitda_last = last.pat_cr, last.revenue_cr, last.ebitda_cr
        d.rev_cagr = _cagr(first.revenue_cr, last.revenue_cr, periods)
        if periods >= 1:
            if first.pat_cr > 0 and last.pat_cr > 0:
                d.pat_cagr = _cagr(first.pat_cr, last.pat_cr, periods)
            elif last.pat_cr > 0:
                d.flags.append("TURNAROUND_PAT")  # E12: never compute CAGR off a non-positive base
        if last.pat_cr <= 0:
            d.flags.append("LOSS_MAKING_LAST_FY")
        if last.revenue_cr > 0:
            d.pat_margin_pct = 100.0 * last.pat_cr / last.revenue_cr
            if last.ebitda_cr is not None:
                d.ebitda_margin_pct = 100.0 * last.ebitda_cr / last.revenue_cr
        if f.net_worth_pre_cr is not None and f.net_worth_pre_cr > 0:
            d.roe_pct = 100.0 * last.pat_cr / f.net_worth_pre_cr
        if f.total_assets_cr:
            d.roa_pct = 100.0 * last.pat_cr / f.total_assets_cr
        window = years[-3:]
        if all(y.cfo_cr is not None for y in window):
            d.cum_cfo = sum(y.cfo_cr for y in window)  # type: ignore[misc]
        d.cum_pat = sum(y.pat_cr for y in window)
        if all(y.ebitda_cr is not None for y in window):
            d.cum_ebitda = sum(y.ebitda_cr for y in window)  # type: ignore[misc]
        if d.cum_cfo is not None and d.cum_ebitda is not None and d.cum_ebitda > 0:
            d.cash_conversion = d.cum_cfo / d.cum_ebitda
        if len(years) >= 3:
            prior = (years[-2].pat_cr + years[-3].pat_cr) / 2.0
            if prior > 0 and last.pat_cr > 0:
                d.profit_spike = last.pat_cr / prior
                rev_growth_last = (last.revenue_cr / years[-2].revenue_cr - 1.0) if years[-2].revenue_cr > 0 else 0.0
                weak_cash = last.cfo_cr is not None and last.cfo_cr < 0.5 * last.pat_cr
                if d.profit_spike > 2.5 and (rev_growth_last < 0.25 or weak_cash):
                    d.hockey_stick = True
                    d.flags.append("HOCKEY_STICK_PROFIT")
        if f.net_worth_pre_cr is not None and f.total_debt_pre_cr is not None and f.net_worth_pre_cr > 0:
            d.de_pre = f.total_debt_pre_cr / f.net_worth_pre_cr
        if f.total_debt_pre_cr is not None:
            if f.cash_pre_cr is None:
                d.flags.append("CASH_PRE_UNKNOWN_ASSUMED_ZERO")
            d.net_debt_pre = f.total_debt_pre_cr - (f.cash_pre_cr or 0.0)
        if f.net_worth_pre_cr is not None:
            d.net_worth_post = f.net_worth_pre_cr + d.fresh_cr
            if d.net_worth_post <= 0:
                d.flags.append("NEGATIVE_NET_WORTH_POST")
            elif d.net_debt_pre is not None:
                d.net_debt_to_equity_post = (d.net_debt_pre - d.fresh_cr) / d.net_worth_post
        if d.fresh_cr > 0:
            if f.debt_repayment_cr is not None:
                d.debt_repay_share = f.debt_repayment_cr / d.fresh_cr
            productive = (f.capex_cr or 0.0) + (f.working_capital_cr or 0.0)
            if any(v is not None for v in (f.capex_cr, f.working_capital_cr, f.debt_repayment_cr, f.gcp_cr)):
                d.productive_share = productive / d.fresh_cr
                d.gcp_acq_share = ((f.gcp_cr or 0.0) + (f.unidentified_acquisitions_cr or 0.0)) / d.fresh_cr
        else:
            d.flags.append("PURE_OFS" if d.fresh_share == 0 else "FRESH_UNKNOWN")
        if f.waca_not_applicable:
            d.waca_na = True
            d.flags.append("WACA_NOT_APPLICABLE")
        elif f.waca_18m_inr:
            d.waca_ratio = iss.cap_price / f.waca_18m_inr
        else:
            d.needs_review.append("waca_18m_inr")
        if f.litigation_contingent_cr is not None and d.net_worth_post is not None and d.net_worth_post > 0:
            d.litigation_ratio = f.litigation_contingent_cr / d.net_worth_post
        if d.rev_cagr is not None and d.ebitda_margin_pct is not None:
            d.rule_of_40 = 100.0 * d.rev_cagr + d.ebitda_margin_pct

    # ---------------- valuation multiples
    if d.mcap_cr is not None and d.pat_last is not None and d.pat_last > 0:
        d.pe_ipo = d.mcap_cr / d.pat_last
    if d.mcap_cr is not None and d.net_debt_pre is not None and not bfsi:
        d.ev_cr = d.mcap_cr + d.net_debt_pre - d.fresh_cr
        if d.ebitda_last is not None and d.ebitda_last > 0:
            d.ev_ebitda_ipo = d.ev_cr / d.ebitda_last
    if d.mcap_cr is not None and d.rev_last is not None and d.rev_last > 0:
        d.ev_sales_ipo = (d.ev_cr if d.ev_cr is not None else d.mcap_cr) / d.rev_last
    if d.mcap_cr is not None and d.net_worth_post is not None and d.net_worth_post > 0:
        d.pb_ipo = d.mcap_cr / d.net_worth_post

    if bfsi:
        d.valuation_route = "BFSI"
    elif d.pat_last is not None and d.pat_last <= 0:
        d.valuation_route = "LOSS_MAKING"
    elif d.pe_ipo is not None and d.pe_ipo > cfg.near_zero_earnings_pe:
        d.valuation_route = "LOSS_MAKING"
        d.flags.append("NEAR_ZERO_EARNINGS_PE")
    if d.pe_ipo is not None and d.pat_cagr is not None and d.pat_cagr > 0:
        d.peg = d.pe_ipo / (100.0 * d.pat_cagr)

    v = inp.valuation
    if v is not None:
        peers = v.peers
        pes = _winsorized([p.pe_value for p in peers], cfg.cap_pe)
        evs = _winsorized([p.ev_ebitda for p in peers], cfg.cap_ev_ebitda)
        evsales = _winsorized([p.ev_sales for p in peers], cfg.cap_ev_sales)
        pbroe = [
            min(p.pb_value, cfg.cap_pb) / p.roe_pct
            for p in peers
            if p.pb_value is not None and p.pb_value > 0 and p.roe_pct is not None and p.roe_pct > 0
        ]
        d.peer_median_pe, d.peer_median_ev_ebitda = _median(pes), _median(evs)
        d.peer_median_ev_sales, d.peer_median_pb_roe = _median(evsales), _median(pbroe)
        if d.pe_ipo is not None and d.peer_median_pe:
            d.vsm_pe = 100.0 * (1.0 - d.pe_ipo / d.peer_median_pe)
        if d.ev_ebitda_ipo is not None and d.peer_median_ev_ebitda:
            d.vsm_ev = 100.0 * (1.0 - d.ev_ebitda_ipo / d.peer_median_ev_ebitda)
        if d.ev_sales_ipo is not None and d.peer_median_ev_sales:
            d.vsm_ev_sales = 100.0 * (1.0 - d.ev_sales_ipo / d.peer_median_ev_sales)
        if d.pb_ipo is not None and d.roe_pct is not None and d.roe_pct > 0 and d.peer_median_pb_roe:
            d.vsm_pb_roe = 100.0 * (1.0 - (d.pb_ipo / d.roe_pct) / d.peer_median_pb_roe)

        if d.valuation_route == "STANDARD":
            d.peer_n_valid = len(pes)
            if d.vsm_pe is not None and d.vsm_ev is not None:
                d.vsm = 0.6 * d.vsm_pe + 0.4 * d.vsm_ev
            elif d.vsm_pe is not None:
                d.vsm = d.vsm_pe
                d.flags.append("EV_EBITDA_NOT_BLENDED")
        elif d.valuation_route == "BFSI":
            d.peer_n_valid = len(pbroe)
            if d.vsm_pb_roe is not None and d.vsm_pe is not None:
                d.vsm = 0.7 * d.vsm_pb_roe + 0.3 * d.vsm_pe
            elif d.vsm_pb_roe is not None:
                d.vsm = d.vsm_pb_roe
        else:  # LOSS_MAKING -> EV/Sales
            d.peer_n_valid = len(evsales)
            d.vsm = d.vsm_ev_sales
        if d.vsm is None:
            d.flags.append("NO_PEER_ANCHOR")
        elif d.peer_n_valid < 3:
            d.flags.append("THIN_PEER_SET")
        if d.vsm is not None:
            d.vsm = max(d.vsm, -500.0)

    # ---------------- subscription
    s = inp.subscription
    if s is not None:
        d.qib, d.total, d.retail = s.qib_x, s.total_x, s.retail_x
        d.bnii = s.bnii_x if s.bnii_x is not None else s.nii_x
        d.snii = s.snii_x if s.snii_x is not None else s.nii_x
        if s.nii_x is not None:
            d.nii = s.nii_x
        elif s.bnii_x is not None and s.snii_x is not None:
            d.nii = (2.0 / 3.0) * s.bnii_x + (1.0 / 3.0) * s.snii_x  # post-2022 NII split
        else:
            d.nii = d.bnii if d.bnii is not None else d.snii
        if s.qib_d2_close_x is not None:
            d.velocity = _clip((s.qib_x / max(s.qib_d2_close_x, 0.5) - 1.0) / 9.0, 0.0, 1.0)
        if d.bnii is not None:
            d.hni_breakeven_pct = d.bnii * cfg.hni_ltv * cfg.hni_rate_pa * cfg.hni_days / 365.0 * 100.0 + cfg.hni_stt_pct
        d.data_age_min = (inp.decision_at - s.captured_at).total_seconds() / 60.0

    # ---------------- anchor book
    a = inp.anchor
    if a is not None:
        d.anchor_available = True
        if a.has_anchor_portion and a.entries:
            d.anchor_present = True
            total = sum(e.amount_cr for e in a.entries)
            d.anchor_total_cr = total
            fam_share: dict[str, float] = {}
            fam_tier: dict[str, AnchorTier] = {}
            dii = insurer = t1 = obscure = quality = 0.0
            for e in a.entries:
                cls = classify_anchor(e.name)
                tier = e.tier or cls.tier
                cat = e.category or cls.category
                share = e.amount_cr / total
                fam = cls.family
                fam_share[fam] = fam_share.get(fam, 0.0) + share
                fam_tier[fam] = tier
                if cat in (AnchorCategory.MF, AnchorCategory.INSURER, AnchorCategory.PENSION):
                    dii += share
                if cat in (AnchorCategory.INSURER, AnchorCategory.PENSION):
                    insurer += share
                if tier == AnchorTier.T1:
                    t1 += share
                if tier in (AnchorTier.T3, AnchorTier.UNKNOWN):
                    obscure += share
                quality += share * TIER_WEIGHTS[tier.value]
            d.dii_share, d.insurer_pension_share, d.t1_share = dii, insurer, t1
            d.obscure_share, d.tier_quality = obscure, quality
            d.t1_families = sum(1 for fam, tier in fam_tier.items() if tier == AnchorTier.T1)
            d.top1_share = max(fam_share.values())
            if a.anchor_price is not None:
                d.anchor_price_ok = a.anchor_price >= iss.cap_price * 0.995
        else:
            d.flags.append("NO_ANCHOR_BOOK")
    return d


# ----------------------------------------------------------------------------- pillars


def _pillar(name: str, available: bool, components: dict[str, float], metrics: dict[str, Any], flags: list[str], cap: float | None = None) -> PillarResult:
    pts = sum(components.values())
    hi = PILLAR_MAX[name] if cap is None else min(cap, PILLAR_MAX[name])
    return PillarResult(
        name=name,
        points=_clip(pts, 0.0, hi) if available else 0.0,
        max_points=PILLAR_MAX[name],
        available=available,
        components=components,
        metrics=metrics,
        flags=flags,
    )


def pillar_subscription(inp: EngineInput, d: Derived, cfg: EngineConfig) -> PillarResult:
    if inp.subscription is None or d.qib is None:
        return _pillar("subscription", False, {}, {}, ["SUBSCRIPTION_MISSING"])
    flags: list[str] = []
    # E9: Day-3 QIB velocity is logged and displayed but NOT scored in v1.0, because no
    # historical dataset carries Day-2 snapshots, so the backtest could not validate it.
    # It becomes a v1.1 candidate once the live trial has accumulated D1/D2/D3 snapshots.
    comps = {
        "qib": 22.0 * f_log(d.qib, 100.0),
        "bnii": 6.0 * f_log(d.bnii or 0.0, 100.0),
        "snii": 3.0 * f_log(d.snii or 0.0, 50.0),
        "retail": 3.0 * f_log(d.retail, 30.0) if d.retail is not None else 1.5,
    }
    if d.bnii is None and d.snii is None:
        flags.append("NII_MISSING")
    if d.retail is None:
        flags.append("RETAIL_MISSING_HALF_CREDIT")
    metrics = {
        "qib_x": d.qib,
        "bnii_x": d.bnii,
        "snii_x": d.snii,
        "nii_x": d.nii,
        "retail_x": d.retail,
        "total_x": d.total,
        "qib_velocity": d.velocity,
        "hni_breakeven_gain_pct": d.hni_breakeven_pct,
        "data_age_min": d.data_age_min,
        "source": inp.subscription.source.value,
    }
    return _pillar("subscription", True, comps, metrics, flags)


_VSM_KNOTS = [(-45.0, 0.0), (-25.0, 4.5), (-10.0, 9.0), (5.0, 12.5), (20.0, 15.0)]


def pillar_valuation(inp: EngineInput, d: Derived, cfg: EngineConfig) -> PillarResult:
    if inp.valuation is None or d.mcap_cr is None:
        return _pillar("valuation", False, {}, {}, ["VALUATION_INPUT_MISSING"])
    flags = [x for x in d.flags if x in ("NO_PEER_ANCHOR", "THIN_PEER_SET", "EV_EBITDA_NOT_BLENDED", "NEAR_ZERO_EARNINGS_PE", "WACA_NOT_APPLICABLE")]
    cap: float | None = None
    comps: dict[str, float] = {}
    if d.vsm is not None:
        comps["vsm"] = interp(d.vsm, _VSM_KNOTS)
    else:  # E4: no peer anchor -> treat as 'fully priced' and cap the pillar at 40%
        comps["vsm"] = 4.5
        cap = 0.40 * PILLAR_MAX["valuation"]

    if d.valuation_route == "STANDARD":
        comps["abs_multiple"] = tier_points_le(d.pe_ipo, [(25, 3.0), (40, 2.0), (60, 1.0)], 0.0)
        comps["peg"] = tier_points_le(d.peg, [(1.2, 2.0), (2.5, 1.0)], 0.0)
    elif d.valuation_route == "BFSI":
        justified_pb = (d.roe_pct / cfg.bfsi_cost_of_equity_pct) if d.roe_pct and d.roe_pct > 0 else None
        if d.pb_ipo is not None and justified_pb:
            comps["abs_multiple"] = tier_points_le(d.pb_ipo / justified_pb, [(1.0, 3.0), (1.5, 2.0), (2.0, 1.0)], 0.0)
        else:
            comps["abs_multiple"] = 0.0
            flags.append("BFSI_PB_UNAVAILABLE")
        comps["peg"] = tier_points_le(d.peg, [(1.2, 2.0), (2.5, 1.0)], 0.0)
    else:  # E1: loss-making / near-zero earnings
        comps["abs_multiple"], comps["peg"] = 0.0, 0.0
        passes = d.rule_of_40 is not None and d.rule_of_40 >= 40.0
        loss_cap = (0.40 if passes else 0.25) * PILLAR_MAX["valuation"]
        cap = loss_cap if cap is None else min(cap, loss_cap)
        flags.append("LOSS_ROUTE_RULE_OF_40_PASS" if passes else "LOSS_ROUTE_RULE_OF_40_FAIL")

    if d.waca_na:
        comps["waca"] = 1.0
    elif d.waca_ratio is not None:
        comps["waca"] = tier_points_le(d.waca_ratio, [(2.0, 2.0), (3.0, 1.0)], 0.0)
    else:
        comps["waca"] = 0.5
        flags.append("WACA_UNKNOWN")
    metrics = {
        "route": d.valuation_route,
        "pe_ipo": d.pe_ipo,
        "ev_ebitda_ipo": d.ev_ebitda_ipo,
        "ev_sales_ipo": d.ev_sales_ipo,
        "pb_ipo": d.pb_ipo,
        "peer_n_valid": d.peer_n_valid,
        "peer_median_pe": d.peer_median_pe,
        "peer_median_ev_ebitda": d.peer_median_ev_ebitda,
        "peer_median_ev_sales": d.peer_median_ev_sales,
        "peer_median_pb_over_roe": d.peer_median_pb_roe,
        "vsm_pe_pct": d.vsm_pe,
        "vsm_ev_ebitda_pct": d.vsm_ev,
        "vsm_pb_roe_pct": d.vsm_pb_roe,
        "vsm_ev_sales_pct": d.vsm_ev_sales,
        "vsm_pct": d.vsm,
        "peg": d.peg,
        "waca_ratio": d.waca_ratio,
        "rule_of_40": d.rule_of_40,
    }
    return _pillar("valuation", True, comps, metrics, flags, cap)


def pillar_anchor(inp: EngineInput, d: Derived, cfg: EngineConfig) -> PillarResult:
    if not d.anchor_available:
        return _pillar("anchor", False, {}, {}, ["ANCHOR_DATA_MISSING"])
    if not d.anchor_present:  # E7: genuine zero-anchor issue
        return _pillar("anchor", True, {"no_anchor_book": 4.5}, {"anchor_total_cr": 0.0}, ["NO_ANCHOR_BOOK"])
    flags: list[str] = []
    dii_pts = tier_points(d.dii_share, [(0.40, 4.0), (0.25, 3.0), (0.15, 1.5)], 0.0)
    if (d.insurer_pension_share or 0.0) < 0.035 and (d.t1_share or 0.0) < 0.40:
        dii_pts -= 1.5
        flags.append("INSURER_PENSION_SLICE_UNFILLED")
    comps = {
        "tier_quality": 6.0 * (d.tier_quality or 0.0),
        "dii_share": max(dii_pts, 0.0),
        "t1_breadth": tier_points(float(d.t1_families), [(5, 3.0), (2, 2.0), (1, 1.0)], 0.0),
        "concentration": 1.0 if (d.top1_share is not None and d.top1_share <= 0.25) else 0.0,
        "upper_band_price": 0.0 if d.anchor_price_ok is False else 1.0,
    }
    if d.anchor_price_ok is None:
        flags.append("ANCHOR_PRICE_NOT_SUPPLIED_ASSUMED_CAP")
    metrics = {
        "anchor_total_cr": d.anchor_total_cr,
        "dii_mf_insurer_share": d.dii_share,
        "insurer_pension_share": d.insurer_pension_share,
        "t1_share": d.t1_share,
        "t1_families": d.t1_families,
        "top1_family_share": d.top1_share,
        "obscure_t3_unknown_share": d.obscure_share,
        "tier_quality": d.tier_quality,
    }
    return _pillar("anchor", True, comps, metrics, flags)


def pillar_fundamentals(inp: EngineInput, d: Derived, cfg: EngineConfig) -> PillarResult:
    f = inp.fundamentals
    if f is None:
        return _pillar("fundamentals", False, {}, {}, ["FUNDAMENTALS_MISSING"])
    bfsi = inp.issue.sector_class == SectorClass.BFSI
    flags = [x for x in d.flags if x in ("TURNAROUND_PAT", "LOSS_MAKING_LAST_FY", "HOCKEY_STICK_PROFIT", "PURE_OFS", "NEGATIVE_NET_WORTH_POST")]
    comps: dict[str, float] = {
        "rev_growth": tier_points(d.rev_cagr, [(0.20, 2.0), (0.10, 1.5), (0.0, 0.75)], 0.0),
        "pat_growth": tier_points(d.pat_cagr, [(0.25, 2.0), (0.10, 1.5), (0.0, 0.75)], 0.0),
        "hockey_stick": -1.5 if d.hockey_stick else 0.0,
        "roe": tier_points(d.roe_pct, [(18.0, 2.0), (12.0, 1.25), (0.0001, 0.5)], 0.0),
    }
    if bfsi:  # E3: lenders -> ROA instead of PAT margin; D/E and CFO are not meaningful
        comps["margin_or_roa"] = tier_points(d.roa_pct, [(2.0, 2.0), (1.0, 1.25), (0.0001, 0.5)], 0.0)
        comps["leverage"] = 1.25
        comps["cash_conversion"] = 1.25
        flags.append("BFSI_LEVERAGE_AND_CFO_NEUTRALISED")
    else:
        comps["margin_or_roa"] = tier_points(d.pat_margin_pct, [(8.0, 2.0), (4.0, 1.25), (0.0001, 0.5)], 0.0)
        if d.net_worth_post is not None and d.net_worth_post <= 0:
            comps["leverage"] = 0.0
        elif d.net_debt_to_equity_post is None:
            comps["leverage"] = 0.75
            flags.append("LEVERAGE_UNKNOWN")
        else:
            comps["leverage"] = tier_points_le(d.net_debt_to_equity_post, [(0.6, 2.0), (1.0, 1.25), (2.0, 0.5)], 0.0)
        if d.cash_conversion is None:
            comps["cash_conversion"] = 0.75
            flags.append("CASH_CONVERSION_UNKNOWN")
        else:
            comps["cash_conversion"] = tier_points(d.cash_conversion, [(0.7, 2.0), (0.4, 1.25), (0.0, 0.5)], 0.0)

    comps["fresh_share"] = tier_points(d.fresh_share, [(0.75, 2.0), (0.50, 1.5), (0.25, 0.75), (0.0, 0.25)], 1.0)
    if d.fresh_cr <= 0:
        comps["objects"] = 1.0  # E15: 100% OFS -> objects not applicable
    elif d.debt_repay_share is not None and d.debt_repay_share >= 0.40:
        comps["objects"] = 0.5
        flags.append("HEAVY_DEBT_REPAYMENT_OBJECT")
    elif d.gcp_acq_share is not None and d.gcp_acq_share > 0.35:
        comps["objects"] = 0.5
        flags.append("HIGH_GCP_OR_UNIDENTIFIED_ACQUISITIONS")
    elif d.productive_share is not None:
        comps["objects"] = 2.0 if d.productive_share >= 0.60 else 1.25
    else:
        comps["objects"] = 1.0
        flags.append("OBJECTS_UNKNOWN")
    if f.no_identifiable_promoter:
        comps["promoter"] = 0.5
    else:
        comps["promoter"] = tier_points(f.promoter_post_pct, [(50.0, 1.0), (30.0, 0.5)], 0.0)
    if d.litigation_ratio is None:
        comps["litigation"] = 1.0
        flags.append("LITIGATION_UNKNOWN")
    else:
        comps["litigation"] = tier_points_le(d.litigation_ratio, [(0.05, 2.0), (0.20, 1.0)], 0.0)
    comps["rpt"] = -1.0 if (f.rpt_pct_revenue is not None and f.rpt_pct_revenue > 20.0) else 0.0
    metrics = {
        "rev_cagr": d.rev_cagr,
        "pat_cagr": d.pat_cagr,
        "pat_margin_pct": d.pat_margin_pct,
        "ebitda_margin_pct": d.ebitda_margin_pct,
        "roe_pct": d.roe_pct,
        "roa_pct": d.roa_pct,
        "cash_conversion_cfo_over_ebitda": d.cash_conversion,
        "profit_spike_ratio": d.profit_spike,
        "de_pre": d.de_pre,
        "net_debt_to_equity_post": d.net_debt_to_equity_post,
        "fresh_share": d.fresh_share,
        "debt_repay_share_of_fresh": d.debt_repay_share,
        "litigation_to_networth_post": d.litigation_ratio,
        "promoter_post_pct": f.promoter_post_pct,
    }
    return _pillar("fundamentals", True, comps, metrics, flags)


def pillar_macro(inp: EngineInput, d: Derived, cfg: EngineConfig) -> PillarResult:
    m = inp.macro
    if m is None:
        return _pillar("macro", False, {}, {}, ["MACRO_MISSING"])
    flags: list[str] = []
    frac = cfg.conservative_fraction
    if m.nifty_close and m.nifty_dma50 and m.nifty_dma200:
        if m.nifty_close > m.nifty_dma50 > m.nifty_dma200:
            trend = 3.0
        elif m.nifty_close > m.nifty_dma200:
            trend = 1.5
        else:
            trend = 0.0
    else:
        trend = 3.0 * frac
        flags.append("NIFTY_TREND_MISSING")
    if m.india_vix is not None:
        vix = tier_points_le(m.india_vix, [(13.0, 2.0), (16.0, 1.5), (20.0, 0.75)], 0.0)
    else:
        vix = 2.0 * frac
        flags.append("VIX_MISSING")
    if m.midcap150_20d_ret_pct is not None:
        mid = tier_points(m.midcap150_20d_ret_pct, [(3.0001, 2.0), (-3.0, 1.2)], 0.4)
    else:
        mid = 2.0 * frac
        flags.append("MIDCAP_MISSING")
    if m.trailing_hit_rate is not None and m.trailing_n >= 5:
        hit = tier_points(m.trailing_hit_rate, [(0.80, 3.0), (0.60, 1.8)], 0.6)
    else:
        hit = 3.0 * frac
        flags.append("TRAILING_HIT_RATE_THIN")
    sector = -1.0 if (m.sector_trailing_listing_median_pct is not None and m.sector_trailing_listing_median_pct < 0) else 0.0
    comps = {"nifty_trend": trend, "india_vix": vix, "midcap_momentum": mid, "trailing_hit_rate": hit, "sector": sector}
    metrics = {
        "as_of": m.as_of.isoformat(),
        "nifty_5d_ret_pct": m.nifty_5d_ret_pct,
        "india_vix": m.india_vix,
        "midcap150_20d_ret_pct": m.midcap150_20d_ret_pct,
        "trailing_hit_rate": m.trailing_hit_rate,
        "trailing_n": m.trailing_n,
    }
    return _pillar("macro", True, comps, metrics, flags)


PILLAR_FUNCS: dict[str, Callable[[EngineInput, Derived, EngineConfig], PillarResult]] = {
    "subscription": pillar_subscription,
    "valuation": pillar_valuation,
    "anchor": pillar_anchor,
    "fundamentals": pillar_fundamentals,
    "macro": pillar_macro,
}


def divergence_penalty(d: Derived, cfg: EngineConfig) -> tuple[float, list[str]]:
    """NII-vs-QIB divergence (Gemini) + retail froth (Claude); max 6 points off the 0-100 score."""
    pen, notes = 0.0, []
    if d.qib is None:
        return 0.0, notes
    q = max(d.qib, 0.1)
    if d.nii is not None and d.qib < cfg.div_qib_ceiling and d.nii / q > cfg.div_nii_qib_ratio:
        pen += cfg.div_points
        notes.append(f"NII/QIB {d.nii / q:.1f}x with QIB {d.qib:.1f}x (<{cfg.div_qib_ceiling:.0f}x): -{cfg.div_points:.0f}")
    if d.retail is not None and d.qib < cfg.froth_qib_ceiling and d.retail / q > cfg.froth_retail_qib_ratio:
        pen += cfg.froth_points
        notes.append(f"Retail/QIB {d.retail / q:.1f}x with QIB {d.qib:.1f}x (<{cfg.froth_qib_ceiling:.0f}x): -{cfg.froth_points:.0f}")
    return pen, notes


# ------------------------------------------------------------------------------ vetoes

VetoOutcome = tuple[Literal["FIRED", "CLEAR", "UNEVALUABLE"], str]


def _veto_checks(inp: EngineInput, d: Derived, cfg: EngineConfig) -> dict[str, VetoOutcome]:
    iss, f = inp.issue, inp.fundamentals
    bfsi = iss.sector_class == SectorClass.BFSI
    out: dict[str, VetoOutcome] = {}

    # V01 demand floor (Claude QIB<3x merged with Gemini total<2x). v1.1: handled as gate G5 in
    # score_ipo, because 65% of 2022-26 IPOs it caught still opened at or above issue.
    if d.qib is None or d.total is None:
        out["V01"] = ("UNEVALUABLE", "no subscription data")
    elif d.qib < 3.0 or d.total < 2.0:
        out["V01"] = ("FIRED", f"QIB {d.qib:.2f}x (<3x) or total {d.total:.2f}x (<2x)")
    else:
        out["V01"] = ("CLEAR", "")

    # V02 Reg 6(2) QIB-route issuer without overwhelming QIB support
    if d.qib is None:
        out["V02"] = ("UNEVALUABLE", "no subscription data")
    elif iss.route == Route.REG_6_2 and d.qib < 10.0:
        out["V02"] = ("FIRED", f"Reg 6(2) route with QIB {d.qib:.2f}x (<10x)")
    else:
        out["V02"] = ("CLEAR", "")

    # V03 NII/retail frenzy detached from QIB
    if d.qib is None or d.nii is None:
        out["V03"] = ("UNEVALUABLE", "no QIB/NII split")
    elif d.qib < 10.0 and d.nii / max(d.qib, 0.1) > 10.0:
        out["V03"] = ("FIRED", f"NII/QIB = {d.nii / max(d.qib, 0.1):.1f}x with QIB {d.qib:.2f}x")
    else:
        out["V03"] = ("CLEAR", "")

    # V04 exit at a premium: loss-making + heavy OFS, or 100% OFS priced above peers
    clause_a = clause_b = None
    if d.pat_last is not None:
        clause_a = d.pat_last <= 0 and (
            (d.ofs_share is not None and d.ofs_share >= 0.45) or (d.vsm is not None and d.vsm < -50.0)
        )
    if d.ofs_share is not None and d.vsm is not None:
        clause_b = d.ofs_share >= 0.999 and d.vsm < 0.0
    if clause_a or clause_b:
        why = []
        if clause_a:
            why.append(f"last FY PAT {d.pat_last:.2f} cr <= 0 with OFS {100 * (d.ofs_share or 0):.1f}% / VSM {d.vsm}")
        if clause_b:
            why.append(f"100% OFS at {d.vsm:.1f}% VSM (premium to peers)")
        out["V04"] = ("FIRED", "; ".join(why))
    elif clause_a is None and clause_b is None:
        out["V04"] = ("UNEVALUABLE", "need fundamentals or peer VSM")
    else:
        out["V04"] = ("CLEAR", "")

    # V05 extreme winsorized-peer premium
    if d.vsm is None:
        out["V05"] = ("UNEVALUABLE", "no peer anchor")
    elif d.vsm < -45.0 or (d.vsm < -30.0 and (d.rev_cagr is None or d.rev_cagr < 0.35)):
        out["V05"] = ("FIRED", f"VSM {d.vsm:.1f}% with revenue CAGR {d.rev_cagr}")
    else:
        out["V05"] = ("CLEAR", "")

    # V06 thin-margin leveraged debt bailout (Skyways pattern); D/E is PRE-issue
    if bfsi:
        out["V06"] = ("CLEAR", "BFSI exempt")
    elif iss.fresh_cr is not None and iss.fresh_cr <= 0:
        out["V06"] = ("CLEAR", "pure OFS: no proceeds go to debt repayment")
    elif d.pat_last is not None and d.pat_last <= 0:
        out["V06"] = ("CLEAR", "loss-making: no P/E (V04 covers this pattern)")
    elif None in (d.pat_margin_pct, d.de_pre, d.debt_repay_share, d.pe_ipo):
        out["V06"] = ("UNEVALUABLE", "need PAT margin, pre-issue D/E, debt-repay share, IPO P/E")
    elif d.pat_margin_pct < 3.5 and d.de_pre > 1.5 and d.debt_repay_share >= 0.40 and d.pe_ipo > 35.0:  # type: ignore[operator]
        out["V06"] = (
            "FIRED",
            f"PAT margin {d.pat_margin_pct:.2f}% (<3.5), D/E pre {d.de_pre:.2f} (>1.5), "
            f"debt repayment {100 * d.debt_repay_share:.1f}% of fresh (>=40%), IPO P/E {d.pe_ipo:.1f} (>35)",  # type: ignore[operator]
        )
    else:
        out["V06"] = ("CLEAR", "")

    # V07 hollow anchor book (Gemini V7 + Claude V8 + single-entity foreign book)
    if not d.anchor_available:
        out["V07"] = ("UNEVALUABLE", "no anchor data")
    elif not d.anchor_present:
        out["V07"] = ("CLEAR", "no anchor portion")
    else:
        reasons = []
        if iss.issue_size_cr is not None and iss.issue_size_cr >= 250.0 and (d.dii_share or 0.0) < 0.15:
            reasons.append(f"issue {iss.issue_size_cr:.0f} cr with DII share {100 * (d.dii_share or 0):.1f}% (<15%)")
        if d.anchor_price_ok is False:
            reasons.append("anchor price below upper band")
        if (d.anchor_total_cr or 0.0) < 50.0 and (d.obscure_share or 0.0) > 0.50:
            reasons.append(f"anchor book {d.anchor_total_cr:.1f} cr with T3+Unknown {100 * (d.obscure_share or 0):.1f}% (>50%)")
        if (d.dii_share or 0.0) < 0.05 and (d.top1_share or 0.0) > 0.50:
            reasons.append(f"single family holds {100 * (d.top1_share or 0):.1f}% with DII {100 * (d.dii_share or 0):.1f}%")
        out["V07"] = ("FIRED", "; ".join(reasons)) if reasons else ("CLEAR", "")

    # V08 macro circuit breaker
    m = inp.macro
    if m is None or (m.india_vix is None and m.nifty_5d_ret_pct is None):
        out["V08"] = ("UNEVALUABLE", "no VIX / Nifty 5D data")
    elif (m.india_vix is not None and m.india_vix >= 22.0) or (m.nifty_5d_ret_pct is not None and m.nifty_5d_ret_pct <= -3.5):
        out["V08"] = ("FIRED", f"India VIX {m.india_vix} (>=22) or Nifty 5D {m.nifty_5d_ret_pct}% (<=-3.5%)")
    else:
        out["V08"] = ("CLEAR", "")

    # V09 negative cumulative 3y CFO while cumulative PAT positive (lenders exempt, E3)
    if bfsi:
        out["V09"] = ("CLEAR", "BFSI exempt (loan-book growth makes CFO negative by design)")
    elif d.cum_cfo is None or d.cum_pat is None:
        out["V09"] = ("UNEVALUABLE", "need 3y CFO and PAT")
    elif d.cum_cfo < 0 and d.cum_pat > 0:
        out["V09"] = ("FIRED", f"3y cumulative CFO {d.cum_cfo:.1f} cr vs PAT {d.cum_pat:.1f} cr")
    else:
        out["V09"] = ("CLEAR", "")

    # V10 governance
    if f is None:
        out["V10"] = ("UNEVALUABLE", "no fundamentals")
    else:
        g = [n for n, flag in (
            ("auditor qualification / adverse CARO", f.auditor_qualification),
            ("auditor resignation within 24m", f.auditor_resigned_24m),
            ("SEBI/ED/CBI enforcement", f.enforcement_action),
            ("wilful defaulter", f.wilful_defaulter),
        ) if flag]
        out["V10"] = ("FIRED", ", ".join(g)) if g else ("CLEAR", "")

    # V11 insider pricing (cap / WACA 18m > 4x)
    if d.waca_na:
        out["V11"] = ("CLEAR", "no transactions in window")
    elif d.waca_ratio is None:
        out["V11"] = ("UNEVALUABLE", "WACA unknown")
    elif d.waca_ratio > 4.0:
        out["V11"] = ("FIRED", f"cap/WACA = {d.waca_ratio:.2f}x (>4x)")
    else:
        out["V11"] = ("CLEAR", "")

    # V12 litigation overhang (E18: non-positive post-issue net worth fires too)
    if d.net_worth_post is not None and d.net_worth_post <= 0:
        out["V12"] = ("FIRED", f"post-issue net worth {d.net_worth_post:.1f} cr <= 0")
    elif d.litigation_ratio is None:
        out["V12"] = ("UNEVALUABLE", "litigation or net worth unknown")
    elif d.litigation_ratio > 0.50:
        out["V12"] = ("FIRED", f"litigation+contingent = {100 * d.litigation_ratio:.1f}% of post-issue net worth")
    else:
        out["V12"] = ("CLEAR", "")

    # V13 stale / missing / future-dated subscription data at the FINAL snapshot
    if inp.snapshot_type == SnapshotType.PRELIM:
        out["V13"] = ("CLEAR", "PRELIM snapshot")
    elif inp.subscription is None:
        out["V13"] = ("FIRED", "no subscription snapshot at decision time")
    elif d.data_age_min is not None and d.data_age_min < -5.0:
        out["V13"] = ("FIRED", f"snapshot captured {-d.data_age_min:.0f} min AFTER decision time (leakage guard)")
    elif d.data_age_min is not None and d.data_age_min > cfg.stale_minutes:
        out["V13"] = ("FIRED", f"snapshot is {d.data_age_min:.0f} min old (>{cfg.stale_minutes:.0f})")
    else:
        out["V13"] = ("CLEAR", "")
    return out


# ------------------------------------------------------------------------- main entry


def _regime(p: PillarResult) -> Literal["GREEN", "AMBER", "RED", "UNKNOWN"]:
    if not p.available:
        return "UNKNOWN"
    if p.points >= 7.0:
        return "GREEN"
    if p.points >= 4.5:
        return "AMBER"
    return "RED"


def _round_any(x: Any, dp: int) -> Any:
    if isinstance(x, float):
        r = round(x, dp)
        return 0.0 if r == 0 else r
    return x


def _explanations(d: Derived, pillars: dict[str, PillarResult], vetoes: list[VetoHit], gates: list[str], pen_notes: list[str], regime: str) -> list[str]:
    out = [f"VETO {v.code} {v.name}: {v.detail}" for v in vetoes]
    out += [f"GATE {g}" for g in gates]
    if d.qib is not None:
        def fx(x: float | None) -> str:
            return "n/a" if x is None else f"{x:.1f}x"

        txt = f"QIB (ex-anchor) {fx(d.qib)}, NII {fx(d.nii)}, retail {fx(d.retail)}, total {fx(d.total)}"
        if d.velocity is not None:
            txt += f"; Day-3 QIB velocity {d.velocity:.2f} (display only)"
        if d.hni_breakeven_pct is not None:
            txt += f"; implied HNI break-even gain {d.hni_breakeven_pct:.1f}%"
        out.append(txt)
    if d.vsm is not None:
        out.append(f"Valuation ({d.valuation_route}): winsorized-peer VSM {d.vsm:+.1f}% across {d.peer_n_valid} valid peers")
    elif pillars["valuation"].available:
        out.append(f"Valuation ({d.valuation_route}): no usable peer anchor; pillar capped")
    if d.anchor_present:
        out.append(f"Anchor: DII (MF+insurer+pension) {100 * (d.dii_share or 0):.0f}%, {d.t1_families} Tier-1 families, top family {100 * (d.top1_share or 0):.0f}%")
    out += [f"Penalty: {n}" for n in pen_notes]
    out.append(f"Macro regime {regime}")
    return out


def _sanitise(inp: EngineInput) -> tuple[EngineInput, list[str]]:
    """Macro must be built from closes strictly before the decision day (T-1). Anything else is a
    pipeline bug or look-ahead, so it is ignored rather than trusted."""
    if inp.macro is not None and inp.macro.as_of >= inp.decision_at.astimezone(IST).date():
        return inp.model_copy(update={"macro": None}), ["MACRO_DATED_ON_OR_AFTER_DECISION_IGNORED"]
    return inp, []


def score_ipo(inp: EngineInput, mode: Mode = Mode.DEFAULT, config: EngineConfig = LOCKED_CONFIG) -> ScoreResult:
    """Score one Mainboard IPO snapshot. Pure and deterministic."""
    cfg = config
    original = inp
    inp, pre_flags = _sanitise(inp)
    d = compute_derived(inp, cfg)
    pillars = {name: PILLAR_FUNCS[name](inp, d, cfg) for name in PILLAR_ORDER}
    flags: list[str] = list(d.flags) + pre_flags

    raw = denom = 0.0
    for name in PILLAR_ORDER:
        p = pillars[name]
        if name in cfg.disabled_pillars:
            p.counted_in_total = False
            continue
        if p.available:
            raw += p.points
            denom += p.max_points
            continue
        policy = cfg.missing_pillar_policy
        if inp.snapshot_type == SnapshotType.PRELIM and name == "subscription":
            policy = "RENORMALIZE"  # Pre-Book Read: renormalise without subscription
        if policy == "RENORMALIZE":
            p.counted_in_total = False
        elif policy == "CONSERVATIVE":
            p.points = cfg.conservative_fraction * p.max_points
            raw += p.points
            denom += p.max_points
            flags.append(f"{name.upper()}_MISSING_CONSERVATIVE_CREDIT")
        else:  # ZERO
            raw += 0.0
            denom += p.max_points
            flags.append(f"{name.upper()}_MISSING_ZERO_CREDIT")
    pen, pen_notes = divergence_penalty(d, cfg)
    if denom <= 0:
        total = 0.0
        flags.append("NO_SCORABLE_DATA")
    else:
        total = _clip(raw * 100.0 / denom - pen, 0.0, 100.0)

    # vetoes
    vetoes: list[VetoHit] = []
    unevaluable: list[str] = []
    weak_demand: str | None = None
    market_stress: str | None = None
    prelim = inp.snapshot_type == SnapshotType.PRELIM
    for code, (status, detail) in _veto_checks(inp, d, cfg).items():
        if code in cfg.disabled_vetoes or not cfg.vetoes_enabled:
            continue
        if prelim and code in ("V01", "V02", "V03"):
            continue  # decision-time demand rules: QIBs mostly bid on the last day, so Day 1-2 numbers mislead
        if code == "V01":
            if status == "FIRED":
                weak_demand = detail
            continue
        if code == "V08":
            # v1.1: in the 2022-26 backtest the breaker fired on 10 IPOs and 9 still opened at or
            # above issue, so market stress now blocks APPLY (gate G6) without labelling AVOID.
            if status == "FIRED":
                market_stress = detail
            elif status == "UNEVALUABLE":
                unevaluable.append(code)
            continue
        if status == "FIRED":
            vetoes.append(VetoHit(code=code, name=VETO_NAMES[code], detail=detail))
        elif status == "UNEVALUABLE":
            unevaluable.append(code)

    # APPLY gates
    gates: list[str] = []
    if inp.snapshot_type == SnapshotType.PRELIM:
        gates.append("G1_PRELIM_SNAPSHOT_CANNOT_APPLY")
    if mode == Mode.SNIPER and (d.qib is None or d.qib < cfg.sniper_qib_min):
        gates.append(f"G2_SNIPER_REQUIRES_QIB_{cfg.sniper_qib_min:.0f}X")
    if inp.issue.issue_size_cr is not None and inp.issue.issue_size_cr >= cfg.mega_issue_cr and (
        d.qib is None or d.qib < cfg.mega_issue_min_qib or d.vsm is None or d.vsm < cfg.mega_issue_min_vsm_pct
    ):
        gates.append("G3_MEGA_ISSUE_NEEDS_QIB25_AND_NONNEGATIVE_VSM")
    if cfg.require_core_pillars_for_apply and not (pillars["valuation"].available and pillars["fundamentals"].available):
        gates.append("G4_CORE_RHP_DATA_INCOMPLETE")
    if weak_demand:
        gates.append("G5_WEAK_DEMAND: " + weak_demand)
    if market_stress:
        gates.append("G6_MARKET_STRESS: " + market_stress)

    if vetoes:
        verdict = Verdict.AVOID
    elif cfg.avoid_threshold is not None and not prelim and total < cfg.avoid_threshold:
        verdict = Verdict.AVOID
    elif total >= cfg.apply_threshold and not gates:
        verdict = Verdict.HIGH_CONFIDENCE_APPLY
    else:
        verdict = Verdict.NEUTRAL_SKIP

    regime = _regime(pillars["macro"])
    dp = cfg.output_round_dp
    for p in pillars.values():
        p.points = _round_any(p.points, dp)
        p.components = {k: _round_any(v, dp) for k, v in p.components.items()}
        p.metrics = {k: _round_any(v, dp) for k, v in p.metrics.items()}

    evidence: dict[str, int] = {}
    if inp.fundamentals is not None:
        evidence.update(inp.fundamentals.citations)
    if inp.valuation is not None and inp.valuation.peer_table_page is not None:
        evidence["peer_table"] = inp.valuation.peer_table_page
    if d.needs_review:
        flags.extend(f"NEEDS_REVIEW:{x}" for x in d.needs_review)

    draft = ScoreResult(
        schema_version=SCHEMA_VERSION,
        model_version=MODEL_VERSION,
        label=OUTPUT_LABEL,
        ipo_id=inp.issue.ipo_id,
        company=inp.issue.company,
        segment="MAINBOARD",
        mode=mode,
        snapshot_type=inp.snapshot_type,
        decision_at=inp.decision_at,
        data_age_min=_round_any(d.data_age_min, dp),
        pillars=pillars,
        divergence_penalty=_round_any(pen, dp),
        total_score=_round_any(total, dp),
        regime=regime,
        vetoes=vetoes,
        vetoes_unevaluable=unevaluable,
        gates_failed=gates,
        verdict=verdict,
        explanations=_explanations(d, pillars, vetoes, gates, pen_notes, regime),
        flags=sorted(set(flags)),
        evidence=evidence,
        config_hash=config_hash(cfg),
        input_hash=input_hash(original, cfg.hash_round_dp),
        sha256_hash="0" * 64,
        disclaimer=DISCLAIMER,
    )
    draft.sha256_hash = result_hash(draft, cfg.hash_round_dp)
    return draft


def hashed_payload(result: ScoreResult, dp: int = 6) -> str:
    """The exact canonical string that is hashed (stored in score_verdicts.hashed_payload)."""
    payload = result.model_dump(mode="json")
    payload["sha256_hash"] = ""
    return canonical_json(payload, dp)


def result_hash(result: ScoreResult, dp: int = 6) -> str:
    """SHA-256 over the canonical result with the hash field blanked."""
    return sha256_hex(hashed_payload(result, dp))


def verify_result(result: ScoreResult, inp: EngineInput | None = None, config: EngineConfig = LOCKED_CONFIG) -> bool:
    """True if the stored hash matches; optionally re-score and compare byte-for-byte."""
    if result.sha256_hash != result_hash(result, config.hash_round_dp):
        return False
    if inp is not None:
        fresh = score_ipo(inp, result.mode, config)
        return fresh.sha256_hash == result.sha256_hash
    return True


def score_all_modes(inp: EngineInput, config: EngineConfig = LOCKED_CONFIG) -> dict[Mode, ScoreResult]:
    return {m: score_ipo(inp, m, config) for m in Mode}


# --------------------------------------------------------------------------------- CLI


def _selftest() -> int:
    from .cases import CASES

    print(f"{'case':28s} {'mode':7s} {'score':>6s}  {'verdict':22s} {'vetoes':18s} expected  actual_open")
    failures = 0
    for case in CASES:
        for mode, expected in case.expected.items():
            r = score_ipo(case.engine_input, mode)
            ok = r.verdict == expected
            failures += 0 if ok else 1
            codes = ",".join(v.code for v in r.vetoes) or "-"
            print(f"{case.name:28s} {mode.value:7s} {r.total_score:6.1f}  {r.verdict.value:22s} {codes:18s} {'OK ' if ok else 'FAIL'}       {case.actual_open_pct if case.actual_open_pct is not None else 'n/a'}")
    print("selftest:", "PASS" if failures == 0 else f"{failures} FAILURE(S)")
    return 0 if failures == 0 else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Score a Mainboard IPO snapshot (Model Research Score v1.0)")
    ap.add_argument("input", nargs="?", help="EngineInput JSON file")
    ap.add_argument("--mode", choices=[m.value for m in Mode], default=Mode.DEFAULT.value)
    ap.add_argument("--all-modes", action="store_true")
    ap.add_argument("--selftest", action="store_true", help="Run the documented 2024-2026 case checks")
    args = ap.parse_args(argv)
    if args.selftest:
        return _selftest()
    if not args.input:
        ap.error("input JSON required unless --selftest")
    inp = EngineInput.model_validate_json(Path(args.input).read_text(encoding="utf-8"))
    if args.all_modes:
        out = {m.value: r.model_dump(mode="json") for m, r in score_all_modes(inp).items()}
    else:
        out = score_ipo(inp, Mode(args.mode)).model_dump(mode="json")
    json.dump(out, sys.stdout, indent=2, ensure_ascii=False)
    print()
    return 0


# ------------------------------------------------------------------ two-stage signal (v1.2)

DEMAND_VETOES = frozenset({"V01", "V02", "V03", "V13"})  # need decision-time subscription data
HARD_NON_DEMAND_VETOES = frozenset({"V04", "V05", "V06", "V07", "V09", "V10", "V11", "V12"})
COMPANY_PILLARS = ("valuation", "anchor", "fundamentals")
INTRINSIC_PILLARS = COMPANY_PILLARS + ("macro",)
PENDING_DAY3 = (
    "V01 demand floor: QIB >= 3x and total >= 2x",
    "V02 Reg 6(2) issuer needs QIB >= 10x",
    "V03 NII/QIB divergence (NII > 10x QIB while QIB < 10x)",
    "Subscription-based listing-gain estimate",
)
STAGE1_LABELS = {
    "HARD_VETO_AVOID": "HARD VETO — AVOID",
    "HIGH_QUALITY_PRE_OPEN": "HIGH QUALITY PRE-OPEN",
    "QUALITY_OK_WAIT": "QUALITY OK · WAIT FOR DAY 3",
    "WEAK_QUALITY_CAUTION": "WEAK QUALITY · CAUTION",
    "NO_PRE_OPEN_DATA": "WAIT FOR DAY 3",
}


def stage1_signal(inp: EngineInput, config: EngineConfig = LOCKED_CONFIG, high_quality: float = 80.0,
                  ok_quality: float = 60.0, min_company_pillars: int = 2) -> Stage1Signal:
    """Stage 1 (upcoming / Day 1-2): intrinsic quality from valuation, anchor, fundamentals and macro.

    Subscription is ignored on purpose: QIBs mostly bid on the last day. Demand rules (V01-V03) are
    listed as pending Day-3 checks. Hard non-demand red flags (governance, debt bailout, exit at a
    premium, hollow anchors, insider pricing, litigation, cash-flow divergence) fire immediately.
    Needs at least `min_company_pillars` of valuation / anchor / fundamentals; macro alone is not a
    view on the company. Not backtested: no historical RHP data has been parsed yet.
    """
    clean, _ = _sanitise(inp.model_copy(update={"subscription": None}))
    d = compute_derived(clean, config)
    pillars = {n: PILLAR_FUNCS[n](clean, d, config) for n in INTRINSIC_PILLARS}
    hard = [VetoHit(code=c, name=VETO_NAMES[c], detail=det)
            for c, (status, det) in _veto_checks(clean, d, config).items()
            if c in HARD_NON_DEMAND_VETOES and status == "FIRED" and c not in config.disabled_vetoes and config.vetoes_enabled]
    used = [n for n in INTRINSIC_PILLARS if pillars[n].available]
    missing = [n for n in INTRINSIC_PILLARS if not pillars[n].available]
    company = [n for n in COMPANY_PILLARS if pillars[n].available]
    score = partial = None
    if company:
        pts = sum(pillars[n].points for n in used)
        mx = sum(pillars[n].max_points for n in used)
        partial = round(100.0 * pts / mx, 2) if mx else None
    if len(company) >= min_company_pillars:
        score = partial
    if hard:
        badge, reason = "HARD_VETO_AVOID", "; ".join(f"{v.code} {v.name}: {v.detail}" for v in hard)
    elif score is None:
        badge = "NO_PRE_OPEN_DATA"
        reason = (f"Only {len(company)} of valuation / anchor / fundamentals available "
                  f"(need {min_company_pillars}). The decision waits for Day-3 subscription.")
    elif score >= high_quality:
        badge, reason = "HIGH_QUALITY_PRE_OPEN", f"Intrinsic quality {score:.0f}/100 from {', '.join(used)}."
    elif score >= ok_quality:
        badge, reason = "QUALITY_OK_WAIT", f"Intrinsic quality {score:.0f}/100: decent; confirm with Day-3 QIB demand."
    else:
        badge, reason = "WEAK_QUALITY_CAUTION", f"Intrinsic quality {score:.0f}/100: weak on {', '.join(used)}."
    return Stage1Signal(intrinsic_quality_score=score, pillars_used=used, pillars_missing=missing, hard_vetoes=hard,
                        pending_day3_checks=list(PENDING_DAY3), badge=badge, label=STAGE1_LABELS[badge], reason=reason,
                        partial_quality_score=partial, company_pillars_n=len(company))


TIER_ORDER = ("STRONG_APPLY", "APPLY_GOOD", "WATCH_MODERATE", "AVOID")
DEMAND_FINAL_STAGES = ("DAY3_ACTIONABLE", "FINAL", "LISTED")


def _veto_line(v: VetoHit) -> str:
    return f"Hard veto {v.code} ({v.name.replace('_', ' ').lower()}): {v.detail}"


def action_signal(stage: str, stage1: Stage1Signal, result: ScoreResult | None = None,
                  gain: float | dict | None = None, early: dict | None = None) -> ActionSignal:
    """One badge per IPO, with a one-line reason (model v1.3).

    * A non-demand hard veto (V04-V07, V09-V12) gives AVOID at any stage.
    * From 14:30 on the closing day (DAY3_ACTIONABLE, FINAL): a demand veto (V01-V03) gives AVOID; otherwise the
      validated Day-3 listing-gain tier, stepped down one tier when the mega-issue (G3) or market-stress (G6)
      gate is open. An estimate below +3% is AVOID.
    * Earlier (PRE_OPEN, DAY3_LIVE before 14:30) every IPO has an early estimate (listing_gain.model_a_estimate):
      BASE_RATE (no bids, no RHP) stays WATCH; RHP_QUALITY is capped at APPLY / GOOD and never AVOID; EARLY_BIDS
      uses the full tiers, but AVOID only when demand is still near zero from late morning of Day 2 (WEAK_EARLY_DEMAND).
      Before 14:30 on the closing day a low live number never gives AVOID.
    `gain` is the Day-3 estimate (median % or GainEstimate.to_dict()); `early` comes from listing_gain.model_a_estimate.
    """
    from .listing_gain import TIER_LABELS, gain_tier

    if isinstance(gain, (int, float)):
        gain = {"median_pct": float(gain)}
    vetoes = list(result.vetoes) if result is not None else []
    non_demand = list(stage1.hard_vetoes) + [v for v in vetoes if v.code in HARD_NON_DEMAND_VETOES
                                             and v.code not in {h.code for h in stage1.hard_vetoes}]
    demand = [v for v in vetoes if v.code in DEMAND_VETOES and v.code != "V13"]
    final = stage in DEMAND_FINAL_STAGES

    def mk(code: str, reason: str, provisional: bool, basis: str = "NONE", avoid_kind: str | None = None,
           tier: str | None = None, codes: list[str] | None = None, flags: list[str] | None = None) -> ActionSignal:
        return ActionSignal(stage=stage, badge=code, label=TIER_LABELS[code], reason=reason, provisional=provisional,
                            gain_tier=tier, hard_veto_codes=codes or [], avoid_kind=avoid_kind, basis=basis, flags=flags or [])

    if non_demand:
        return mk("AVOID", _veto_line(non_demand[0]) + (f" (+{len(non_demand) - 1} more)" if len(non_demand) > 1 else ""),
                  False, "HARD_VETO", "HARD_VETO", codes=sorted({v.code for v in non_demand}))
    if final and demand:
        return mk("AVOID", _veto_line(demand[0]), False, "HARD_VETO", "HARD_VETO", codes=sorted({v.code for v in demand}))

    if not final:
        live = stage == "DAY3_LIVE"
        if live:
            if not gain or gain.get("median_pct") is None:
                return mk("WATCH_MODERATE", "Closing day: subscription numbers not in yet. The signal firms up by 2:30 pm.", True)
            g = float(gain["median_pct"])
            code = gain_tier(g)[0]
            return mk("WATCH_MODERATE" if code == "AVOID" else code,
                      f"Live closing-day read: est. open {g:+.1f}% so far. Bids still coming in; firm signal at 2:30 pm.",
                      True, "DAY3_SUBSCRIPTION", tier=code)
        est = early
        if est is None or est.get("median_pct") is None:
            return mk("WATCH_MODERATE", "Not enough listing history to estimate yet.", True)
        g = float(est["median_pct"])
        basis = est.get("basis", "BASE_RATE")
        flags = list(est.get("flags") or [])
        tier = gain_tier(g)[0]
        code = tier
        comp = est.get("components") or {}
        if basis == "BASE_RATE":
            code = "WATCH_MODERATE"  # the market's typical outcome says nothing about this company yet
            reason = (f"Est. {g:+.1f}% is the typical recent listing, adjusted for the market: no bids or RHP data yet. "
                      "Institutions bid on the last day.")
        elif basis == "RHP_QUALITY":
            code = {"STRONG_APPLY": "APPLY_GOOD", "AVOID": "WATCH_MODERATE"}.get(code, code)
            reason = (f"Early estimate {g:+.1f}% from RHP quality {est.get('quality') or 0:.0f}/100 before bidding "
                      "(not backtested). Confirm with closing-day QIB demand.")
        else:  # EARLY_BIDS
            if code == "AVOID" and "WEAK_EARLY_DEMAND" not in flags:
                code = "WATCH_MODERATE"
            if "EARLY_QIB_STRONG" in flags or "EARLY_QIB" in flags:
                lead = "Institutions are already bidding before the closing day, which is unusual. "
            elif "WEAK_EARLY_DEMAND" in flags:
                lead = "Very little demand so far for this stage of bidding. "
            else:
                lead = ""
            reason = lead + (f"Past IPOs with demand like this by now opened around {g:+.1f}% "
                             f"({comp.get('progress', 0):.1f} of 3 bidding days in). Early estimate.")
        return mk(code, reason, True, basis, "LOW_GAIN" if code == "AVOID" else None, tier=tier, flags=flags)

    if gain is None or gain.get("median_pct") is None:
        if result is None or any(v.code == "V13" for v in vetoes):
            why = ("Subscription data is stale or missing; refresh after NSE updates." if result is not None
                   else "NSE has not published category-wise subscription for this issue yet.")
            return mk("PENDING", why, True)
        return mk("WATCH_MODERATE", "No listing-gain estimate: QIB, NII and retail multiples are all needed.", False)
    g = float(gain["median_pct"])
    code, _ = gain_tier(g)
    tier = code
    share = gain.get("share_opened_at_or_above_issue")
    n = gain.get("n_neighbours") or 25
    similar = f" ({round(share * n)} of {n} similar IPOs opened at or above issue)" if share is not None else ""
    if code == "AVOID":
        reason = f"Est. open {g:+.1f}%: near zero or negative{similar}."
    else:
        reason = f"Est. open {g:+.1f}%{similar}."
    gates = [x for x in (result.gates_failed if result is not None else []) if x.startswith(("G3_", "G6_"))]
    if gates and code in ("STRONG_APPLY", "APPLY_GOOD"):
        code = TIER_ORDER[TIER_ORDER.index(code) + 1]
        names = {"G3": "very large issue", "G6": "market stress"}
        reason += " One tier lower: " + ", ".join(names.get(x[:2], x[:2]) for x in gates) + "."
    return mk(code, reason, False, "DAY3_SUBSCRIPTION", "LOW_GAIN" if code == "AVOID" else None, tier=tier)


if __name__ == "__main__":
    raise SystemExit(main())
