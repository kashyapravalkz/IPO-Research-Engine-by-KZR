"""Listing-day OPEN gain estimator (the GMP replacement number).

Method: k-nearest-neighbours over past Mainboard IPOs (2012 onwards) in log-subscription
space (QIB, NII, Retail; weights 1.5 / 1.0 / 0.7). The estimate is the median open gain of
the 25 most similar past IPOs; the range is their 10th-90th percentile. No GMP is used.

Accuracy is measured walk-forward: for every test year 2021-2026 the neighbours come only
from earlier years, and test inputs are QIB/NII x 0.80 to mimic numbers read at Day-3
15:15 IST (history holds end-of-day final numbers). Run:

    python -m ipo_engine.listing_gain --evaluate      # rewrites data/listing_gain_accuracy.json
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
HISTORY_CSV = ROOT / "data" / "listing_history_mainboard.csv"
ACCURACY_JSON = ROOT / "data" / "listing_gain_accuracy.json"

K = 25
SINCE_YEAR = 2012
WEIGHTS = np.array([1.5, 1.0, 0.7])  # QIB, NII, Retail
LIVE_VISIBILITY = 0.80  # 15:15 numbers are ~80% of end-of-day final QIB/NII

# post_apr2022_nii structural break (RBI Rs 1 cr NBFC cap + SEBI sNII/bNII lottery split, issues opening on or after
# 1 Apr 2022). Pro-rata-era NII multiples are not the same demand unit, so the kNN carries an explicit regime flag:
# neighbours from the same regime are preferred. Walk-forward 2021-2026: MAE 16.99 -> 16.56 points with weight 1.0.
# A fixed rescale of pre-2022 NII by 17/38 (SEBI Sep-2024 study averages) was also tested and was slightly worse (17.10).
REGIME_CUTOFF = pd.Timestamp("2022-04-15")  # listing-date proxy for "opened on or after 1 Apr 2022"
REGIME_WEIGHT = 1.0


# Action tiers for the estimated listing-day open gain (median of the 25 most similar past IPOs).
# (lower bound %, code, label). Checked top-down; boundaries are inclusive at the lower end.
# v1.3: AVOID is reserved for a near-zero or negative estimate (below +3%) or a hard veto. The 3-10% band
# is its own WATCH tier: in the walk-forward test it opened at or above issue 73% of the time (avg +5.4%)
# against 56% (avg +0.9%) below +3%.
NEAR_ZERO_PCT = 3.0
GAIN_TIERS: tuple[tuple[float, str, str], ...] = (
    (20.0, "STRONG_APPLY", "STRONG APPLY"),
    (10.0, "APPLY_GOOD", "APPLY / GOOD"),
    (NEAR_ZERO_PCT, "WATCH_MODERATE", "WATCH / MODERATE"),
    (float("-inf"), "AVOID", "AVOID"),
)
TIER_LABELS = {code: label for _lo, code, label in GAIN_TIERS} | {"PENDING": "PENDING"}


def gain_tier(median_pct: float) -> tuple[str, str]:
    """Map an estimated open gain (%) to (code, label)."""
    for lo, code, label in GAIN_TIERS:
        if median_pct >= lo:
            return code, label
    return GAIN_TIERS[-1][1], GAIN_TIERS[-1][2]  # pragma: no cover


# ---------------------------------------------------------------- Model A: pre-open and Day 1-2 estimate
# Not backtested: no day-by-day subscription history and no parsed historical RHPs exist in the dataset. Every
# open or upcoming IPO still gets an estimate, built from what is public at that moment:
#   1. BASE RATE  - recency-weighted listing gains of past Mainboard IPOs (half-life 24 months), p25-p75 range.
#   2. EARLY BIDS - past IPOs whose FINAL subscription was at least today's numbers (subscription only grows),
#      weighted by how plausible the remaining growth is (retail and NII growth priors by bidding progress; QIB
#      is left open because institutions bid on the last day). Multiples are first converted to Reg 6(1) quota
#      sizes (a Reg 6(2) retail tranche is 10%, not 35%).
#   3. RHP QUALITY - Stage-1 quality score (valuation, anchors, fundamentals, market) shifts the estimate by
#      (score - 60) x 0.5 points, scaled by how many company pillars are known, at half weight once bids exist.
#   4. ISSUE STRUCTURE - small blueprint adjustments from NSE's fresh/OFS split and size (mega-OFS -5, 100% OFS -2,
#      mostly fresh +2 points).
#   5. MARKET REGIME - multiplier from India VIX, Nifty 5-day move and the last-10-listings hit rate, matched to the
#      two worked examples in the research blueprint (calm market x1.06, FPI sell-off x0.69).
QUALITY_PIVOT = 60.0
QUALITY_SLOPE = 0.5
QUALITY_CAP = 15.0
TYPICAL_RECENT_N = 20
HALF_LIFE_MONTHS = 24.0
MIN_PROGRESS = 0.3            # before ~12:00 on Day 1 the numbers carry no information
EARLY_QIB_ANOMALY = 0.5       # ex-anchor QIB above this before the closing day is unusual
WEAK_DEMAND_FROM = 1.25       # near-zero early estimates count as AVOID only from late morning of Day 2
EARLY_PRIORS_JSON = ROOT / "data" / "early_growth_priors.json"
# [progress, expected final/now multiple, sd of log multiple]; progress 1 = end of Day 1, 2 = end of Day 2.
DEFAULT_GROWTH_PRIORS = {
    "retail": [[0.3, 20.0, 1.4], [1.0, 6.0, 1.0], [2.0, 3.0, 0.8], [3.0, 1.0, 0.3]],
    "nii": [[0.3, 40.0, 1.6], [1.0, 12.0, 1.2], [2.0, 5.0, 1.0], [3.0, 1.0, 0.4]],
}
ROUTE_SHARES = {"REG_6_1": {"qib": 0.50, "nii": 0.15, "retail": 0.35},
                "REG_6_2": {"qib": 0.75, "nii": 0.15, "retail": 0.10}}


def typical_gain(history: pd.DataFrame, before: object, n: int = TYPICAL_RECENT_N) -> float | None:
    """Typical listing-day open gain known before `before`: half the median of the last n Mainboard listings,
    half the long-run median since 2012."""
    prior = history[history["listing_date"] < pd.Timestamp(before)]
    if prior.empty:
        return None
    recent = float(prior["open_gain_pct"].tail(n).median())
    long_run = float(prior["open_gain_pct"].median())
    return round(0.5 * recent + 0.5 * long_run, 2)


def quality_shift(quality: float) -> float:
    return max(-QUALITY_CAP, min(QUALITY_CAP, (quality - QUALITY_PIVOT) * QUALITY_SLOPE))


def load_growth_priors(path: Path = EARLY_PRIORS_JSON) -> dict:
    """Fitted priors from tools/calibrate_early.py when at least 20 IPOs were logged, else the blueprint defaults."""
    try:
        blob = json.loads(Path(path).read_text(encoding="utf-8"))
        if int(blob.get("n_ipos", 0)) >= 20 and all(k in blob for k in ("retail", "nii")):
            return {"retail": blob["retail"], "nii": blob["nii"], "source": f"fitted on {blob['n_ipos']} logged IPOs"}
    except (OSError, ValueError, TypeError):
        pass
    return {**DEFAULT_GROWTH_PRIORS, "source": "blueprint defaults"}


def _prior_at(knots: list, progress: float) -> tuple[float, float]:
    p = min(max(progress, knots[0][0]), knots[-1][0])
    for (p0, m0, s0), (p1, m1, s1) in zip(knots, knots[1:]):
        if p0 <= p <= p1:
            t = 0.0 if p1 == p0 else (p - p0) / (p1 - p0)
            return math.exp((1 - t) * math.log(m0) + t * math.log(m1)), (1 - t) * s0 + t * s1
    return knots[-1][1], knots[-1][2]  # pragma: no cover


def recency_weights(dates: pd.Series, as_of: object, half_life_months: float = HALF_LIFE_MONTHS) -> np.ndarray:
    age = (pd.Timestamp(as_of) - pd.to_datetime(dates)).dt.days.to_numpy(float) / 30.44
    return np.power(0.5, np.maximum(age, 0.0) / half_life_months)


def weighted_quantiles(values: np.ndarray, weights: np.ndarray, qs: tuple[float, ...]) -> list[float]:
    o = np.argsort(values, kind="stable")
    v, w = np.asarray(values, float)[o], np.asarray(weights, float)[o]
    c = (np.cumsum(w) - 0.5 * w) / w.sum()
    return [float(np.interp(q, c, v)) for q in qs]


def _summary(y: np.ndarray, w: np.ndarray) -> dict:
    p25, p50, p75 = weighted_quantiles(y, w, (0.25, 0.5, 0.75))
    return {"median_pct": p50, "low_pct": p25, "high_pct": p75,
            "share_opened_at_or_above_issue": float((w * (y >= 0)).sum() / w.sum()),
            "n_eff": float(w.sum() ** 2 / (w ** 2).sum())}


def base_rate(history: pd.DataFrame, as_of: object) -> dict | None:
    h = history[history["listing_date"] < pd.Timestamp(as_of)]
    if len(h) < 20:
        return None
    return _summary(h["open_gain_pct"].to_numpy(float), recency_weights(h["listing_date"], as_of))


def to_reg61(qib: float | None, nii: float | None, retail: float | None, route: str | None) -> tuple:
    """Convert multiples to Reg 6(1) quota sizes so 3x on a 10% retail tranche is not read as 3x on 35%."""
    sh, base = ROUTE_SHARES.get(route or "REG_6_1", ROUTE_SHARES["REG_6_1"]), ROUTE_SHARES["REG_6_1"]
    f = lambda x, k: None if x is None else x * sh[k] / base[k]  # noqa: E731
    return f(qib, "qib"), f(nii, "nii"), f(retail, "retail")


def bids_estimate(history: pd.DataFrame, as_of: object, qib: float | None, nii: float | None, retail: float | None,
                  progress: float, route: str | None = None, priors: dict | None = None) -> dict | None:
    """Day 1-2 read: outcomes of past IPOs whose final numbers are consistent with today's partial numbers."""
    if progress < MIN_PROGRESS or (qib is None and nii is None and retail is None):
        return None
    priors = priors or load_growth_priors()
    q, n, r = to_reg61(qib, nii, retail, route)
    h = history[history["listing_date"] < pd.Timestamp(as_of)]
    y = h["open_gain_pct"].to_numpy(float)
    ok = np.ones(len(h), dtype=bool)
    for col, now in (("qib_x", q), ("nii_x", n), ("retail_x", r)):
        if now:
            ok &= h[col].to_numpy(float) >= now
    base_w = recency_weights(h["listing_date"], as_of) * ok
    for widen in (1.0, 2.0, 4.0):
        w = base_w.copy()
        for col, now in (("retail", r), ("nii", n)):
            if now is not None and now >= 0.01:
                mult, sd = _prior_at(priors[col], progress)
                z = (np.log(np.maximum(h[col + "_x"].to_numpy(float), 1e-6) / now) - math.log(mult)) / (sd * widen)
                w = w * np.exp(-0.5 * z * z)
        if w.sum() > 0 and w.sum() ** 2 / (w ** 2).sum() >= 10:
            out = _summary(y[w > 0], w[w > 0])
            out.update(method="conditional", widened=widen, priors=priors.get("source"))
            return out
    # numbers beyond anything in history: fall back to the nearest neighbours on today's numbers (a floor)
    e = ListingGainEstimator(h).estimate(q or 0.0, n or 0.0, r or 0.0)
    return {"median_pct": e.median_pct, "low_pct": e.p25_pct, "high_pct": e.p75_pct,
            "share_opened_at_or_above_issue": e.share_opened_at_or_above_issue, "n_eff": float(e.n_neighbours),
            "method": "nearest_floor", "widened": None, "priors": priors.get("source")}


