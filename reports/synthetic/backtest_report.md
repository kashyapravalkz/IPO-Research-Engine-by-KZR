# Walk-forward backtest - Mainboard Model Research Score (model_v1.0)

Generated 2026-12-17 23:51 IST. Label: listing-day OPEN >= issue price. Day-3 visibility haircut: 0.80x on final QIB/NII. Locked APPLY threshold 75; SNIPER adds QIB >= 100x (seen after haircut).

> **SYNTHETIC DATA. These numbers test the code path only and say nothing about real IPOs.**

## 1. Data

| item | value |
|---|---|
| rows_loaded | 760 |
| sme_rows_dropped | 200 |
| unknown_segment_dropped | 0 |
| dropped_no_open_label | 0 |
| mainboard_rows_usable | 560 |
| rows_missing_qib | 0 |

- `SYNTHETIC_ipo_dataset.csv`: 760 rows; mapped 13 columns; GMP columns dropped on read: ['GMP']; post-listing columns quarantined (never features): ['CMP(BSE)']
- 560 close dates approximated as listing_date - 3 business days (T+3).
- Scored rows: 560. Pillar data availability: subscription 100%, valuation 0%, anchor 0%, fundamentals 0%, macro 100%
- Missing pillars are RENORMALIZED in backtests (live uses CONSERVATIVE 40% credit + core-data gate). Until Phase 2 backfills RHP/anchor data, this backtest measures subscription + macro + vetoes only.
- Effective weights after renormalization: subscription 77%, macro 23% (vs subscription 34%, valuation 22%, anchor 15%, fundamentals 19%, macro 10% in the full model).
- Leakage guard: passed (allow-list, label quarantine, temporal checks, univariate AUC probe).

## 2. Walk-forward folds - DEFAULT

| test_year | train | n | apply | coverage | precision | wilson95 | FPR | worst_loss | base_rate | t*_train | prec@t* |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 2022 | 2021-2021 | 83 | 0 | 0.0% | n/a | n/a-n/a | 0.0% | n/a | 55.4% | n/a | n/a |
| 2023 | 2021-2022 | 83 | 6 | 7.2% | 100.0% | 61.0%-100.0% | 0.0% | 20.0 | 54.2% | n/a | n/a |
| 2024 | 2021-2023 | 102 | 6 | 5.9% | 100.0% | 61.0%-100.0% | 0.0% | 9.3 | 51.0% | n/a | n/a |
| 2025 | 2021-2024 | 83 | 2 | 2.4% | 100.0% | 34.2%-100.0% | 0.0% | 27.4 | 57.8% | 60 | 100.0% |
| 2026 | 2021-2025 | 106 | 1 | 0.9% | 100.0% | 20.7%-100.0% | 0.0% | 24.3 | 49.1% | 60 | 90.0% |

**Pooled out-of-sample (2022+), DEFAULT:** n=457, APPLY=15 (3.3% coverage), precision 100.0% [Wilson 95% 79.6%-100.0%], FPR 0.0%, loss rate among APPLY 0.0%, worst single loss 9.3%, base rate 53.2%.

Confusion matrix (rows = model, cols = actual open vs issue):

|  | open >= issue | open < issue |
|---|---|---|
| APPLY | 15 | 0 |
| not APPLY | 228 | 214 |

Verdict x outcome:

| verdict | open < issue | open >= issue |
|---|---|---|
| AVOID | 209 | 172 |
| HIGH_CONFIDENCE_APPLY | 0 | 15 |
| NEUTRAL_SKIP | 5 | 56 |

- Secondary label `label_close`: precision 100.0% [79.6%-100.0%]
- Secondary label `label_open_friction`: precision 100.0% [79.6%-100.0%]

## 2. Walk-forward folds - SNIPER

| test_year | train | n | apply | coverage | precision | wilson95 | FPR | worst_loss | base_rate | t*_train | prec@t* |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 2022 | 2021-2021 | 83 | 0 | 0.0% | n/a | n/a-n/a | 0.0% | n/a | 55.4% | n/a | n/a |
| 2023 | 2021-2022 | 83 | 5 | 6.0% | 100.0% | 56.6%-100.0% | 0.0% | 20.0 | 54.2% | n/a | n/a |
| 2024 | 2021-2023 | 102 | 2 | 2.0% | 100.0% | 34.2%-100.0% | 0.0% | 19.7 | 51.0% | n/a | n/a |
| 2025 | 2021-2024 | 83 | 0 | 0.0% | n/a | n/a-n/a | 0.0% | n/a | 57.8% | n/a | n/a |
| 2026 | 2021-2025 | 106 | 1 | 0.9% | 100.0% | 20.7%-100.0% | 0.0% | 24.3 | 49.1% | n/a | n/a |

