"""Map engine objects to Supabase rows (used by Phase-2 workers and the schema test)."""

from __future__ import annotations

from typing import Any

from .models import EngineInput, ScoreResult
from .scoring_engine import hashed_payload


def verdict_row(inp: EngineInput, result: ScoreResult) -> dict[str, Any]:
    """Row for public.score_verdicts. The DB re-checks sha256(hashed_payload) == sha256_hash."""
    p = result.pillars
    return {
        "ipo_id": result.ipo_id,
        "model_version": result.model_version,
        "mode": result.mode.value,
        "snapshot_type": result.snapshot_type.value,
        "decision_at": result.decision_at.isoformat(),
        "p_subscription": p["subscription"].points,
        "p_valuation": p["valuation"].points,
        "p_anchor": p["anchor"].points,
        "p_fundamentals": p["fundamentals"].points,
        "p_macro": p["macro"].points,
        "divergence_penalty": result.divergence_penalty,
        "total_score": result.total_score,
        "regime": result.regime,
        "vetoes": [v.model_dump() for v in result.vetoes],
        "gates_failed": result.gates_failed,
        "verdict": result.verdict.value,
        "input_json": inp.model_dump(mode="json"),
        "result_json": result.model_dump(mode="json"),
        "hashed_payload": hashed_payload(result),
        "input_hash": result.input_hash,
        "config_hash": result.config_hash,
        "sha256_hash": result.sha256_hash,
    }


def ipo_row(inp: EngineInput) -> dict[str, Any]:
    i = inp.issue
    return {
        "id": i.ipo_id, "company": i.company, "board": "MAINBOARD", "route": i.route.value,
        "sector": i.sector, "sector_class": i.sector_class.value, "price_low": i.price_band_low,
        "price_high": i.cap_price, "lot_size": i.lot_size, "issue_size_cr": i.issue_size_cr,
        "fresh_cr": i.fresh_cr, "ofs_cr": i.ofs_cr, "post_issue_shares": i.post_issue_shares,
        "open_date": i.open_date.isoformat() if i.open_date else None,
        "close_date": i.close_date.isoformat() if i.close_date else None,
    }
