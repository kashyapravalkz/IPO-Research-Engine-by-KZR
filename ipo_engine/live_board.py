"""Turn auto-fetched NSE data into scored rows for the Live and Past tabs of the web app."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

import numpy as np
import pandas as pd

from .config import BACKTEST_CONFIG, LOCKED_CONFIG, EngineConfig
from .haircut import apply_visibility_haircut
from .listing_gain import ListingGainEstimator, gain_tier, listing_outlook, load_history, model_a_estimate
from .models import (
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
)
from .nse_live import LiveIPO, clean_macro
from . import profiles as _profiles
from .profiles import engine_parts
from .scoring_engine import action_signal, score_ipo, stage1_signal

DECISION = time(15, 15)


def history_with_recent(recent: list[dict[str, Any]]) -> pd.DataFrame:
    """Bundled history + IPOs listed since then (from NSE), for the estimator and the hit-rate."""
    hist = load_history()
    rows = []
    for d in recent:
        if d.get("listing_open") and d.get("issue_price") and None not in (d.get("qib_x"), d.get("retail_x")):
            nii = d.get("nii_x")
            if nii is None and d.get("bnii_x") is not None and d.get("snii_x") is not None:
                nii = (2 / 3) * d["bnii_x"] + (1 / 3) * d["snii_x"]
            if nii is None:
                continue
            rows.append({"company": d["company"], "listing_date": pd.Timestamp(d["listing_date"]), "issue_price": d["issue_price"],
                         "issue_size_cr": d.get("issue_size_cr"), "qib_x": d["qib_x"], "nii_x": nii, "retail_x": d["retail_x"],
                         "total_x": d.get("total_x"), "listing_open": d["listing_open"], "listing_close": d.get("listing_close"),
                         "open_gain_pct": round(100 * (d["listing_open"] / d["issue_price"] - 1), 3), "open_source": "NSE_BHAVCOPY_LIVE"})
    if rows:
        hist = pd.concat([hist, pd.DataFrame(rows)], ignore_index=True)
        hist["k"] = hist["company"].str.lower().str.replace(r"[^a-z0-9]", "", regex=True).str[:14]
        hist = hist.sort_values("listing_date").drop_duplicates(subset=["k", "issue_price"], keep="last").drop(columns="k")
    return hist.sort_values("listing_date").reset_index(drop=True)


def trailing_hit_rate(hist: pd.DataFrame, before: date, n: int = 10) -> tuple[float | None, int]:
    prior = hist[hist["listing_date"] < pd.Timestamp(before)].tail(n)
    if prior.empty:
        return None, 0
    return float((prior["open_gain_pct"] >= 0).mean()), len(prior)


DAY3_CUTOFF = time(14, 30)     # Day-3 signal is "actionable" from here (UPI/ASBA still open)
BIDDING_CLOSE = time(17, 0)


def _prev_business_day(d: date) -> date:
    p = d - timedelta(days=1)
    while p.weekday() >= 5:
        p -= timedelta(days=1)
    return p


def bidding_progress(open_d: date | None, close_d: date | None, as_of: datetime | None) -> float:
    """How far bidding has gone, on a 0-3 scale (1 = end of Day 1, 2 = end of Day 2 of a 3-day issue).
    Longer issues (holidays) are scaled to the same 0-3 range."""
    if not open_d or not close_d or as_of is None:
        return 0.0
    d = as_of.astimezone(IST)
    day = d.date()
    if day < open_d:
        return 0.0
    if day > close_d:
        return 3.0
    total = int(np.busday_count(open_d, close_d + timedelta(days=1)))
    if total <= 0:
        return 0.0
    done = int(np.busday_count(open_d, day))
    frac = 0.0 if day.weekday() >= 5 else min(1.0, max(0.0, (d.hour * 60 + d.minute - 600) / 420))
    return round(3.0 * (done + frac) / total, 3)


def live_status(ipo: LiveIPO, today: date) -> str:
    """UPCOMING / OPEN / CLOSING_TODAY / CLOSED (awaiting listing), from the dates, not NSE's label."""
    if ipo.open_date and ipo.open_date > today:
        return "UPCOMING"
    if ipo.close_date and ipo.close_date == today:
        return "CLOSING_TODAY"
    if ipo.close_date and ipo.close_date < today:
        return "CLOSED"
    if ipo.open_date is None and ipo.status == "UPCOMING":
        return "UPCOMING"
    return "OPEN"


