"""Expanding-window walk-forward backtester for the Mainboard Model Research Score (v1.0).

What it does
------------
1. Loads one or more historical IPO CSVs, maps their headers onto a canonical schema
   (aliases for bebhuvan/ipo-performance-verification, ipoagent.kredfit.com and common
   Kaggle layouts; override with --column-map), DROPS any GMP/kostak/sauda column on
   read, and keeps MAINBOARD rows only.
2. Builds engine inputs ONLY from an allow-listed, pre-close feature frame. A
   programmatic leakage guard aborts if a label or post-listing column reaches feature
   construction, if macro data is dated on/after the decision day, or if the trailing
   hit-rate peeks at an IPO that had not listed yet.
3. Applies a Day-3 visibility haircut (default 0.80x) to historical FINAL QIB/NII
   multiples to mimic the 15:15 IST decision snapshot.
4. Runs expanding-window walk-forward folds (train 2021..Y-1 -> test Y, Y = 2022..2026).
   The locked thresholds are never re-tuned; the train window is used only to report a
   diagnostic t* (lowest score whose Wilson-95% lower precision bound >= 0.85).
5. Reports confusion matrices, precision with Wilson 95% CI, FPR (FP/(FP+TN)) and loss
   rate (FP/(TP+FP)), worst single loss, veto save rates, pillar ablation, haircut
   sensitivity and allotment-adjusted expected value per retail application,
   with P(allot) = min(1, 1/retail_x).

Label: positive = listing-day OPEN >= issue price (locked). Close basis and a +1.5%
friction-adjusted open are reported as secondary labels.

Usage
-----
    python backtest.py baseline --data outcomes.csv
    python backtest.py run --data features.csv [--outcomes outcomes.csv] \
        [--index nifty50=nifty.csv --index vix=vix.csv --index midcap150=mid.csv] \
        [--haircut 0.80] [--out reports/]
    python backtest.py run --inputs-jsonl backfill.jsonl --outcomes outcomes.csv ...
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import warnings
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ipo_engine.haircut import ROUTE_BOOK_WEIGHTS, apply_visibility_haircut
from ipo_engine.config import BACKTEST_CONFIG, MODEL_VERSION, PILLAR_ORDER, EngineConfig
from ipo_engine.models import (
    IST,
    EngineInput,
    IssueInfo,
    MacroSnapshot,
    Mode,
    Route,
    SectorClass,
    SnapshotType,
    SubscriptionSnapshot,
    SubscriptionSource,
    Verdict,
)
from ipo_engine.scoring_engine import score_ipo

Z95 = 1.959963984540054

# ============================================================================ schema

CANONICAL_COLUMNS = (
    "ipo_id", "company", "symbol", "isin", "segment", "route", "sector", "sector_class",
    "open_date", "close_date", "listing_date", "issue_price", "issue_size_cr", "fresh_cr", "ofs_cr", "lot_size",
    "qib_x", "nii_x", "bnii_x", "snii_x", "retail_x", "total_x",
    "listing_open", "listing_close", "listing_gain_open_pct", "listing_gain_close_pct", "listing_gain_ambiguous_pct",
)

# Normalised header -> canonical. bebhuvan + kredfit headers were verified (Dec 2026);
# Kaggle variants are best-effort; pass --column-map for anything else.
ALIASES: dict[str, str] = {
    # identity
    "issue_id": "ipo_id", "ipo_id": "ipo_id",
    "company": "company", "company_name": "company", "issue_name": "company", "ipo_name": "company",
    "iponame": "company", "issuer_company": "company", "name": "company", "ipo": "company",
    "symbol": "symbol", "nse_symbol": "symbol", "ticker": "symbol", "isin": "isin",
    "board": "segment", "board_type": "segment", "segment": "segment", "ipo_type": "segment", "exchange_board": "segment",
    "route": "route", "icdr_route": "route", "sector": "sector", "industry": "sector", "sector_class": "sector_class",
    # dates
    "offer_open_date": "open_date", "open_date": "open_date", "issue_open_date": "open_date", "ipo_open_date": "open_date",
    "offer_close_date": "close_date", "close_date": "close_date", "issue_close_date": "close_date", "ipo_close_date": "close_date",
    "listing_date": "listing_date", "date_of_listing": "listing_date", "list_date": "listing_date", "date": "listing_date",
    # issue
    "issue_price": "issue_price", "issue_price_inr": "issue_price", "offer_price": "issue_price",
    "issue_price_rs": "issue_price", "final_issue_price": "issue_price",
    "issue_size_cr": "issue_size_cr", "issue_size": "issue_size_cr", "issue_size_crores": "issue_size_cr",
    "issue_size_rs_cr": "issue_size_cr", "issue_size_in_crores": "issue_size_cr", "size_cr": "issue_size_cr",
    "fresh_cr": "fresh_cr", "fresh_issue_cr": "fresh_cr", "fresh_issue": "fresh_cr",
    "ofs_cr": "ofs_cr", "offer_for_sale_cr": "ofs_cr", "ofs": "ofs_cr",
    "lot_size": "lot_size", "market_lot": "lot_size", "min_lot": "lot_size",
    # subscription (final, times)
    "qib": "qib_x", "qib_x": "qib_x", "subscription_qib": "qib_x", "qib_times": "qib_x", "qib_ex_anchor": "qib_x",
    "nii": "nii_x", "hni": "nii_x", "nii_x": "nii_x", "subscription_hni": "nii_x", "subscription_nii": "nii_x", "hni_x": "nii_x",
    "bnii": "bnii_x", "bhni": "bnii_x", "big_nii": "bnii_x", "bnii_x": "bnii_x", "nii_above_10l": "bnii_x",
    "snii": "snii_x", "shni": "snii_x", "small_nii": "snii_x", "snii_x": "snii_x", "nii_2_10l": "snii_x",
    "retail": "retail_x", "rii": "retail_x", "retail_x": "retail_x", "subscription_rii": "retail_x", "rii_x": "retail_x",
    "total": "total_x", "total_x": "total_x", "subscription_total": "total_x", "subscription_times": "total_x",
    "overall_subscription": "total_x", "total_subscription": "total_x",
    # labels (post-close; NEVER features)
    "listing_open": "listing_open", "listing_open_inr": "listing_open", "list_price": "listing_open",
    "listing_price": "listing_open", "listing_price_inr": "listing_open", "listing_day_open": "listing_open",
    "listing_close": "listing_close", "listing_close_inr": "listing_close", "listing_day_close": "listing_close",
    "return_pct": "listing_gain_close_pct",
    "listing_gain": "listing_gain_ambiguous_pct", "listing_gains": "listing_gain_ambiguous_pct",
    "listing_gains_percent": "listing_gain_ambiguous_pct", "listing_gain_pct": "listing_gain_ambiguous_pct",
    "listing_gains_pct": "listing_gain_ambiguous_pct",
}

LABEL_COLUMNS = frozenset({
    "listing_open", "listing_close", "listing_gain_open_pct", "listing_gain_close_pct", "listing_gain_ambiguous_pct",
})
ALLOWED_FEATURE_COLUMNS = frozenset({
    "ipo_id", "company", "symbol", "isin", "segment", "route", "sector", "sector_class",
    "open_date", "close_date", "listing_date",  # listing_date: scheduled (T+3), used for ordering only
    "issue_price", "issue_size_cr", "fresh_cr", "ofs_cr", "lot_size",
    "qib_x", "nii_x", "bnii_x", "snii_x", "retail_x", "total_x",
})
GMP_PATTERN = re.compile(r"gmp|grey|gray|kostak|sauda", re.IGNORECASE)
POST_LISTING_PATTERN = re.compile(
    r"(listing_(open|close|high|low|gain|price|return)|list_price|gain|return|cmp|current|day_?1|post_listing|_bps$"
    r"|(^|_)(high|low|ltp|close_price|open_price)(_|$))"
)

class LeakageError(RuntimeError):
    """Raised when post-close information could reach feature construction."""


def norm_header(h: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", str(h).strip().lower())).strip("_")


def norm_company(name: Any) -> str:
    s = str(name or "").lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\b(limited|ltd|pvt|private|the|co|company|inc)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_dates(series: pd.Series) -> pd.Series:
    """ISO strings parsed strictly as Y-M-D; everything else day-first (Indian convention)."""
    s = series.astype("string").str.strip()
    iso = s.str.match(r"^\d{4}-\d{2}-\d{2}")
    out = pd.Series(pd.NaT, index=s.index, dtype="datetime64[ns]")
    if iso.any():
        out[iso] = pd.to_datetime(s[iso].str.slice(0, 10), format="%Y-%m-%d", errors="coerce")
    rest = ~iso & s.notna()
    if rest.any():
        out[rest] = pd.to_datetime(s[rest], dayfirst=True, format="mixed", errors="coerce")
    return out


def normalise_segment(raw: Any, symbol_series: Any = None) -> str:
    text = str(raw or "").strip().lower()
    if any(k in text for k in ("sme", "emerge")):
        return "SME"
    if "main" in text:
        return "MAINBOARD"
    series = str(symbol_series or "").strip().upper()
    if series in {"SM", "ST", "SZ", "MT", "TS"}:  # NSE SME series / BSE SME groups
        return "SME"
    return "UNKNOWN"


# ============================================================================ loading


@dataclass
class LoadReport:
    path: str
    rows_raw: int = 0
    mapped: dict[str, str] = field(default_factory=dict)
    unmapped: list[str] = field(default_factory=list)
    gmp_columns_dropped: list[str] = field(default_factory=list)
    post_listing_columns_quarantined: list[str] = field(default_factory=list)


def load_csv(path: str | Path, column_map: Mapping[str, str] | None = None) -> tuple[pd.DataFrame, LoadReport]:
    """Read a CSV, drop GMP columns immediately, map headers to canonical names."""
    raw = pd.read_csv(path, dtype=str, keep_default_na=True)
    rep = LoadReport(path=str(path), rows_raw=len(raw))
    user_map = {norm_header(k): v for k, v in (column_map or {}).items()}
    keep: dict[str, str] = {}
    series_col = None
    for col in raw.columns:
        n = norm_header(col)
        if GMP_PATTERN.search(n):
            rep.gmp_columns_dropped.append(col)  # compliance: never stored, never used
            continue
        if n in ("nse_series", "series"):
            series_col = col
        canon = user_map.get(n) or ALIASES.get(n)
        if canon and canon not in keep.values():
            keep[col] = canon
            rep.mapped[col] = canon
        else:
            rep.unmapped.append(col)
            if POST_LISTING_PATTERN.search(n):
                rep.post_listing_columns_quarantined.append(col)
    df = raw[list(keep)].rename(columns=keep).copy()
    if series_col is not None:
        df["_series"] = raw[series_col]
    for c in ("open_date", "close_date", "listing_date"):
        if c in df:
            df[c] = parse_dates(df[c])
    numeric = [c for c in df.columns if c.endswith(("_x", "_cr", "_pct")) or c in ("issue_price", "listing_open", "listing_close", "lot_size")]
    for c in numeric:
        df[c] = pd.to_numeric(df[c].astype("string").str.replace(",", "", regex=False).str.replace("x", "", regex=False), errors="coerce")
    if "segment" in df or "_series" in df:
        df["segment"] = [
            normalise_segment(seg, ser)
            for seg, ser in zip(df.get("segment", pd.Series([None] * len(df))), df.get("_series", pd.Series([None] * len(df))))
        ]
    df = df.drop(columns=["_series"], errors="ignore")
    df["_source"] = Path(path).name
    return df, rep


def merge_outcomes(features: pd.DataFrame, outcomes: pd.DataFrame, window_days: int = 10) -> tuple[pd.DataFrame, dict[str, int]]:
    """Attach verified labels (and dates) to feature rows by company name + listing date."""
    out = outcomes.copy()
    out["_key"] = out["company"].map(norm_company)
    feats = features.copy()
    feats["_key"] = feats["company"].map(norm_company)
    by_key: dict[str, list[int]] = {}
    for i, k in zip(out.index, out["_key"]):
        by_key.setdefault(k, []).append(i)
    take_cols = [c for c in out.columns if c in LABEL_COLUMNS or c in ("issue_price", "segment", "close_date", "open_date", "listing_date", "symbol")]
    stats = Counter()
    matched_rows: list[dict[str, Any]] = []
    keys = list(by_key)
    for _, row in feats.iterrows():
        cands = by_key.get(row["_key"], [])
        how = "exact"
        if not cands:
            scored = []
            for k in keys:
                if not k or not row["_key"]:
                    continue
                sm = SequenceMatcher(None, row["_key"], k)
                if sm.real_quick_ratio() >= 0.92 and sm.quick_ratio() >= 0.92:
                    scored.append((sm.ratio(), k))
            best = max(scored, default=(0.0, ""))
            cands = by_key.get(best[1], []) if best[0] >= 0.92 else []
            how = "fuzzy"
        if pd.notna(row.get("listing_date")) and cands:
            cands = [i for i in cands if pd.notna(out.at[i, "listing_date"]) and abs((out.at[i, "listing_date"] - row["listing_date"]).days) <= window_days]
        if not cands:
            stats["unmatched"] += 1
            continue
        stats[f"matched_{how}"] += 1
        best_i = cands[0]
        merged = row.to_dict()
        for c in take_cols:
            val = out.at[best_i, c]
            if pd.notna(val):
                merged[c] = val  # verified outcome data takes precedence
        matched_rows.append(merged)
    result = pd.DataFrame(matched_rows).drop(columns=["_key"], errors="ignore")
    return result, dict(stats)


# ============================================================================ leakage guard


def assert_no_leakage(columns: Iterable[str]) -> None:
    """Abort if anything other than allow-listed pre-close features is present."""
    cols = list(columns)
    labels = [c for c in cols if c in LABEL_COLUMNS]
    if labels:
        raise LeakageError(f"label/post-close columns in feature frame: {labels}")
    unknown = [c for c in cols if c not in ALLOWED_FEATURE_COLUMNS]
    if unknown:
        raise LeakageError(f"non-allow-listed columns in feature frame: {unknown}")
    gmp = [c for c in cols if GMP_PATTERN.search(c)]
    if gmp:
        raise LeakageError(f"GMP-like columns in feature frame: {gmp}")


def _deep_keys(obj: Any) -> Iterable[str]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from _deep_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _deep_keys(v)


_ENGINE_KEY_DENYLIST = re.compile(r"^(listing_(open|close|gain.*)|list_price|cmp|current_gain.*|.*gmp.*|kostak.*|.*sauda.*)$")


def assert_engine_input_clean(inp: EngineInput) -> None:
    bad = sorted({k for k in _deep_keys(inp.model_dump(mode="json")) if _ENGINE_KEY_DENYLIST.match(k)})
    if bad:
        raise LeakageError(f"forbidden keys inside EngineInput: {bad}")
    if inp.subscription is not None and inp.subscription.captured_at > inp.decision_at:
        raise LeakageError("subscription snapshot is dated after the decision time")
    if inp.macro is not None and inp.macro.as_of >= inp.decision_at.date():
        raise LeakageError("macro snapshot is not strictly before the decision day")


def build_feature_frame(df: pd.DataFrame) -> pd.DataFrame:
    """The ONLY way features are produced: an allow-listed copy, verified by the guard."""
    feats = df[[c for c in df.columns if c in ALLOWED_FEATURE_COLUMNS]].copy()
    assert_no_leakage(feats.columns)
    return feats


def univariate_auc_probe(feats: pd.DataFrame, label: pd.Series, threshold: float = 0.97) -> list[str]:
    """Warn on features that separate the label almost perfectly (classic leakage smell)."""
    warnings_out = []
    y = label.astype(bool).to_numpy()
    if y.all() or (~y).all():
        return warnings_out
    for c in ("qib_x", "nii_x", "bnii_x", "snii_x", "retail_x", "total_x", "issue_size_cr", "issue_price"):
        if c not in feats:
            continue
        x = pd.to_numeric(feats[c], errors="coerce")
        mask = x.notna().to_numpy()
        if mask.sum() < 30:
            continue
        ranks = pd.Series(x[mask]).rank().to_numpy()
        yy = y[mask]
        n1, n0 = yy.sum(), (~yy).sum()
        if n1 == 0 or n0 == 0:
            continue
        auc = (ranks[yy].sum() - n1 * (n1 + 1) / 2) / (n1 * n0)
        if auc > threshold or auc < 1 - threshold:
            warnings_out.append(f"{c}: univariate AUC {auc:.3f} is suspiciously extreme; check for leakage")
    return warnings_out


# ============================================================================ features


def _present(v: Any) -> bool:
    return v is not None and not (isinstance(v, float) and math.isnan(v)) and str(v).strip() not in ("", "nan", "None")


def _num(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else f


@dataclass
class IndexStore:
    """Daily index closes; every lookup uses only rows strictly before the decision day."""

    series: dict[str, pd.Series] = field(default_factory=dict)

    @classmethod
    def from_specs(cls, specs: list[str]) -> "IndexStore":
        store = cls()
        for spec in specs:
            name, _, path = spec.partition("=")
            df = pd.read_csv(path)
            df.columns = [norm_header(c) for c in df.columns]
            date_col = "date" if "date" in df else df.columns[0]
            val_col = "close" if "close" in df else [c for c in df.columns if c != date_col][0]
            s = pd.Series(pd.to_numeric(df[val_col], errors="coerce").to_numpy(), index=parse_dates(df[date_col])).dropna().sort_index()
            store.series[name.strip().lower()] = s[~s.index.isna()]
        return store

    def _before(self, name: str, day: date) -> pd.Series | None:
        s = self.series.get(name)
        if s is None:
            return None
        cut = s[s.index < pd.Timestamp(day)]
        if len(cut) and cut.index.max() >= pd.Timestamp(day):
            raise LeakageError(f"index {name} leaked data from {cut.index.max()} into decision {day}")
        return cut

    def macro_for(self, day: date, hit_rate: float | None, hit_n: int) -> MacroSnapshot | None:
        n50 = self._before("nifty50", day)
        vix = self._before("vix", day)
        mid = self._before("midcap150", day)
        if all(x is None or len(x) == 0 for x in (n50, vix, mid)) and hit_rate is None:
            return None
        as_of_candidates = [x.index.max().date() for x in (n50, vix, mid) if x is not None and len(x)]
        as_of = max(as_of_candidates) if as_of_candidates else (pd.Timestamp(day) - pd.tseries.offsets.BDay(1)).date()
        kw: dict[str, Any] = {"as_of": as_of, "trailing_hit_rate": hit_rate, "trailing_n": hit_n}
        if n50 is not None and len(n50) >= 6:
            kw["nifty_close"] = float(n50.iloc[-1])
            kw["nifty_5d_ret_pct"] = float(100 * (n50.iloc[-1] / n50.iloc[-6] - 1))
            if len(n50) >= 50:
                kw["nifty_dma50"] = float(n50.iloc[-50:].mean())
            if len(n50) >= 200:
                kw["nifty_dma200"] = float(n50.iloc[-200:].mean())
        if vix is not None and len(vix):
            kw["india_vix"] = float(vix.iloc[-1])
        if mid is not None and len(mid) >= 21:
            kw["midcap150_20d_ret_pct"] = float(100 * (mid.iloc[-1] / mid.iloc[-21] - 1))
        return MacroSnapshot(**kw)


def trailing_hit_rate(decision_day: date, history: pd.DataFrame, n: int = 10) -> tuple[float | None, int]:
    """Share of the last n Mainboard listings (listed strictly before decision day) that opened >= issue."""
    prior = history[history["listing_date"] < pd.Timestamp(decision_day)]
    if len(prior) and prior["listing_date"].max() >= pd.Timestamp(decision_day):
        raise LeakageError("trailing hit-rate used a listing on/after the decision day")
    prior = prior.tail(n)
    if len(prior) == 0:
        return None, 0
    return float(prior["label_open"].mean()), int(len(prior))


def make_engine_input(row: Mapping[str, Any], haircut: float, macro: MacroSnapshot | None) -> EngineInput | None:
    """Build a FINAL_D3_1515 EngineInput from ONE allow-listed feature row."""
    assert_no_leakage(row.keys())
    qib, total = _num(row.get("qib_x")), _num(row.get("total_x"))
    price = _num(row.get("issue_price"))
    close_d = row.get("close_date")
    if qib is None or price is None or price <= 0 or close_d is None or pd.isna(close_d):
        return None
    route = Route.REG_6_2 if str(row.get("route") or "").upper().replace(" ", "_") in ("REG_6_2", "6_2", "6(2)") else Route.REG_6_1
    nii, bnii, snii, retail = (_num(row.get(k)) for k in ("nii_x", "bnii_x", "snii_x", "retail_x"))
    if total is None:
        if nii is None or retail is None:
            return None
        wq, wn, wr = ROUTE_BOOK_WEIGHTS[route]
        total = wq * qib + wn * nii + wr * retail
    hc = apply_visibility_haircut(qib, nii, bnii, snii, retail, total, haircut, route)
    decision = datetime.combine(pd.Timestamp(close_d).date(), time(15, 15), tzinfo=IST)
    size, fresh, ofs = _num(row.get("issue_size_cr")), _num(row.get("fresh_cr")), _num(row.get("ofs_cr"))
    if size is not None and size <= 0:
        size = None
    if fresh is not None and ofs is not None and size is not None and abs(fresh + ofs - size) > 0.02 * size + 0.01:
        fresh = ofs = None  # unreconciled split in source data: ignore rather than guess
    sector_class = SectorClass.BFSI if str(row.get("sector_class") or "").upper() == "BFSI" else SectorClass.NON_FINANCIAL
    issue = IssueInfo(
        ipo_id=str(row["ipo_id"]) if _present(row.get("ipo_id")) else f"{norm_company(row.get('company'))}-{pd.Timestamp(close_d).date()}",
        company=str(row["company"]) if _present(row.get("company")) else "unknown",
        route=route, sector_class=sector_class, sector=row.get("sector") if isinstance(row.get("sector"), str) else None,
        cap_price=price, issue_size_cr=size, fresh_cr=fresh, ofs_cr=ofs, close_date=pd.Timestamp(close_d).date(),
    )
    sub = SubscriptionSnapshot(captured_at=decision, source=SubscriptionSource.HISTORICAL, **hc)
    inp = EngineInput(issue=issue, subscription=sub, macro=macro, snapshot_type=SnapshotType.FINAL_D3_1515, decision_at=decision)
    assert_engine_input_clean(inp)
    return inp


def haircut_engine_input(inp: EngineInput, haircut: float) -> EngineInput:
    """For Phase-2 JSONL backfills: haircut HISTORICAL subscription snapshots."""
    s = inp.subscription
    if s is None or s.source != SubscriptionSource.HISTORICAL or haircut == 1.0:
        return inp
    hc = apply_visibility_haircut(s.qib_x, s.nii_x, s.bnii_x, s.snii_x, s.retail_x, s.total_x, haircut, inp.issue.route)
    return inp.model_copy(update={"subscription": s.model_copy(update=hc)})


# ============================================================================ dataset


@dataclass
class Dataset:
    rows: pd.DataFrame  # one row per Mainboard IPO with labels + features
    reports: list[LoadReport]
    notes: list[str]
    counts: dict[str, int]


def prepare_dataset(paths: list[str], outcomes_path: str | None, column_map: Mapping[str, str] | None,
                    assume_mainboard: bool, assume_gain_basis: str | None) -> Dataset:
    frames, reports, notes = [], [], []
    counts: Counter[str] = Counter()
    for p in paths:
        df, rep = load_csv(p, column_map)
        frames.append(df)
        reports.append(rep)
    df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    counts["rows_loaded"] = len(df)
    if outcomes_path:
        out_df, rep = load_csv(outcomes_path, column_map)
        reports.append(rep)
        df, stats = merge_outcomes(df, out_df)
        counts.update({f"join_{k}": v for k, v in stats.items()})
    if "segment" not in df:
        if not assume_mainboard:
            raise SystemExit("No segment/board column found. Pass --assume-mainboard only if the file is Mainboard-only.")
        df["segment"] = "MAINBOARD"
        notes.append("No board column: all rows ASSUMED Mainboard (--assume-mainboard).")
    seg = df["segment"].fillna("UNKNOWN")
    if assume_mainboard:
        seg = seg.replace("UNKNOWN", "MAINBOARD")
    counts["sme_rows_dropped"] = int((seg == "SME").sum())
    counts["unknown_segment_dropped"] = int((seg == "UNKNOWN").sum())
    df = df[seg == "MAINBOARD"].copy()

    # labels (evaluation only)
    if "listing_open" not in df and "listing_gain_open_pct" not in df:
        if assume_gain_basis == "open" and "listing_gain_ambiguous_pct" in df:
            df["listing_gain_open_pct"] = df["listing_gain_ambiguous_pct"]
            notes.append("Ambiguous 'listing gain' column treated as OPEN basis (--assume-gain-basis open).")
        else:
            raise SystemExit("No listing-day OPEN price found. Supply --outcomes (e.g. bebhuvan verified CSV) "
                             "or --assume-gain-basis open if you are certain the gain column is open-based.")
    if "listing_open" in df:
        df["open_ret_pct"] = 100 * (df["listing_open"] / df["issue_price"] - 1)
    if "listing_gain_open_pct" in df:
        df["open_ret_pct"] = df.get("open_ret_pct", pd.Series(np.nan, index=df.index)).fillna(df["listing_gain_open_pct"])
    if "listing_close" in df:
        df["close_ret_pct"] = 100 * (df["listing_close"] / df["issue_price"] - 1)
    elif "listing_gain_close_pct" in df:
        df["close_ret_pct"] = df["listing_gain_close_pct"]
    else:
        df["close_ret_pct"] = np.nan
    before = len(df)
    df = df[df["open_ret_pct"].notna() & df["issue_price"].notna()].copy()
    counts["dropped_no_open_label"] = before - len(df)
    df["label_open"] = df["open_ret_pct"] >= -1e-9
    df["label_open_friction"] = df["open_ret_pct"] >= 1.5
    df["label_close"] = df["close_ret_pct"] >= -1e-9

    # decision date
    if "listing_date" not in df:
        df["listing_date"] = pd.NaT
    if "close_date" not in df:
        df["close_date"] = pd.NaT
    approx = df["close_date"].isna() & df["listing_date"].notna()
    if approx.any():
        df.loc[approx, "close_date"] = [
            pd.Timestamp(np.busday_offset(d.date(), -3, roll="backward")) for d in df.loc[approx, "listing_date"]
        ]
        notes.append(f"{int(approx.sum())} close dates approximated as listing_date - 3 business days (T+3).")
    df = df[df["close_date"].notna()].copy()
    df = df.sort_values(["close_date", "company"]).reset_index(drop=True)
    df["year"] = df["close_date"].dt.year
    counts["mainboard_rows_usable"] = len(df)
    counts["rows_missing_qib"] = int(df["qib_x"].isna().sum()) if "qib_x" in df else len(df)
    return Dataset(rows=df, reports=reports, notes=notes, counts=dict(counts))


# ============================================================================ scoring runs


@dataclass
class RunConfig:
    haircut: float = 0.80
    config: EngineConfig = BACKTEST_CONFIG
    label: str = "FULL"


def score_dataset(ds: Dataset, index: IndexStore, rc: RunConfig, jsonl_inputs: dict[str, EngineInput] | None = None) -> pd.DataFrame:
    rows = ds.rows
    feats = build_feature_frame(rows)  # guard: only allow-listed pre-close columns survive
    history = rows[["listing_date", "label_open"]].dropna().sort_values("listing_date")
    out: list[dict[str, Any]] = []
    for i in range(len(rows)):
        frow = feats.iloc[i].to_dict()
        day = pd.Timestamp(frow["close_date"]).date()
        hr, hn = trailing_hit_rate(day, history)
        if jsonl_inputs is not None:
            key = str(rows.iloc[i].get("ipo_id"))
            base = jsonl_inputs.get(key)
            inp = haircut_engine_input(base, rc.haircut) if base is not None else None
            if inp is not None:
                assert_engine_input_clean(inp)
        else:
            inp = make_engine_input(frow, rc.haircut, index.macro_for(day, hr, hn))
        if inp is None:
            continue
        res = {m: score_ipo(inp, m, rc.config) for m in Mode}
        lab = rows.iloc[i]
        for m, r in res.items():
            out.append({
                "variant": rc.label, "mode": m.value, "ipo_id": r.ipo_id, "company": r.company,
                "close_date": day, "year": int(lab["year"]), "score": r.total_score, "verdict": r.verdict.value,
                "apply": r.verdict == Verdict.HIGH_CONFIDENCE_APPLY, "vetoes": ",".join(v.code for v in r.vetoes),
                "gates": ",".join(r.gates_failed),
                "pillars_available": ",".join(n for n in PILLAR_ORDER if r.pillars[n].available),
                "qib_seen": r.pillars["subscription"].metrics.get("qib_x"),
                "label_open": bool(lab["label_open"]), "label_open_friction": bool(lab["label_open_friction"]),
                "label_close": bool(lab["label_close"]) if pd.notna(lab["close_ret_pct"]) else None,
                "open_ret_pct": float(lab["open_ret_pct"]),
                "close_ret_pct": None if pd.isna(lab["close_ret_pct"]) else float(lab["close_ret_pct"]),
                "retail_final_x": _num(lab.get("retail_x")), "lot_size": _num(lab.get("lot_size")),
                "issue_price": float(lab["issue_price"]), "sha256": r.sha256_hash,
            })
    return pd.DataFrame(out)


# ============================================================================ metrics


def wilson(k: int, n: int, z: float = Z95) -> tuple[float, float]:
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    den = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (max(0.0, centre - half), min(1.0, centre + half))


def classification(df: pd.DataFrame, label: str = "label_open", apply_col: str = "apply") -> dict[str, Any]:
    if df.empty:
        return {"n": 0}
    y, a = df[label].astype(bool), df[apply_col].astype(bool)
    tp, fp = int((a & y).sum()), int((a & ~y).sum())
    fn, tn = int((~a & y).sum()), int((~a & ~y).sum())
    n_apply = tp + fp
    lo, hi = wilson(tp, n_apply)
    apply_rets = df.loc[a, "open_ret_pct"]
    return {
        "n": len(df), "tp": tp, "fp": fp, "fn": fn, "tn": tn, "n_apply": n_apply,
        "coverage": n_apply / len(df),
        "precision": tp / n_apply if n_apply else float("nan"), "precision_ci_lo": lo, "precision_ci_hi": hi,
        "recall": tp / (tp + fn) if (tp + fn) else float("nan"),
        "fpr": fp / (fp + tn) if (fp + tn) else float("nan"),
        "loss_rate_among_apply": fp / n_apply if n_apply else float("nan"),
        "worst_loss_pct": float(apply_rets.min()) if n_apply else float("nan"),
        "mean_open_ret_apply_pct": float(apply_rets.mean()) if n_apply else float("nan"),
        "median_open_ret_apply_pct": float(apply_rets.median()) if n_apply else float("nan"),
        "base_rate": float(y.mean()),
    }


def threshold_star(train: pd.DataFrame, lo_target: float = 0.85, min_n: int = 10) -> float | None:
    """Lowest t in [60, 90] whose train APPLY set has Wilson lower bound >= target (diagnostic only)."""
    eligible = train[(train["vetoes"] == "") & (train["gates"] == "")]
    for t in range(60, 91):
        sel = eligible[eligible["score"] >= t]
        if len(sel) >= min_n and wilson(int(sel["label_open"].sum()), len(sel))[0] >= lo_target:
            return float(t)
    return None


def walk_forward(preds: pd.DataFrame, start_year: int, mode: str, locked_t: float) -> pd.DataFrame:
    p = preds[preds["mode"] == mode]
    years = sorted(y for y in p["year"].unique() if y > start_year)
    rows = []
    for y in years:
        train, test = p[(p["year"] >= start_year) & (p["year"] < y)], p[p["year"] == y]
        if test.empty:
            continue
        m = classification(test)
        t_star = threshold_star(train) if len(train) else None
        star_prec = float("nan")
        if t_star is not None:
            elig = test[(test["vetoes"] == "") & (test["gates"] == "") & (test["score"] >= t_star)]
            star_prec = float(elig["label_open"].mean()) if len(elig) else float("nan")
        rows.append({"test_year": y, "train_window": f"{start_year}-{y - 1}", "train_n": len(train), **m,
                     "t_star_train": t_star, "test_precision_at_t_star": star_prec, "locked_threshold": locked_t})
    return pd.DataFrame(rows)


def veto_audit(oos: pd.DataFrame, locked_t: float) -> pd.DataFrame:
    rows = []
    vetoed = oos[oos["vetoes"] != ""]
    rows.append({"veto": "ANY", "fired": len(vetoed), "losers_blocked": int((~vetoed["label_open"]).sum()),
                 "winners_killed": int(vetoed["label_open"].sum()), "decisive": None, "decisive_losers": None, "decisive_winners": None})
    codes = sorted({c for v in oos["vetoes"] for c in v.split(",") if c})
    for code in codes:
        fired = oos[oos["vetoes"].str.split(",").map(lambda xs: code in xs)]
        decisive = fired[(fired["vetoes"] == code) & (fired["gates"] == "") & (fired["score"] >= locked_t)]
        rows.append({"veto": code, "fired": len(fired), "losers_blocked": int((~fired["label_open"]).sum()),
                     "winners_killed": int(fired["label_open"].sum()), "decisive": len(decisive),
                     "decisive_losers": int((~decisive["label_open"]).sum()), "decisive_winners": int(decisive["label_open"].sum())})
    df = pd.DataFrame(rows)
    df["save_rate"] = df["losers_blocked"] / df["fired"].replace(0, np.nan)
    for c in ("decisive", "decisive_losers", "decisive_winners"):
        df[c] = df[c].map(lambda x: "-" if x is None or (isinstance(x, float) and math.isnan(x)) else str(int(x)))
    return df


def expected_value(df: pd.DataFrame, default_app_value: float, friction_pct: float) -> dict[str, Any]:
    """Allotment-adjusted EV per retail application, open basis."""
    if df.empty:
        return {"n": 0}
    retail = df["retail_final_x"].astype(float)
    p_allot = np.where(retail > 0, np.minimum(1.0, 1.0 / retail), np.nan)
    app_value = np.where(df["lot_size"].notna(), df["lot_size"].astype(float) * df["issue_price"], default_app_value)
    ret = (df["open_ret_pct"].astype(float) - friction_pct) / 100.0
    ev = p_allot * app_value * ret
    ok = ~np.isnan(ev)
    return {
        "n": int(len(df)), "n_with_retail": int(ok.sum()),
        "mean_p_allot": float(np.nanmean(p_allot)) if ok.any() else float("nan"),
        "mean_open_ret_pct": float(df["open_ret_pct"].mean()),
        "ev_per_application_inr": float(np.nanmean(ev)) if ok.any() else float("nan"),
        "total_ev_inr_one_app_each": float(np.nansum(ev)),
    }


# ============================================================================ report


def _fmt(x: Any, pct: bool = False, dp: int = 1) -> str:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "n/a"
    if pct:
        return f"{100 * x:.{dp}f}%"
    if isinstance(x, float):
        return f"{x:.{dp}f}"
    return str(x)


def md_table(df: pd.DataFrame) -> str:
    if df.empty:
        return "_(no rows)_\n"
    cols = list(df.columns)
    lines = ["| " + " | ".join(cols) + " |", "|" + "|".join("---" for _ in cols) + "|"]
    for _, r in df.iterrows():
        lines.append("| " + " | ".join(str(r[c]) for c in cols) + " |")
    return "\n".join(lines) + "\n"


def _metric_row(name: str, m: dict[str, Any]) -> dict[str, str]:
    if not m.get("n"):
        return {"variant": name, "n": "0"}
    return {
        "variant": name, "n": str(m["n"]), "apply": str(m["n_apply"]), "coverage": _fmt(m["coverage"], True),
        "precision": _fmt(m["precision"], True), "wilson95": f"{_fmt(m['precision_ci_lo'], True)}-{_fmt(m['precision_ci_hi'], True)}",
        "FPR": _fmt(m["fpr"], True), "loss_rate": _fmt(m["loss_rate_among_apply"], True),
        "worst_loss": _fmt(m["worst_loss_pct"]) + ("%" if m["n_apply"] else ""),
        "mean_open_apply": _fmt(m["mean_open_ret_apply_pct"]) + ("%" if m["n_apply"] else ""),
    }


ABLATIONS: list[tuple[str, dict[str, Any]]] = [
    ("FULL (locked)", {}),
    ("NO_VETOES", {"vetoes_enabled": False}),
    *[(f"minus_{p}", {"disabled_pillars": frozenset({p})}) for p in PILLAR_ORDER],
    ("SUB_ONLY", {"disabled_pillars": frozenset(set(PILLAR_ORDER) - {"subscription"}), "vetoes_enabled": False}),
    ("SUB+VAL", {"disabled_pillars": frozenset({"anchor", "fundamentals", "macro"}), "vetoes_enabled": False}),
    ("SUB+VAL+ANCHOR", {"disabled_pillars": frozenset({"fundamentals", "macro"}), "vetoes_enabled": False}),
    ("SUB+VAL+ANCHOR+FUND", {"disabled_pillars": frozenset({"macro"}), "vetoes_enabled": False}),
    ("ALL_PILLARS (no vetoes)", {"vetoes_enabled": False}),
]


def run_backtest(args: argparse.Namespace) -> int:
    column_map = json.loads(Path(args.column_map).read_text()) if args.column_map else None
    data_paths = list(args.data or [])
    if not data_paths and not args.inputs_jsonl:
        raise SystemExit("--data or --inputs-jsonl is required")
    if args.inputs_jsonl and not data_paths:
        data_paths = [args.outcomes]
        outcomes = None
    else:
        outcomes = args.outcomes
    ds = prepare_dataset(data_paths, outcomes, column_map, args.assume_mainboard, args.assume_gain_basis)
    jsonl = None
    if args.inputs_jsonl:
        jsonl = {}
        for line in Path(args.inputs_jsonl).read_text(encoding="utf-8").splitlines():
            if line.strip():
                inp = EngineInput.model_validate_json(line)
                jsonl[inp.issue.ipo_id] = inp
    index = IndexStore.from_specs(args.index or [])
    base_cfg = BACKTEST_CONFIG.model_copy(update={"apply_threshold": args.apply_threshold})
    locked_t = base_cfg.apply_threshold

    full = score_dataset(ds, index, RunConfig(args.haircut, base_cfg, "FULL"), jsonl)
    if full.empty:
        raise SystemExit("No scorable rows (need issue price, close/listing date and QIB multiple).")
    probe = univariate_auc_probe(build_feature_frame(ds.rows), ds.rows["label_open"])
    oos = full[full["year"] > args.start_year]

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    full.to_csv(out_dir / "predictions.csv", index=False)

    lines: list[str] = []
    w = lines.append
    w(f"# Walk-forward backtest - Mainboard Model Research Score ({MODEL_VERSION})\n")
    w(f"Generated {datetime.now(IST):%Y-%m-%d %H:%M IST}. Label: listing-day OPEN >= issue price. "
      f"Day-3 visibility haircut: {args.haircut:.2f}x on final QIB/NII. Locked APPLY threshold {locked_t:.0f}; "
      f"SNIPER adds QIB >= {base_cfg.sniper_qib_min:.0f}x (seen after haircut).\n")
    if any("SYNTHETIC" in str(p).upper() for p in data_paths):
        w("> **SYNTHETIC DATA. These numbers test the code path only and say nothing about real IPOs.**\n")
    w("## 1. Data\n")
    w(md_table(pd.DataFrame([{"item": k, "value": v} for k, v in ds.counts.items()])))
    for rep in ds.reports:
        w(f"- `{Path(rep.path).name}`: {rep.rows_raw} rows; mapped {len(rep.mapped)} columns; "
          f"GMP columns dropped on read: {rep.gmp_columns_dropped or 'none'}; "
          f"post-listing columns quarantined (never features): {rep.post_listing_columns_quarantined or 'none'}")
    for n in ds.notes:
        w(f"- {n}")
    avail = Counter(p for s in full[full["mode"] == "DEFAULT"]["pillars_available"] for p in s.split(",") if p)
    n_scored = int((full["mode"] == "DEFAULT").sum())
    w(f"- Scored rows: {n_scored}. Pillar data availability: " + ", ".join(f"{p} {100 * avail.get(p, 0) / max(n_scored, 1):.0f}%" for p in PILLAR_ORDER))
    w("- Missing pillars are RENORMALIZED in backtests (live uses CONSERVATIVE 40% credit + core-data gate). "
      "Until Phase 2 backfills RHP/anchor data, this backtest measures subscription + macro + vetoes only.")
    present = [p for p in PILLAR_ORDER if avail.get(p, 0) / max(n_scored, 1) >= 0.5]
    if present and len(present) < len(PILLAR_ORDER):
        from ipo_engine.config import PILLAR_MAX
        tot = sum(PILLAR_MAX[p] for p in present)
        w("- Effective weights after renormalization: " + ", ".join(f"{p} {100 * PILLAR_MAX[p] / tot:.0f}%" for p in present)
          + " (vs " + ", ".join(f"{p} {PILLAR_MAX[p]:.0f}%" for p in PILLAR_ORDER) + " in the full model).")
    for p in probe:
        w(f"- LEAKAGE PROBE WARNING: {p}")
    if not probe:
        w("- Leakage guard: passed (allow-list, label quarantine, temporal checks, univariate AUC probe).")
    w("")

    for mode in ("DEFAULT", "SNIPER"):
        w(f"## 2. Walk-forward folds - {mode}\n")
        wf = walk_forward(full, args.start_year, mode, locked_t)
        if not wf.empty:
            show = pd.DataFrame([{
                "test_year": r.test_year, "train": r.train_window, "n": r.n, "apply": r.n_apply,
                "coverage": _fmt(r.coverage, True), "precision": _fmt(r.precision, True),
                "wilson95": f"{_fmt(r.precision_ci_lo, True)}-{_fmt(r.precision_ci_hi, True)}",
                "FPR": _fmt(r.fpr, True), "worst_loss": _fmt(r.worst_loss_pct), "base_rate": _fmt(r.base_rate, True),
                "t*_train": _fmt(r.t_star_train, dp=0), "prec@t*": _fmt(r.test_precision_at_t_star, True),
            } for r in wf.itertuples()])
            w(md_table(show))
        m = classification(oos[oos["mode"] == mode])
        if m.get("n"):
            w(f"**Pooled out-of-sample ({args.start_year + 1}+), {mode}:** n={m['n']}, APPLY={m['n_apply']} "
              f"({_fmt(m['coverage'], True)} coverage), precision {_fmt(m['precision'], True)} "
              f"[Wilson 95% {_fmt(m['precision_ci_lo'], True)}-{_fmt(m['precision_ci_hi'], True)}], "
              f"FPR {_fmt(m['fpr'], True)}, loss rate among APPLY {_fmt(m['loss_rate_among_apply'], True)}, "
              f"worst single loss {_fmt(m['worst_loss_pct'])}%, base rate {_fmt(m['base_rate'], True)}.\n")
            w("Confusion matrix (rows = model, cols = actual open vs issue):\n")
            w(md_table(pd.DataFrame([
                {"": "APPLY", "open >= issue": m["tp"], "open < issue": m["fp"]},
                {"": "not APPLY", "open >= issue": m["fn"], "open < issue": m["tn"]},
            ])))
            sub = oos[oos["mode"] == mode]
            ct = pd.crosstab(sub["verdict"], sub["label_open"].map({True: "open >= issue", False: "open < issue"}))
            w("Verdict x outcome:\n")
            w(md_table(ct.reset_index()))
            for lab in ("label_close", "label_open_friction"):
                s2 = sub.dropna(subset=[lab])
                m2 = classification(s2, lab)
                if m2.get("n_apply"):
                    w(f"- Secondary label `{lab}`: precision {_fmt(m2['precision'], True)} "
                      f"[{_fmt(m2['precision_ci_lo'], True)}-{_fmt(m2['precision_ci_hi'], True)}]")
            w("")

    w("## 3. Veto audit (pooled out-of-sample, DEFAULT)\n")
    va = veto_audit(oos[oos["mode"] == "DEFAULT"], locked_t)
    va["save_rate"] = va["save_rate"].map(lambda x: _fmt(x, True))
    w(md_table(va))
    w("`decisive` = score >= threshold, no gate, and this veto alone blocked APPLY. "
      "Drop any veto whose decisive winners exceed decisive losers out-of-sample (Day-60 audit rule).\n")

    w("## 4. Pillar ablation (pooled out-of-sample)\n")
    abl_rows = []
    for name, overrides in ABLATIONS:
        cfg = base_cfg.model_copy(update=overrides) if overrides else base_cfg
        res = full if not overrides else score_dataset(ds, index, RunConfig(args.haircut, cfg, name), jsonl)
        for mode in ("DEFAULT", "SNIPER"):
            r = res[(res["mode"] == mode) & (res["year"] > args.start_year)]
            abl_rows.append({**_metric_row(name, classification(r)), "mode": mode})
    w(md_table(pd.DataFrame(abl_rows)))
    w("Pillars with no data are renormalized away, so removing them changes nothing; read this table "
      "together with the availability line in section 1.\n")

    w("## 5. Day-3 haircut sensitivity (pooled out-of-sample)\n")
    hc_rows = []
    for h in sorted({0.75, 0.80, 0.85, 1.00, args.haircut}):
        res = full if h == args.haircut else score_dataset(ds, index, RunConfig(h, base_cfg, f"h{h:.2f}"), jsonl)
        for mode in ("DEFAULT", "SNIPER"):
            r = res[(res["mode"] == mode) & (res["year"] > args.start_year)]
            hc_rows.append({**_metric_row(f"haircut {h:.2f}", classification(r)), "mode": mode})
    w(md_table(pd.DataFrame(hc_rows)))

    w("## 6. Allotment-adjusted expected value per retail application\n")
    ev_rows = []
    for mode in ("DEFAULT", "SNIPER"):
        sub = oos[oos["mode"] == mode]
        for name, part in ((f"{mode} APPLY", sub[sub["apply"]]), ("apply to every IPO", sub)):
            e = expected_value(part, args.retail_app_value, args.friction_pct)
            ev_rows.append({"set": name, "n": e.get("n"), "mean P(allot)": _fmt(e.get("mean_p_allot"), True),
                            "mean open %": _fmt(e.get("mean_open_ret_pct")),
                            "EV per application (INR)": _fmt(e.get("ev_per_application_inr"), dp=0),
                            "sum EV, one app each (INR)": _fmt(e.get("total_ev_inr_one_app_each"), dp=0)})
    w(md_table(pd.DataFrame(ev_rows).drop_duplicates()))
    w(f"P(allot) = min(1, 1/final retail x). Application value = lot x issue price, else INR {args.retail_app_value:,.0f}. "
      f"Friction deducted: {args.friction_pct:.2f} pts. Open basis, before tax.\n")

    w("## 7. Caveats\n")
    w("- Precision CIs are what matter: with <=30 APPLY signals a 90% point estimate is compatible with ~75-97%.")
    w("- Historical subscription is FINAL (to ~19:00 IST); the haircut is a stress assumption, not a measurement.")
    w("- Thresholds were not tuned on these folds; t* is diagnostic only. Freeze before the live trial.")
    (out_dir / "backtest_report.md").write_text("\n".join(lines), encoding="utf-8")
    summary = {
        "model_version": MODEL_VERSION, "haircut": args.haircut, "start_year": args.start_year, "counts": ds.counts,
        "pooled_oos": {mode: classification(oos[oos["mode"] == mode]) for mode in ("DEFAULT", "SNIPER")},
        "leakage_probe_warnings": probe,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    print("\n".join(lines[:3]))
    for mode in ("DEFAULT", "SNIPER"):
        m = summary["pooled_oos"][mode]
        if m.get("n"):
            print(f"{mode}: n={m['n']} apply={m['n_apply']} precision={_fmt(m['precision'], True)} "
                  f"[{_fmt(m['precision_ci_lo'], True)}-{_fmt(m['precision_ci_hi'], True)}] worst={_fmt(m['worst_loss_pct'])}%")
    print(f"report: {out_dir / 'backtest_report.md'}")
    return 0


def run_baseline(args: argparse.Namespace) -> int:
    """Unconditional base rates: what 'apply to every Mainboard IPO' would have scored."""
    df, rep = load_csv(args.data, json.loads(Path(args.column_map).read_text()) if args.column_map else None)
    seg = df.get("segment", pd.Series(["UNKNOWN"] * len(df)))
    main = df[seg == "MAINBOARD"].copy()
    main["year"] = main["listing_date"].dt.year
    main["open_ok"] = main["listing_open"] >= main["issue_price"]
    main["close_ok"] = main["listing_close"] >= main["issue_price"] if "listing_close" in main else np.nan
    g = main.groupby("year").agg(n=("open_ok", "size"), open_ge_issue=("open_ok", "mean"), close_ge_issue=("close_ok", "mean"))
    g["open_ge_issue"] = g["open_ge_issue"].map(lambda x: _fmt(x, True))
    g["close_ge_issue"] = g["close_ge_issue"].map(lambda x: _fmt(x, True))
    print(f"Mainboard rows: {len(main)} (SME dropped: {int((seg == 'SME').sum())}; GMP columns dropped: {rep.gmp_columns_dropped or 'none'})")
    print(md_table(g.reset_index()))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("baseline", help="Unconditional Mainboard base rates from an outcomes CSV")
    b.add_argument("--data", required=True)
    b.add_argument("--column-map")
    r = sub.add_parser("run", help="Walk-forward backtest")
    r.add_argument("--data", action="append", help="Feature CSV (repeatable)")
    r.add_argument("--outcomes", help="Verified outcomes CSV (labels take precedence), e.g. bebhuvan ipo_cohort_verified.csv")
    r.add_argument("--inputs-jsonl", help="Phase-2 backfill: one EngineInput JSON per line (joined on ipo_id)")
    r.add_argument("--index", action="append", help="NAME=path.csv with date,close; NAME in nifty50|vix|midcap150")
    r.add_argument("--column-map", help="JSON {source_header: canonical_name}")
    r.add_argument("--haircut", type=float, default=0.80)
    r.add_argument("--apply-threshold", type=float, default=BACKTEST_CONFIG.apply_threshold,
                   help="APPLY score threshold to test (locked: 75; the app's Balanced setting: 65)")
    r.add_argument("--start-year", type=int, default=2021, help="First (train-only) year of the expanding window")
    r.add_argument("--retail-app-value", type=float, default=15000.0)
    r.add_argument("--friction-pct", type=float, default=0.0)
    r.add_argument("--assume-mainboard", action="store_true")
    r.add_argument("--assume-gain-basis", choices=["open"], default=None)
    r.add_argument("--out", default="reports")
    args = ap.parse_args(argv)
    warnings.simplefilter("ignore", category=FutureWarning)
    return run_baseline(args) if args.cmd == "baseline" else run_backtest(args)


if __name__ == "__main__":
    sys.exit(main())