def macro_multiplier(india_vix: float | None, nifty_5d_pct: float | None, hit_rate: float | None) -> float | None:
    """Market-regime damping for early estimates. Missing inputs count as neutral; None when all are missing."""
    # out-of-range inputs (a corrupted prior, a mis-read field) count as missing, never as a huge move
    india_vix = india_vix if india_vix is not None and 5.0 <= india_vix <= 90.0 else None
    nifty_5d_pct = nifty_5d_pct if nifty_5d_pct is not None and -25.0 <= nifty_5d_pct <= 25.0 else None
    hit_rate = hit_rate if hit_rate is not None and 0.0 <= hit_rate <= 1.0 else None
    if india_vix is None and nifty_5d_pct is None and hit_rate is None:
        return None
    m = 1.0
    if hit_rate is not None:
        m += 0.4 * (hit_rate - 0.70)
    if india_vix is not None:
        m -= 0.025 * (india_vix - 15.0)
    if nifty_5d_pct is not None:
        m += 0.015 * nifty_5d_pct
    return round(min(1.06, max(0.60, m)), 3)


def structure_adjustment(size_cr: float | None, fresh_cr: float | None, ofs_cr: float | None) -> tuple[float, list[str]]:
    """Small blueprint adjustments from the public issue structure (NSE issue-size text)."""
    if fresh_cr is None or ofs_cr is None or fresh_cr + ofs_cr <= 0:
        return 0.0, []
    ofs_share = ofs_cr / (fresh_cr + ofs_cr)
    size = size_cr if size_cr is not None else fresh_cr + ofs_cr
    if size > 5000 and ofs_share > 0.75:
        return -5.0, [f"mega issue (Rs {size:,.0f} cr) that is {ofs_share:.0%} offer for sale"]
    if ofs_share >= 0.999:
        return -2.0, ["100% offer for sale: no fresh capital for the company"]
    if ofs_share <= 0.25:
        return 2.0, [f"mostly fresh capital ({1 - ofs_share:.0%} fresh issue)"]
    return 0.0, []


