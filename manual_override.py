"""60-second manual override for Day-3 subscription numbers (when NSE returns HTTP 403).

Type the category multiples you see on the NSE/BSE bid-details page; the script writes a
validated MANUAL SubscriptionSnapshot to data/overrides/overrides.jsonl (append-only, each
line SHA-256 stamped) and, with --rescore, re-runs the engine on an EngineInput file.

    # fully interactive
    python manual_override.py --ipo-id SKYWAYS-2026

    # one-liner, then rescore the FINAL snapshot
    python manual_override.py --ipo-id SKYWAYS-2026 --qib 139.69 --bnii 95.1 --snii 71.5 \
        --retail 25.4 --total 71.25 --rescore examples/skyways_air_input.json --final

Phase 2 pushes the same JSON line to the Supabase `subscription_snapshots` table.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

from ipo_engine.models import IST, EngineInput, Mode, SnapshotType, SubscriptionSnapshot, SubscriptionSource
from ipo_engine.scoring_engine import canonical_json, score_ipo, sha256_hex

OVERRIDE_LOG = Path("data/overrides/overrides.jsonl")


def _ask(label: str, current: float | None, required: bool) -> float | None:
    while current is None:
        raw = input(f"{label}{'' if required else ' (Enter to skip)'}: ").strip().lower().rstrip("x")
        if not raw and not required:
            return None
        try:
            current = float(raw)
        except ValueError:
            print("  enter a number like 139.69")
    return current


def _parse_ts(text: str | None) -> datetime:
    if not text:
        return datetime.now(IST).replace(microsecond=0)
    ts = datetime.fromisoformat(text)
    return ts if ts.tzinfo else ts.replace(tzinfo=IST)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Manual Day-3 subscription override")
    ap.add_argument("--ipo-id", required=True)
    ap.add_argument("--qib", type=float, help="QIB ex-anchor, times")
    ap.add_argument("--bnii", type=float, help="bNII (>10 lakh), times")
    ap.add_argument("--snii", type=float, help="sNII (2-10 lakh), times")
    ap.add_argument("--nii", type=float, help="overall NII, if no split is shown")
    ap.add_argument("--retail", type=float)
    ap.add_argument("--total", type=float)
    ap.add_argument("--qib-d2", type=float, help="Day-2 close QIB (display-only velocity)")
    ap.add_argument("--at", help="Time the numbers were read, ISO (default: now, IST)")
    ap.add_argument("--source", choices=["MANUAL", "NSE", "BSE"], default="MANUAL")
    ap.add_argument("--rescore", help="EngineInput JSON to re-score with this snapshot")
    ap.add_argument("--final", action="store_true", help="Score as FINAL_D3_1515 (default PRELIM)")
    ap.add_argument("--decision-at", help="Decision time for --rescore (default: --at)")
    args = ap.parse_args(argv)

    qib = _ask("QIB (ex-anchor) x", args.qib, True)
    bnii = _ask("bNII x", args.bnii, False) if args.nii is None else None
    snii = _ask("sNII x", args.snii, False) if args.nii is None else None
    retail = _ask("Retail x", args.retail, False)
    total = _ask("Total x", args.total, True)
    snap = SubscriptionSnapshot(
        captured_at=_parse_ts(args.at), source=SubscriptionSource(args.source), qib_x=qib, nii_x=args.nii,
        bnii_x=bnii, snii_x=snii, retail_x=retail, total_x=total, qib_d2_close_x=args.qib_d2,
    )
    record = {"ipo_id": args.ipo_id, "snapshot": snap.model_dump(mode="json"),
              "entered_at": datetime.now(IST).replace(microsecond=0).isoformat()}
    record["sha256"] = sha256_hex(canonical_json(record))
    OVERRIDE_LOG.parent.mkdir(parents=True, exist_ok=True)
    with OVERRIDE_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(f"saved MANUAL snapshot for {args.ipo_id} -> {OVERRIDE_LOG} (sha256 {record['sha256'][:12]}...)")

    if args.rescore:
        base = EngineInput.model_validate_json(Path(args.rescore).read_text(encoding="utf-8"))
        if base.issue.ipo_id != args.ipo_id:
            raise SystemExit(f"--rescore file is for {base.issue.ipo_id}, not {args.ipo_id}")
        inp = base.model_copy(update={
            "subscription": snap,
            "snapshot_type": SnapshotType.FINAL_D3_1515 if args.final else SnapshotType.PRELIM,
            "decision_at": _parse_ts(args.decision_at or args.at),
        })
        inp = EngineInput.model_validate(inp.model_dump())  # re-validate the edited input
        for mode in Mode:
            r = score_ipo(inp, mode)
            vetoes = ",".join(v.code for v in r.vetoes) or "none"
            print(f"{mode.value:7s} score {r.total_score:5.1f}  {r.verdict.value:22s} vetoes={vetoes} gates={r.gates_failed or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
