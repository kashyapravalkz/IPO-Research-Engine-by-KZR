"""Anchor-investor tier classification.

STARTER whitelist only. Curate it once against the latest AMFI AUM ranking and the
anchor PDFs you actually see, then freeze it with model_v1.0. Matching is by
normalised substring (alias contained in the normalised name). If ``rapidfuzz`` is
installed, a partial-ratio >= 90 fallback is used for near-misses; otherwise the
standard-library ``difflib`` is used.

Tier semantics (Claude report 2c, Gemini Pillar 3):
  T1 (1.0)  top domestic AMCs by AUM, LIC + large life insurers, sovereign/pension funds,
            global long-only majors
  T2 (0.6)  other SEBI-registered MFs, mid-size insurers, established long-only FPIs
  T3 (0.2)  small AIFs, ODI/prop/arbitrage desks, little-known FPIs, body corporates
  UNKNOWN (0.1) unmatched names
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from .models import AnchorCategory, AnchorTier

try:  # optional dependency
    from rapidfuzz import fuzz as _rf_fuzz  # type: ignore
except Exception:  # pragma: no cover - exercised only when rapidfuzz is absent
    _rf_fuzz = None


@dataclass(frozen=True)
class AnchorClass:
    family: str
    tier: AnchorTier
    category: AnchorCategory
    matched_by: str  # "whitelist" | "fuzzy" | "keyword" | "none"


# (family key, tier, category, aliases)  -- aliases are matched after normalisation
_WHITELIST: tuple[tuple[str, AnchorTier, AnchorCategory, tuple[str, ...]], ...] = (
    # --- T1 domestic AMCs (largest by AUM; refresh from AMFI quarterly) ---
    ("SBI_MF", AnchorTier.T1, AnchorCategory.MF, ("SBI MUTUAL FUND", "SBI MF")),
    ("ICICI_PRU_MF", AnchorTier.T1, AnchorCategory.MF, ("ICICI PRUDENTIAL MUTUAL FUND", "ICICI PRUDENTIAL MF")),
    ("HDFC_MF", AnchorTier.T1, AnchorCategory.MF, ("HDFC MUTUAL FUND", "HDFC MF", "HDFC TRUSTEE")),
    ("NIPPON_MF", AnchorTier.T1, AnchorCategory.MF, ("NIPPON LIFE INDIA TRUSTEE", "NIPPON INDIA MUTUAL FUND", "NIPPON INDIA MF")),
    ("KOTAK_MF", AnchorTier.T1, AnchorCategory.MF, ("KOTAK MAHINDRA TRUSTEE", "KOTAK MUTUAL FUND", "KOTAK MF")),
    ("AXIS_MF", AnchorTier.T1, AnchorCategory.MF, ("AXIS MUTUAL FUND", "AXIS MF")),
    ("ABSL_MF", AnchorTier.T1, AnchorCategory.MF, ("ADITYA BIRLA SUN LIFE TRUSTEE", "ADITYA BIRLA SUN LIFE MUTUAL FUND", "ABSL MF")),
    ("UTI_MF", AnchorTier.T1, AnchorCategory.MF, ("UTI MUTUAL FUND", "UTI MF")),
    ("MIRAE_MF", AnchorTier.T1, AnchorCategory.MF, ("MIRAE ASSET MUTUAL FUND", "MIRAE ASSET MF")),
    ("DSP_MF", AnchorTier.T1, AnchorCategory.MF, ("DSP MUTUAL FUND", "DSP MF")),
    # --- T1 insurers / pension / sovereign ---
    ("LIC", AnchorTier.T1, AnchorCategory.INSURER, ("LIFE INSURANCE CORPORATION OF INDIA",)),
    ("HDFC_LIFE", AnchorTier.T1, AnchorCategory.INSURER, ("HDFC LIFE INSURANCE",)),
    ("ICICI_PRU_LIFE", AnchorTier.T1, AnchorCategory.INSURER, ("ICICI PRUDENTIAL LIFE INSURANCE",)),
    ("SBI_LIFE", AnchorTier.T1, AnchorCategory.INSURER, ("SBI LIFE INSURANCE",)),
    ("NPS_TRUST", AnchorTier.T1, AnchorCategory.PENSION, ("NPS TRUST", "NATIONAL PENSION SYSTEM TRUST")),
    ("GIC_SG", AnchorTier.T1, AnchorCategory.SOVEREIGN, ("GOVERNMENT OF SINGAPORE",)),
    ("MAS_SG", AnchorTier.T1, AnchorCategory.SOVEREIGN, ("MONETARY AUTHORITY OF SINGAPORE",)),
    ("ADIA", AnchorTier.T1, AnchorCategory.SOVEREIGN, ("ABU DHABI INVESTMENT AUTHORITY",)),
    ("NORGES", AnchorTier.T1, AnchorCategory.SOVEREIGN, ("GOVERNMENT PENSION FUND GLOBAL", "NORGES BANK")),
    ("KIA", AnchorTier.T1, AnchorCategory.SOVEREIGN, ("KUWAIT INVESTMENT AUTHORITY",)),
    # --- T1 global long-only (illustrative; verify the exact fund entity) ---
    ("FIDELITY", AnchorTier.T1, AnchorCategory.FPI, ("FIDELITY INVESTMENT FUNDS", "FIDELITY FUNDS")),
    ("CAPITAL_GROUP", AnchorTier.T1, AnchorCategory.FPI, ("SMALLCAP WORLD FUND", "NEW WORLD FUND", "CAPITAL GROUP")),
    ("BLACKROCK", AnchorTier.T1, AnchorCategory.FPI, ("BLACKROCK GLOBAL FUNDS", "ISHARES")),
    # --- T2 domestic AMCs ---
    ("TATA_MF", AnchorTier.T2, AnchorCategory.MF, ("TATA MUTUAL FUND", "TATA MF")),
    ("FRANKLIN_MF", AnchorTier.T2, AnchorCategory.MF, ("FRANKLIN TEMPLETON MUTUAL FUND", "FRANKLIN INDIA")),
    ("INVESCO_MF", AnchorTier.T2, AnchorCategory.MF, ("INVESCO INDIA",)),
    ("MOTILAL_MF", AnchorTier.T2, AnchorCategory.MF, ("MOTILAL OSWAL MUTUAL FUND", "MOTILAL OSWAL MF")),
    ("EDELWEISS_MF", AnchorTier.T2, AnchorCategory.MF, ("EDELWEISS TRUSTEESHIP", "EDELWEISS MUTUAL FUND")),
    ("BANDHAN_MF", AnchorTier.T2, AnchorCategory.MF, ("BANDHAN MUTUAL FUND",)),
    ("CANARA_ROBECO_MF", AnchorTier.T2, AnchorCategory.MF, ("CANARA ROBECO",)),
    ("HSBC_MF", AnchorTier.T2, AnchorCategory.MF, ("HSBC MUTUAL FUND",)),
    ("SUNDARAM_MF", AnchorTier.T2, AnchorCategory.MF, ("SUNDARAM MUTUAL FUND",)),
    ("WHITEOAK_MF", AnchorTier.T2, AnchorCategory.MF, ("WHITEOAK CAPITAL MUTUAL FUND",)),
    ("QUANT_MF", AnchorTier.T2, AnchorCategory.MF, ("QUANT MUTUAL FUND",)),
    ("BARODA_BNP_MF", AnchorTier.T2, AnchorCategory.MF, ("BARODA BNP PARIBAS MUTUAL FUND",)),
    ("PGIM_MF", AnchorTier.T2, AnchorCategory.MF, ("PGIM INDIA",)),
    ("LIC_MF", AnchorTier.T2, AnchorCategory.MF, ("LIC MUTUAL FUND",)),
    # --- T2 insurers ---
    ("TATA_AIA", AnchorTier.T2, AnchorCategory.INSURER, ("TATA AIA LIFE",)),
    ("MAX_LIFE", AnchorTier.T2, AnchorCategory.INSURER, ("MAX LIFE INSURANCE", "AXIS MAX LIFE")),
    ("BAJAJ_LIFE", AnchorTier.T2, AnchorCategory.INSURER, ("BAJAJ ALLIANZ LIFE", "BAJAJ LIFE INSURANCE")),
    ("KOTAK_LIFE", AnchorTier.T2, AnchorCategory.INSURER, ("KOTAK MAHINDRA LIFE",)),
    ("ABSL_LIFE", AnchorTier.T2, AnchorCategory.INSURER, ("ADITYA BIRLA SUN LIFE INSURANCE",)),
    ("PNB_METLIFE", AnchorTier.T2, AnchorCategory.INSURER, ("PNB METLIFE",)),
    ("GO_DIGIT", AnchorTier.T2, AnchorCategory.INSURER, ("GO DIGIT",)),
)

# Keyword fallbacks: (regex, category, default tier when not whitelisted)
_KEYWORDS: tuple[tuple[str, AnchorCategory, AnchorTier], ...] = (
    (r"\bMUTUAL FUND\b|\bTRUSTEE\b|\bMF\b", AnchorCategory.MF, AnchorTier.T2),
    (r"\bPENSION\b|\bPROVIDENT\b", AnchorCategory.PENSION, AnchorTier.T2),
    (r"\bINSURANCE\b|\bASSURANCE\b", AnchorCategory.INSURER, AnchorTier.T2),
    (r"\bODI\b|\bARBITRAGE\b|\bFINANCIAL MARKETS\b|\bGLOBAL MARKETS\b", AnchorCategory.FPI, AnchorTier.T3),
    (r"\bAIF\b|\bALTERNATIVE INVESTMENT\b|\bCATEGORY I+\b|\bCAT I+\b", AnchorCategory.AIF, AnchorTier.T3),
    (r"\bPCC\b|\bMAURITIUS\b|\bCAYMAN\b|\bPTE\b|\bSICAV\b|\bFUND\b|\bFUNDS\b|\bMASTER\b", AnchorCategory.FPI, AnchorTier.T3),
    (r"\bBANK\b", AnchorCategory.BANK, AnchorTier.T3),
    (r"\bLIMITED\b|\bLTD\b|\bLLP\b|\bPRIVATE\b", AnchorCategory.BODY_CORPORATE, AnchorTier.T3),
)

_NORMALISE_DROP = re.compile(r"[^A-Z0-9 ]+")


def normalise_name(name: str) -> str:
    """Upper-case, strip punctuation, collapse whitespace, drop 'A/C' noise."""
    upper = name.upper().replace("&", " AND ").replace("A/C", " ")
    upper = _NORMALISE_DROP.sub(" ", upper)
    return re.sub(r"\s+", " ", upper).strip()


def _fuzzy_score(alias: str, name: str) -> float:
    if _rf_fuzz is not None:
        return float(_rf_fuzz.partial_ratio(alias, name))
    # difflib fallback: best ratio of alias against same-length windows of name
    if len(alias) >= len(name):
        return SequenceMatcher(None, alias, name).ratio() * 100
    best = 0.0
    step = max(1, len(alias) // 4)
    for start in range(0, len(name) - len(alias) + 1, step):
        best = max(best, SequenceMatcher(None, alias, name[start : start + len(alias)]).ratio())
    return best * 100


def classify_anchor(name: str, fuzzy_threshold: float = 90.0) -> AnchorClass:
    """Classify one anchor allottee name into (family, tier, category)."""
    norm = normalise_name(name)
    for family, tier, category, aliases in _WHITELIST:
        for alias in aliases:
            if f" {alias} " in f" {norm} ":
                return AnchorClass(family, tier, category, "whitelist")
    best: tuple[float, tuple[str, AnchorTier, AnchorCategory] | None] = (0.0, None)
    for family, tier, category, aliases in _WHITELIST:
        for alias in aliases:
            if len(alias) < 8:  # short aliases are too ambiguous for fuzzy matching
                continue
            score = _fuzzy_score(alias, norm)
            if score > best[0]:
                best = (score, (family, tier, category))
    if best[1] is not None and best[0] >= fuzzy_threshold:
        family, tier, category = best[1]
        return AnchorClass(family, tier, category, "fuzzy")
    for pattern, category, tier in _KEYWORDS:
        if re.search(pattern, norm):
            return AnchorClass(f"UNLISTED::{norm}", tier, category, "keyword")
    return AnchorClass(f"UNLISTED::{norm}", AnchorTier.UNKNOWN, AnchorCategory.OTHER, "none")