def model_a_estimate(history: pd.DataFrame, as_of: object, *, qib: float | None = None, nii: float | None = None,
                     retail: float | None = None, progress: float = 0.0, route: str | None = None,
                     quality: float | None = None, quality_pillars: int = 0, size_cr: float | None = None,
                     fresh_cr: float | None = None, ofs_cr: float | None = None, india_vix: float | None = None,
                     nifty_5d_pct: float | None = None, hit_rate: float | None = None) -> dict | None:
    """Pre-open / Day 1-2 listing-gain estimate (median and likely p25-p75 range, %). Always returns a value once
    20+ past listings exist. Labelled 'early': it is replaced by the tested Day-3 estimate on the closing day."""
    base = base_rate(history, as_of)
    if base is None:
        return None
    bids = bids_estimate(history, as_of, qib, nii, retail, progress, route)
    core = bids or base
    basis = "EARLY_BIDS" if bids else "BASE_RATE"
    med, lo, hi = core["median_pct"], core["low_pct"], core["high_pct"]
    comp = {"base_rate_pct": round(base["median_pct"], 2), "bids_pct": round(bids["median_pct"], 2) if bids else None,
            "quality": quality, "quality_shift_pct": 0.0, "structure_pct": 0.0, "macro_multiplier": None,
            "progress": round(progress, 2), "method": bids.get("method") if bids else "base_rate"}
    if quality is not None and quality_pillars > 0:
        qs = quality_shift(quality) * min(quality_pillars, 3) / 3 * (0.5 if bids else 1.0)
        med, lo, hi = med + qs, lo + qs, hi + qs
        comp["quality_shift_pct"] = round(qs, 2)
        if not bids:
            basis = "RHP_QUALITY"
    sp, notes = structure_adjustment(size_cr, fresh_cr, ofs_cr)
    med, lo, hi = med + sp, lo + sp, hi + sp
    comp["structure_pct"], comp["structure_notes"] = sp, notes
    mm = macro_multiplier(india_vix, nifty_5d_pct, hit_rate)
    if mm is not None:
        f = lambda g: g * mm if g > 0 else g / mm  # noqa: E731
        med, lo, hi = f(med), f(lo), f(hi)
        comp["macro_multiplier"] = mm
    q61 = to_reg61(qib, None, None, route)[0]
    flags = []
    if q61 is not None and q61 >= EARLY_QIB_ANOMALY and progress < 3:
        flags.append("EARLY_QIB_STRONG" if q61 >= 1.0 else "EARLY_QIB")
    if bids and progress >= WEAK_DEMAND_FROM and med < NEAR_ZERO_PCT:
        flags.append("WEAK_EARLY_DEMAND")
    return {"median_pct": round(med, 2), "low_pct": round(min(lo, med), 2), "high_pct": round(max(hi, med), 2),
            "basis": basis, "validated": False, "flags": flags, "components": comp,
            "share_opened_at_or_above_issue": round(core["share_opened_at_or_above_issue"], 3),
            "n_neighbours": int(round(core["n_eff"])), "quality": quality}