def stage_of(status: str, now: datetime) -> str:
    if status in ("UPCOMING", "OPEN"):
        return "PRE_OPEN"
    if status == "CLOSING_TODAY":
        t = now.astimezone(IST).time()
        if t < DAY3_CUTOFF:
            return "DAY3_LIVE"
        return "DAY3_ACTIONABLE" if t < BIDDING_CLOSE else "FINAL"
    return "FINAL"


@dataclass
class LiveEval:
    row: dict[str, Any]
    inp: EngineInput | None = None
    config: EngineConfig | None = None
    notes: dict[str, Any] = field(default_factory=dict)
    # what the badge was built from, so the optional sentiment overlay can re-run the same rules
    parts: dict[str, Any] = field(default_factory=dict)


def evaluate_live(ipo: LiveIPO, macro: dict[str, Any], hit_rate: float | None, now: datetime,
                  apply_threshold: float = 75.0, est: ListingGainEstimator | None = None,
                  profile: dict[str, Any] | None = None) -> LiveEval:
    """Everything the dashboard shows for one IPO: status, stage, Stage-1 read, engine score,
    listing-gain estimate and the single action badge. No manual input involved."""
    now = now.astimezone(IST)
    today = now.date()
    macro = clean_macro(macro)
    status = live_status(ipo, today)
    stage = stage_of(status, now)
    row: dict[str, Any] = {k: getattr(ipo, k) for k in (
        "symbol", "company", "price_low", "price_high", "lot_size", "issue_size_cr", "issue_size_estimated",
        "qib_x", "nii_x", "bnii_x", "snii_x", "retail_x", "total_x", "industry", "notes", "rhp_url")}
    row.update({"status": status, "stage": stage, "route_inferred": ipo.route_inferred, "fresh_cr": ipo.fresh_cr,
                "ofs_cr": ipo.ofs_cr,
                "open_date": ipo.open_date.isoformat() if ipo.open_date else None,
                "close_date": ipo.close_date.isoformat() if ipo.close_date else None,
                "subscription_as_of": ipo.subscription_as_of.isoformat() if ipo.subscription_as_of else None})
    price = ipo.price_high or ipo.issue_price
    row["lot_value"] = ipo.lot_size * price if ipo.lot_size and price else None
    row["estimate"] = None
    row["rhp_summary"] = (profile if profile is not None else _profiles.load_profile(ipo.symbol)).get("rhp_summary")
    est = est or ListingGainEstimator()
    if not price:
        if status in ("UPCOMING", "OPEN"):
            e = model_a_estimate(est.history, today, size_cr=ipo.issue_size_cr, fresh_cr=ipo.fresh_cr, ofs_cr=ipo.ofs_cr,
                                 india_vix=macro.get("india_vix"), nifty_5d_pct=macro.get("nifty_5d_ret_pct"), hit_rate=hit_rate)
            if e:
                row["estimate"] = {**{k: e[k] for k in ("median_pct", "low_pct", "high_pct", "basis", "validated", "flags",
                                                        "components", "share_opened_at_or_above_issue", "n_neighbours")},
                                   **listing_outlook(None, ipo.lot_size, e["median_pct"], e["low_pct"], e["high_pct"])}
                row["action"] = {"stage": stage, "badge": "WATCH_MODERATE", "label": "WATCH / MODERATE", "provisional": True,
                                 "basis": "BASE_RATE", "reason": f"Price band not announced yet. Est. {e['median_pct']:+.1f}% is the "
                                 "typical recent listing, adjusted for the market."}
                return LiveEval(row=row, parts={"stage": stage, "price": None, "lot_size": ipo.lot_size, "early": e})
        row["action"] = {"stage": stage, "badge": "PENDING", "label": "PENDING",
                         "reason": "Price band not announced yet.", "provisional": True, "basis": "NONE"}
        return LiveEval(row=row)

    if profile is None:  # saved by rhp_fetcher (or the owner) in data/ipo_profiles/<SYMBOL>.json
        profile = _profiles.load_profile(ipo.symbol)
    fundamentals, valuation, anchor, pnotes = engine_parts(profile)
    row["rhp_summary"] = profile.get("rhp_summary")
    row["profile"] = {"has_fundamentals": fundamentals is not None, "has_valuation": valuation is not None,
                      "has_anchor": anchor is not None, "source": (profile.get("rhp") or {}).get("source"), "notes": pnotes,
                      "documents": (profile.get("auto") or {}).get("documents_status") or {}}
    full = fundamentals is not None and valuation is not None
    close_d = ipo.close_date or today
    has_sub = ipo.qib_x is not None and ipo.total_x is not None
    as_of = ipo.subscription_as_of or now
    basis = "LIVE"
    if stage == "PRE_OPEN":
        snapshot, decision_at = SnapshotType.PRELIM, now.replace(microsecond=0)
        captured = min(as_of, decision_at)
    elif stage in ("DAY3_LIVE", "DAY3_ACTIONABLE"):
        snapshot = SnapshotType.FINAL_D3_1515
        decision_at = captured = min(as_of, now).replace(microsecond=0)  # live read, not the frozen ledger row
    elif as_of.date() == close_d and as_of.time() <= time(15, 20):
        snapshot, decision_at, captured = SnapshotType.FINAL_D3_1515, datetime.combine(close_d, time(15, 15), tzinfo=IST), as_of
    else:  # after the close: end-of-day numbers scaled back to their 15:15 equivalent, as in the backtest
        snapshot, decision_at = SnapshotType.FINAL_D3_1515, datetime.combine(close_d, time(15, 15), tzinfo=IST)
        captured, basis = datetime.combine(close_d, time(15, 10), tzinfo=IST), "FINAL_EOD"
    route = Route.REG_6_2 if ipo.route_inferred == "REG_6_2" else Route.REG_6_1
    sub = None
    if has_sub:
        vals = {"qib_x": ipo.qib_x, "nii_x": ipo.nii_x, "bnii_x": ipo.bnii_x, "snii_x": ipo.snii_x,
                "retail_x": ipo.retail_x, "total_x": ipo.total_x}
        if basis == "FINAL_EOD":
            vals = apply_visibility_haircut(ipo.qib_x, ipo.nii_x, ipo.bnii_x, ipo.snii_x, ipo.retail_x, ipo.total_x, 0.8, route)
        sub = SubscriptionSnapshot(captured_at=captured, source=SubscriptionSource.NSE, **vals)
    fresh, ofs, size = ipo.fresh_cr, ipo.ofs_cr, ipo.issue_size_cr
    if fresh is not None and ofs is not None and size is not None and abs(fresh + ofs - size) > 0.02 * size + 0.01:
        fresh = ofs = None
    industry = (ipo.industry or "").lower()
    issue = IssueInfo(ipo_id=f"{ipo.symbol}-{close_d.year}", company=ipo.company, route=route,
                      sector_class=SectorClass.BFSI if any(w in industry for w in ("bank", "finance", "nbfc", "insurance")) else SectorClass.NON_FINANCIAL,
                      sector=ipo.industry, cap_price=price, price_band_low=ipo.price_low, issue_size_cr=size,
                      fresh_cr=fresh, ofs_cr=ofs, open_date=ipo.open_date, close_date=close_d, lot_size=ipo.lot_size,
                      post_issue_mcap_cr=(profile.get("rhp") or {}).get("post_issue_mcap_cr"))
    mvals = {k: macro.get(k) for k in ("nifty_5d_ret_pct", "india_vix", "midcap150_20d_ret_pct")}
    msnap = None
    if any(v is not None for v in mvals.values()) or hit_rate is not None:
        msnap = MacroSnapshot(as_of=_prev_business_day(decision_at.date()), trailing_hit_rate=hit_rate,
                              trailing_n=10 if hit_rate is not None else 0, **mvals)
    inp = EngineInput(issue=issue, fundamentals=fundamentals, valuation=valuation, anchor=anchor, subscription=sub,
                      macro=msnap, snapshot_type=snapshot, decision_at=decision_at)
    cfg = (LOCKED_CONFIG if full else BACKTEST_CONFIG).model_copy(update={"apply_threshold": apply_threshold})

    s1 = stage1_signal(inp, cfg)
    result = sniper = None
    gain = None
    nii = None
    if sub is not None:
        result = score_ipo(inp, Mode.DEFAULT, cfg)
        sniper = score_ipo(inp, Mode.SNIPER, cfg)
        nii = sub.nii_x if sub.nii_x is not None else (
            (2 / 3) * sub.bnii_x + (1 / 3) * sub.snii_x if sub.bnii_x is not None and sub.snii_x is not None else None)
        if stage != "PRE_OPEN" and nii is not None and sub.retail_x is not None:
            gain = est.estimate(sub.qib_x, nii, sub.retail_x).to_dict()
    early = None
    if stage == "PRE_OPEN":
        progress = bidding_progress(ipo.open_date, ipo.close_date, ipo.subscription_as_of if has_sub else now)
        quality_ok = not s1.hard_vetoes and s1.partial_quality_score is not None
        early = model_a_estimate(
            est.history, today, qib=ipo.qib_x if has_sub else None, nii=nii, retail=ipo.retail_x if has_sub else None,
            progress=progress if has_sub else 0.0, route=ipo.route_inferred,
            quality=s1.partial_quality_score if quality_ok else None, quality_pillars=s1.company_pillars_n if quality_ok else 0,
            size_cr=ipo.issue_size_cr, fresh_cr=ipo.fresh_cr, ofs_cr=ipo.ofs_cr, india_vix=macro.get("india_vix"),
            nifty_5d_pct=macro.get("nifty_5d_ret_pct"), hit_rate=hit_rate)
    action = action_signal(stage, s1, result, gain, early)
    shown = gain or early
    if shown is not None:
        lo = shown.get("p25_pct", shown.get("low_pct"))
        hi = shown.get("p75_pct", shown.get("high_pct"))
        row["estimate"] = {
            "median_pct": round(shown["median_pct"], 2), "low_pct": None if lo is None else round(lo, 2),
            "high_pct": None if hi is None else round(hi, 2),
            "basis": "DAY3_SUBSCRIPTION" if gain else early["basis"], "validated": gain is not None and stage != "DAY3_LIVE",
            "share_opened_at_or_above_issue": shown.get("share_opened_at_or_above_issue"),
            "n_neighbours": shown.get("n_neighbours"), "flags": (early or {}).get("flags", []),
            "components": (early or {}).get("components"),
            **listing_outlook(price, ipo.lot_size, shown["median_pct"], lo, hi),
        }
    row.update({
        "mode": "FULL" if full else "QUICK", "stage1": s1.model_dump(), "action": action.model_dump(),
        "verdict": result.verdict.value if result else None, "score": result.total_score if result else None,
        "sniper": sniper.verdict.value if sniper else None, "vetoes": [v.code for v in result.vetoes] if result else [],
        "gates": result.gates_failed if result else [],
        "gain": {k: gain[k] for k in ("median_pct", "p10_pct", "p90_pct", "share_opened_at_or_above_issue")} if gain else None,
        "early": early,
    })
    notes = {"mode": row["mode"], "messages": list(pnotes), "final_numbers": False, "apply_threshold": apply_threshold,
             "raw_subscription": {k: getattr(sub, k) if sub else None for k in ("qib_x", "nii_x", "bnii_x", "snii_x", "retail_x")},
             "application_amount_inr": row["lot_value"] or 15000.0}
    if basis == "FINAL_EOD":
        notes["messages"].append("End-of-day numbers were scaled to their 15:15 equivalent (QIB/NII x 0.80), as in the backtest.")
    if stage == "PRE_OPEN" and has_sub:
        notes["messages"].append("Day 1-2 numbers feed the early estimate: past IPOs whose final subscription was at least this "
                                 "much, weighted by how much retail and NII demand usually still arrives. QIBs mostly bid on the last day.")
    return LiveEval(row=row, inp=inp, config=cfg, notes=notes,
                    parts={"stage": stage, "s1": s1, "result": result, "gain": gain, "early": early,
                           "price": price, "lot_size": ipo.lot_size})


