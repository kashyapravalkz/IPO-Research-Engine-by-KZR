"""Fit the Day 1-2 growth priors on the app's own subscription log.

    python tools/calibrate_early.py          # writes data/early_growth_priors.json when 20+ listed IPOs are logged

The app logs NSE numbers every time it reads them (data/subscription_log/). After an IPO lists, its final
numbers come from the bundled history plus recent NSE listings.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ipo_engine import live_board, nse_live, sub_log  # noqa: E402
from ipo_engine.listing_gain import EARLY_PRIORS_JSON  # noqa: E402


def main() -> int:
    try:
        recent = json.loads((nse_live.CACHE_DIR / "recent_listed.json").read_text(encoding="utf-8"))["data"]["ipos"]
    except (OSError, ValueError, KeyError, TypeError):
        recent = []
    hist = live_board.history_with_recent(recent)
    finals = {sub_log._key(r.company): {"retail_x": r.retail_x, "nii_x": r.nii_x} for r in hist.itertuples()}
    logs = sub_log.load_logs()
    fitted = sub_log.fit_growth_priors(logs, finals)
    if fitted is None:
        print(f"Not enough data yet: {len(logs)} IPOs logged, need 20 that have also listed. Defaults stay in use.")
        return 0
    EARLY_PRIORS_JSON.write_text(json.dumps(fitted, indent=2), encoding="utf-8")
    print(f"Wrote {EARLY_PRIORS_JSON} from {fitted['n_ipos']} IPOs:")
    print(json.dumps(fitted, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