def listing_outlook(price: float | None, lot_size: int | None, median_pct: float | None,
                    low_pct: float | None = None, high_pct: float | None = None) -> dict:
    """Estimated listing price and profit per lot from a gain estimate (upper band price; no GMP)."""
    out = {"issue_price": price, "lot_size": lot_size, "lot_value": price * lot_size if price and lot_size else None,
           "est_listing_price": None, "est_listing_low": None, "est_listing_high": None,
           "profit_per_lot": None, "profit_low": None, "profit_high": None}
    if not price or median_pct is None:
        return out
    px = lambda g: round(price * (1 + g / 100.0), 2)  # noqa: E731
    out.update(est_listing_price=px(median_pct),
               est_listing_low=px(low_pct) if low_pct is not None else None,
               est_listing_high=px(high_pct) if high_pct is not None else None)
    if lot_size:
        pl = lambda g: round(price * lot_size * g / 100.0)  # noqa: E731
        out.update(profit_per_lot=pl(median_pct), profit_low=pl(low_pct) if low_pct is not None else None,
                   profit_high=pl(high_pct) if high_pct is not None else None)
    return out


@dataclass(frozen=True)
class GainEstimate:
    median_pct: float
    p10_pct: float
    p25_pct: float
    p75_pct: float
    p90_pct: float
    share_opened_at_or_above_issue: float
    n_neighbours: int
    neighbours: list[dict]

    def to_dict(self) -> dict:
        return {
            "median_pct": round(self.median_pct, 2), "p10_pct": round(self.p10_pct, 2),
            "p25_pct": round(self.p25_pct, 2), "p75_pct": round(self.p75_pct, 2), "p90_pct": round(self.p90_pct, 2),
            "share_opened_at_or_above_issue": round(self.share_opened_at_or_above_issue, 3),
            "n_neighbours": self.n_neighbours, "neighbours": self.neighbours,
        }


