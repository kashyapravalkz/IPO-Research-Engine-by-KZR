"""Local web app for the Mainboard IPO Model Research Score.

Run it any of these ways (all show the same dashboard):

    python app.py              # opens http://127.0.0.1:8501 in your browser (recommended)
    streamlit run app.py       # Streamlit page that embeds the same dashboard
    Spyder: open this file and press F5 / Run
    python app.py --port 9000 --no-browser

The dashboard's header shows the version (e.g. model_v2.3). If it does not, an older copy is still running:
close every other Python / Streamlit window and start again.

Stop it with Ctrl+C (in Spyder: the red square "stop" button, or restart the console).
Only the Python standard library is used for the server; nothing is sent anywhere.
Every scored IPO is saved to data/app_history/ so you can reload it from the page.
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import sys
import threading
import time
import traceback
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ipo_engine.cases import CASES  # noqa: E402
from ipo_engine.config import MODEL_VERSION  # noqa: E402
from ipo_engine.listing_gain import ACCURACY_JSON, ListingGainEstimator, listing_outlook, model_a_estimate, typical_gain  # noqa: E402
from ipo_engine import live_board, nse_live, profiles, sub_log  # noqa: E402
import rhp_fetcher  # noqa: E402  (next to app.py)
import sentiment_tracker  # noqa: E402  (next to app.py)
from ipo_engine.models import IST, Mode, SnapshotType  # noqa: E402
from ipo_engine.scoring_engine import action_signal, score_ipo, stage1_signal  # noqa: E402
from ipo_engine.webform import FormError, build_input, form_from_input  # noqa: E402

WEB_DIR = ROOT / "web"
HISTORY_DIR = ROOT / "data" / "app_history"
VERDICT_ACCURACY_JSON = ROOT / "data" / "verdict_accuracy.json"
SETTINGS_PATH = ROOT / "data" / "settings.json"

_estimator: ListingGainEstimator | None = None
_lock = threading.Lock()


def estimator() -> ListingGainEstimator:
    global _estimator
    with _lock:
        if _estimator is None:
            _estimator = ListingGainEstimator()
        return _estimator


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _result_summary(r) -> dict:
    return {
        "verdict": r.verdict.value, "score": r.total_score, "regime": r.regime,
        "vetoes": [v.model_dump() for v in r.vetoes], "gates": r.gates_failed,
        "vetoes_unevaluable": r.vetoes_unevaluable, "divergence_penalty": r.divergence_penalty,
        "pillars": {k: {"points": p.points, "max": p.max_points, "available": p.available, "counted": p.counted_in_total,
                        "flags": p.flags} for k, p in r.pillars.items()},
        "explanations": r.explanations, "flags": r.flags, "sha256": r.sha256_hash,
    }


def gain_block(notes: dict, est: ListingGainEstimator | None = None) -> dict:
    raw = notes["raw_subscription"]
    qib, retail = raw["qib_x"], raw["retail_x"]
    nii = raw["nii_x"]
    if nii is None and raw["bnii_x"] is not None and raw["snii_x"] is not None:
        nii = (2 / 3) * raw["bnii_x"] + (1 / 3) * raw["snii_x"]
    elif nii is None:
        nii = raw["bnii_x"] if raw["bnii_x"] is not None else raw["snii_x"]
    if qib is None or nii is None or retail is None:
        return {"available": False, "reason": "Enter QIB, NII (or bNII + sNII) and Retail to get a listing-gain estimate."}
    est = (est or estimator()).estimate(qib, nii, retail, final_numbers=notes["final_numbers"]).to_dict()
    amount = float(notes["application_amount_inr"])
    p_allot = 1.0 if retail <= 1 else min(1.0, 1.0 / retail)
    money = {
        "application_inr": amount,
        "if_allotted_median_inr": amount * est["median_pct"] / 100,
        "if_allotted_p10_inr": amount * est["p10_pct"] / 100,
        "if_allotted_p90_inr": amount * est["p90_pct"] / 100,
        "p_allot": p_allot,
        "expected_inr": p_allot * amount * est["median_pct"] / 100,
    }
    return {"available": True, **est, "money": money}


# ----------------------------------------------------------------------------- external sentiment switch

_settings_lock = threading.Lock()


def load_settings() -> dict:
    """Dashboard settings kept in data/settings.json. External sentiment is OFF unless the owner turns it on."""
    raw = _read_json(SETTINGS_PATH)
    try:
        w = sentiment_tracker.normalise_weight(raw.get("sentiment_weight", sentiment_tracker.DEFAULT_WEIGHT))
    except ValueError:
        w = sentiment_tracker.DEFAULT_WEIGHT
    return {"sentiment_enabled": bool(raw.get("sentiment_enabled", False)), "sentiment_weight": w,
            "updated_at": raw.get("updated_at")}


def sentiment_settings() -> dict:
    st = load_settings()
    w = st["sentiment_weight"]
    return {"enabled": st["sentiment_enabled"], "weight": w, "weight_pct": round(w * 100, 1),
            "applied_weight_pct": round(w * 100, 1) if st["sentiment_enabled"] else 0.0,
            "choices_pct": [round(c * 100) for c in sentiment_tracker.WEIGHT_CHOICES],
            "default_pct": round(sentiment_tracker.DEFAULT_WEIGHT * 100), "max_pct": round(sentiment_tracker.MAX_WEIGHT * 100),
            "updated_at": st["updated_at"]}


def save_sentiment_settings(body: dict) -> dict:
    """POST /api/settings/sentiment {"enabled": true|false, "weight": 5 | 0.05 (optional)}."""
    if not isinstance(body, dict) or "enabled" not in body:
        raise ValueError('send {"enabled": true or false} and, optionally, "weight" (5 to 20 percent)')
    enabled = body["enabled"]
    if isinstance(enabled, str):
        if enabled.lower() not in ("true", "false", "on", "off", "1", "0"):
            raise ValueError("enabled must be true or false")
        enabled = enabled.lower() in ("true", "on", "1")
    elif not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    with _settings_lock:
        cur = load_settings()
        w = cur["sentiment_weight"]
        if body.get("weight") is not None:
            w = sentiment_tracker.normalise_weight(body["weight"])
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps({"sentiment_enabled": enabled, "sentiment_weight": w,
                                   "updated_at": datetime.now(IST).isoformat(timespec="seconds")}, indent=2), encoding="utf-8")
        tmp.replace(SETTINGS_PATH)
    return {"ok": True, "sentiment": sentiment_settings()}


def _rebadger(parts: dict, core_action: dict):
    """A function that re-runs the core badge rules (scoring_engine.action_signal) on an adjusted estimate."""
    def rebadge(adj_est: dict | None) -> dict:
        if not parts.get("s1") or not adj_est or adj_est.get("median_pct") is None:
            a = dict(core_action)
            if adj_est and adj_est.get("median_pct") is not None and a.get("basis") == "BASE_RATE":
                a["reason"] = (f"Price band not announced yet. Est. {adj_est['median_pct']:+.1f}% is the typical recent "
                               "listing, adjusted for the market and the crowd.")
            return a
        gain, early = parts.get("gain"), parts.get("early")
        if gain is not None:
            gain = {**gain, "median_pct": adj_est["median_pct"]}
        elif early is not None:
            early = {**early, "median_pct": adj_est["median_pct"]}
        return action_signal(parts["stage"], parts["s1"], parts.get("result"), gain, early).model_dump()
    return rebadge


def overlay_for(core: dict, parts: dict, sent: dict | None, weight: float) -> dict:
    price, lot = parts.get("price"), parts.get("lot_size")
    return sentiment_tracker.apply_overlay(
        core, sent, weight, rebadge=_rebadger(parts, core.get("action") or {}),
        outlook=lambda m, lo, hi: listing_outlook(price, lot, m, lo, hi))


def _core_of_live(ev) -> dict:
    r = ev.row
    res = (ev.parts or {}).get("result")
    return {"score": r.get("score"), "verdict": r.get("verdict"), "vetoes": r.get("vetoes") or [],
            "gates": r.get("gates") or [], "apply_threshold": (ev.notes or {}).get("apply_threshold", 75.0),
            "avoid_threshold": ev.config.avoid_threshold if ev.config is not None else None,
            "prelim": ev.inp is not None and ev.inp.snapshot_type == SnapshotType.PRELIM,
            "estimate": r.get("estimate"), "action": r.get("action") or {}, "has_result": res is not None}


def _overlay_live(evals: dict) -> dict:
    """Adds row["adjusted"] (crowd counted at the chosen weight) to every live IPO. Network reads run in parallel."""
    st = sentiment_settings()
    if not st["enabled"]:
        return {**st, "counted": 0, "not_counted": 0}
    todo = [ev for ev in evals.values() if ev.row.get("status") != "CLOSED" or ev.row.get("estimate")]

    def one(ev):
        a = ev.row.get("action") or {}
        return sentiment_tracker.analyse(ev.row.get("company") or ev.row.get("symbol"), a.get("badge"), ev.row.get("verdict"))

    with ThreadPoolExecutor(max_workers=6) as pool:
        sents = list(pool.map(one, todo))
    counted = 0
    for ev, sent in zip(todo, sents):
        try:
            adj = overlay_for(_core_of_live(ev), ev.parts or {}, sent, st["weight"])
        except Exception as exc:  # the core row must always survive
            traceback.print_exc()
            adj = {"on": True, "counted": False, "why_not": f"{type(exc).__name__}: {exc}", "label": "crowd not counted"}
        ev.row["adjusted"] = adj
        counted += bool(adj.get("counted"))
    return {**st, "counted": counted, "not_counted": len(todo) - counted}


def manual_action(inp, cfg, gain: dict, est: ListingGainEstimator | None = None,
                  parts: dict | None = None) -> tuple[dict, dict | None]:
    """The same single badge the live board shows, for numbers typed in by hand."""
    s1 = stage1_signal(inp, cfg)
    res = score_ipo(inp, Mode.DEFAULT, cfg)
    g = gain if gain.get("available") else None
    if inp.snapshot_type == SnapshotType.PRELIM:
        hist = (est or estimator()).history
        sub, iss, mac = inp.subscription, inp.issue, inp.macro
        nii = None
        if sub is not None:
            nii = sub.nii_x if sub.nii_x is not None else (
                (2 / 3) * sub.bnii_x + (1 / 3) * sub.snii_x if sub.bnii_x is not None and sub.snii_x is not None else None)
        ok = not s1.hard_vetoes and s1.partial_quality_score is not None
        early = model_a_estimate(
            hist, inp.decision_at.date(), qib=sub.qib_x if sub else None, nii=nii, retail=sub.retail_x if sub else None,
            progress=2.0 if sub else 0.0, route=iss.route.value, quality=s1.partial_quality_score if ok else None,
            quality_pillars=s1.company_pillars_n if ok else 0, size_cr=iss.issue_size_cr, fresh_cr=iss.fresh_cr,
            ofs_cr=iss.ofs_cr, india_vix=mac.india_vix if mac else None, nifty_5d_pct=mac.nifty_5d_ret_pct if mac else None,
            hit_rate=mac.trailing_hit_rate if mac else None)
        a = action_signal("PRE_OPEN", s1, res if inp.subscription else None, None, early)
        shown, lo_k, hi_k = early, "low_pct", "high_pct"
        if parts is not None:
            parts.update(stage="PRE_OPEN", s1=s1, result=res if inp.subscription else None, gain=None, early=early)
    else:
        a = action_signal("FINAL", s1, res if inp.subscription else None, g)
        shown, lo_k, hi_k = g, "p25_pct", "p75_pct"
        if parts is not None:
            parts.update(stage="FINAL", s1=s1, result=res if inp.subscription else None, gain=g, early=None)
    if parts is not None:
        parts.update(price=inp.issue.cap_price, lot_size=inp.issue.lot_size)
    outlook = None
    if shown is not None:
        outlook = {"median_pct": shown["median_pct"], "low_pct": shown.get(lo_k), "high_pct": shown.get(hi_k),
                   "basis": shown.get("basis", "DAY3_SUBSCRIPTION"), "validated": inp.snapshot_type != SnapshotType.PRELIM,
                   "flags": shown.get("flags", []), "components": shown.get("components"),
                   "share_opened_at_or_above_issue": shown.get("share_opened_at_or_above_issue"), "n_neighbours": shown.get("n_neighbours"),
                   **listing_outlook(inp.issue.cap_price, inp.issue.lot_size, shown["median_pct"], shown.get(lo_k), shown.get(hi_k))}
    return {**a.model_dump(), "stage1": s1.model_dump()}, outlook


def score_form(form: dict, save: bool = True, est: ListingGainEstimator | None = None) -> dict:
    inp, cfg, notes = build_input(form)
    results = {m.value: _result_summary(score_ipo(inp, m, cfg)) for m in Mode}
    gain = gain_block(notes, est)
    parts: dict = {}
    action, outlook = manual_action(inp, cfg, gain, est, parts)
    out = {
        "ok": True, "company": inp.issue.company, "ipo_id": inp.issue.ipo_id, "mode": notes["mode"],
        "snapshot_type": inp.snapshot_type.value, "decision_at": inp.decision_at.isoformat(),
        "verdicts": results, "gain": gain, "action": action, "estimate": outlook, "messages": notes["messages"],
        "apply_threshold": notes.get("apply_threshold"),
        "accuracy": {"listing_gain": _read_json(ACCURACY_JSON), "verdict": _read_json(VERDICT_ACCURACY_JSON)},
    }
    st = sentiment_settings()
    out["sentiment_settings"] = st
    if form.get("with_sentiment") or st["enabled"]:  # runs after scoring; the core results above never read it
        sentiment_tracker.attach(out, inp.issue.company, action.get("badge"), results["DEFAULT"]["verdict"])
    if st["enabled"]:
        d = results["DEFAULT"]
        core = {"score": d["score"] if inp.subscription else None, "verdict": d["verdict"] if inp.subscription else None,
                "vetoes": d["vetoes"], "gates": d["gates"], "apply_threshold": cfg.apply_threshold,
                "avoid_threshold": cfg.avoid_threshold, "prelim": inp.snapshot_type == SnapshotType.PRELIM,
                "estimate": outlook, "action": action}
        out["adjusted"] = overlay_for(core, parts, out.get("external_sentiment"), st["weight"])
    if not save:
        return out
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(IST).strftime("%Y%m%d-%H%M%S")
    name = f"{re.sub(r'[^A-Za-z0-9-]+', '-', inp.issue.ipo_id)}_{stamp}.json"
    (HISTORY_DIR / name).write_text(json.dumps({"form": form, "input": inp.model_dump(mode="json"), "result": out},
                                               indent=2, ensure_ascii=False), encoding="utf-8")
    out["saved_as"] = name
    return out


# ----------------------------------------------------------------------------- live + past boards

_board_lock = threading.RLock()
_state: dict = {"live": None, "live_evals": {}, "past": {}, "hist": None, "live_est": None}


def _recent_cached() -> list[dict]:
    blob = _read_json(nse_live.CACHE_DIR / "recent_listed.json")
    return (blob.get("data") or {}).get("ipos") or []


def _history() -> "object":
    if _state["hist"] is None:
        _state["hist"] = live_board.history_with_recent(_recent_cached())
        _state["live_est"] = ListingGainEstimator(_state["hist"][_state["hist"]["listing_date"].dt.year >= 2012])
    return _state["hist"]


def _threshold(q: dict) -> float:
    try:
        t = float((q.get("t") or ["75"])[0])
    except ValueError:
        t = 75.0
    return t if 50 <= t <= 95 else 75.0


def _log_snapshot(ipo) -> None:
    """Keep day-by-day numbers so the Day 1-2 growth priors can be fitted later (tools/calibrate_early.py)."""
    try:
        if ipo.subscription_as_of is not None:
            sub_log.record(ipo, live_board.bidding_progress(ipo.open_date, ipo.close_date, ipo.subscription_as_of))
    except Exception as exc:  # logging must never break the board
        print(f"[log] {ipo.symbol}: {type(exc).__name__}: {exc}")


def live_board_data(refresh: bool = False, threshold: float = 75.0) -> dict:
    with _board_lock:
        try:
            raw = nse_live.fetch_live(max_age_s=0 if refresh else 300)
        except nse_live.NSEError as exc:
            return {"ok": False, "error": str(exc), "rows": []}
        hist = _history()
        now = datetime.now(IST)
        raw["macro"] = nse_live.clean_macro(raw.get("macro"))  # also repairs values cached before the fix
        hit, hit_n = live_board.trailing_hit_rate(hist, now.date())
        typical = typical_gain(hist, now.date())
        rows, evals = [], {}
        order = {"CLOSING_TODAY": 0, "OPEN": 1, "UPCOMING": 2, "CLOSED": 3}
        for d in raw.get("ipos", []):
            ipo = nse_live.LiveIPO.from_dict(d)
            _log_snapshot(ipo)
            prof = profiles.load_profile(ipo.symbol)
            try:
                ev = live_board.evaluate_live(ipo, raw.get("macro") or {}, hit, now, threshold, _state["live_est"], prof)
            except Exception as exc:  # one bad IPO must not break the board
                traceback.print_exc()
                ev = live_board.LiveEval(row={"symbol": ipo.symbol, "company": ipo.company, "status": ipo.status,
                                              "action": {"badge": "PENDING", "label": "PENDING",
                                                         "reason": f"{type(exc).__name__}: {exc}", "provisional": True}})
            rows.append(ev.row)
            evals[ipo.symbol] = ev
        rows.sort(key=lambda r: (order.get(r.get("status"), 9), r.get("close_date") or ""))
        _state["live_evals"] = evals
        past = past_board_data(threshold=threshold, _locked=True)["rows"][:8]
    sentiment = _overlay_live(evals)  # outside the lock: may wait on Google News / Reddit
    with _board_lock:
        return {"ok": True, "rows": rows, "recent_listed": past, "fetched_at": raw.get("fetched_at"), "sentiment": sentiment,
                "from_cache": raw.get("from_cache"), "errors": raw.get("errors") or [], "macro": raw.get("macro") or {},
                "hit_rate": hit, "hit_rate_n": hit_n, "backend": raw.get("backend"), "typical_gain_pct": typical,
                "tiers": _read_json(ACCURACY_JSON).get("tiers", [])}


def live_detail(symbol: str, threshold: float = 75.0, with_sentiment: bool = False) -> dict:
    ev = (_state.get("live_evals") or {}).get(symbol)
    if ev is None:
        live_board_data(threshold=threshold)
        ev = (_state.get("live_evals") or {}).get(symbol)
    if ev is None or ev.inp is None:
        return {"ok": False, "error": "Not enough data for this IPO yet (no price band)."}
    inp, cfg, notes = ev.inp, ev.config, dict(ev.notes)
    results = {m.value: _result_summary(score_ipo(inp, m, cfg)) for m in Mode} if inp.subscription else None
    out = {"ok": True, "company": inp.issue.company, "ipo_id": inp.issue.ipo_id, "symbol": symbol, "mode": notes["mode"],
           "snapshot_type": inp.snapshot_type.value, "decision_at": inp.decision_at.isoformat(), "verdicts": results,
           "gain": gain_block(notes, _state["live_est"]) if ev.row.get("gain") else
           {"available": False, "reason": "The validated listing-gain estimate starts on the closing day, when QIB demand is visible."},
           "messages": notes["messages"], "apply_threshold": notes["apply_threshold"], "row": ev.row,
           "stage1": ev.row.get("stage1"), "action": ev.row.get("action"),
           "accuracy": {"listing_gain": _read_json(ACCURACY_JSON), "verdict": _read_json(VERDICT_ACCURACY_JSON)},
           "form": form_from_input(inp, notes["mode"])}
    out["form"]["issue"]["ipo_id"] = inp.issue.ipo_id
    out["form"]["profile_symbol"] = symbol
    st = sentiment_settings()
    out["sentiment_settings"] = st
    out["row"] = {k: v for k, v in ev.row.items() if k != "adjusted"}
    if with_sentiment or st["enabled"]:
        sentiment_tracker.attach(out, inp.issue.company, (ev.row.get("action") or {}).get("badge"),
                                 (results or {}).get("DEFAULT", {}).get("verdict"))
    if st["enabled"]:
        out["adjusted"] = overlay_for(_core_of_live(ev), ev.parts or {}, out.get("external_sentiment"), st["weight"])
        out["row"]["adjusted"] = out["adjusted"]
    return out


def sentiment_for(symbol: str = "", company: str = "", badge: str | None = None, verdict: str | None = None) -> dict:
    """External sentiment for a live IPO (by symbol) or any company name. Read-only, 0% weight."""
    if symbol:
        ev = (_state.get("live_evals") or {}).get(symbol)
        if ev is None:
            return {"ok": False, "error": f"{symbol} is not on the live board"}
        company = ev.row.get("company") or symbol
        badge = (ev.row.get("action") or {}).get("badge")
        verdict = ev.row.get("verdict")
    if not company.strip():
        return {"ok": False, "error": "company or symbol required"}
    return {"ok": True, "company": company, "external_sentiment": sentiment_tracker.analyse(company, badge, verdict)}


def save_profile_from_form(form: dict) -> dict:
    symbol = str(form.get("profile_symbol") or "").strip().upper()
    if not symbol:
        raise FormError("Enter the NSE symbol to save this RHP data under")
    inp, _cfg, _notes = build_input({**form, "mode": "FULL"})
    if inp.fundamentals is None and inp.valuation is None and inp.anchor is None:
        raise FormError("Nothing to save: fill valuation, fundamentals or the anchor list first")
    profiles.save_rhp(symbol, inp.issue.company, inp.fundamentals, inp.valuation, inp.anchor, "manual", inp.issue.mcap_cr)
    with _board_lock:
        _state["live_evals"] = {}
    return {"ok": True, "message": f"Saved for {symbol}. The live board will use it on the next refresh."}


def enrich_once() -> None:
    """Background job: refresh live data, store auto facts per IPO, pull recent listings."""
    try:
        raw = nse_live.fetch_live(max_age_s=300)
        client = None
        for d in raw.get("ipos", []):
            profiles.update_auto(d["symbol"], d["company"], {k: d.get(k) for k in (
                "industry", "rhp_url", "fresh_cr", "ofs_cr", "issue_size_cr", "lot_size", "price_low", "price_high",
                "route_inferred", "open_date", "close_date", "status", "documents")})
            _log_snapshot(nse_live.LiveIPO.from_dict(d))
            try:  # RHP / anchor documents from NSE: parsed once, never overwrites the owner's own RHP data
                client = client or nse_live.NSEClient()
                status = rhp_fetcher.ingest(nse_live.LiveIPO.from_dict(d), client)
                if status.get("saved"):
                    with _board_lock:
                        _state["live_evals"] = {}
            except Exception as exc:
                print(f"[enricher] documents for {d.get('symbol')}: {type(exc).__name__}: {exc}")
    except Exception as exc:
        print(f"[enricher] live refresh failed: {type(exc).__name__}: {exc}")
    try:
        last = live_board.load_history()["listing_date"].max().date()
        got = nse_live.fetch_recent_listed(after=last, max_age_s=6 * 3600)
        if not got.get("from_cache"):
            with _board_lock:
                _state["hist"] = None
                _state["past"] = {}
    except Exception as exc:
        print(f"[enricher] recent listings failed: {type(exc).__name__}: {exc}")


def _enricher_loop(every_s: int = 600) -> None:
    while True:
        enrich_once()
        time.sleep(every_s)


def past_board_data(refresh: bool = False, threshold: float = 75.0, _locked: bool = False) -> dict:
    from contextlib import nullcontext
    with (nullcontext() if _locked else _board_lock):
        errors: list[str] = []
        if refresh:
            last = live_board.load_history()["listing_date"].max().date()
            try:
                got = nse_live.fetch_recent_listed(after=last, max_age_s=0)
                errors = got.get("errors") or []
            except nse_live.NSEError as exc:
                errors = [str(exc)]
            _state["hist"] = None
            _state["past"] = {}
        if threshold not in _state["past"]:
            _state["past"][threshold] = live_board.past_table(_history(), apply_threshold=threshold)
        rows = _state["past"][threshold]
        decided = [r for r in rows if r["verdict"] == "HIGH_CONFIDENCE_APPLY"]
        wins = sum(1 for r in decided if r["actual_open_pct"] >= 0)
        by_signal = {}
        for code in ("STRONG_APPLY", "APPLY_GOOD", "WATCH_MODERATE", "AVOID"):
            sel = [r for r in rows if r["action"] == code]
            by_signal[code] = {"n": len(sel), "opened_at_or_above_issue": sum(1 for r in sel if r["actual_open_pct"] >= 0),
                               "avg_open_pct": round(sum(r["actual_open_pct"] for r in sel) / len(sel), 1) if sel else None}
        return {"ok": True, "rows": rows, "errors": errors, "n": len(rows), "by_signal": by_signal,
                "apply_n": len(decided), "apply_wins": wins,
                "latest_listing": rows[0]["listing_date"] if rows else None,
                "recent_from_nse": len(_recent_cached())}


APP_FEATURES = {
    "external_sentiment": "sentiment_tracker.py (next to app.py); OFF by default, switch in the status bar, 5-20% weight when ON",
    "rhp_fetcher": "rhp_fetcher.py (next to app.py), runs every 10 minutes in the background",
    "macro_header_fix": "ipo_engine/nse_live.py pct_change + clean_macro",
}


def meta() -> dict:
    saved = sorted((p.name for p in HISTORY_DIR.glob("*.json")), reverse=True)[:200] if HISTORY_DIR.exists() else []
    return {"examples": [c.name for c in CASES], "saved": saved, "model_version": MODEL_VERSION,
            "app_file": str(Path(__file__).resolve()), "features": APP_FEATURES, "sentiment": sentiment_settings(),
            "accuracy": {"listing_gain": _read_json(ACCURACY_JSON), "verdict": _read_json(VERDICT_ACCURACY_JSON)}}


def other_instance(port: int = 8501) -> str | None:
    """Version string of another copy of this app already answering on `port` (None if nothing is there)."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/meta", timeout=1.5) as r:
            return str(json.loads(r.read() or b"{}").get("model_version") or "an older version (no version reported)")
    except Exception:
        return None


