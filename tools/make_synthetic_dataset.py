"""Generate a SYNTHETIC IPO dataset + index series to smoke-test backtest.py.

Everything produced here is fake. It exists only to exercise the loader (Kaggle-style
headers, a GMP column that must be dropped, a post-listing CMP column that must be
quarantined, SME rows that must be filtered), the leakage guard, the walk-forward folds
and the report. Never read its metrics as evidence about real IPOs.

    python tools/make_synthetic_dataset.py --out examples
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd


def make_indices(rng: np.random.Generator) -> pd.DataFrame:
    days = pd.bdate_range("2020-01-01", "2026-12-16")
    drift = np.full(len(days), 0.0004)
    drift[(days >= "2022-01-01") & (days < "2022-07-01")] = -0.0009  # 2022 bear phase
    drift[(days >= "2026-03-01") & (days < "2026-04-01")] = -0.0020  # March-2026 style shock
    rets = drift + rng.normal(0, 0.009, len(days))
    nifty = 12000 * np.exp(np.cumsum(rets))
    vol20 = pd.Series(rets).rolling(20, min_periods=5).std().bfill().to_numpy()
    vix = np.clip(10 + 900 * vol20 + rng.normal(0, 0.8, len(days)), 9, 40)
    mid = 15000 * np.exp(np.cumsum(1.3 * rets + rng.normal(0, 0.004, len(days))))
    return pd.DataFrame({"date": days, "nifty50": nifty, "vix": vix, "midcap150": mid})


def make_ipos(rng: np.random.Generator, idx: pd.DataFrame, n_main: int, n_sme: int) -> pd.DataFrame:
    close_days = idx["date"][(idx["date"] >= "2021-01-04") & (idx["date"] <= "2026-11-27")].to_numpy()
    nifty = idx.set_index("date")["nifty50"]
    rows = []
    for i in range(n_main + n_sme):
        board = "Mainboard" if i < n_main else "SME"
        close_d = pd.Timestamp(rng.choice(close_days))
        hist = nifty[nifty.index < close_d]
        mkt = float(hist.iloc[-1] / hist.iloc[-21] - 1) if len(hist) > 21 else 0.0
        mkt_z = mkt / 0.04
        q, h = rng.normal(), rng.normal()
        trap = rng.random() < 0.06
        if trap:  # retail/HNI frenzy without institutions
            q, h = rng.normal(-1.0, 0.3), rng.normal(2.6, 0.3)
        reg62 = rng.random() < 0.15
        qib = float(np.exp(1.5 + 1.5 * q + 0.4 * mkt_z + rng.normal(0, 0.6)))
        nii = float(np.exp(1.3 + 0.9 * q + 1.0 * h + rng.normal(0, 0.6)))
        rii = float(np.exp(1.0 + 0.6 * q + 0.7 * h + rng.normal(0, 0.5)))
        w = (30 / 55, 15 / 55, 10 / 55) if reg62 else (20 / 70, 15 / 70, 35 / 70)
        total = w[0] * qib + w[1] * nii + w[2] * rii
        price = float(np.round(np.exp(rng.normal(5.2, 0.7)), 0))
        open_ret = 2 + 10 * q + 3 * mkt_z + rng.normal(0, 9) - (22 if trap else 0)
        open_ret = float(np.clip(open_ret, -45, 160))
        listing_d = pd.Timestamp(np.busday_offset(close_d.date(), 3, roll="forward"))
        rows.append({
            "IPO_Name": f"Synthetic Co {i:04d} Limited",
            "Date ": listing_d.strftime("%d/%m/%Y"),
            "Board": board,
            "Route": "REG_6_2" if reg62 else "REG_6_1",
            "Issue_Size(crores)": round(float(np.exp(rng.normal(6.3, 1.0))), 2),
            "QIB": round(qib, 2), "HNI": round(nii, 2), "RII": round(rii, 2), "Total": round(total, 2),
            "Offer Price": price,
            "Lot Size": max(1, int(round(15000 / price))),
            "List Price": round(price * (1 + open_ret / 100), 2),
            "Listing_Close": round(price * (1 + open_ret / 100) * (1 + rng.normal(0, 0.05)), 2),
            "CMP(BSE)": round(price * (1 + rng.normal(0.1, 0.5)), 2),  # post-listing: must never be a feature
            "GMP": round(price * open_ret / 100 + rng.normal(0, 5), 1),  # must be dropped on read
        })
    return pd.DataFrame(rows)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="examples")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--n-main", type=int, default=560)
    ap.add_argument("--n-sme", type=int, default=200)
    args = ap.parse_args()
    rng = np.random.default_rng(args.seed)
    out = Path(args.out)
    (out / "SYNTHETIC_indices").mkdir(parents=True, exist_ok=True)
    idx = make_indices(rng)
    for name in ("nifty50", "vix", "midcap150"):
        idx[["date", name]].rename(columns={name: "close"}).to_csv(out / "SYNTHETIC_indices" / f"{name}.csv", index=False)
    ipos = make_ipos(rng, idx, args.n_main, args.n_sme)
    ipos.to_csv(out / "SYNTHETIC_ipo_dataset.csv", index=False)
    print(f"wrote {len(ipos)} synthetic IPO rows and 3 index files to {out}/")


if __name__ == "__main__":
    main()