**Pooled out-of-sample (2022+), SNIPER:** n=457, APPLY=8 (1.8% coverage), precision 100.0% [Wilson 95% 67.6%-100.0%], FPR 0.0%, loss rate among APPLY 0.0%, worst single loss 19.7%, base rate 53.2%.

Confusion matrix (rows = model, cols = actual open vs issue):

|  | open >= issue | open < issue |
|---|---|---|
| APPLY | 8 | 0 |
| not APPLY | 235 | 214 |

Verdict x outcome:

| verdict | open < issue | open >= issue |
|---|---|---|
| AVOID | 209 | 172 |
| HIGH_CONFIDENCE_APPLY | 0 | 8 |
| NEUTRAL_SKIP | 5 | 63 |

- Secondary label `label_close`: precision 100.0% [67.6%-100.0%]
- Secondary label `label_open_friction`: precision 100.0% [67.6%-100.0%]

## 3. Veto audit (pooled out-of-sample, DEFAULT)

| veto | fired | losers_blocked | winners_killed | decisive | decisive_losers | decisive_winners | save_rate |
|---|---|---|---|---|---|---|---|
| ANY | 256 | 174 | 82 | - | - | - | 68.0% |
| V01 | 228 | 166 | 62 | 0 | 0 | 0 | 72.8% |
| V02 | 52 | 36 | 16 | 0 | 0 | 0 | 69.2% |
| V03 | 45 | 39 | 6 | 0 | 0 | 0 | 86.7% |
| V08 | 31 | 17 | 14 | 0 | 0 | 0 | 54.8% |

`decisive` = score >= threshold, no gate, and this veto alone blocked APPLY. Drop any veto whose decisive winners exceed decisive losers out-of-sample (Day-60 audit rule).

## 4. Pillar ablation (pooled out-of-sample)

| variant | n | apply | coverage | precision | wilson95 | FPR | loss_rate | worst_loss | mean_open_apply | mode |
|---|---|---|---|---|---|---|---|---|---|---|
| FULL (locked) | 457 | 15 | 3.3% | 100.0% | 79.6%-100.0% | 0.0% | 0.0% | 9.3% | 24.7% | DEFAULT |
| FULL (locked) | 457 | 8 | 1.8% | 100.0% | 67.6%-100.0% | 0.0% | 0.0% | 19.7% | 27.3% | SNIPER |
| NO_VETOES | 457 | 15 | 3.3% | 100.0% | 79.6%-100.0% | 0.0% | 0.0% | 9.3% | 24.7% | DEFAULT |
| NO_VETOES | 457 | 8 | 1.8% | 100.0% | 67.6%-100.0% | 0.0% | 0.0% | 19.7% | 27.3% | SNIPER |
| minus_subscription | 457 | 19 | 4.2% | 73.7% | 51.2%-88.2% | 2.3% | 26.3% | -22.0% | 9.5% | DEFAULT |
| minus_subscription | 457 | 1 | 0.2% | 100.0% | 20.7%-100.0% | 0.0% | 0.0% | 36.3% | 36.3% | SNIPER |
| minus_valuation | 457 | 15 | 3.3% | 100.0% | 79.6%-100.0% | 0.0% | 0.0% | 9.3% | 24.7% | DEFAULT |
| minus_valuation | 457 | 8 | 1.8% | 100.0% | 67.6%-100.0% | 0.0% | 0.0% | 19.7% | 27.3% | SNIPER |
| minus_anchor | 457 | 15 | 3.3% | 100.0% | 79.6%-100.0% | 0.0% | 0.0% | 9.3% | 24.7% | DEFAULT |
| minus_anchor | 457 | 8 | 1.8% | 100.0% | 67.6%-100.0% | 0.0% | 0.0% | 19.7% | 27.3% | SNIPER |
| minus_fundamentals | 457 | 15 | 3.3% | 100.0% | 79.6%-100.0% | 0.0% | 0.0% | 9.3% | 24.7% | DEFAULT |
| minus_fundamentals | 457 | 8 | 1.8% | 100.0% | 67.6%-100.0% | 0.0% | 0.0% | 19.7% | 27.3% | SNIPER |
| minus_macro | 457 | 24 | 5.3% | 100.0% | 86.2%-100.0% | 0.0% | 0.0% | 2.6% | 20.8% | DEFAULT |
| minus_macro | 457 | 8 | 1.8% | 100.0% | 67.6%-100.0% | 0.0% | 0.0% | 19.7% | 27.3% | SNIPER |
| SUB_ONLY | 457 | 24 | 5.3% | 100.0% | 86.2%-100.0% | 0.0% | 0.0% | 2.6% | 20.8% | DEFAULT |
| SUB_ONLY | 457 | 8 | 1.8% | 100.0% | 67.6%-100.0% | 0.0% | 0.0% | 19.7% | 27.3% | SNIPER |
| SUB+VAL | 457 | 24 | 5.3% | 100.0% | 86.2%-100.0% | 0.0% | 0.0% | 2.6% | 20.8% | DEFAULT |
| SUB+VAL | 457 | 8 | 1.8% | 100.0% | 67.6%-100.0% | 0.0% | 0.0% | 19.7% | 27.3% | SNIPER |
| SUB+VAL+ANCHOR | 457 | 24 | 5.3% | 100.0% | 86.2%-100.0% | 0.0% | 0.0% | 2.6% | 20.8% | DEFAULT |
| SUB+VAL+ANCHOR | 457 | 8 | 1.8% | 100.0% | 67.6%-100.0% | 0.0% | 0.0% | 19.7% | 27.3% | SNIPER |
| SUB+VAL+ANCHOR+FUND | 457 | 24 | 5.3% | 100.0% | 86.2%-100.0% | 0.0% | 0.0% | 2.6% | 20.8% | DEFAULT |
| SUB+VAL+ANCHOR+FUND | 457 | 8 | 1.8% | 100.0% | 67.6%-100.0% | 0.0% | 0.0% | 19.7% | 27.3% | SNIPER |
| ALL_PILLARS (no vetoes) | 457 | 15 | 3.3% | 100.0% | 79.6%-100.0% | 0.0% | 0.0% | 9.3% | 24.7% | DEFAULT |
| ALL_PILLARS (no vetoes) | 457 | 8 | 1.8% | 100.0% | 67.6%-100.0% | 0.0% | 0.0% | 19.7% | 27.3% | SNIPER |

