"""Convert between the local web app's form JSON and the engine's EngineInput.

Two modes:
  QUICK  subscription (+ optional macro) only, scored with BACKTEST_CONFIG. This is exactly the
         configuration that was backtested on 2022-2026 Mainboard IPOs, so its accuracy is known.
  FULL   every section, scored with the LOCKED live rules (missing RHP data -> 40% credit and the
         G4 gate, so APPLY needs valuation + fundamentals). Not yet validated on history.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from typing import Any

from .config import BACKTEST_CONFIG, LOCKED_CONFIG, EngineConfig
from .haircut import apply_visibility_haircut
from .models import (
    IST,
    AnchorBook,
    AnchorEntry,
    EngineInput,
    FinancialYear,
    Fundamentals,
    IssueInfo,
    MacroSnapshot,
    Peer,
    Route,
    SectorClass,
    SnapshotType,
    SubscriptionSnapshot,
    SubscriptionSource,
    Valuation,
)

FINAL_TO_LIVE = 0.80


class FormError(ValueError):
    """User-facing input problem (shown on the page)."""


def num(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace("₹", "").replace("%", "").rstrip("xX").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError as exc:
        raise FormError(f"'{v}' is not a number") from exc


def num_list(text: Any) -> list[float]:
    if text is None:
        return []
    parts = [p for p in re.split(r"[,\s;]+", str(text).strip()) if p]
    return [float(n) for n in (num(p) for p in parts) if n is not None]


def _prev_business_day(d: date) -> date:
    p = d - timedelta(days=1)
    while p.weekday() >= 5:
        p -= timedelta(days=1)
    return p


def _slug(text: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^A-Za-z0-9]+", "-", text.upper())).strip("-")[:40] or "IPO"


def _clock(text: Any, default: time) -> time:
    if not text:
        return default
    m = re.match(r"^\s*(\d{1,2})[:.](\d{2})\s*$", str(text))
    if not m:
        raise FormError(f"time '{text}' must look like 15:10")
    return time(int(m.group(1)), int(m.group(2)))


def _parse_anchor_lines(text: str) -> list[AnchorEntry]:
    entries = []
    for line_no, line in enumerate(str(text or "").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^(.*?)[,\t|;-]+\s*₹?\s*([\d.,]+)\s*(cr|crore)?\s*$", line, flags=re.IGNORECASE)
        if not m:
            raise FormError(f"anchor line {line_no} must be 'Name, amount in Rs crore' (got: {line[:60]})")
        amount = num(m.group(2))
        if not amount or amount <= 0:
            raise FormError(f"anchor line {line_no}: amount must be positive")
        entries.append(AnchorEntry(name=m.group(1).strip(" ,"), amount_cr=amount))
    return entries


def build_input(form: dict[str, Any], now: datetime | None = None) -> tuple[EngineInput, EngineConfig, dict[str, Any]]:
    """Form JSON -> (EngineInput, config, notes). Raises FormError with a readable message."""
    now = (now or datetime.now(IST)).astimezone(IST)
    mode = str(form.get("mode") or "QUICK").upper()
    notes: dict[str, Any] = {"mode": mode, "messages": []}
    iss = form.get("issue") or {}
    company = str(iss.get("company") or "").strip()
    cap = num(iss.get("cap_price"))
    if not company:
        raise FormError("Company name is required")
    if not cap or cap <= 0:
        raise FormError("Upper price band (issue price) is required")
    close_d = date.fromisoformat(iss["close_date"]) if iss.get("close_date") else now.date()
    route = Route.REG_6_2 if str(iss.get("route")) == "REG_6_2" else Route.REG_6_1
    sector_class = SectorClass.BFSI if str(iss.get("sector_class")) == "BFSI" else SectorClass.NON_FINANCIAL
    shares = num(iss.get("post_issue_shares"))
    lot = num(iss.get("lot_size"))
    try:
        issue = IssueInfo(
            ipo_id=str(iss.get("ipo_id") or f"{_slug(company)}-{close_d.year}"),
            company=company, route=route, sector_class=sector_class, sector=(iss.get("sector") or None),
            cap_price=cap, price_band_low=num(iss.get("price_band_low")), issue_size_cr=num(iss.get("issue_size_cr")),
            fresh_cr=num(iss.get("fresh_cr")), ofs_cr=num(iss.get("ofs_cr")),
            post_issue_shares=shares, post_issue_mcap_cr=num(iss.get("post_issue_mcap_cr")),
            close_date=close_d, lot_size=int(lot) if lot else None,
        )
    except ValueError as exc:
        raise FormError(_pretty(exc)) from exc

    snapshot = SnapshotType.FINAL_D3_1515 if str(form.get("snapshot_type")) == "FINAL_D3_1515" else SnapshotType.PRELIM
    if snapshot == SnapshotType.FINAL_D3_1515:
        decision_at = datetime.combine(close_d, time(15, 15), tzinfo=IST)
    else:
        decision_at = now.replace(microsecond=0)

    # ---------------- subscription
    s = form.get("subscription") or {}
    sub = None
    qib, total = num(s.get("qib_x")), num(s.get("total_x"))
    nii, bnii, snii, retail = num(s.get("nii_x")), num(s.get("bnii_x")), num(s.get("snii_x")), num(s.get("retail_x"))
    final_numbers = str(s.get("numbers_basis")) == "FINAL_EOD"
    if qib is not None:
        if total is None:
            raise FormError("Total subscription (x) is required with QIB")
        if final_numbers:
            hc = apply_visibility_haircut(qib, nii, bnii, snii, retail, total, FINAL_TO_LIVE, route)
            qib, nii, bnii, snii, total = hc["qib_x"], hc["nii_x"], hc["bnii_x"], hc["snii_x"], hc["total_x"]
            notes["messages"].append("End-of-day numbers were scaled to their 15:15 equivalent (QIB/NII x 0.80), "
                                     "the same way the backtest treated history.")
        if snapshot == SnapshotType.FINAL_D3_1515:
            captured = datetime.combine(close_d, _clock(s.get("read_at"), time(15, 10)), tzinfo=IST)
        else:
            captured = decision_at
        try:
            sub = SubscriptionSnapshot(captured_at=captured, source=SubscriptionSource.MANUAL, qib_x=qib, nii_x=nii,
                                       bnii_x=bnii, snii_x=snii, retail_x=retail, total_x=total,
                                       qib_d2_close_x=num(s.get("qib_d2_close_x")))
        except ValueError as exc:
            raise FormError(_pretty(exc)) from exc
    notes["final_numbers"] = final_numbers
    notes["raw_subscription"] = {"qib_x": num(s.get("qib_x")), "nii_x": num(s.get("nii_x")), "bnii_x": num(s.get("bnii_x")),
                                 "snii_x": num(s.get("snii_x")), "retail_x": num(s.get("retail_x"))}

    # ---------------- macro (both modes)
    m = form.get("macro") or {}
    macro = None
    mvals = {k: num(m.get(k)) for k in ("nifty_close", "nifty_dma50", "nifty_dma200", "nifty_5d_ret_pct", "india_vix",
                                        "midcap150_20d_ret_pct", "trailing_hit_rate_pct", "sector_trailing_listing_median_pct")}
    if any(v is not None for v in mvals.values()):
        hit = mvals.pop("trailing_hit_rate_pct")
        try:
            macro = MacroSnapshot(as_of=_prev_business_day(decision_at.date()),
                                  trailing_hit_rate=None if hit is None else hit / 100.0,
                                  trailing_n=10 if hit is not None else 0, **mvals)
        except ValueError as exc:
            raise FormError(_pretty(exc)) from exc

    valuation = fundamentals = anchor = None
    if mode == "FULL":
        v = form.get("valuation") or {}
        pes, evs = num_list(v.get("peer_pe")), num_list(v.get("peer_ev_ebitda"))
        pbs, roes = num_list(v.get("peer_pb")), num_list(v.get("peer_roe"))
        n = max(len(pes), len(evs), len(pbs), len(roes))
        if n:
            def at(xs: list[float], i: int) -> float | None:
                return xs[i] if i < len(xs) else None
            valuation = Valuation(peers=[Peer(name=f"Peer {i + 1}", pe=at(pes, i), ev_ebitda=at(evs, i), pb=at(pbs, i),
                                              roe_pct=at(roes, i)) for i in range(n)])
        elif v.get("no_listed_peers"):
            valuation = Valuation(peers=[])

        f = form.get("fundamentals") or {}
        years = []
        for i, y in enumerate(f.get("years") or []):
            rev, pat = num(y.get("revenue_cr")), num(y.get("pat_cr"))
            if rev is None or pat is None:
                continue
            years.append(FinancialYear(label=str(y.get("label") or f"FY{i + 1}"), revenue_cr=rev, pat_cr=pat,
                                       ebitda_cr=num(y.get("ebitda_cr")), cfo_cr=num(y.get("cfo_cr"))))
        if years:
            try:
                fundamentals = Fundamentals(
                    years=years, net_worth_pre_cr=num(f.get("net_worth_pre_cr")), total_debt_pre_cr=num(f.get("total_debt_pre_cr")),
                    cash_pre_cr=num(f.get("cash_pre_cr")), total_assets_cr=num(f.get("total_assets_cr")),
                    capex_cr=num(f.get("capex_cr")), working_capital_cr=num(f.get("working_capital_cr")),
                    debt_repayment_cr=num(f.get("debt_repayment_cr")), gcp_cr=num(f.get("gcp_cr")),
                    unidentified_acquisitions_cr=num(f.get("unidentified_acquisitions_cr")),
                    promoter_post_pct=num(f.get("promoter_post_pct")), no_identifiable_promoter=bool(f.get("no_identifiable_promoter")),
                    waca_18m_inr=num(f.get("waca_18m_inr")), waca_not_applicable=bool(f.get("waca_not_applicable")),
                    litigation_contingent_cr=num(f.get("litigation_contingent_cr")), rpt_pct_revenue=num(f.get("rpt_pct_revenue")),
                    auditor_qualification=bool(f.get("auditor_qualification")), auditor_resigned_24m=bool(f.get("auditor_resigned_24m")),
                    enforcement_action=bool(f.get("enforcement_action")), wilful_defaulter=bool(f.get("wilful_defaulter")),
                )
            except ValueError as exc:
                raise FormError(_pretty(exc)) from exc

        a = form.get("anchor") or {}
        if a.get("no_anchor_portion"):
            anchor = AnchorBook(has_anchor_portion=False)
        else:
            entries = _parse_anchor_lines(a.get("entries_text") or "")
            if entries:
                anchor = AnchorBook(anchor_price=num(a.get("anchor_price")), entries=entries)
        config = LOCKED_CONFIG
    else:
        config = BACKTEST_CONFIG
        if any(_has_content(form.get(k)) for k in ("valuation", "fundamentals", "anchor")):
            notes["messages"].append("Quick mode ignores valuation, anchor and fundamentals so the result matches the backtested setup.")
    t = num(form.get("apply_threshold"))
    if t is not None and t != config.apply_threshold:
        if not 50 <= t <= 95:
            raise FormError("APPLY threshold must be between 50 and 95")
        config = config.model_copy(update={"apply_threshold": t})
    notes["apply_threshold"] = config.apply_threshold
    if macro is None:
        notes["messages"].append("Macro fields are blank: the score uses subscription alone (the backtest also had market data).")

    inp = EngineInput(issue=issue, fundamentals=fundamentals, valuation=valuation, anchor=anchor, subscription=sub,
                      macro=macro, snapshot_type=snapshot, decision_at=decision_at)
    amount = num(form.get("application_amount_inr"))
    if amount is None:
        amount = (lot * cap) if lot else 15000.0
    notes["application_amount_inr"] = amount
    return inp, config, notes


def _has_content(obj: Any) -> bool:
    if isinstance(obj, dict):
        return any(_has_content(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_content(v) for v in obj)
    if isinstance(obj, bool):
        return obj
    return obj not in (None, "")


def _pretty(exc: Exception) -> str:
    text = str(exc)
    msgs = re.findall(r"\n([^\n]+)\n\s+(?:Value error, )?([^\[\n]+)", text)
    if msgs:
        return "; ".join(f"{field.strip()}: {msg.strip()}" for field, msg in msgs)
    return text.splitlines()[-1] if text else "invalid input"


def form_from_input(inp: EngineInput, mode: str = "FULL") -> dict[str, Any]:
    """EngineInput -> form JSON (used for the built-in examples)."""
    i = inp.issue
    form: dict[str, Any] = {
        "mode": mode,
        "snapshot_type": inp.snapshot_type.value,
        "issue": {"company": i.company, "ipo_id": i.ipo_id, "cap_price": i.cap_price, "price_band_low": i.price_band_low,
                  "issue_size_cr": i.issue_size_cr, "fresh_cr": i.fresh_cr, "ofs_cr": i.ofs_cr, "lot_size": i.lot_size,
                  "route": i.route.value, "sector_class": i.sector_class.value, "sector": i.sector,
                  "post_issue_shares": i.post_issue_shares, "post_issue_mcap_cr": i.post_issue_mcap_cr,
                  "close_date": i.close_date.isoformat() if i.close_date else None},
        "subscription": {}, "macro": {}, "valuation": {}, "fundamentals": {}, "anchor": {},
    }
    if inp.subscription:
        s = inp.subscription
        form["subscription"] = {"qib_x": s.qib_x, "nii_x": s.nii_x, "bnii_x": s.bnii_x, "snii_x": s.snii_x,
                                "retail_x": s.retail_x, "total_x": s.total_x, "qib_d2_close_x": s.qib_d2_close_x,
                                "read_at": s.captured_at.astimezone(IST).strftime("%H:%M"), "numbers_basis": "LIVE_1515"}
    if inp.macro:
        mm = inp.macro
        form["macro"] = {"nifty_close": mm.nifty_close, "nifty_dma50": mm.nifty_dma50, "nifty_dma200": mm.nifty_dma200,
                         "nifty_5d_ret_pct": mm.nifty_5d_ret_pct, "india_vix": mm.india_vix,
                         "midcap150_20d_ret_pct": mm.midcap150_20d_ret_pct,
                         "trailing_hit_rate_pct": None if mm.trailing_hit_rate is None else round(mm.trailing_hit_rate * 100, 2),
                         "sector_trailing_listing_median_pct": mm.sector_trailing_listing_median_pct}
    if inp.valuation is not None:
        ps = inp.valuation.peers

        def join(vals: list[float | None]) -> str:
            return ", ".join("" if v is None else f"{v:g}" for v in vals) if any(v is not None for v in vals) else ""
        form["valuation"] = {"peer_pe": join([p.pe_value for p in ps]), "peer_ev_ebitda": join([p.ev_ebitda for p in ps]),
                             "peer_pb": join([p.pb_value for p in ps]), "peer_roe": join([p.roe_pct for p in ps]),
                             "no_listed_peers": not ps}
    if inp.fundamentals is not None:
        f = inp.fundamentals
        form["fundamentals"] = {
            "years": [{"label": y.label, "revenue_cr": y.revenue_cr, "ebitda_cr": y.ebitda_cr, "pat_cr": y.pat_cr,
                       "cfo_cr": y.cfo_cr} for y in f.years],
            **{k: getattr(f, k) for k in ("net_worth_pre_cr", "total_debt_pre_cr", "cash_pre_cr", "total_assets_cr", "capex_cr",
                                          "working_capital_cr", "debt_repayment_cr", "gcp_cr", "unidentified_acquisitions_cr",
                                          "promoter_post_pct", "no_identifiable_promoter", "waca_18m_inr", "waca_not_applicable",
                                          "litigation_contingent_cr", "rpt_pct_revenue", "auditor_qualification",
                                          "auditor_resigned_24m", "enforcement_action", "wilful_defaulter")},
        }
    if inp.anchor is not None:
        form["anchor"] = {"no_anchor_portion": not inp.anchor.has_anchor_portion, "anchor_price": inp.anchor.anchor_price,
                          "entries_text": "\n".join(f"{e.name}, {e.amount_cr:g}" for e in inp.anchor.entries)}
    return form