class Handler(BaseHTTPRequestHandler):
    server_version = "IPOResearchLocal/1.0"

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj: dict, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802
        try:
            self._get()
        except Exception as exc:  # keep the page alive and show the reason
            traceback.print_exc()
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}", "rows": []}, 500)

    def _get(self) -> None:
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path in ("/", "/index.html"):
            self._send(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/api/meta":
            self._json(meta())
        elif url.path == "/api/settings":
            self._json({"ok": True, "sentiment": sentiment_settings()})
        elif url.path == "/api/live":
            self._json(live_board_data(refresh=(q.get("refresh") or ["0"])[0] == "1", threshold=_threshold(q)))
        elif url.path == "/api/live/detail":
            self._json(live_detail((q.get("symbol") or [""])[0].upper(), _threshold(q), (q.get("sentiment") or ["0"])[0] == "1"))
        elif url.path == "/api/sentiment":
            self._json(sentiment_for((q.get("symbol") or [""])[0].upper(), (q.get("company") or [""])[0],
                                     (q.get("badge") or [None])[0], (q.get("verdict") or [None])[0]))
        elif url.path == "/api/past":
            self._json(past_board_data(refresh=(q.get("refresh") or ["0"])[0] == "1", threshold=_threshold(q)))
        elif url.path == "/api/example":
            name = (q.get("name") or [""])[0]
            case = next((c for c in CASES if c.name == name), None)
            if case is None:
                self._json({"ok": False, "error": "unknown example"}, 404)
            else:
                self._json({"ok": True, "form": form_from_input(case.engine_input, "FULL"),
                            "note": "Example inputs are partly illustrative (see ipo_engine/cases.py)."})
        elif url.path == "/api/saved":
            fname = Path((q.get("file") or [""])[0]).name  # no path traversal
            data = _read_json(HISTORY_DIR / fname)
            self._json({"ok": bool(data), "form": data.get("form"), "result": data.get("result")}, 200 if data else 404)
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path not in ("/api/score", "/api/profile", "/api/settings/sentiment"):
            self._send(404, b"not found", "text/plain")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            try:
                form = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                self._json({"ok": False, "error": "the request body is not valid JSON"}, 400)
                return
            if path == "/api/settings/sentiment":
                self._json(save_sentiment_settings(form))
            else:
                self._json(score_form(form) if path == "/api/score" else save_profile_from_form(form))
        except (FormError, ValueError) as exc:
            self._json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:  # show the problem on the page instead of a dead button
            traceback.print_exc()
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)

    def log_message(self, fmt: str, *args) -> None:  # keep the console quiet
        return