Pillars with no data are renormalized away, so removing them changes nothing; read this table together with the availability line in section 1.

## 5. Day-3 haircut sensitivity (pooled out-of-sample)

| variant | n | apply | coverage | precision | wilson95 | FPR | loss_rate | worst_loss | mean_open_apply | mode |
|---|---|---|---|---|---|---|---|---|---|---|
| haircut 0.75 | 457 | 12 | 2.6% | 100.0% | 75.8%-100.0% | 0.0% | 0.0% | 9.3% | 24.7% | DEFAULT |
| haircut 0.75 | 457 | 6 | 1.3% | 100.0% | 61.0%-100.0% | 0.0% | 0.0% | 19.7% | 26.5% | SNIPER |
| haircut 0.80 | 457 | 15 | 3.3% | 100.0% | 79.6%-100.0% | 0.0% | 0.0% | 9.3% | 24.7% | DEFAULT |
| haircut 0.80 | 457 | 8 | 1.8% | 100.0% | 67.6%-100.0% | 0.0% | 0.0% | 19.7% | 27.3% | SNIPER |
| haircut 0.85 | 457 | 15 | 3.3% | 100.0% | 79.6%-100.0% | 0.0% | 0.0% | 9.3% | 24.7% | DEFAULT |
| haircut 0.85 | 457 | 10 | 2.2% | 100.0% | 72.2%-100.0% | 0.0% | 0.0% | 12.8% | 24.6% | SNIPER |
| haircut 1.00 | 457 | 19 | 4.2% | 100.0% | 83.2%-100.0% | 0.0% | 0.0% | 9.3% | 22.4% | DEFAULT |
| haircut 1.00 | 457 | 10 | 2.2% | 100.0% | 72.2%-100.0% | 0.0% | 0.0% | 12.8% | 24.6% | SNIPER |

## 6. Allotment-adjusted expected value per retail application

| set | n | mean P(allot) | mean open % | EV per application (INR) | sum EV, one app each (INR) |
|---|---|---|---|---|---|
| DEFAULT APPLY | 15 | 8.7% | 24.7 | 343 | 5146 |
| apply to every IPO | 457 | 44.7% | 0.2 | -143 | -65433 |
| SNIPER APPLY | 8 | 9.6% | 27.3 | 417 | 3335 |

P(allot) = min(1, 1/final retail x). Application value = lot x issue price, else INR 15,000. Friction deducted: 0.00 pts. Open basis, before tax.

## 7. Caveats

- Precision CIs are what matter: with <=30 APPLY signals a 90% point estimate is compatible with ~75-97%.
- Historical subscription is FINAL (to ~19:00 IST); the haircut is a stress assumption, not a measurement.
- Thresholds were not tuned on these folds; t* is diagnostic only. Freeze before the live trial.