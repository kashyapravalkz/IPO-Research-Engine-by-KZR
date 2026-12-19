"""Build data/listing_history_mainboard.csv: past Mainboard IPOs with final category
subscription and listing-day OPEN gain, for the listing-gain estimator and backtests.

Sources (public GitHub repos; clone them first):
  * amansingh2116/ipo_analysis  capital_market_ipo_scrape/ipo_historical_data_all_pages.csv
      Mainboard list (1999-May 2026): issue size, QIB/NII/RII/Total (x), offer price, list price.
  * bebhuvan/ipo-performance-verification  data/verified/ipo_cohort_verified.csv
      Bhavcopy-verified listing-day open/close (2020-Oct 2026).
The verified open replaces the scraped list price whenever the two sources match on
name prefix + listing date (+/- 3 days). GMP files in either repo are never read.

    git clone --depth 1 https://github.com/amansingh2116/ipo_analysis ext/aman
    git clone --depth 1 https://github.com/bebhuvan/ipo-performance-verification ext/bebhuvan
    python tools/build_listing_history.py --aman ext/aman --bebhuvan ext/bebhuvan
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]


def norm(name: object) -> str:
    s = re.sub(r"\.\.\.$", "", str(name)).lower()
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    s = re.sub(r"\b(limited|ltd|pvt|private|the|india|co)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def build(aman_dir: Path, bebhuvan_dir: Path) -> pd.DataFrame:
    raw = pd.read_csv(aman_dir / "capital_market_ipo_scrape" / "ipo_historical_data_all_pages.csv")
    raw.columns = ["page", "date", "company", "issue_size_cr", "qib_x", "nii_x", "retail_x", "total_x",
                   "issue_price", "list_price", "list_gain_pct", "cmp_bse", "cmp_nse", "current_gain_pct"]
    df = raw[["company", "date", "issue_size_cr", "qib_x", "nii_x", "retail_x", "total_x", "issue_price", "list_price"]].copy()
    df["listing_date"] = pd.to_datetime(df.pop("date"), format="%d %b %Y", errors="coerce")
    for c in ("issue_size_cr", "qib_x", "nii_x", "retail_x", "total_x", "issue_price", "list_price"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["listing_date", "issue_price", "total_x"])
    df = df[(df["issue_price"] > 0) & (df["total_x"] > 0)]
    df = df[~df["company"].astype(str).str.contains(r"\bREIT\b|InvIT|\bTrust\b", case=False, regex=True)]

    ver = pd.read_csv(bebhuvan_dir / "data" / "verified" / "ipo_cohort_verified.csv")
    ver = ver[ver["board_type"] == "Main Board"].copy()
    ver["listing_date"] = pd.to_datetime(ver["listing_date"])
    ver["k"] = ver["company_name"].map(norm)
    df["k"] = df["company"].map(norm)

    df["listing_open"] = df["list_price"]
    df["open_source"] = "CAPITALMARKET_LIST_PRICE"
    df["listing_close"] = float("nan")
    for i, r in df[df["listing_date"] >= "2019-12-01"].iterrows():
        if len(r["k"]) < 6:
            continue
        cand = ver[(ver["listing_date"] - r["listing_date"]).abs().dt.days <= 3]
        cand = cand[cand["k"].str.startswith(r["k"][:12])]
        if len(cand) == 1 and abs(cand.iloc[0]["issue_price_inr"] / r["issue_price"] - 1) < 0.01:
            df.at[i, "listing_open"] = cand.iloc[0]["listing_open_inr"]
            df.at[i, "listing_close"] = cand.iloc[0]["listing_close_inr"]
            df.at[i, "open_source"] = "BHAVCOPY_VERIFIED"
            df.at[i, "company"] = cand.iloc[0]["company_name"]
    df = df.dropna(subset=["listing_open"])
    df = df[df["listing_open"] > 0]
    df["open_gain_pct"] = (100 * (df["listing_open"] / df["issue_price"] - 1)).round(3)
    out = df[["company", "listing_date", "issue_price", "issue_size_cr", "qib_x", "nii_x", "retail_x", "total_x",
              "listing_open", "listing_close", "open_gain_pct", "open_source"]].sort_values("listing_date")
    out["listing_date"] = out["listing_date"].dt.date
    return out.reset_index(drop=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--aman", type=Path, default=ROOT / "ext" / "aman")
    ap.add_argument("--bebhuvan", type=Path, default=ROOT / "ext" / "bebhuvan")
    ap.add_argument("--out", type=Path, default=ROOT / "data" / "listing_history_mainboard.csv")
    args = ap.parse_args()
    out = build(args.aman, args.bebhuvan)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    out.to_csv(args.out, index=False)
    print(f"{len(out)} Mainboard IPOs written to {args.out} "
          f"({(out['open_source'] == 'BHAVCOPY_VERIFIED').sum()} with bhavcopy-verified opens)")


if __name__ == "__main__":
    main()
