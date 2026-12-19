"""Locked v1.0 configuration for the Mainboard IPO Model Research Score.

Every number here is frozen for the 4-month live trial (model_v1.0). Change
nothing in this file during Months 1-2; the Day-60 audit may produce exactly one
tagged recalibration (model_v1.1). See docs/BLUEPRINT_v1.0.md section 2.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

MODEL_VERSION = "model_v2.5"
SCHEMA_VERSION = "1.0.0"
OUTPUT_LABEL = "Model Research Score"
DISCLAIMER = (
    "Private model research output for an invite-only, unpaid test group (<=15 people). "
    "Not investment advice and not a SEBI-registered research service. "
    "No grey-market premium (GMP) data is collected, stored or shown."
)

# Final 5-pillar point budget (sums to 100). Ranges agreed in the brief:
# Subscription 32-35, Valuation 20-22, Anchor 15-18, Fundamentals 18-20, Macro 10.
PILLAR_MAX: dict[str, float] = {
    "subscription": 34.0,
    "valuation": 22.0,
    "anchor": 15.0,
    "fundamentals": 19.0,
    "macro": 10.0,
}
PILLAR_ORDER: tuple[str, ...] = ("subscription", "valuation", "anchor", "fundamentals", "macro")

# Anchor tier weights (Claude report, section 2c).
TIER_WEIGHTS: dict[str, float] = {"T1": 1.0, "T2": 0.6, "T3": 0.2, "UNKNOWN": 0.1}

MissingPolicy = Literal["CONSERVATIVE", "RENORMALIZE", "ZERO"]


class EngineConfig(BaseModel):
    """Runtime knobs. The defaults ARE the locked v1.0 live configuration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Verdict thresholds (locked decision 3)
    apply_threshold: float = 75.0
    # v1.1: a low score alone no longer means AVOID. On 2022-26 Mainboard data, IPOs scoring
    # below 55 still opened at or above issue ~60% of the time, so the label was misleading.
    # AVOID now comes only from hard red flags (vetoes). Set a number here to restore the old rule.
    avoid_threshold: float | None = None
    sniper_qib_min: float = 100.0

    # Fail-safe: subscription data older than this at the FINAL snapshot -> veto V13
    stale_minutes: float = 45.0

    # How to treat a pillar whose input data is missing.
    #   CONSERVATIVE: award 40% of the pillar max and flag it (live default; missing data never helps)
    #   RENORMALIZE:  drop the pillar from numerator and denominator (backtest default)
    #   ZERO:         award 0
    missing_pillar_policy: MissingPolicy = "CONSERVATIVE"
    conservative_fraction: float = 0.40

    # APPLY gates (downgrade APPLY -> NEUTRAL_SKIP; never force AVOID)
    require_core_pillars_for_apply: bool = True  # valuation + fundamentals must be real data
    mega_issue_cr: float = 4000.0
    mega_issue_min_qib: float = 25.0
    mega_issue_min_vsm_pct: float = 0.0

    # Ablation / research switches (backtest only)
    disabled_pillars: frozenset[str] = Field(default_factory=frozenset)
    vetoes_enabled: bool = True
    disabled_vetoes: frozenset[str] = Field(default_factory=frozenset)

    # Implied HNI break-even (Gemini formula): S_bNII * LTV * r * d/365 * 100 + STT
    hni_ltv: float = 0.90
    hni_rate_pa: float = 0.11
    hni_days: float = 7.0
    hni_stt_pct: float = 0.10

    # Winsorized peer median: drop non-positive multiples, then cap each peer
    cap_pe: float = 120.0
    cap_ev_ebitda: float = 50.0
    cap_pb: float = 15.0
    cap_ev_sales: float = 30.0

    # Valuation routing edge cases
    near_zero_earnings_pe: float = 150.0  # P/E above this -> treat as loss-making route
    bfsi_cost_of_equity_pct: float = 13.0  # justified P/B = ROE / CoE

    # Divergence penalty (NII-vs-QIB), applied to the final 0-100 score
    div_nii_qib_ratio: float = 5.0
    div_qib_ceiling: float = 25.0
    div_points: float = 4.0
    froth_retail_qib_ratio: float = 4.0
    froth_qib_ceiling: float = 10.0
    froth_points: float = 2.0

    # Rounding applied to every number before hashing (cross-platform reproducibility)
    hash_round_dp: int = 6
    output_round_dp: int = 4


LOCKED_CONFIG = EngineConfig()
BACKTEST_CONFIG = EngineConfig(missing_pillar_policy="RENORMALIZE", require_core_pillars_for_apply=False)