def _features(qib: np.ndarray, nii: np.ndarray, retail: np.ndarray, post_regime: np.ndarray | None = None) -> np.ndarray:
    x = np.column_stack([np.log1p(qib), np.log1p(nii), np.log1p(retail)]) * WEIGHTS
    if post_regime is None:
        post_regime = np.ones(len(x))
    return np.column_stack([x, np.asarray(post_regime, dtype=float) * REGIME_WEIGHT])


def post_apr2022_nii(listing_dates: pd.Series) -> np.ndarray:
    """1.0 for issues under the lottery-based NII regime, 0.0 for the pro-rata era."""
    return (pd.to_datetime(listing_dates) >= REGIME_CUTOFF).to_numpy(dtype=float)


def load_history(path: Path = HISTORY_CSV) -> pd.DataFrame:
    df = pd.read_csv(path, parse_dates=["listing_date"])
    df = df.dropna(subset=["qib_x", "nii_x", "retail_x", "open_gain_pct"])
    df = df[df["listing_date"].dt.year >= SINCE_YEAR].copy()
    # REITs / InvITs have no retail category (0x) and are not company IPOs
    df = df[(df["retail_x"] > 0) & ~df["company"].astype(str).str.contains(r"\bREIT\b|InvIT|\bTrust\b", case=False, regex=True)]
    return df.sort_values("listing_date").reset_index(drop=True)


