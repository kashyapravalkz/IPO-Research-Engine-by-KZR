"""Per-IPO profile cache: data/ipo_profiles/<SYMBOL>.json.

Each profile has two parts, merged automatically into the live board:
  auto  facts the app fetched from NSE (issue structure, lot, band, industry, RHP link). Rewritten
        on every refresh by the background enricher.
  rhp   fundamentals / valuation / anchor book in the engine's own JSON shape. Filled by the
        Phase-2 document parser, or once by the app owner from the "Score manually" tab. Never
        overwritten by the enricher. End users never have to type anything.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .models import IST, AnchorBook, Fundamentals, Valuation

ROOT = Path(__file__).resolve().parents[1]
PROFILE_DIR = ROOT / "data" / "ipo_profiles"
# Zero-GMP firewall: nothing that names grey-market premium, kostak or subject-to-sauda is ever stored.
GMP_TERMS = re.compile(r"(?<![a-z])(gmp|grey[\s_-]*market|gray[\s_-]*market|kostak|subject[\s_-]*to[\s_-]*sauda)(?![a-z])", re.I)


class FirewallError(ValueError):
    pass


def firewall_check(obj: Any, where: str = "profile") -> None:
    """Raise FirewallError if any key or text value mentions grey-market data."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if GMP_TERMS.search(str(k)):
                raise FirewallError(f"{where}: field '{k}' looks like grey-market data; refused")
            firewall_check(v, f"{where}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            firewall_check(v, f"{where}[{i}]")
    elif isinstance(obj, str) and GMP_TERMS.search(obj):
        raise FirewallError(f"{where}: text mentions grey-market data; refused")


def _path(symbol: str) -> Path:
    safe = re.sub(r"[^A-Z0-9_-]", "", symbol.upper())
    if not safe:
        raise ValueError("symbol required")
    return PROFILE_DIR / f"{safe}.json"


def load_profile(symbol: str) -> dict[str, Any]:
    try:
        return json.loads(_path(symbol).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write(symbol: str, profile: dict[str, Any]) -> None:
    firewall_check(profile)
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    profile["updated_at"] = datetime.now(IST).isoformat(timespec="seconds")
    tmp = _path(symbol).with_suffix(".tmp")
    tmp.write_text(json.dumps(profile, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(_path(symbol))


def update_auto(symbol: str, company: str, auto: dict[str, Any]) -> dict[str, Any]:
    prof = load_profile(symbol)
    prof.update({"symbol": symbol.upper(), "company": company})
    keep = {k: v for k, v in (prof.get("auto") or {}).items() if k == "documents_status"}
    prof["auto"] = {**keep, **{k: v for k, v in auto.items() if v not in (None, "", [])},
                    "fetched_at": datetime.now(IST).isoformat(timespec="seconds")}
    _write(symbol, prof)
    return prof


def save_rhp(symbol: str, company: str, fundamentals: Fundamentals | None, valuation: Valuation | None,
             anchor: AnchorBook | None, source: str, post_issue_mcap_cr: float | None = None) -> dict[str, Any]:
    prof = load_profile(symbol)
    prof.update({"symbol": symbol.upper(), "company": company or prof.get("company")})
    rhp = dict(prof.get("rhp") or {})
    if source == "auto_parser" and rhp.get("source") == "manual":
        return prof  # the owner's own numbers always win
    for key, obj in (("fundamentals", fundamentals), ("valuation", valuation), ("anchor", anchor)):
        if obj is not None:
            rhp[key] = obj.model_dump(mode="json")
    if post_issue_mcap_cr:
        rhp["post_issue_mcap_cr"] = round(float(post_issue_mcap_cr), 2)
    rhp.update({"source": source, "saved_at": datetime.now(IST).isoformat(timespec="seconds")})
    prof["rhp"] = rhp
    _write(symbol, prof)
    return prof


def engine_parts(profile: dict[str, Any]) -> tuple[Fundamentals | None, Valuation | None, AnchorBook | None, list[str]]:
    """Validated engine objects from a profile; broken parts are skipped with a note."""
    rhp = profile.get("rhp") or {}
    notes: list[str] = []
    out: list[Any] = []
    for key, model in (("fundamentals", Fundamentals), ("valuation", Valuation), ("anchor", AnchorBook)):
        raw = rhp.get(key)
        if raw is None:
            out.append(None)
            continue
        try:
            out.append(model.model_validate(raw))
        except ValidationError as exc:
            out.append(None)
            notes.append(f"profile {key} ignored: {exc.errors()[0].get('msg', 'invalid')}")
    return out[0], out[1], out[2], notes