def past_table(hist: pd.DataFrame, since_year: int = 2021, limit: int = 400, apply_threshold: float = 75.0) -> list[dict[str, Any]]:
    """Every past IPO with what the model would have said at the time (no look-ahead) vs what happened."""
    from .config import BACKTEST_CONFIG
    from .haircut import apply_visibility_haircut
    from .models import EngineInput, IssueInfo, Mode, Route, SnapshotType, SubscriptionSnapshot, SubscriptionSource
    from .scoring_engine import score_ipo

    rows = []
    sub_hist = hist[hist["listing_date"].dt.year >= since_year].tail(limit)
    for r in sub_hist.itertuples():
        before = hist[hist["listing_date"] < r.listing_date]
        if len(before) < 30:
            continue
        est = ListingGainEstimator(before).estimate(r.qib_x * 0.8, r.nii_x * 0.8, r.retail_x)
        close_d = (r.listing_date - pd.tseries.offsets.BDay(3)).date()
        decision = datetime.combine(close_d, DECISION, tzinfo=IST)
        total = r.total_x if pd.notna(r.total_x) else (20 * r.qib_x + 15 * r.nii_x + 35 * r.retail_x) / 70
        hc = apply_visibility_haircut(r.qib_x, r.nii_x, None, None, r.retail_x, total, 0.8, Route.REG_6_1)
        inp = EngineInput(
            issue=IssueInfo(ipo_id=f"H-{r.Index}", company=str(r.company), cap_price=float(r.issue_price),
                            issue_size_cr=float(r.issue_size_cr) if pd.notna(r.issue_size_cr) and r.issue_size_cr > 0 else None,
                            close_date=close_d),
            subscription=SubscriptionSnapshot(captured_at=decision, source=SubscriptionSource.HISTORICAL, **hc),
            snapshot_type=SnapshotType.FINAL_D3_1515, decision_at=decision)
        cfg = BACKTEST_CONFIG.model_copy(update={"apply_threshold": apply_threshold})
        res = {m: score_ipo(inp, m, cfg) for m in Mode}
        d = res[Mode.DEFAULT]
        rows.append({
            "company": str(r.company), "listing_date": r.listing_date.date().isoformat(), "issue_price": float(r.issue_price),
            "issue_size_cr": None if pd.isna(r.issue_size_cr) else float(r.issue_size_cr),
            "qib_x": float(r.qib_x), "nii_x": float(r.nii_x), "retail_x": float(r.retail_x),
            "verdict": d.verdict.value, "sniper": res[Mode.SNIPER].verdict.value, "score": d.total_score,
            "vetoes": [v.code for v in d.vetoes], "est_median_pct": round(est.median_pct, 1),
            "est_p10_pct": round(est.p10_pct, 1), "est_p90_pct": round(est.p90_pct, 1),
            "actual_open_pct": round(float(r.open_gain_pct), 1), "source": str(r.open_source),
            "action": "AVOID" if d.vetoes else gain_tier(est.median_pct)[0],
            "avoid_kind": "HARD_VETO" if d.vetoes else ("LOW_GAIN" if gain_tier(est.median_pct)[0] == "AVOID" else None),
            "est_share_ge_issue": round(est.share_opened_at_or_above_issue, 2),
            "est_listing_price": round(float(r.issue_price) * (1 + est.median_pct / 100), 2),
            "actual_open_price": round(float(r.listing_open), 2) if pd.notna(r.listing_open) else
            round(float(r.issue_price) * (1 + float(r.open_gain_pct) / 100), 2),
        })
    rows.reverse()
    return rows