class ListingGainEstimator:
    def __init__(self, history: pd.DataFrame | None = None, k: int = K):
        self.history = load_history() if history is None else history.reset_index(drop=True)
        self.k = k
        h = self.history
        self._x = _features(h["qib_x"].to_numpy(float), h["nii_x"].to_numpy(float), h["retail_x"].to_numpy(float),
                            post_apr2022_nii(h["listing_date"]))
        self._y = h["open_gain_pct"].to_numpy(float)

    def estimate(self, qib_x: float, nii_x: float, retail_x: float, final_numbers: bool = False,
                 post_regime: bool = True) -> GainEstimate:
        """Inputs are category multiples. Pass final_numbers=True for end-of-day (post-close) figures.
        post_regime=False only for back-testing issues from the pro-rata NII era."""
        if min(qib_x, nii_x, retail_x) < 0:
            raise ValueError("subscription multiples cannot be negative")
        scale = LIVE_VISIBILITY if final_numbers else 1.0
        q = _features(np.array([qib_x * scale]), np.array([nii_x * scale]), np.array([retail_x]),
                      np.array([1.0 if post_regime else 0.0]))[0]
        dist = np.sqrt(((self._x - q) ** 2).sum(axis=1))
        idx = np.argsort(dist, kind="stable")[: self.k]
        g = self._y[idx]
        rows = self.history.iloc[idx]
        neighbours = [
            {"company": str(r.company), "year": int(r.listing_date.year), "qib_x": float(r.qib_x),
             "nii_x": float(r.nii_x), "retail_x": float(r.retail_x), "open_gain_pct": float(r.open_gain_pct)}
            for r in rows.head(8).itertuples()
        ]
        return GainEstimate(
            median_pct=float(np.median(g)), p10_pct=float(np.percentile(g, 10)), p25_pct=float(np.percentile(g, 25)),
            p75_pct=float(np.percentile(g, 75)), p90_pct=float(np.percentile(g, 90)),
            share_opened_at_or_above_issue=float((g >= 0).mean()), n_neighbours=len(g), neighbours=neighbours,
        )


def _wilson(k: int, n: int, z: float = 1.959963984540054) -> tuple[float, float]:
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (max(0.0, c - half), min(1.0, c + half))


