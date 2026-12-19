"""Pydantic v2 input/output contracts for the Mainboard scoring engine.

Conventions
-----------
* Money is in INR crore (cr) everywhere. Per-share prices are in INR.
* Subscription multiples are "times subscribed" (x), QIB is always ex-anchor.
* Percentages that are *inputs* are given in percent (e.g. 14.14 for 14.14 %).
* Financial years are FULL audited years, oldest -> latest. Stub periods are
  informational only and are never annualised (edge case E13).
* All datetimes must be timezone-aware (IST recommended).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

try:
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # Windows without the tzdata package: IST has no DST, a fixed offset is exact
    IST = timezone(timedelta(hours=5, minutes=30), "IST")

_FROZEN = ConfigDict(extra="forbid", frozen=True)
_SME_ALIASES = {"SME", "SME BOARD", "SME_BOARD", "NSE EMERGE", "NSE_EMERGE", "EMERGE", "BSE SME", "BSE_SME"}


class Route(StrEnum):
    REG_6_1 = "REG_6_1"  # profitability route: >=35% retail, <=50% QIB
    REG_6_2 = "REG_6_2"  # QIB route: >=75% QIB, <=10% retail


class SectorClass(StrEnum):
    NON_FINANCIAL = "NON_FINANCIAL"
    BFSI = "BFSI"  # banks, NBFCs, HFCs, insurers -> P/B routing, CFO/D-E exemptions


class SnapshotType(StrEnum):
    PRELIM = "PRELIM"  # any time before Day-3 15:15 IST; can never be APPLY
    FINAL_D3_1515 = "FINAL_D3_1515"  # the frozen, hashed decision snapshot


class Mode(StrEnum):
    DEFAULT = "DEFAULT"  # score >= 75, no veto
    SNIPER = "SNIPER"  # DEFAULT + QIB (ex-anchor) >= 100x


class Verdict(StrEnum):
    HIGH_CONFIDENCE_APPLY = "HIGH_CONFIDENCE_APPLY"
    NEUTRAL_SKIP = "NEUTRAL_SKIP"
    AVOID = "AVOID"


class SubscriptionSource(StrEnum):
    NSE = "NSE"
    BSE = "BSE"
    MANUAL = "MANUAL"
    HISTORICAL = "HISTORICAL"  # final-day numbers from a dataset (backtest only)


class AnchorCategory(StrEnum):
    MF = "MF"
    INSURER = "INSURER"
    PENSION = "PENSION"
    FPI = "FPI"
    SOVEREIGN = "SOVEREIGN"
    AIF = "AIF"
    BANK = "BANK"
    BODY_CORPORATE = "BODY_CORPORATE"
    OTHER = "OTHER"


class AnchorTier(StrEnum):
    T1 = "T1"
    T2 = "T2"
    T3 = "T3"
    UNKNOWN = "UNKNOWN"


def _require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware (use Asia/Kolkata)")
    return value


# --------------------------------------------------------------------------- inputs


class IssueInfo(BaseModel):
    model_config = _FROZEN

    ipo_id: str = Field(min_length=1)
    company: str = Field(min_length=1)
    segment: Literal["MAINBOARD"] = "MAINBOARD"
    route: Route = Route.REG_6_1
    sector_class: SectorClass = SectorClass.NON_FINANCIAL
    sector: str | None = None
    cap_price: float = Field(gt=0, description="Upper end of price band, INR/share")
    price_band_low: float | None = Field(default=None, gt=0)
    issue_size_cr: float | None = Field(default=None, gt=0, description="Required live; may be unknown in history")
    fresh_cr: float | None = Field(default=None, ge=0)
    ofs_cr: float | None = Field(default=None, ge=0)
    post_issue_shares: float | None = Field(default=None, gt=0, description="Fully diluted post-issue share count")
    post_issue_mcap_cr: float | None = Field(default=None, gt=0, description="Used if share count is unknown")
    open_date: date | None = None
    close_date: date | None = None
    lot_size: int | None = Field(default=None, gt=0)

    @field_validator("segment", mode="before")
    @classmethod
    def _reject_sme(cls, v: Any) -> Any:
        if isinstance(v, str) and v.strip().upper() in _SME_ALIASES:
            raise ValueError("SME IPOs are out of scope for v1.0 (Mainboard only)")
        if isinstance(v, str):
            return v.strip().upper().replace(" ", "")
        return v

    @model_validator(mode="after")
    def _check_structure(self) -> "IssueInfo":
        if self.fresh_cr is not None and self.ofs_cr is not None and self.issue_size_cr is not None:
            total = self.fresh_cr + self.ofs_cr
            if abs(total - self.issue_size_cr) > 0.02 * self.issue_size_cr + 0.01:
                raise ValueError(
                    f"fresh_cr + ofs_cr ({total:.2f}) does not reconcile with issue_size_cr "
                    f"({self.issue_size_cr:.2f}) within 2%"
                )
        if self.price_band_low is not None and self.price_band_low > self.cap_price:
            raise ValueError("price_band_low cannot exceed cap_price")
        return self

    @property
    def mcap_cr(self) -> float | None:
        if self.post_issue_shares is not None:
            return self.cap_price * self.post_issue_shares / 1e7
        return self.post_issue_mcap_cr

    @property
    def fresh_share(self) -> float | None:
        if self.fresh_cr is None or self.ofs_cr is None:
            return None
        total = self.fresh_cr + self.ofs_cr
        return self.fresh_cr / total if total > 0 else None


class FinancialYear(BaseModel):
    model_config = _FROZEN

    label: str = Field(min_length=2, description="e.g. FY24")
    revenue_cr: float
    ebitda_cr: float | None = None
    pat_cr: float
    cfo_cr: float | None = None


class Fundamentals(BaseModel):
    """Raw RHP/Abridged-Prospectus numbers. The engine computes every ratio."""

    model_config = _FROZEN

    years: list[FinancialYear] = Field(min_length=1, max_length=5, description="Full audited FYs, oldest -> latest")
    stub_period: FinancialYear | None = Field(default=None, description="Informational only, never annualised")
    net_worth_pre_cr: float | None = None
    total_debt_pre_cr: float | None = Field(default=None, ge=0)
    cash_pre_cr: float | None = Field(default=None, ge=0)
    total_assets_cr: float | None = Field(default=None, gt=0, description="Needed for BFSI ROA")

    # Objects of the issue (fresh proceeds), INR cr
    capex_cr: float | None = Field(default=None, ge=0)
    working_capital_cr: float | None = Field(default=None, ge=0)
    debt_repayment_cr: float | None = Field(default=None, ge=0)
    gcp_cr: float | None = Field(default=None, ge=0)
    unidentified_acquisitions_cr: float | None = Field(default=None, ge=0)

    promoter_post_pct: float | None = Field(default=None, ge=0, le=100)
    no_identifiable_promoter: bool = False
    waca_18m_inr: float | None = Field(default=None, gt=0, description="Weighted avg cost of acquisition, last 18m")
    waca_not_applicable: bool = Field(default=False, description="RHP states no transactions in the window")
    litigation_contingent_cr: float | None = Field(default=None, ge=0)
    rpt_pct_revenue: float | None = Field(default=None, ge=0, le=100)

    # Hard governance flags (any -> veto V10)
    auditor_qualification: bool = False
    auditor_resigned_24m: bool = False
    enforcement_action: bool = False
    wilful_defaulter: bool = False

    citations: dict[str, int] = Field(default_factory=dict, description="field -> RHP/abridged page number")


class Peer(BaseModel):
    model_config = _FROZEN

    name: str
    pe: float | None = None
    ev_ebitda: float | None = None
    pb: float | None = None
    roe_pct: float | None = None
    ev_sales: float | None = None
    # Raw inputs so Python (never the LLM) can compute the multiple
    ltp: float | None = Field(default=None, gt=0)
    eps: float | None = None
    bvps: float | None = None
    source_page: int | None = None

    @property
    def pe_value(self) -> float | None:
        if self.pe is not None:
            return self.pe
        if self.ltp is not None and self.eps is not None and self.eps > 0:
            return self.ltp / self.eps
        return None

    @property
    def pb_value(self) -> float | None:
        if self.pb is not None:
            return self.pb
        if self.ltp is not None and self.bvps is not None and self.bvps > 0:
            return self.ltp / self.bvps
        return None


class Valuation(BaseModel):
    """peers=[] means the issuer genuinely has no listed peers (NO_PEER_ANCHOR)."""

    model_config = _FROZEN

    peers: list[Peer] = Field(default_factory=list)
    peer_table_page: int | None = None


class AnchorEntry(BaseModel):
    model_config = _FROZEN

    name: str = Field(min_length=1)
    amount_cr: float = Field(gt=0)
    category: AnchorCategory | None = None  # None -> inferred by anchor_tiers
    tier: AnchorTier | None = None  # None -> inferred by anchor_tiers


class AnchorBook(BaseModel):
    model_config = _FROZEN

    has_anchor_portion: bool = True
    anchor_price: float | None = Field(default=None, gt=0)
    entries: list[AnchorEntry] = Field(default_factory=list)


class SubscriptionSnapshot(BaseModel):
    model_config = _FROZEN

    captured_at: datetime
    source: SubscriptionSource
    qib_x: float = Field(ge=0, description="QIB ex-anchor")
    nii_x: float | None = Field(default=None, ge=0)
    bnii_x: float | None = Field(default=None, ge=0, description="NII > INR 10 lakh")
    snii_x: float | None = Field(default=None, ge=0, description="NII INR 2-10 lakh")
    retail_x: float | None = Field(default=None, ge=0)
    total_x: float = Field(ge=0)
    qib_d2_close_x: float | None = Field(default=None, ge=0, description="Day-2 close QIB, for velocity")

    @field_validator("captured_at")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        return _require_aware(v)


class MacroSnapshot(BaseModel):
    """All values must be known BEFORE the decision (use T-1 closes)."""

    model_config = _FROZEN

    as_of: date
    nifty_close: float | None = Field(default=None, gt=0)
    nifty_dma50: float | None = Field(default=None, gt=0)
    nifty_dma200: float | None = Field(default=None, gt=0)
    nifty_5d_ret_pct: float | None = None
    india_vix: float | None = Field(default=None, gt=0)
    midcap150_20d_ret_pct: float | None = None
    trailing_hit_rate: float | None = Field(default=None, ge=0, le=1, description="Last N mainboard opens >= issue")
    trailing_n: int = Field(default=0, ge=0)
    sector_trailing_listing_median_pct: float | None = None


class EngineInput(BaseModel):
    model_config = _FROZEN

    issue: IssueInfo
    fundamentals: Fundamentals | None = None
    valuation: Valuation | None = None
    anchor: AnchorBook | None = None
    subscription: SubscriptionSnapshot | None = None
    macro: MacroSnapshot | None = None
    snapshot_type: SnapshotType
    decision_at: datetime

    @field_validator("decision_at")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        return _require_aware(v)


# -------------------------------------------------------------------------- outputs


class PillarResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    points: float
    max_points: float
    available: bool
    counted_in_total: bool = True
    components: dict[str, float] = Field(default_factory=dict)
    metrics: dict[str, float | str | bool | None] = Field(default_factory=dict)
    flags: list[str] = Field(default_factory=list)


class VetoHit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    name: str
    detail: str


class ScoreResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str
    model_version: str
    label: str
    ipo_id: str
    company: str
    segment: Literal["MAINBOARD"]
    mode: Mode
    snapshot_type: SnapshotType
    decision_at: datetime
    data_age_min: float | None
    pillars: dict[str, PillarResult]
    divergence_penalty: float
    total_score: float
    regime: Literal["GREEN", "AMBER", "RED", "UNKNOWN"]
    vetoes: list[VetoHit]
    vetoes_unevaluable: list[str]
    gates_failed: list[str]
    verdict: Verdict
    explanations: list[str]
    flags: list[str]
    evidence: dict[str, int]
    config_hash: str
    input_hash: str
    sha256_hash: str
    disclaimer: str


class Stage1Signal(BaseModel):
    """Pre-open / Day 1-2 read from the non-subscription pillars only (not yet backtested)."""

    model_config = ConfigDict(extra="forbid")

    intrinsic_quality_score: float | None
    pillars_used: list[str]
    pillars_missing: list[str]
    hard_vetoes: list[VetoHit]
    pending_day3_checks: list[str]
    badge: Literal["HARD_VETO_AVOID", "HIGH_QUALITY_PRE_OPEN", "QUALITY_OK_WAIT", "WEAK_QUALITY_CAUTION", "NO_PRE_OPEN_DATA"]
    label: str
    reason: str
    validated: bool = False
    partial_quality_score: float | None = None  # from whatever company pillars exist (even one), for the early estimate
    company_pillars_n: int = 0


class ActionSignal(BaseModel):
    """The one badge the dashboard shows for an IPO at its current stage (model v1.3).

    STRONG_APPLY / APPLY_GOOD / WATCH_MODERATE / AVOID follow the estimated listing gain (20% / 10% / 3%).
    AVOID means a hard veto or a near-zero / negative estimate on the closing day; before 14:30 on the
    closing day only a non-demand hard veto can give AVOID. PENDING means no usable data yet.
    """

    model_config = ConfigDict(extra="forbid")

    stage: Literal["PRE_OPEN", "DAY3_LIVE", "DAY3_ACTIONABLE", "FINAL", "LISTED"]
    badge: Literal["STRONG_APPLY", "APPLY_GOOD", "WATCH_MODERATE", "AVOID", "PENDING"]
    label: str
    reason: str
    provisional: bool
    gain_tier: str | None = None
    hard_veto_codes: list[str] = Field(default_factory=list)
    avoid_kind: Literal["HARD_VETO", "LOW_GAIN"] | None = None
    basis: Literal["DAY3_SUBSCRIPTION", "EARLY_BIDS", "RHP_QUALITY", "BASE_RATE", "HARD_VETO", "NONE"] = "NONE"
    flags: list[str] = Field(default_factory=list)
