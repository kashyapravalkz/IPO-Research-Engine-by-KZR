"""Tests for backtest.py: leakage guard, loaders, haircut, temporal safety, folds, end-to-end."""

from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import backtest as bt
from ipo_engine.models import IST, Route, SubscriptionSource

ROOT = Path(__file__).resolve().parents[1]


def test_wilson_matches_textbook_values():
    lo, hi = bt.wilson(18, 20)
    assert lo == pytest.approx(0.699, abs=1e-3) and hi == pytest.approx(0.972, abs=1e-3)
    assert bt.wilson(0, 0)[0] != bt.wilson(0, 0)[0]  # NaN for empty set


def test_guard_rejects_label_and_unknown_columns():
    with pytest.raises(bt.LeakageError, match="label"):
        bt.assert_no_leakage(["qib_x", "listing_open"])
    with pytest.raises(bt.LeakageError, match="non-allow-listed"):
        bt.assert_no_leakage(["qib_x", "cmp_bse"])
    bt.assert_no_leakage(["qib_x", "total_x", "close_date"])


def test_make_engine_input_refuses_post_close_keys():
    row = {"qib_x": 50.0, "total_x": 30.0, "issue_price": 100.0, "close_date": pd.Timestamp("2025-01-10"),
           "listing_close": 120.0}
    with pytest.raises(bt.LeakageError):
        bt.make_engine_input(row, 0.8, None)


def test_build_feature_frame_strips_labels():
    df = pd.DataFrame({"qib_x": [10.0], "issue_price": [100.0], "listing_open": [110.0], "label_open": [True]})
    feats = bt.build_feature_frame(df)
    assert list(feats.columns) == ["qib_x", "issue_price"]


def test_engine_input_with_future_subscription_is_rejected():
    row = {"qib_x": 50.0, "total_x": 30.0, "issue_price": 100.0, "close_date": pd.Timestamp("2025-01-10")}
    inp = bt.make_engine_input(row, 0.8, None)
    late = inp.subscription.model_copy(update={"captured_at": datetime(2025, 1, 10, 18, 0, tzinfo=IST)})
    with pytest.raises(bt.LeakageError, match="after the decision"):
        bt.assert_engine_input_clean(inp.model_copy(update={"subscription": late}))


def test_gmp_columns_are_dropped_on_read(tmp_path):
    p = tmp_path / "x.csv"
    pd.DataFrame({
        "IPO_Name": ["A Ltd"], "Board": ["Mainboard"], "QIB": [10], "GMP": [12], "Kostak Rate": [500],
        "Subject To Sauda": [900], "Listing Date": ["2025-01-15"],
    }).to_csv(p, index=False)
    df, rep = bt.load_csv(p)
    assert sorted(rep.gmp_columns_dropped) == ["GMP", "Kostak Rate", "Subject To Sauda"]
    assert not any("gmp" in c.lower() or "kostak" in c.lower() or "sauda" in c.lower() for c in df.columns)


def test_iso_dates_are_not_parsed_day_first():
    s = bt.parse_dates(pd.Series(["2020-01-06", "06/01/2020", "03-01-22"]))
    assert [d.date() for d in s] == [date(2020, 1, 6), date(2020, 1, 6), date(2022, 1, 3)]


def _bebhuvan_shaped(tmp_path: Path) -> Path:
    """Same headers as bebhuvan/ipo-performance-verification ipo_cohort_verified.csv (values invented)."""
    p = tmp_path / "outcomes.csv"
    pd.DataFrame({
        "issue_id": ["a-1", "b-2", "c-3"], "company_name": ["Alpha Limited", "Beta Ltd", "Gamma SME Ltd"],
        "board_type": ["Main Board", "Main Board", "SME Board"], "listing_date": ["2025-02-03", "2025-03-03", "2025-03-04"],
        "listing_year": [2025, 2025, 2025], "issue_price_inr": [100, 200, 50], "listing_open_inr": [110, 190, 60],
        "listing_close_inr": [115, 185, 63], "return_bps": [1500, -750, 2600], "return_pct": [15, -7.5, 26],
        "codex_close": [115, 185, 63], "nse_symbol": ["ALPHA", "BETA", "GAMMA"], "nse_series": ["EQ", "EQ", "ST"],
    }).to_csv(p, index=False)
    return p


def test_bebhuvan_schema_is_understood(tmp_path):
    df, rep = bt.load_csv(_bebhuvan_shaped(tmp_path))
    assert set(df["segment"]) == {"MAINBOARD", "SME"}
    assert {"listing_open", "listing_close", "issue_price", "ipo_id", "company"} <= set(df.columns)
    assert "return_bps" in rep.post_listing_columns_quarantined


def test_outcome_merge_and_sme_filter(tmp_path):
    feats = tmp_path / "features.csv"
    pd.DataFrame({
        "Company": ["ALPHA LTD", "Beta Limited", "Gamma SME Ltd"], "Listing Date": ["03/02/2025", "03/03/2025", "04/03/2025"],
        "QIB": [80, 2, 50], "NII": [60, 1, 300], "RII": [20, 1.5, 100], "Total": [45, 1.6, 120],
    }).to_csv(feats, index=False)
    ds = bt.prepare_dataset([str(feats)], str(_bebhuvan_shaped(tmp_path)), None, False, None)
    assert ds.counts["sme_rows_dropped"] == 1
    assert len(ds.rows) == 2
    alpha = ds.rows.set_index("company").loc["ALPHA LTD"]
    assert alpha["open_ret_pct"] == pytest.approx(10.0) and bool(alpha["label_open"])


