# Walk-forward backtest - Mainboard Model Research Score (model_v1.1)

Generated 2026-12-18 11:20 IST. Label: listing-day OPEN >= issue price. Day-3 visibility haircut: 0.80x on final QIB/NII. Locked APPLY threshold 65; SNIPER adds QIB >= 100x (seen after haircut).

## 1. Data

| item | value |
|---|---|
| rows_loaded | 787 |
| sme_rows_dropped | 0 |
| unknown_segment_dropped | 0 |
| dropped_no_open_label | 0 |
| mainboard_rows_usable | 787 |
| rows_missing_qib | 0 |

- `bt_features_real.csv`: 787 rows; mapped 11 columns; GMP columns dropped on read: none; post-listing columns quarantined (never features): none
- 787 close dates approximated as listing_date - 3 business days (T+3).
- Scored rows: 787. Pillar data availability: subscription 100%, valuation 0%, anchor 0%, fundamentals 0%, macro 100%
- Missing pillars are RENORMALIZED in backtests (live uses CONSERVATIVE 40% credit + core-data gate). Until Phase 2 backfills RHP/anchor data, this backtest measures subscription + macro + vetoes only.
- Effective weights after renormalization: subscription 77%, macro 23% (vs subscription 34%, valuation 22%, anchor 15%, fundamentals 19%, macro 10% in the full model).
- Leakage guard: passed (allow-list, label quarantine, temporal checks, univariate AUC probe).

## 2. Walk-forward folds - DEFAULT

| test_year | train | n | apply | coverage | precision | wilson95 | FPR | worst_loss | base_rate | t*_train | prec@t* |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 2022 | 2021-2021 | 40 | 11 | 27.5% | 90.9% | 62.3%-98.4% | 8.3% | -0.3 | 70.0% | 74 | 90.0% |
| 2023 | 2021-2022 | 59 | 38 | 64.4% | 89.5% | 75.9%-95.8% | 57.1% | -14.3 | 88.1% | 74 | 97.1% |
| 2024 | 2021-2023 | 91 | 53 | 58.2% | 90.6% | 79.7%-95.9% | 31.2% | -13.2 | 82.4% | 71 | 92.0% |
| 2025 | 2021-2024 | 107 | 55 | 51.4% | 96.4% | 87.7%-99.0% | 9.5% | -3.4 | 80.4% | 69 | 96.2% |
| 2026 | 2021-2025 | 23 | 2 | 8.7% | 50.0% | 9.5%-90.5% | 9.1% | -11.9 | 52.2% | 60 | 50.0% |

**Pooled out-of-sample (2022+), DEFAULT:** n=320, APPLY=159 (49.7% coverage), precision 91.8% [Wilson 95% 86.5%-95.2%], FPR 19.4%, loss rate among APPLY 8.2%, worst single loss -14.3%, base rate 79.1%.

Confusion matrix (rows = model, cols = actual open vs issue):

|  | open >= issue | open < issue |
|---|---|---|
| APPLY | 146 | 13 |
| not APPLY | 107 | 54 |

Verdict x outcome:

| verdict | open < issue | open >= issue |
|---|---|---|
| AVOID | 2 | 4 |
| HIGH_CONFIDENCE_APPLY | 13 | 146 |
| NEUTRAL_SKIP | 52 | 103 |

- Secondary label `label_close`: precision 87.4% [81.2%-91.8%]
- Secondary label `label_open_friction`: precision 84.3% [77.8%-89.1%]

## 2. Walk-forward folds - SNIPER

| test_year | train | n | apply | coverage | precision | wilson95 | FPR | worst_loss | base_rate | t*_train | prec@t* |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 2022 | 2021-2021 | 40 | 3 | 7.5% | 100.0% | 43.9%-100.0% | 0.0% | 23.3 | 70.0% | n/a | n/a |
| 2023 | 2021-2022 | 59 | 17 | 28.8% | 100.0% | 81.6%-100.0% | 0.0% | 7.6 | 88.1% | n/a | n/a |
| 2024 | 2021-2023 | 91 | 25 | 27.5% | 100.0% | 86.7%-100.0% | 0.0% | 8.4 | 82.4% | 60 | 100.0% |
| 2025 | 2021-2024 | 107 | 25 | 23.4% | 96.0% | 80.5%-99.3% | 4.8% | -3.4 | 80.4% | 60 | 96.0% |
| 2026 | 2021-2025 | 23 | 1 | 4.3% | 100.0% | 20.7%-100.0% | 0.0% | 95.7 | 52.2% | 60 | 100.0% |