def walk_forward_evaluation(history: pd.DataFrame | None = None, test_years: range = range(2021, 2027)) -> dict:
    """Out-of-sample accuracy: each test year sees only earlier years."""
    h = load_history() if history is None else history
    years = h["listing_date"].dt.year
    rows = []
    for y in test_years:
        train, test = h[years < y], h[years == y]
        if len(train) < K or test.empty:
            continue
        est = ListingGainEstimator(train)
        for r in test.itertuples():
            e = est.estimate(r.qib_x * LIVE_VISIBILITY, r.nii_x * LIVE_VISIBILITY, r.retail_x,
                             post_regime=bool(r.listing_date >= REGIME_CUTOFF))
            rows.append({"year": y, "actual": r.open_gain_pct, "median": e.median_pct, "p10": e.p10_pct, "p90": e.p90_pct,
                         "p25": e.p25_pct, "p75": e.p75_pct, "base": float(train["open_gain_pct"].median())})
    r = pd.DataFrame(rows)
    buckets = []
    for label, lo, hi in (("estimate >= +20%", 20, 1e9), ("+10% to +20%", 10, 20), ("0% to +10%", 0, 10), ("below 0%", -1e9, 0)):
        s = r[(r["median"] >= lo) & (r["median"] < hi)]
        k = int((s["actual"] >= 0).sum())
        lo_ci, hi_ci = _wilson(k, len(s))
        buckets.append({"bucket": label, "n": len(s), "opened_at_or_above_issue": k,
                        "share": round(k / len(s), 3) if len(s) else None,
                        "wilson95": [round(lo_ci, 3), round(hi_ci, 3)] if len(s) else None,
                        "mean_actual_pct": round(float(s["actual"].mean()), 1) if len(s) else None})
    tiers = []
    bounds = [t[0] for t in GAIN_TIERS]
    for i, (lo, code, label) in enumerate(GAIN_TIERS):
        hi = bounds[i - 1] if i > 0 else float("inf")
        s = r[(r["median"] >= lo) & (r["median"] < hi)]
        k = int((s["actual"] >= 0).sum())
        lo_ci, hi_ci = _wilson(k, len(s))
        tiers.append({"code": code, "label": label, "from_pct": None if lo == float("-inf") else lo,
                      "to_pct": None if hi == float("inf") else hi, "n": len(s), "opened_at_or_above_issue": k,
                      "share": round(k / len(s), 3) if len(s) else None,
                      "wilson95": [round(lo_ci, 3), round(hi_ci, 3)] if len(s) else None,
                      "avg_actual_pct": round(float(s["actual"].mean()), 1) if len(s) else None,
                      "median_actual_pct": round(float(s["actual"].median()), 1) if len(s) else None,
                      "worst_actual_pct": round(float(s["actual"].min()), 1) if len(s) else None,
                      "share_gained_10pct_plus": round(float((s["actual"] >= 10).mean()), 3) if len(s) else None,
                      "share_lost_5pct_plus": round(float((s["actual"] <= -5).mean()), 3) if len(s) else None})
    return {
        "tiers": tiers,
        "method": (f"kNN k={K}, since {SINCE_YEAR}, weights QIB/NII/Retail = {WEIGHTS.tolist()}, post_apr2022_nii regime flag "
                   f"weight {REGIME_WEIGHT}, test QIB/NII x {LIVE_VISIBILITY}"),
        "test_period": f"{min(test_years)}-{max(test_years)} (walk-forward, yearly refit)",
        "n_test": int(len(r)),
        "mae_pct_points": round(float((r["actual"] - r["median"]).abs().mean()), 1),
        "mae_naive_median_pct_points": round(float((r["actual"] - r["base"]).abs().mean()), 1),
        "share_inside_p10_p90": round(float(((r["actual"] >= r["p10"]) & (r["actual"] <= r["p90"])).mean()), 3),
        "share_inside_p25_p75": round(float(((r["actual"] >= r["p25"]) & (r["actual"] <= r["p75"])).mean()), 3),
        "spearman": round(float(r[["actual", "median"]].corr("spearman").iloc[0, 1]), 3),
        "base_rate_opened_at_or_above_issue": round(float((r["actual"] >= 0).mean()), 3),
        "buckets": buckets,
        "per_year_mae": {int(y): round(float((g["actual"] - g["median"]).abs().mean()), 1) for y, g in r.groupby("year")},
        "near_zero_pct": NEAR_ZERO_PCT,
        "feature_tests": FEATURE_TESTS,
        "early_estimate_note": ("Pre-open and Day 1-2 estimates are not backtested: no day-by-day subscription history and "
                                "no historical RHP data exist in the dataset. They are labelled 'early' in the app."),
        "data_note": "History: amansingh2116/ipo_analysis (Mainboard list, capitalmarket scrape, to May 2026) with "
                     "bebhuvan/ipo-performance-verification bhavcopy opens replacing list prices where matched (2020+).",
    }


# Recorded once (18 Dec 2026) with the same walk-forward split; kept so the app can show why the estimate uses
# subscription only. Re-run the experiment before changing these numbers.
FEATURE_TESTS = {
    "subscription_knn_mae": 17.0,
    "plus_market_heat_mae": 16.8,
    "plus_log_issue_size_mae": 16.8,
    "gradient_boosting_6_features_mae": 17.3,
    "post_apr2022_nii": {"regime_flag_weight_1_mae": 16.56, "regime_flag_weight_2_mae": 16.43,
                         "fixed_rescale_17_over_38_mae": 17.10, "quantile_mapping_mae": 17.63,
                         "chosen": "regime flag, weight 1.0 (weight 2.0 blurred the AVOID/WATCH separation)"},
    "pre_open_heat_and_size_only": {"mae": 22.3, "spearman": 0.003},
    "conclusion": ("Market mood (median of the last 15 listings), issue size and issue price add nothing measurable on top of "
                   "QIB/NII/retail subscription, and alone they do not predict the listing gain. Valuation and anchor data "
                   "could, but need parsed historical RHPs to test."),
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--evaluate", action="store_true")
    ap.add_argument("--qib", type=float)
    ap.add_argument("--nii", type=float)
    ap.add_argument("--retail", type=float)
    args = ap.parse_args()
    if args.evaluate:
        acc = walk_forward_evaluation()
        ACCURACY_JSON.write_text(json.dumps(acc, indent=2))
        print(json.dumps(acc, indent=2))
    elif args.qib is not None:
        print(json.dumps(ListingGainEstimator().estimate(args.qib, args.nii or 0, args.retail or 0).to_dict(), indent=2))
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