def test_haircut_scales_qib_nii_and_rederives_total():
    out = bt.apply_visibility_haircut(100.0, 50.0, None, None, 10.0, 45.0, 0.8, Route.REG_6_1)
    assert out["qib_x"] == pytest.approx(80.0) and out["nii_x"] == pytest.approx(40.0)
    assert out["retail_x"] == pytest.approx(10.0)
    assert 0.8 * 45.0 < out["total_x"] < 45.0


def test_macro_uses_only_prior_days(tmp_path):
    days = pd.bdate_range("2024-01-01", "2024-12-31")
    p = tmp_path / "n.csv"
    pd.DataFrame({"date": days, "close": np.arange(len(days), dtype=float) + 100}).to_csv(p, index=False)
    store = bt.IndexStore.from_specs([f"nifty50={p}"])
    decision = date(2024, 6, 14)
    m = store.macro_for(decision, None, 0)
    assert m.as_of < decision
    assert m.nifty_close == pytest.approx(float(store.series["nifty50"][store.series["nifty50"].index < pd.Timestamp(decision)].iloc[-1]))


def test_trailing_hit_rate_never_peeks():
    hist = pd.DataFrame({"listing_date": pd.to_datetime(["2025-01-02", "2025-01-09", "2025-01-20"]),
                         "label_open": [True, False, True]})
    rate, n = bt.trailing_hit_rate(date(2025, 1, 10), hist)
    assert n == 2 and rate == pytest.approx(0.5)


def test_walk_forward_is_chronological():
    rows = []
    for y in range(2021, 2025):
        for k in range(12):
            rows.append({"mode": "DEFAULT", "year": y, "score": 80.0, "vetoes": "", "gates": "", "apply": k % 2 == 0,
                         "label_open": k % 3 != 0, "open_ret_pct": 5.0 if k % 3 else -5.0})
    wf = bt.walk_forward(pd.DataFrame(rows), 2021, "DEFAULT", 75.0)
    assert list(wf["test_year"]) == [2022, 2023, 2024]
    assert all(int(r.train_window.split("-")[1]) < r.test_year for r in wf.itertuples())


def test_end_to_end_on_synthetic_data(tmp_path):
    sys.path.insert(0, str(ROOT / "tools"))
    import make_synthetic_dataset as syn  # noqa: E402

    rng = np.random.default_rng(3)
    idx = syn.make_indices(rng)
    ipos = syn.make_ipos(rng, idx, 160, 40)
    data = tmp_path / "SYNTHETIC_small.csv"
    ipos.to_csv(data, index=False)
    specs = []
    for name in ("nifty50", "vix", "midcap150"):
        f = tmp_path / f"{name}.csv"
        idx[["date", name]].rename(columns={name: "close"}).to_csv(f, index=False)
        specs += ["--index", f"{name}={f}"]
    out = tmp_path / "rep"
    assert bt.main(["run", "--data", str(data), *specs, "--out", str(out)]) == 0
    summary = json.loads((out / "summary.json").read_text())
    assert summary["counts"]["sme_rows_dropped"] == 40
    assert (out / "backtest_report.md").read_text().count("SYNTHETIC DATA") == 1
    preds = pd.read_csv(out / "predictions.csv")
    assert not any(c.lower().startswith("gmp") for c in preds.columns)
    assert preds["sha256"].str.len().eq(64).all()


def test_jsonl_backfill_path(tmp_path):
    """Phase-2 path: full EngineInputs (all five pillars) joined to verified outcomes on ipo_id."""
    from ipo_engine.cases import LALBABA, SKYWAYS

    lines, outcome_rows = [], []
    for case in (LALBABA, SKYWAYS):
        inp = case.engine_input
        hist = inp.subscription.model_copy(update={"source": SubscriptionSource.HISTORICAL})
        lines.append(inp.model_copy(update={"subscription": hist}).model_dump_json())
        price = inp.issue.cap_price
        outcome_rows.append({"issue_id": inp.issue.ipo_id, "company_name": inp.issue.company, "board_type": "Main Board",
                             "listing_date": str(np.busday_offset(inp.issue.close_date, 3, roll="forward")), "issue_price_inr": price,
                             "listing_open_inr": round(price * (1 + case.actual_open_pct / 100), 2), "listing_close_inr": price})
    jsonl = tmp_path / "backfill.jsonl"
    jsonl.write_text("\n".join(lines))
    outcomes = tmp_path / "outcomes.csv"
    pd.DataFrame(outcome_rows).to_csv(outcomes, index=False)
    out = tmp_path / "rep"
    assert bt.main(["run", "--inputs-jsonl", str(jsonl), "--outcomes", str(outcomes), "--start-year", "2023", "--out", str(out)]) == 0
    preds = pd.read_csv(out / "predictions.csv")
    full = preds[preds["variant"] == "FULL"].set_index(["ipo_id", "mode"])
    assert full.loc[("SKYWAYS-2026", "DEFAULT"), "verdict"] == "AVOID"
    assert "V06" in full.loc[("SKYWAYS-2026", "DEFAULT"), "vetoes"]
    assert full.loc[("LALBABA-2026", "DEFAULT"), "verdict"] == "HIGH_CONFIDENCE_APPLY"
    assert set(full.loc[("LALBABA-2026", "DEFAULT"), "pillars_available"].split(",")) == {
        "subscription", "valuation", "anchor", "fundamentals", "macro"}
