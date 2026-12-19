"""Day-by-day subscription log, so the Day 1-2 growth priors can be fitted on real data.

No public dataset holds intraday or day-wise category subscription for past Mainboard IPOs, so the early estimate
starts from blueprint priors (listing_gain.DEFAULT_GROWTH_PRIORS). Every time the app reads NSE it appends the
numbers to data/subscription_log/<SYMBOL>.csv. Once an IPO has listed, its final numbers are known, and
`python tools/calibrate_early.py` fits "final / numbers at this point of bidding" for retail and NII. With 20+
logged IPOs the fitted values replace the defaults automatically (data/early_growth_priors.json).
"""

from __future__ import annotations

import csv
import json
import math
import re
from pathlib import Path
from statistics import median, pstdev
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LOG_DIR = ROOT / "data" / "subscription_log"
FIELDS = ["as_of", "progress", "qib_x", "nii_x", "bnii_x", "snii_x", "retail_x", "total_x"]
KNOTS = (0.3, 1.0, 2.0)


def _key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())[:14]


def record(ipo: Any, progress: float, log_dir: Path | None = None) -> bool:
    """Append one snapshot (skips duplicates and IPOs without numbers). Returns True when a row was written."""
    if ipo.subscription_as_of is None or ipo.total_x is None:
        return False
    d = Path(log_dir or LOG_DIR)
    d.mkdir(parents=True, exist_ok=True)
    meta = d / f"{ipo.symbol}.json"
    if not meta.exists():
        meta.write_text(json.dumps({"symbol": ipo.symbol, "company": ipo.company, "price_high": ipo.price_high,
                                    "open_date": ipo.open_date.isoformat() if ipo.open_date else None,
                                    "close_date": ipo.close_date.isoformat() if ipo.close_date else None}, indent=2),
                        encoding="utf-8")
    path = d / f"{ipo.symbol}.csv"
    stamp = ipo.subscription_as_of.isoformat()
    if path.exists():
        with path.open(encoding="utf-8") as f:
            if any(r.get("as_of") == stamp for r in csv.DictReader(f)):
                return False
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerow({"as_of": stamp, "progress": round(progress, 3),
                    **{k: getattr(ipo, k) for k in FIELDS[2:]}})
    return True


def load_logs(log_dir: Path | None = None) -> dict[str, dict]:
    out = {}
    for meta in sorted(Path(log_dir or LOG_DIR).glob("*.json")):
        rows_path = meta.with_suffix(".csv")
        if not rows_path.exists():
            continue
        with rows_path.open(encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        out[meta.stem] = {"meta": json.loads(meta.read_text(encoding="utf-8")), "rows": rows}
    return out


def _f(x: Any) -> float | None:
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def fit_growth_priors(logs: dict[str, dict], finals: dict[str, dict], min_ipos: int = 20) -> dict | None:
    """finals: company key (see _key) -> {"retail_x", "nii_x"} final numbers. Returns the priors JSON or None."""
    growth: dict[str, dict[float, list[float]]] = {"retail": {k: [] for k in KNOTS}, "nii": {k: [] for k in KNOTS}}
    used = set()
    for sym, blob in logs.items():
        fin = finals.get(_key(blob["meta"].get("company", ""))) or finals.get(sym)
        if not fin:
            continue
        per_knot: dict[tuple[str, float], list[float]] = {}
        for r in blob["rows"]:
            p = _f(r.get("progress"))
            if p is None or p < 0.3 or p > 2.6:
                continue
            knot = min(KNOTS, key=lambda k: abs(k - p))
            for col in ("retail", "nii"):
                now, final = _f(r.get(col + "_x")), _f(fin.get(col + "_x"))
                if now and final and now >= 0.01 and final >= now:
                    per_knot.setdefault((col, knot), []).append(math.log(final / now))
        if per_knot:
            used.add(sym)
            for (col, knot), vals in per_knot.items():
                growth[col][knot].append(median(vals))  # one value per IPO per knot
    if len(used) < min_ipos:
        return None
    out: dict[str, Any] = {"n_ipos": len(used)}
    for col, default_last in (("retail", 0.3), ("nii", 0.4)):
        knots = []
        for k in KNOTS:
            vals = growth[col][k]
            if len(vals) >= 5:
                knots.append([k, round(math.exp(median(vals)), 3), round(max(0.2, pstdev(vals)), 3)])
        if len(knots) < 2:
            return None
        knots.append([3.0, 1.0, default_last])
        out[col] = knots
    return out