**Pooled out-of-sample (2022+), SNIPER:** n=320, APPLY=71 (22.2% coverage), precision 98.6% [Wilson 95% 92.4%-99.8%], FPR 1.5%, loss rate among APPLY 1.4%, worst single loss -3.4%, base rate 79.1%.

Confusion matrix (rows = model, cols = actual open vs issue):

|  | open >= issue | open < issue |
|---|---|---|
| APPLY | 70 | 1 |
| not APPLY | 183 | 66 |

Verdict x outcome:

| verdict | open < issue | open >= issue |
|---|---|---|
| AVOID | 2 | 4 |
| HIGH_CONFIDENCE_APPLY | 1 | 70 |
| NEUTRAL_SKIP | 64 | 179 |

- Secondary label `label_close`: precision 97.0% [89.8%-99.2%]
- Secondary label `label_open_friction`: precision 98.6% [92.4%-99.8%]

## 3. Veto audit (pooled out-of-sample, DEFAULT)

| veto | fired | losers_blocked | winners_killed | decisive | decisive_losers | decisive_winners | save_rate |
|---|---|---|---|---|---|---|---|
| ANY | 6 | 2 | 4 | - | - | - | 33.3% |
| V03 | 6 | 2 | 4 | 0 | 0 | 0 | 33.3% |

`decisive` = score >= threshold, no gate, and this veto alone blocked APPLY. Drop any veto whose decisive winners exceed decisive losers out-of-sample (Day-60 audit rule).

## 4. Pillar ablation (pooled out-of-sample)

| variant | n | apply | coverage | precision | wilson95 | FPR | loss_rate | worst_loss | mean_open_apply | mode |
|---|---|---|---|---|---|---|---|---|---|---|
| FULL (locked) | 320 | 159 | 49.7% | 91.8% | 86.5%-95.2% | 19.4% | 8.2% | -14.3% | 28.8% | DEFAULT |
| FULL (locked) | 320 | 71 | 22.2% | 98.6% | 92.4%-99.8% | 1.5% | 1.4% | -3.4% | 43.6% | SNIPER |
| NO_VETOES | 320 | 164 | 51.2% | 92.1% | 86.9%-95.3% | 19.4% | 7.9% | -14.3% | 29.6% | DEFAULT |
| NO_VETOES | 320 | 74 | 23.1% | 98.6% | 92.7%-99.8% | 1.5% | 1.4% | -3.4% | 44.8% | SNIPER |
| minus_subscription | 320 | 165 | 51.6% | 84.2% | 77.9%-89.0% | 38.8% | 15.8% | -39.6% | 23.5% | DEFAULT |
| minus_subscription | 320 | 57 | 17.8% | 98.2% | 90.7%-99.7% | 1.5% | 1.8% | -3.4% | 45.3% | SNIPER |
| minus_valuation | 320 | 159 | 49.7% | 91.8% | 86.5%-95.2% | 19.4% | 8.2% | -14.3% | 28.8% | DEFAULT |
| minus_valuation | 320 | 71 | 22.2% | 98.6% | 92.4%-99.8% | 1.5% | 1.4% | -3.4% | 43.6% | SNIPER |
| minus_anchor | 320 | 159 | 49.7% | 91.8% | 86.5%-95.2% | 19.4% | 8.2% | -14.3% | 28.8% | DEFAULT |
| minus_anchor | 320 | 71 | 22.2% | 98.6% | 92.4%-99.8% | 1.5% | 1.4% | -3.4% | 43.6% | SNIPER |
| minus_fundamentals | 320 | 159 | 49.7% | 91.8% | 86.5%-95.2% | 19.4% | 8.2% | -14.3% | 28.8% | DEFAULT |
| minus_fundamentals | 320 | 71 | 22.2% | 98.6% | 92.4%-99.8% | 1.5% | 1.4% | -3.4% | 43.6% | SNIPER |
| minus_macro | 320 | 157 | 49.1% | 92.4% | 87.1%-95.6% | 17.9% | 7.6% | -14.3% | 29.2% | DEFAULT |
| minus_macro | 320 | 71 | 22.2% | 98.6% | 92.4%-99.8% | 1.5% | 1.4% | -3.4% | 43.6% | SNIPER |
| SUB_ONLY | 320 | 162 | 50.6% | 92.6% | 87.5%-95.7% | 17.9% | 7.4% | -14.3% | 30.0% | DEFAULT |
| SUB_ONLY | 320 | 74 | 23.1% | 98.6% | 92.7%-99.8% | 1.5% | 1.4% | -3.4% | 44.8% | SNIPER |
| SUB+VAL | 320 | 162 | 50.6% | 92.6% | 87.5%-95.7% | 17.9% | 7.4% | -14.3% | 30.0% | DEFAULT |
| SUB+VAL | 320 | 74 | 23.1% | 98.6% | 92.7%-99.8% | 1.5% | 1.4% | -3.4% | 44.8% | SNIPER |
| SUB+VAL+ANCHOR | 320 | 162 | 50.6% | 92.6% | 87.5%-95.7% | 17.9% | 7.4% | -14.3% | 30.0% | DEFAULT |
| SUB+VAL+ANCHOR | 320 | 74 | 23.1% | 98.6% | 92.7%-99.8% | 1.5% | 1.4% | -3.4% | 44.8% | SNIPER |
| SUB+VAL+ANCHOR+FUND | 320 | 162 | 50.6% | 92.6% | 87.5%-95.7% | 17.9% | 7.4% | -14.3% | 30.0% | DEFAULT |
| SUB+VAL+ANCHOR+FUND | 320 | 74 | 23.1% | 98.6% | 92.7%-99.8% | 1.5% | 1.4% | -3.4% | 44.8% | SNIPER |
| ALL_PILLARS (no vetoes) | 320 | 164 | 51.2% | 92.1% | 86.9%-95.3% | 19.4% | 7.9% | -14.3% | 29.6% | DEFAULT |
| ALL_PILLARS (no vetoes) | 320 | 74 | 23.1% | 98.6% | 92.7%-99.8% | 1.5% | 1.4% | -3.4% | 44.8% | SNIPER |