def _free_port(start: int) -> int:
    for port in range(start, start + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise SystemExit("No free port found between %d and %d" % (start, start + 29))


def make_server(port: int = 8501) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(("127.0.0.1", _free_port(port)), Handler)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Local IPO Model Research Score web app")
    ap.add_argument("--port", type=int, default=8501)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--no-enricher", action="store_true", help="do not fetch NSE in the background")
    args, _unknown = ap.parse_known_args(argv)  # Spyder may pass extra arguments
    estimator()  # load history once so the first request is fast
    old = other_instance(args.port)
    if old is not None:
        print("=" * 78)
        print(f"WARNING: another copy of this app ({old}) is already running at http://127.0.0.1:{args.port}")
        print("         That tab shows the OLD code. Close the other Python / Spyder / Streamlit window,")
        print("         or use the new address printed below.")
        print("=" * 78)
    httpd = make_server(args.port)
    if not args.no_enricher:
        threading.Thread(target=_enricher_loop, daemon=True, name="enricher").start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    print(f"IPO Model Research Score {MODEL_VERSION} is running at {url}")
    print(f"Code: {Path(__file__).resolve()}")
    print("Press Ctrl+C (or Spyder's stop button) to stop.")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        httpd.server_close()


# ----------------------------------------------------------------------------- streamlit run app.py

def running_under_streamlit() -> bool:
    if "streamlit" not in sys.modules:  # plain `python app.py` never imports streamlit
        return False
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
        try:
            return get_script_run_ctx(suppress_warning=True) is not None
        except TypeError:
            return get_script_run_ctx() is not None
    except Exception:
        return False


def streamlit_entry() -> None:
    """`streamlit run app.py`: start the dashboard server once (port 8601, Streamlit keeps 8501) and embed it."""
    import streamlit as st

    st.set_page_config(page_title=f"IPO Model Research Score {MODEL_VERSION}", layout="wide")

    @st.cache_resource
    def _server() -> int:
        estimator()
        httpd = make_server(8601)
        threading.Thread(target=httpd.serve_forever, daemon=True, name="dashboard").start()
        threading.Thread(target=_enricher_loop, daemon=True, name="enricher").start()
        return httpd.server_address[1]

    port = _server()
    url = f"http://127.0.0.1:{port}"
    st.caption(f"IPO Model Research Score {MODEL_VERSION}. The dashboard below also runs on its own at {url} "
               f"(code: {Path(__file__).resolve()}).")
    st.link_button("Open the dashboard in its own tab", url)
    if hasattr(st, "iframe"):  # Streamlit 1.5x+
        st.iframe(url + "/", height=2400)
    else:  # older Streamlit
        import streamlit.components.v1 as components
        components.iframe(url + "/", height=2400, scrolling=True)


if __name__ == "__main__":
    if running_under_streamlit():
        streamlit_entry()
    else:
        main()
