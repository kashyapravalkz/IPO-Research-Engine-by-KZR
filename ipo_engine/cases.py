"""Stress-test fixtures: documented 2024-2026 Mainboard IPOs.

PROVENANCE RULE (read before trusting any number here)
------------------------------------------------------
Each case lists ``documented`` fields: values quoted in the two research reports
(Gemini blueprint section 1 failure modes + section 3 stress matrix; Claude report
section 1.4). Every other field is ILLUSTRATIVE: chosen only so the engine has a
complete input, mirroring the Gemini report's own caveat that Lalbaba, Unimech,
Veritas and Oravel used "representative RHP/anchor inputs solely to illustrate
formula mechanics". Replace illustrative values with parsed RHP data in Phase 2
before treating these as evidence. The reports' 2026 figures post-date the model
author's knowledge and were not independently re-verified.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from .models import (
    IST,
    AnchorBook,
    AnchorCategory,
    AnchorEntry,
    EngineInput,
    FinancialYear,
    Fundamentals,
    IssueInfo,
    MacroSnapshot,
    Mode,
    Peer,
    Route,
    SectorClass,
    SnapshotType,
    SubscriptionSnapshot,
    SubscriptionSource,
    Valuation,
    Verdict,
)


@dataclass(frozen=True)
class Case:
    name: str
    listing: str
    engine_input: EngineInput
    expected: dict[Mode, Verdict]
    expected_vetoes: frozenset[str]
    actual_open_pct: float | None
    documented: tuple[str, ...]
    note: str = ""
    expected_gates: frozenset[str] = field(default_factory=frozenset)


def _decision(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 15, 15, tzinfo=IST)


def _sub(d: date, qib: float, total: float, nii: float | None = None, bnii: float | None = None,
         snii: float | None = None, retail: float | None = None) -> SubscriptionSnapshot:
    return SubscriptionSnapshot(
        captured_at=datetime(d.year, d.month, d.day, 15, 5, tzinfo=IST),
        source=SubscriptionSource.NSE,
        qib_x=qib, nii_x=nii, bnii_x=bnii, snii_x=snii, retail_x=retail, total_x=total,
    )


def _prev_business_day(d: date) -> date:
    prev = d - timedelta(days=1)
    while prev.weekday() >= 5:
        prev -= timedelta(days=1)
    return prev


def _macro(d: date, *, close: float, dma50: float, dma200: float, ret5: float, vix: float, mid20: float,
           hit: float, sector: float | None = None) -> MacroSnapshot:
    """Macro snapshot for a decision on day d, built from T-1 closes."""
    return MacroSnapshot(
        as_of=_prev_business_day(d), nifty_close=close, nifty_dma50=dma50, nifty_dma200=dma200, nifty_5d_ret_pct=ret5,
        india_vix=vix, midcap150_20d_ret_pct=mid20, trailing_hit_rate=hit, trailing_n=10,
        sector_trailing_listing_median_pct=sector,
    )


def _strong_anchor_book(scale: float = 1.0, price: float | None = None) -> AnchorBook:
    rows = [
        ("SBI Mutual Fund A/C SBI Small Cap Fund", 20), ("HDFC Mutual Fund - HDFC Mid-Cap Opportunities", 15),
        ("ICICI Prudential Mutual Fund - Smallcap", 12), ("Nippon Life India Trustee Ltd - Growth Fund", 10),
        ("Kotak Mahindra Trustee Co - Emerging Equity", 8), ("Life Insurance Corporation of India", 6),
        ("HDFC Life Insurance Company Limited", 4), ("Government of Singapore", 10),
        ("Smallcap World Fund Inc", 8), ("Alpha Opportunities Fund PCC", 7),
    ]
    return AnchorBook(anchor_price=price, entries=[AnchorEntry(name=n, amount_cr=a * scale) for n, a in rows])



# --------------------------------------------------------------------------- 1. Lalbaba
_LB = date(2026, 12, 9)
GREEN_DEC26 = _macro(_LB, close=26100, dma50=25600, dma200=24900, ret5=0.8, vix=12.6, mid20=3.6, hit=0.8)
LALBABA = Case(
    name="Lalbaba Engineering",
    listing="Dec 2026",
    engine_input=EngineInput(
        issue=IssueInfo(ipo_id="LALBABA-2026", company="Lalbaba Engineering Ltd", cap_price=200, issue_size_cr=400,
                        fresh_cr=250, ofs_cr=150, post_issue_shares=1.0e8, close_date=_LB, lot_size=75),
        fundamentals=Fundamentals(
            years=[FinancialYear(label="FY24", revenue_cr=600, ebitda_cr=96, pat_cr=55, cfo_cr=70),
                   FinancialYear(label="FY25", revenue_cr=750, ebitda_cr=125, pat_cr=72, cfo_cr=85),
                   FinancialYear(label="FY26", revenue_cr=900, ebitda_cr=155, pat_cr=91, cfo_cr=110)],
            net_worth_pre_cr=450, total_debt_pre_cr=120, cash_pre_cr=30, capex_cr=150, working_capital_cr=70,
            debt_repayment_cr=20, gcp_cr=10, promoter_post_pct=62, waca_18m_inr=120, litigation_contingent_cr=10,
            citations={"fy_financials": 4, "waca": 9}),
        valuation=Valuation(peers=[Peer(name="Peer A", pe=32, ev_ebitda=18), Peer(name="Peer B", pe=28, ev_ebitda=16),
                                   Peer(name="Peer C", pe=35, ev_ebitda=20), Peer(name="Peer D", pe=26, ev_ebitda=15)]),
        anchor=_strong_anchor_book(price=200),
        subscription=_sub(_LB, qib=141.1, nii=67.1, retail=25.0, total=62.7),
        macro=GREEN_DEC26,
        snapshot_type=SnapshotType.FINAL_D3_1515, decision_at=_decision(_LB)),
    expected={Mode.DEFAULT: Verdict.HIGH_CONFIDENCE_APPLY, Mode.SNIPER: Verdict.HIGH_CONFIDENCE_APPLY},
    expected_vetoes=frozenset(),
    actual_open_pct=25.6,
    documented=("qib_x", "nii_x", "total_x", "actual_open_pct"),
    note="Gemini: fundamentals/anchor 'representative'. Clean high-demand APPLY.",
)

# --------------------------------------------------------------------------- 2. Unimech
_UM = date(2024, 12, 26)
UNIMECH = Case(
    name="Unimech Aerospace",
    listing="Dec 2024",
    engine_input=EngineInput(
        issue=IssueInfo(ipo_id="UNIMECH-2024", company="Unimech Aerospace and Manufacturing Ltd", cap_price=785,
                        issue_size_cr=500, fresh_cr=250, ofs_cr=250, post_issue_mcap_cr=3990, close_date=_UM),
        fundamentals=Fundamentals(
            years=[FinancialYear(label="FY22", revenue_cr=35, ebitda_cr=9, pat_cr=10, cfo_cr=6),
                   FinancialYear(label="FY23", revenue_cr=95, ebitda_cr=33, pat_cr=23, cfo_cr=14),
                   FinancialYear(label="FY24", revenue_cr=210, ebitda_cr=82, pat_cr=58, cfo_cr=40)],
            net_worth_pre_cr=250, total_debt_pre_cr=70, cash_pre_cr=20, capex_cr=130, working_capital_cr=60,
            debt_repayment_cr=40, gcp_cr=20, promoter_post_pct=76, waca_18m_inr=330, litigation_contingent_cr=4),
        valuation=Valuation(peers=[Peer(name="Aero peer A", pe=95, ev_ebitda=55), Peer(name="Aero peer B", pe=140, ev_ebitda=62),
                                   Peer(name="Aero peer C", pe=80, ev_ebitda=45)]),
        anchor=_strong_anchor_book(scale=1.5, price=785),
        subscription=_sub(_UM, qib=317.6, nii=263.8, retail=57.0, total=175.3),
        macro=_macro(_UM, close=23750, dma50=24100, dma200=23900, ret5=0.4, vix=13.5, mid20=1.5, hit=0.8),
        snapshot_type=SnapshotType.FINAL_D3_1515, decision_at=_decision(_UM)),
    expected={Mode.DEFAULT: Verdict.HIGH_CONFIDENCE_APPLY, Mode.SNIPER: Verdict.HIGH_CONFIDENCE_APPLY},
    expected_vetoes=frozenset(),
    actual_open_pct=86.0,
    documented=("qib_x", "nii_x", "total_x", "actual_open_pct"),
    note="Gemini: inputs 'representative'. Rich absolute P/E offset by peer discount and extreme demand.",
)

# --------------------------------------------------------------------------- 3. Skyways
_SK = date(2026, 9, 10)
_SK_PAT = 0.1415 * 332.64  # documented ROE 14.15% on documented net worth -> 47.07 cr
_SK_REV = _SK_PAT / 0.0226  # documented PAT margin 2.26%
SKYWAYS = Case(
    name="Skyways Air Services",
    listing="Sep 2026",
    engine_input=EngineInput(
        issue=IssueInfo(ipo_id="SKYWAYS-2026", company="Skyways Air Services Ltd", sector="Logistics", cap_price=138,
                        issue_size_cr=582.80, fresh_cr=398.80, ofs_cr=184.00, post_issue_mcap_cr=48.94 * _SK_PAT,
                        close_date=_SK),
        fundamentals=Fundamentals(
            years=[FinancialYear(label="FY24", revenue_cr=1500, ebitda_cr=75, pat_cr=40, cfo_cr=30),
                   FinancialYear(label="FY25", revenue_cr=1800, ebitda_cr=85, pat_cr=46, cfo_cr=35),
                   FinancialYear(label="FY26", revenue_cr=_SK_REV, ebitda_cr=0.0447 * _SK_REV, pat_cr=_SK_PAT, cfo_cr=40)],
            net_worth_pre_cr=332.64, total_debt_pre_cr=624.06, cash_pre_cr=24, capex_cr=120, working_capital_cr=40,
            debt_repayment_cr=216.79, gcp_cr=22.01, promoter_post_pct=65, waca_18m_inr=85, litigation_contingent_cr=15),
        valuation=Valuation(peers=[Peer(name="Outlier peer", pe=1853.0, ev_ebitda=60), Peer(name="Logistics peer B", pe=38, ev_ebitda=22),
                                   Peer(name="Logistics peer C", pe=30, ev_ebitda=18), Peer(name="Logistics peer D", pe=45, ev_ebitda=25)]),
        anchor=_strong_anchor_book(scale=1.0, price=138),
        subscription=_sub(_SK, qib=139.69, nii=87.24, retail=25.40, total=71.25),
        macro=_macro(_SK, close=25300, dma50=25500, dma200=24800, ret5=-0.6, vix=14.2, mid20=0.5, hit=0.7, sector=-8.6),
        snapshot_type=SnapshotType.FINAL_D3_1515, decision_at=_decision(_SK)),
    expected={Mode.DEFAULT: Verdict.AVOID, Mode.SNIPER: Verdict.AVOID},
    expected_vetoes=frozenset({"V06"}),
    actual_open_pct=-10.14,
    documented=("issue_size_cr", "fresh_cr", "debt_repayment_cr", "qib_x", "nii_x", "retail_x", "total_x",
                "pat_margin_2.26%", "ebitda_margin_4.47%", "total_debt_pre_cr", "net_worth_pre_cr", "roe_14.15%",
                "ipo_pe_48.94", "raw_peer_avg_pe_491.50", "sector_-8.6%", "actual_open_pct"),
    note="Outlier peer P/E 1853 reproduces the documented 491.50x raw average; winsorized median ~41.5x.",
)

# --------------------------------------------------------------------------- 4. NSE India
_NS = date(2026, 9, 18)
NSE_INDIA = Case(
    name="NSE India",
    listing="Sep 2026",
    engine_input=EngineInput(
        issue=IssueInfo(ipo_id="NSE-2026", company="National Stock Exchange of India Ltd", cap_price=1785,
                        issue_size_cr=22563, fresh_cr=0, ofs_cr=22563, post_issue_mcap_cr=441787, close_date=_NS),
        fundamentals=Fundamentals(
            years=[FinancialYear(label="FY24", revenue_cr=16400, ebitda_cr=11200, pat_cr=8300, cfo_cr=9000),
                   FinancialYear(label="FY25", revenue_cr=19200, ebitda_cr=13300, pat_cr=10500, cfo_cr=11800),
                   FinancialYear(label="FY26", revenue_cr=21000, ebitda_cr=14600, pat_cr=12000, cfo_cr=13100)],
            net_worth_pre_cr=34000, total_debt_pre_cr=0, cash_pre_cr=30000, no_identifiable_promoter=True,
            waca_not_applicable=True, litigation_contingent_cr=900),
        valuation=Valuation(peers=[Peer(name="Exchange peer A", pe=40), Peer(name="Exchange peer B", pe=38),
                                   Peer(name="Depository peer C", pe=42)]),
        anchor=_strong_anchor_book(scale=60, price=1785),
        subscription=_sub(_NS, qib=12.68, nii=6.5, retail=2.5, total=5.71),
        macro=_macro(_NS, close=25400, dma50=25450, dma200=24850, ret5=0.2, vix=14.0, mid20=0.8, hit=0.7),
        snapshot_type=SnapshotType.FINAL_D3_1515, decision_at=_decision(_NS)),
    expected={Mode.DEFAULT: Verdict.NEUTRAL_SKIP, Mode.SNIPER: Verdict.NEUTRAL_SKIP},
    expected_vetoes=frozenset(),
    expected_gates=frozenset({"G3_MEGA_ISSUE_NEEDS_QIB25_AND_NONNEGATIVE_VSM"}),
    actual_open_pct=0.84,
    documented=("issue_size_cr", "100%_OFS", "qib_x", "nii_x", "total_x", "cap_price", "actual_open_pct"),
    note="Mega-issue supply overhang: modest QIB keeps it out of APPLY; positive open means no veto should fire.",
)

# --------------------------------------------------------------------------- 5. Amagi
_AM = date(2026, 1, 16)
AMAGI = Case(
    name="Amagi Media Labs",
    listing="Jan 2026",
    engine_input=EngineInput(
        issue=IssueInfo(ipo_id="AMAGI-2026", company="Amagi Media Labs Ltd", route=Route.REG_6_2, cap_price=361,
                        issue_size_cr=1788.62, fresh_cr=815.61, ofs_cr=973.01, post_issue_mcap_cr=7764, close_date=_AM),
        fundamentals=Fundamentals(
            years=[FinancialYear(label="FY23", revenue_cr=700, ebitda_cr=-250, pat_cr=-320, cfo_cr=-180),
                   FinancialYear(label="FY24", revenue_cr=880, ebitda_cr=-150, pat_cr=-245.0, cfo_cr=-90),
                   FinancialYear(label="FY25", revenue_cr=1160, ebitda_cr=30, pat_cr=-68.71, cfo_cr=40)],
            stub_period=FinancialYear(label="H1FY26", revenue_cr=705, pat_cr=6.47),
            net_worth_pre_cr=1400, total_debt_pre_cr=50, cash_pre_cr=600, capex_cr=300, working_capital_cr=0,
            gcp_cr=200, unidentified_acquisitions_cr=315.61, promoter_post_pct=14.14, waca_18m_inr=180,
            litigation_contingent_cr=30),
        valuation=Valuation(peers=[]),  # Gemini: no direct listed domestic peers
        anchor=_strong_anchor_book(scale=8, price=361),
        subscription=_sub(_AM, qib=33.13, nii=38.26, retail=15.0, total=30.24),
        macro=_macro(_AM, close=25800, dma50=25900, dma200=25100, ret5=-0.5, vix=13.8, mid20=-1.0, hit=0.6),
        snapshot_type=SnapshotType.FINAL_D3_1515, decision_at=_decision(_AM)),
    expected={Mode.DEFAULT: Verdict.AVOID, Mode.SNIPER: Verdict.AVOID},
    expected_vetoes=frozenset({"V04"}),
    actual_open_pct=-11.91,
    documented=("issue_size_cr", "ofs_54.4%", "pat_FY25_-68.71", "pat_FY24_-245", "h1fy26_pat_6.47", "qib_x",
                "nii_x", "total_x", "promoter_post_14.14%", "no_listed_domestic_peers", "actual_open_pct"),
    note="Stub-period profit is informational only (never annualised); last full FY is a loss -> V04.",
)

# --------------------------------------------------------------------------- 6. Veritas
_VF = date(2026, 12, 10)
VERITAS = Case(
    name="Veritas Finance",
    listing="Dec 2026",
    engine_input=EngineInput(
        issue=IssueInfo(ipo_id="VERITAS-2026", company="Veritas Finance Ltd", sector_class=SectorClass.BFSI, cap_price=280,
                        issue_size_cr=2800, fresh_cr=600, ofs_cr=2200, post_issue_mcap_cr=9000, close_date=_VF),
        fundamentals=Fundamentals(
            years=[FinancialYear(label="FY24", revenue_cr=900, pat_cr=180, cfo_cr=-900),
                   FinancialYear(label="FY25", revenue_cr=1150, pat_cr=240, cfo_cr=-1100),
                   FinancialYear(label="FY26", revenue_cr=1400, pat_cr=300, cfo_cr=-1300)],
            net_worth_pre_cr=2700, total_debt_pre_cr=5000, cash_pre_cr=400, total_assets_cr=8000,
            capex_cr=0, working_capital_cr=600, promoter_post_pct=30, waca_18m_inr=190, litigation_contingent_cr=40),
        valuation=Valuation(peers=[Peer(name="NBFC peer A", pb=3.0, roe_pct=15, pe=22), Peer(name="NBFC peer B", pb=2.2, roe_pct=12, pe=19),
                                   Peer(name="NBFC peer C", pb=4.5, roe_pct=20, pe=25)]),
        anchor=_strong_anchor_book(scale=8, price=280),
        subscription=_sub(_VF, qib=3.1, nii=0.5, retail=0.9, total=1.1),
        macro=_macro(_VF, close=26050, dma50=25550, dma200=24880, ret5=0.6, vix=12.8, mid20=3.2, hit=0.8),
        snapshot_type=SnapshotType.FINAL_D3_1515, decision_at=_decision(_VF)),
    expected={Mode.DEFAULT: Verdict.NEUTRAL_SKIP, Mode.SNIPER: Verdict.NEUTRAL_SKIP},
    expected_vetoes=frozenset(),
    expected_gates=frozenset({"G5_WEAK_DEMAND"}),
    actual_open_pct=-7.4,
    documented=("qib_x", "nii_x", "total_x", "actual_open_pct"),
    note="BFSI routing test: P/B-over-ROE valuation, negative CFO must NOT trigger V09 for a lender. "
         "v1.1: weak demand (V01) blocks APPLY via gate G5 instead of forcing AVOID.",
)

# --------------------------------------------------------------------------- 7. Shree Ram Twistex
_SR = date(2026, 3, 12)
_SR_NW = 100.0
_SR_PAT = 0.1136 * _SR_NW  # documented RoNW 11.36%
SHREE_RAM = Case(
    name="Shree Ram Twistex",
    listing="Mar 2026",
    engine_input=EngineInput(
        issue=IssueInfo(ipo_id="SHREERAM-2026", company="Shree Ram Twistex Ltd", route=Route.REG_6_2, sector="Textiles",
                        cap_price=104, issue_size_cr=110.24, fresh_cr=110.24, ofs_cr=0,
                        post_issue_mcap_cr=38.24 * _SR_PAT + 110.24, close_date=_SR),
        fundamentals=Fundamentals(
            years=[FinancialYear(label="FY23", revenue_cr=300, ebitda_cr=24, pat_cr=8.0, cfo_cr=5),
                   FinancialYear(label="FY24", revenue_cr=330, ebitda_cr=27, pat_cr=9.5, cfo_cr=6),
                   FinancialYear(label="FY25", revenue_cr=_SR_PAT / 0.0314, ebitda_cr=30, pat_cr=_SR_PAT, cfo_cr=7)],
            net_worth_pre_cr=_SR_NW, total_debt_pre_cr=90, cash_pre_cr=5, capex_cr=60, working_capital_cr=35,
            gcp_cr=15.24, promoter_post_pct=55, waca_18m_inr=70, litigation_contingent_cr=3),
        valuation=Valuation(peers=[Peer(name="Textile peer A", pe=25, ev_ebitda=12), Peer(name="Textile peer B", pe=18, ev_ebitda=9),
                                   Peer(name="Textile peer C", pe=30, ev_ebitda=14)]),
        anchor=AnchorBook(anchor_price=104, entries=[AnchorEntry(name="Minor Opportunities Fund PCC", amount_cr=12),
                                                     AnchorEntry(name="Small Cat III AIF Scheme", amount_cr=10)]),
        subscription=_sub(_SR, qib=3.94, bnii=240.94, snii=179.00, retail=76.63, total=43.66),
        macro=_macro(_SR, close=22900, dma50=23600, dma200=23800, ret5=-1.8, vix=17.5, mid20=-4.0, hit=0.5, sector=0.8),
        snapshot_type=SnapshotType.FINAL_D3_1515, decision_at=_decision(_SR)),
    expected={Mode.DEFAULT: Verdict.AVOID, Mode.SNIPER: Verdict.AVOID},
    expected_vetoes=frozenset({"V02", "V03"}),
    actual_open_pct=-34.6,
    documented=("issue_size_cr", "issue_price_104", "qib_x", "bnii_x", "snii_x", "retail_x", "total_x", "reg_6_2_75pct_qib",
                "pat_margin_3.14%", "ronw_11.36%", "pre_issue_pe_38.24", "actual_open_pct"),
    note="Documented NII 220.3x vs QIB 3.94x. Post-issue mcap assumes the whole issue was fresh (illustrative).",
)

# --------------------------------------------------------------------------- 8. Om Power (veto-only)
_OP = date(2026, 4, 9)
OM_POWER = Case(
    name="Om Power Transmission",
    listing="Apr 2026",
    engine_input=EngineInput(
        issue=IssueInfo(ipo_id="OMPOWER-2026", company="Om Power Transmission Ltd", cap_price=175, issue_size_cr=150,
                        fresh_cr=120, ofs_cr=30, post_issue_mcap_cr=700, close_date=_OP),
        fundamentals=Fundamentals(
            years=[FinancialYear(label="FY23", revenue_cr=250, ebitda_cr=30, pat_cr=17, cfo_cr=15),
                   FinancialYear(label="FY24", revenue_cr=300, ebitda_cr=38, pat_cr=22, cfo_cr=18),
                   FinancialYear(label="FY25", revenue_cr=360, ebitda_cr=46, pat_cr=28, cfo_cr=24)],
            net_worth_pre_cr=160, total_debt_pre_cr=60, cash_pre_cr=10, capex_cr=70, working_capital_cr=40,
            gcp_cr=10, promoter_post_pct=68, waca_18m_inr=90, litigation_contingent_cr=4),
        valuation=Valuation(peers=[Peer(name="EPC peer A", pe=30, ev_ebitda=16), Peer(name="EPC peer B", pe=28, ev_ebitda=15),
                                   Peer(name="EPC peer C", pe=34, ev_ebitda=18)]),
        anchor=AnchorBook(anchor_price=175, entries=[AnchorEntry(name="Single Foreign Anchor Entity", amount_cr=45,
                                                                 category=AnchorCategory.FPI)]),
        subscription=_sub(_OP, qib=60.0, nii=70.0, retail=30.0, total=55.0),
        macro=_macro(_OP, close=23500, dma50=23300, dma200=23400, ret5=0.5, vix=14.5, mid20=1.0, hit=0.6),
        snapshot_type=SnapshotType.FINAL_D3_1515, decision_at=_decision(_OP)),
    expected={Mode.DEFAULT: Verdict.AVOID, Mode.SNIPER: Verdict.AVOID},
    expected_vetoes=frozenset({"V07"}),
    actual_open_pct=None,
    documented=("anchor_total_45cr", "100%_single_foreign_entity", "0%_domestic_MF_insurer_pension"),
    note="Veto-only check: listing outcome not given in the reports; other inputs deliberately strong.",
)

CASES: tuple[Case, ...] = (LALBABA, UNIMECH, SKYWAYS, NSE_INDIA, AMAGI, VERITAS, SHREE_RAM, OM_POWER)