Pillars with no data are renormalized away, so removing them changes nothing; read this table together with the availability line in section 1.

## 5. Day-3 haircut sensitivity (pooled out-of-sample)

| variant | n | apply | coverage | precision | wilson95 | FPR | loss_rate | worst_loss | mean_open_apply | mode |
|---|---|---|---|---|---|---|---|---|---|---|
| haircut 0.75 | 320 | 158 | 49.4% | 92.4% | 87.2%-95.6% | 17.9% | 7.6% | -14.3% | 29.1% | DEFAULT |
| haircut 0.75 | 320 | 64 | 20.0% | 98.4% | 91.7%-99.7% | 1.5% | 1.6% | -3.4% | 42.8% | SNIPER |
| haircut 0.80 | 320 | 159 | 49.7% | 91.8% | 86.5%-95.2% | 19.4% | 8.2% | -14.3% | 28.8% | DEFAULT |
| haircut 0.80 | 320 | 71 | 22.2% | 98.6% | 92.4%-99.8% | 1.5% | 1.4% | -3.4% | 43.6% | SNIPER |
| haircut 0.85 | 320 | 160 | 50.0% | 91.9% | 86.6%-95.2% | 19.4% | 8.1% | -14.3% | 28.7% | DEFAULT |
| haircut 0.85 | 320 | 77 | 24.1% | 98.7% | 93.0%-99.8% | 1.5% | 1.3% | -3.4% | 44.7% | SNIPER |
| haircut 1.00 | 320 | 163 | 50.9% | 92.0% | 86.8%-95.3% | 19.4% | 8.0% | -14.3% | 28.3% | DEFAULT |
| haircut 1.00 | 320 | 92 | 28.7% | 98.9% | 94.1%-99.8% | 1.5% | 1.1% | -3.4% | 41.6% | SNIPER |

## 6. Allotment-adjusted expected value per retail application

| set | n | mean P(allot) | mean open % | EV per application (INR) | sum EV, one app each (INR) |
|---|---|---|---|---|---|
| DEFAULT APPLY | 159 | 8.3% | 28.8 | 235 | 37349 |
| apply to every IPO | 320 | 32.3% | 17.4 | 205 | 64331 |
| SNIPER APPLY | 71 | 5.4% | 43.6 | 286 | 20306 |

P(allot) = min(1, 1/final retail x). Application value = lot x issue price, else INR 15,000. Friction deducted: 0.00 pts. Open basis, before tax.

## 7. Caveats

- Precision CIs are what matter: with <=30 APPLY signals a 90% point estimate is compatible with ~75-97%.
- Historical subscription is FINAL (to ~19:00 IST); the haircut is a stress assumption, not a measurement.
- Thresholds were not tuned on these folds; t* is diagnostic only. Freeze before the live trial.