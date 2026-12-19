# Mainboard IPO "GMP Replacement Engine" — Master Blueprint v1.0 (LOCKED)

Merged from: *GMP Replacement Engine for Indian IPOs* (Claude report) and *Quantitative Design and Technical Blueprint* (Gemini report), both December 2026. Output name: **Model Research Score**. Verdicts: `HIGH_CONFIDENCE_APPLY` / `NEUTRAL_SKIP` / `AVOID`. Code of record: `ipo_engine/` (engine), `backtest.py`, `db/schema.sql`. If this document and the code disagree, `ipo_engine/config.py` + `scoring_engine.py` win.

---

## 0. Scope lock (not open for debate in v1.0)

| # | Decision | How it is enforced in code |
|---|---|---|
| 1 | Mainboard only | `IssueInfo.segment` accepts only `MAINBOARD` (SME aliases raise); DB enum `board_t` has one value; backtest drops SME rows on load |
| 2 | Zero GMP | No GMP field exists in any model or table; backtest loader drops any `gmp/grey/kostak/sauda` column on read and logs it |
| 3 | Downside protection, ~90% precision, 20–30% coverage | DEFAULT = score ≥ 75 + no veto; SNIPER = DEFAULT + QIB(ex-anchor) ≥ 100x; PRELIM can never be APPLY |
| 4 | ₹0/month, no card | GitHub Actions + Supabase Free + Gemini Flash-Lite (Groq/OpenRouter failover) + Firebase Spark; no Cloud Run; app reads Supabase REST under RLS |
| 5 | `curl_cffi` NSE → BSE failover → manual override | `manual_override.py` writes a validated `MANUAL` snapshot in < 60 s |
| 6 | Abridged Prospectus first, 5 RHP sections, LLM extracts only | Engine accepts raw numbers only (`Fundamentals`, `Peer.ltp/eps/bvps`) and computes every ratio |

Label for all evaluation: **listing-day OPEN ≥ issue price** (close and open ≥ issue + 1.5% are secondary).

---

## 1. Reconciliation log (where the two reports disagreed)

| Topic | Claude report | Gemini report | **Locked v1.0** | Why |
|---|---|---|---|---|
| Weights Sub/Val/Anchor/Fund/Macro | 35/20/15/20/10 | 32/22/18/18/10 | **34/22/15/19/10** | Within the agreed ranges. Anchor at the floor because 40% of the book is now reserved for MFs/insurers, so DII presence is partly mechanical; valuation at the ceiling because 2025–26 discount listings clustered in aggressive pricing (Skyways, Amagi) |
| Subscription scoring | log-scaled, continuous | step tiers | **log-scaled** `f(x,cap)=min(1, log10(1+x)/log10(1+cap))` | No cliff effects at tier edges |
| Day-3 QIB velocity | scored (10%) | scored with retail | **display-only** | No historical dataset carries Day-2 snapshots, so it cannot be backtested. Candidate for v1.1 after the trial logs D1/D2/D3 snapshots |
| Decision snapshot | 15:30 | 15:15 | **15:15 IST** (`FINAL_D3_1515`) | Leaves 45+ min for UPI mandates; DB rejects FINAL rows stamped before 15:15 IST |
| APPLY threshold | 72 + QIB≥50x, total≥25x, D_pe≥−10% gates | 75 | **75** (DEFAULT), **75 + QIB≥100x** (SNIPER) | Locked decision 3. Claude's extra gates are not in the live rule; test them as an ablation if wanted |
| Demand-floor veto | QIB < 3x | QIB < 2x or total < 2x | **QIB < 3x OR total < 2x** | Veritas (QIB 3.1x, total 1.1x) passes Claude's rule alone |
| Peer-premium veto | premium > 30% | premium > 45% and rev CAGR < 35% | **VSM < −45%, or VSM < −30% with rev CAGR < 35%** | Two-tier: growth can justify a moderate premium, never an extreme one |
| Macro breaker | VIX > 22 AND Nifty < 200DMA | VIX ≥ 22 OR Nifty 5D ≤ −3.5% | **Gemini (OR)** | Downside-first objective |
| Earnings basis for P/E | latest FY "annualised" | last full audited FY | **last full audited FY** | Stub annualisation flattered Amagi (H1 profit after a loss year) |
| Anchor score | tier-weighted share | DII %, Tier-1 count, integrity | **both, rescaled to 15** | Tier weights capture quality; DII % captures the Nov-2025 40% reservation |
| Debt repayment object | "productive" | penalise ≥ 35–40% | **penalise ≥ 40% of fresh** | Skyways pattern |
| D/E used by V06 | — | pre-issue 1.88x | **pre-issue D/E** for V06; post-issue net debt/equity for the pillar | Matches the documented failure; the pillar rewards the post-issue balance sheet |
| "False-positive rate" | FP/(FP+TN) | FP/(TP+FP) | **report both**: FPR = FP/(FP+TN); loss rate = FP/(TP+FP) | They answer different questions |
| Day-3 haircut | 0.70x | 0.75–0.85x | **0.80x default**, sensitivity 0.75/0.80/0.85/1.00 | Locked brief |
| Mega-issue rule | — | demand strong QIB + discount | **Gate G3** (blocks APPLY, never AVOID) | NSE India listed +0.84%: a veto would kill a winner |
| Missing data | — | — | **live: 40% credit + core-data gate; backtest: renormalise** | Missing data must never improve a live verdict |

---

## 2. The five pillars (exact rubric, 100 points)

All money in ₹ crore; multiples at the **upper band** on **post-issue diluted** shares; earnings = **last full audited FY**.

### P1 Subscription Dynamics — 34 pts (decision snapshot, QIB ex-anchor)
| Component | Points | Formula |
|---|---|---|
| QIB | 22 | `22 · f(QIB, 100)` |
| bNII (> ₹10 lakh) | 6 | `6 · f(bNII, 100)` (uses NII if no split) |
| sNII (₹2–10 lakh) | 3 | `3 · f(sNII, 50)` |
| Retail | 3 | `3 · f(Retail, 30)`; 1.5 if missing |

Displayed, not scored: Day-3 velocity `clip((QIB_D3/max(QIB_D2,0.5) − 1)/9, 0, 1)`; **Implied HNI break-even gain** `= bNII × LTV × r × d/365 × 100 + 0.10` (defaults LTV 0.90, r 11%, d 7) — e.g. Skyways bNII 87.24x → 16.7%.

### P2 Peer-Relative Winsorized Valuation — 22 pts
**Winsorized peer median:** drop peers with non-positive multiples (loss-makers), cap each peer (P/E 120, EV/EBITDA 50, P/B 15, EV/Sales 30), take the median. Peer P/E is computed from RHP EPS + exchange LTP when raw values are supplied. **VSM% = (1 − M_IPO / M_peer_median) × 100**.

| Route (auto) | VSM blend | Absolute sanity (3) | PEG (2) | Cap |
|---|---|---|---|---|
| STANDARD (profitable non-financial) | 0.6·P/E + 0.4·EV/EBITDA (P/E alone if no EBITDA) | P/E ≤25 → 3, ≤40 → 2, ≤60 → 1 | ≤1.2 → 2, ≤2.5 → 1 | — |
| BFSI | 0.7·(P/B ÷ ROE) + 0.3·P/E | P/B vs justified P/B = ROE/13%: ≤1× → 3, ≤1.5× → 2, ≤2× → 1 | same | — |
| LOSS_MAKING (last FY PAT ≤ 0, or P/E > 150) | EV/Sales | 0 | 0 | 40% of 22 if Rule of 40 passes, else 25% |

VSM points (15), piecewise-linear through (−45%, 0), (−25%, 4.5), (−10%, 9), (+5%, 12.5), (+20%, 15). WACA (2): cap/WACA-18m ≤2 → 2, ≤3 → 1, else 0; "not applicable" → 1; unknown → 0.5 + review flag. **No usable peers → VSM points 4.5 and pillar capped at 8.8** (`NO_PEER_ANCHOR`).

### P3 T-1 Anchor Book Quality — 15 pts
| Component | Points | Rule |
|---|---|---|
| Tier quality | 6 | `6 · Σ share × weight` (T1 1.0, T2 0.6, T3 0.2, Unknown 0.1) |
| DII (MF + insurer + pension) share | 4 | ≥40% → 4, ≥25% → 3, ≥15% → 1.5; −1.5 if insurer/pension < 3.5% and T1 share < 40% (reserved 7% slice unfilled) |
| Tier-1 breadth (distinct fund families) | 3 | ≥5 → 3, 2–4 → 2, 1 → 1 |
| Concentration | 1 | top family ≤ 25% |
| Upper-band price | 1 | anchor price ≥ cap − 0.5% |

No anchor portion → 4.5 flat (`NO_ANCHOR_BOOK`). Starter tier whitelist in `ipo_engine/anchor_tiers.py` (curate from AMFI AUM ranks before the trial).

### P4 RHP Fundamentals & Issue Structure — 19 pts
| Block | Points | Rule |
|---|---|---|
| Revenue CAGR (3 FY = 2 periods) | 2 | ≥20% → 2, ≥10% → 1.5, ≥0 → 0.75 |
| PAT CAGR | 2 | ≥25% → 2, ≥10% → 1.5, ≥0 → 0.75; undefined if base ≤ 0 (turnaround) → 0 |
| Hockey-stick | −1.5 | last PAT > 2.5× avg of prior two AND (revenue growth < 25% or CFO < 0.5×PAT) |
| ROE | 2 | ≥18% → 2, ≥12% → 1.25, >0 → 0.5 |
| PAT margin (BFSI: ROA) | 2 | ≥8% → 2, ≥4% → 1.25, >0 → 0.5 (ROA ≥2 / ≥1 / >0) |
| Post-issue net debt / equity (BFSI: neutral 1.25) | 2 | ≤0.6 → 2, ≤1 → 1.25, ≤2 → 0.5 |
| Cash conversion ΣCFO/ΣEBITDA, 3y (BFSI: neutral 1.25) | 2 | ≥0.7 → 2, ≥0.4 → 1.25, ≥0 → 0.5 |
| Fresh share of issue | 2 | ≥75% → 2, ≥50% → 1.5, ≥25% → 0.75, else 0.25 |
| Objects | 2 | debt repayment ≥40% of fresh or GCP + unidentified acquisitions >35% → 0.5; productive (capex + WC) ≥60% → 2; else 1.25; pure OFS → 1 |
| Promoter post-issue holding | 1 | ≥50% → 1, ≥30% → 0.5; no identifiable promoter → 0.5 |
| Litigation + contingent / post-issue net worth | 2 | ≤5% → 2, ≤20% → 1 |
| Related-party revenue | −1 | > 20% of revenue |

### P5 Macro & Sector Regime — 10 pts (T−1 closes only)
| Component | Points | Rule |
|---|---|---|
| Nifty 50 trend | 3 | close > 50DMA > 200DMA → 3; > 200DMA → 1.5; else 0 |
| India VIX | 2 | ≤13 → 2, ≤16 → 1.5, ≤20 → 0.75 |
| Midcap 150, 20-day | 2 | > +3% → 2, ≥ −3% → 1.2, else 0.4 |
| Trailing Mainboard hit-rate (last 10 opens ≥ issue) | 3 | ≥80% → 3, ≥60% → 1.8, else 0.6 |
| Sector trailing listing median < 0 | −1 | e.g. logistics −8.6% |

Regime colour: GREEN ≥ 7, AMBER ≥ 4.5, RED < 4.5. Missing components get 40% credit.

### Divergence penalty (subtracted from the 0–100 total, max 6)
−4 if NII/QIB > 5 with QIB < 25x (Gemini) · −2 if Retail/QIB > 4 with QIB < 10x (Claude froth rule). NII = overall NII or `2/3·bNII + 1/3·sNII`.

**Total** = Σ pillar points × 100 / Σ counted pillar max − penalty, clipped to [0, 100].

---

## 3. Unified hard red-flag veto table (any hit ⇒ `AVOID`, zero override)

| Code | Name | Condition | Origin | Blocks |
|---|---|---|---|---|
| V01 | DEMAND_FLOOR | QIB < 3x OR total < 2x at the snapshot | Claude V1 + Gemini V1 | Veritas Finance (1.1x total → −7.4%) |
| V02 | REG62_WEAK_QIB | Reg 6(2) QIB-route issuer with QIB < 10x | Gemini V2 | Shree Ram Twistex |
| V03 | NII_QIB_DIVERGENCE | QIB < 10x AND NII/QIB > 10 | Gemini V3 | Shree Ram Twistex (NII 220x vs QIB 3.94x → −34.6%) |
| V04 | EXIT_AT_PREMIUM | (last FY PAT ≤ 0 AND (OFS ≥ 45% OR VSM < −50%)) OR (100% OFS AND VSM < 0) | Gemini V4 + Claude V4 | Amagi Media Labs (FY25 loss, 54.4% OFS → −11.9%) |
| V05 | EXTREME_PEER_PREMIUM | VSM < −45%, or VSM < −30% with revenue CAGR < 35% | Gemini V5 + Claude V3 | aggressive pricing |
| V06 | LEVERAGED_DEBT_BAILOUT | PAT margin < 3.5% AND pre-issue D/E > 1.5 AND debt repayment ≥ 40% of fresh AND IPO P/E > 35 (non-BFSI) | Gemini V6 | Skyways Air (2.26%, 1.88x, 54.4%, 48.9x → −10.1%) |
| V07 | HOLLOW_ANCHOR_BOOK | issue ≥ ₹250 cr with DII < 15%; OR anchor price < cap; OR anchor book < ₹50 cr with T3+Unknown > 50%; OR DII < 5% with one family > 50% | Gemini V7 + Claude V8 | Om Power Transmission (₹45 cr, 100% one foreign entity, 0% DII) |
| V08 | MACRO_CIRCUIT_BREAKER | India VIX ≥ 22 OR Nifty 5-day ≤ −3.5% | Gemini V8 (⊇ Claude V10) | T-to-T+3 shocks |
| V09 | CASHFLOW_PROFIT_DIVERGENCE | 3y cumulative CFO < 0 while 3y cumulative PAT > 0 (lenders exempt) | Claude V5 | revenue inflation / working-capital stress |
| V10 | GOVERNANCE_RED_FLAG | auditor qualification / adverse CARO, auditor resignation ≤ 24m, SEBI/ED/CBI action, wilful defaulter | Claude V6 | |
| V11 | INSIDER_PRICING | cap / WACA-18m > 4x | Claude V7 | |
| V12 | LITIGATION_OVERHANG | litigation + contingent > 50% of post-issue net worth, or post-issue net worth ≤ 0 | Claude V12 | |
| V13 | STALE_OR_MISSING_SUBSCRIPTION | FINAL snapshot with no data, data > 45 min old, or data stamped after the decision time | Claude V11 + leakage guard | fail-safe |

A veto with missing inputs is reported as `vetoes_unevaluable`, never silently passed as clear. **V06 is a four-way AND fitted to one documented case — the backtest veto audit decides whether it stays.**

### APPLY gates (block APPLY → `NEUTRAL_SKIP`; never force AVOID)
G1 PRELIM snapshot · G2 SNIPER needs QIB ≥ 100x · G3 issue ≥ ₹4,000 cr needs QIB ≥ 25x and VSM ≥ 0 · G4 (live) valuation and fundamentals pillars must be real data.

### Verdict
`AVOID` if any veto or total < 55 → else `HIGH_CONFIDENCE_APPLY` if total ≥ 75 and no gate → else `NEUTRAL_SKIP`.

---

## 4. Edge-case register (all handled in `scoring_engine.py`, all unit-tested)

| ID | Case | Handling |
|---|---|---|
| E1 | Loss-making / Reg 6(2) issuer | LOSS_MAKING route: EV/Sales VSM, P/E + PEG = 0, pillar cap 40% (Rule of 40 pass) or 25% |
| E2 | Near-zero earnings (P/E > 150) | treated as LOSS_MAKING, flag `NEAR_ZERO_EARNINGS_PE` |
| E3 | BFSI | P/B÷ROE + P/E valuation; ROA replaces PAT margin; D/E and CFO neutralised; V06 and V09 exempt |
| E4 | No listed peers / all peers loss-making | `NO_PEER_ANCHOR`: VSM 4.5 pts, pillar ≤ 8.8, V05 unevaluable |
| E5 | 1–2 valid peers | `THIN_PEER_SET` flag (median still used) |
| E6 | Outlier peer (Skyways 491.5x average) | drop ≤ 0, cap per multiple, median |
| E7 | Zero-anchor issue | anchor 4.5/15, `NO_ANCHOR_BOOK`, V07 clear |
| E8 | Anchor data not yet parsed | pillar unavailable → 40% credit live; V07 unevaluable |
| E9 | No Day-2 QIB | velocity not scored anyway (display-only) |
| E10 | NII without bNII/sNII split | overall NII used for both components |
| E11 | QIB = 0 | ratios use max(QIB, 0.1) |
| E12 | Turnaround (PAT base ≤ 0) | PAT CAGR undefined → 0 pts, `TURNAROUND_PAT` |
| E13 | Stub period (H1) | stored, never annualised (Amagi) |
| E14 | WACA not applicable | 1 pt, V11 clear |
| E15 | 100% OFS | objects neutral; V06 clear; V04 checks premium |
| E16 | Units | ₹ crore everywhere; Phase 2 parser normalises lakh/million |
| E17 | Missing/stale/future subscription at FINAL | V13 |
| E18 | Non-positive post-issue net worth | leverage 0 pts, V12 fires |
| E19 | Mega-issue supply overhang | G3 |
| E20 | Fresh + OFS ≠ issue size (> 2%) | input rejected (live) / split ignored (backtest) |

---

## 5. JSON output contract

Full JSON Schema: `schemas/score_output.schema.json` (input: `schemas/engine_input.schema.json`). Real example: `examples/skyways_air_output_DEFAULT.json`. Shape:

```json
{
  "schema_version": "1.0.0", "model_version": "model_v1.0", "label": "Model Research Score",
  "ipo_id": "SKYWAYS-2026", "company": "Skyways Air Services Ltd", "segment": "MAINBOARD",
  "mode": "DEFAULT", "snapshot_type": "FINAL_D3_1515", "decision_at": "2026-09-10T15:15:00+05:30",
  "data_age_min": 10.0,
  "pillars": { "subscription": {"points": 33.68, "max_points": 34, "available": true,
                                "components": {...}, "metrics": {"qib_x": 139.69, "hni_breakeven_gain_pct": 16.66, ...}, "flags": []},
               "valuation": {...}, "anchor": {...}, "fundamentals": {...}, "macro": {...} },
  "divergence_penalty": 0.0, "total_score": 75.63, "regime": "AMBER",
  "vetoes": [{"code": "V06", "name": "LEVERAGED_DEBT_BAILOUT", "detail": "PAT margin 2.26% (<3.5), D/E pre 1.88 ..."}],
  "vetoes_unevaluable": [], "gates_failed": [], "verdict": "AVOID",
  "explanations": ["VETO V06 ...", "QIB (ex-anchor) 139.7x, NII 87.2x, ...", "Valuation (STANDARD): winsorized-peer VSM -16.6% ..."],
  "flags": [], "evidence": {"fy_financials": 4},
  "config_hash": "<64 hex>", "input_hash": "<64 hex>", "sha256_hash": "<64 hex>",
  "disclaimer": "Private model research output ... No grey-market premium (GMP) data is collected, stored or shown."
}
```

**Hashing:** canonical JSON (sorted keys, no whitespace, floats rounded to 6 dp, `-0.0 → 0.0`, UTF-8). `input_hash` = SHA-256 of the full EngineInput; `sha256_hash` = SHA-256 of the full result with the hash field blanked (it embeds `input_hash` and `config_hash`, so a verdict is bound to its inputs and its thresholds). `verify_result(result, input)` re-scores and compares.

---

## 6. Supabase schema (`db/schema.sql`) — guarantees

Tables: `ipos`, `rhp_extractions` (raw cited LLM extractions), `anchor_books` + `anchor_entries`, `subscription_snapshots` (NSE/BSE/MANUAL), `macro_regime_daily`, `score_verdicts`, `listing_outcomes` (generated gain/hit columns), `heartbeat_log`, `allowed_testers`, `device_tokens`; views `v_final_ledger`, `v_live_precision` (Wilson CI in SQL).

* **Immutable Day-3 freeze:** trigger blocks UPDATE/DELETE of `FINAL_D3_1515` rows and any TRUNCATE; one FINAL per (ipo, model_version, mode); FINAL rows stamped before 15:15 IST rejected; a vetoed row must be `AVOID`.
* **Tamper-evident:** `hashed_payload` stores the exact canonical string; `CHECK (sha256_hash = encode(sha256(convert_to(hashed_payload,'UTF8')),'hex'))` uses Postgres' built-in `sha256()`, so the DB itself verifies Python's hash.
* **Anti-pause:** GitHub Actions inserts a row into `heartbeat_log` daily; `prune_heartbeats(90)` keeps it small.
* **RLS:** read-only for authenticated users whose JWT email is in `allowed_testers` (max 15 active, trigger-enforced); nothing for `anon`; testers manage only their own FCM tokens; `allowed_testers` and `heartbeat_log` are invisible to clients. Writes use the service-role key from GitHub Secrets only.

Verified on PostgreSQL 16 with real engine output: `python tools/verify_schema_local.py` (19 checks, incl. Python↔Postgres hash agreement and RLS). Phase 1 tests: 82 pytest tests pass on Python 3.12 (pandas 2.2 and 3.x) and 3.13.

---

## 7. Backtest protocol (`backtest.py`)

1. **Data:** labels from `bebhuvan/ipo-performance-verification` `data/verified/ipo_cohort_verified.csv` (bhavcopy-verified open/close; headers verified); kredfit 2026 CSV gives total subscription + fresh/OFS + listing open (headers verified from its datapackage.json); category QIB/NII/retail splits must come from a Kaggle-style file (headers vary — aliases + `--column-map`). Join on normalised company name + listing date (±10 days).
2. **Leakage guard:** features come only from an allow-list frame; labels and post-listing columns abort the run; macro uses closes strictly before the decision day; trailing hit-rate uses only IPOs listed before the decision day; EngineInput keys deep-scanned; univariate-AUC probe warns on suspiciously perfect features.
3. **Haircut:** QIB/NII × 0.80; total re-derived from route bid-book weights (6(1): 20/15/35, 6(2): 30/15/10 ex-anchor).
4. **Walk-forward:** train 2021..Y−1 → test Y for Y = 2022…2026. Locked thresholds are never refit; train windows report a diagnostic t* (lowest score with Wilson-95% lower precision ≥ 0.85, n ≥ 10).
5. **Outputs:** per-fold and pooled confusion matrices, precision + Wilson 95% CI, FPR and loss rate, worst single loss, verdict × outcome, secondary labels, veto audit (losers blocked vs winners killed, and *decisive* blocks), pillar ablation (each pillar removed + Gemini's build-up sequence), haircut sensitivity, allotment-adjusted EV with `P(allot) = min(1, 1/retail_x)`.

**Real base rates** (`python backtest.py baseline`, bebhuvan verified data to 6 Oct 2026, Mainboard): open ≥ issue 73.4% (2021), 68.4% (2022), 88.1% (2023), 82.2% (2024), 79.8% (2025), 76.6% (2026 YTD). The model must beat ~77–80% by ~10 points to hit the 90% target.

---

## 8. Phase 1 results on the documented cases

Inputs beyond the documented fields are illustrative (see `ipo_engine/cases.py`); the table shows engine behaviour, not evidence.

| Case | Sub/34 | Val/22 | Anc/15 | Fund/19 | Mac/10 | Pen | Score | Vetoes | Verdict | Without vetoes | Actual open % |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Lalbaba Engineering (Dec 2026) | 33.3 | 22.0 | 14.7 | 18.5 | 10.0 | 0 | 98.5 | – | APPLY | APPLY | +25.6 |
| Unimech Aerospace (Dec 2024) | 34.0 | 17.9 | 14.7 | 17.8 | 5.7 | 0 | 90.0 | – | APPLY | APPLY | +86.0 |
| Skyways Air Services (Sep 2026) | 33.7 | 10.0 | 14.7 | 12.2 | 5.0 | 0 | 75.6 | V06 | AVOID | **APPLY** | −10.14 |
| NSE India (Sep 2026) | 17.7 | 17.0 | 14.7 | 14.8 | 6.0 | 0 | 70.1 | – (G3) | NEUTRAL | NEUTRAL | +0.84 |
| Amagi Media Labs (Jan 2026) | 26.8 | 5.5 | 14.7 | 8.0 | 6.0 | 0 | 61.0 | V04 | AVOID | NEUTRAL | −11.91 |
| Veritas Finance (Dec 2026) | 8.1 | 8.1 | 14.7 | 13.8 | 10.0 | 0 | 54.6 | V01 | AVOID | AVOID | −7.4 |
| Shree Ram Twistex (Mar 2026) | 19.6 | 3.0 | 2.2 | 12.8 | 1.8 | 6 | 33.3 | V02,V03,V05,V07 | AVOID | AVOID | −34.6 |
| Om Power Transmission (Apr 2026) | 31.1 | 21.3 | 1.6 | 16.2 | 6.0 | 0 | 76.3 | V07 | AVOID | **APPLY** | n/a |

Key finding: heavy subscription plus a strong anchor book can carry a mediocre issue past 75 on additive points alone (Skyways, Om Power). The veto gate is load-bearing, which is why the veto audit in the backtest matters as much as the headline precision.

---

## 9. Execution roadmap

### Phase 2 — data pipeline (start once the full-pillar backtest is in hand; target 3–4 weeks)
- [ ] **Accounts & secrets:** private GitHub repo; Supabase project (run `db/schema.sql`, add ≤ 15 tester emails, enable email OTP); Google AI Studio key (check the live Flash-Lite RPM/RPD on your project page — free-tier limits changed several times in 2026); Groq + OpenRouter keys; Firebase project (Spark). GitHub Secrets: `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `FCM_SERVICE_ACCOUNT_JSON`.
- [ ] **`fetchers/nse.py`:** `curl_cffi` (`impersonate="chrome"`), homepage cookie warm-up, ≤ 1 request / 5–10 s, open-IPO days only; on HTTP 403 twice → `fetchers/bse.py` (Cumulative Demand page, `Referer` header) → on failure, FCM push to you: "enter Day-3 numbers" (`manual_override.py`).
- [ ] **`parsers/abridged.py` → `parsers/rhp_sections.py`:** download Abridged Prospectus first; PyMuPDF outline/regex TOC; slice Summary of Restated Financials, Objects of the Offer, Basis for Offer Price (peers, KPIs, WACA), Outstanding Litigation + top risk factors, Related-Party Transactions; `pdfplumber` tables → Gemini Flash-Lite with `response_schema` = `Fundamentals` / `Valuation` (raw numbers + page); 429 → Groq (chunks < 5.5k tokens) → OpenRouter; validators: fresh + OFS = total ±1%, unit normalisation (lakh/million → crore), totals reconcile; failures → `needs_review`. LLM never computes a ratio.
- [ ] **`parsers/anchor.py` (T−1 evening):** BSE/NSE anchor notice PDF → `pdfplumber` rows → `classify_anchor()`; LLM only for unmatched names → `anchor_books` / `anchor_entries`.
- [ ] **Workflows:** `ingest_calendar.yml` (09:00 + 19:30 IST), `parse_docs.yml` (on new RHP), `poll_subscription.yml` (every 15 min 10:00–17:00 IST on open-IPO days, exits in < 55 s when none open), `freeze_d3.yml` (triggered by cron-job.org → `workflow_dispatch` at 15:12 IST, because scheduled Actions can be skipped or late; scores FINAL_D3_1515 for both modes, inserts via `ipo_engine.db_rows.verdict_row`, pushes FCM), `macro_daily.yml` (18:30 IST), `outcomes.yml` (listing day 16:30 IST, bhavcopy), `heartbeat.yml` (daily insert + weekly `pg_dump` artifact).
- [ ] **Backfill:** run the parsers over 2023–2026 Mainboard RHPs → `backfill.jsonl` (one EngineInput per line, `ipo_id` = bebhuvan `issue_id`, subscription `source: HISTORICAL`) → `python backtest.py run --inputs-jsonl backfill.jsonl --outcomes ipo_cohort_verified.csv`. This is the real validation; until then only subscription + macro + vetoes V01–V03/V08 are tested.
- [ ] **Go/no-go for the live trial:** pooled out-of-sample DEFAULT precision Wilson lower bound ≥ 0.80 with ≥ 30 APPLY signals; no APPLY opening below −5%; every veto has decisive losers ≥ decisive winners; ≥ 90% of filings parse without manual edits. Then freeze `model_v1.0`.

### Phase 3 — private APK (target 2–3 weeks, can overlap the end of Phase 2)
- [ ] **Stack:** Flutter + Riverpod + `supabase_flutter` (anon key + user JWT, RLS does the rest) + `firebase_messaging` + `fl_chart`; Room-equivalent cache via `drift` or `hive`. (Kotlin/Compose with Retrofit + Vico is equally fine if all testers are on Android.) Never embed the service-role key.
- [ ] **Screens:** (1) Pipeline — open/upcoming/listed, verdict chip, PRELIM vs FINAL badge, countdown to 15:15; (2) Scorecard — five pillar bars, red veto banner with the exact rule text, flags, RHP page citations; (3) Live Book — Day 1–3 category curves, data age, HNI break-even, "STALE — no verdict" when V13 fires; (4) Tracker — `v_final_ledger` + `v_live_precision` with Wilson CI, worst loss, coverage, both modes; (5) Regime & Health — macro card, last successful fetch per source, model/config hash, disclaimer.
- [ ] **Compliance UX:** first-launch disclaimer acknowledgement (add a `security definer` RPC `ack_disclaimer()` that stamps `allowed_testers.acknowledged_disclaimer_at`); label every verdict "Model Research Score"; no GMP, no broker links, no performance claims beyond the model's own ledger with CIs.
- [ ] **Distribution:** signed release APK via Firebase App Distribution to ≤ 15 invited testers; FCM topics: `anchor_t1`, `d3_verdict`, `listing_result`.
- [ ] **Trial governance:** Months 1–2 frozen; Day-60 audit allows one tagged `model_v1.1`; Day-120 go / tune / kill on Mainboard APPLY precision ≥ 90% across ≥ 10 signals and zero APPLY opens below −5%.

---

## 10. Compliance note
Free, private, invite-only (≤ 15), no fees, ads, referral or broker links, no public channel, no return claims; persistent disclaimer; logs of what was shown and when (the hashed ledger). This reduces but does not remove regulatory risk under the SEBI RA definition ("for consideration"); get a securities lawyer's view before sharing verdicts. This is not legal or investment advice.

---

## 11. Change log — model_v1.1 (18 Dec 2026, after the first real backtest)

Measured on 320 Mainboard IPOs, 2022 to May 2026, walk-forward (Quick mode: subscription + market). APPLY rules unchanged: Strict 75+ was right 131 of 137 times (95.6%, Wilson 90.8–98.0%), worst open −5.5%.

| Change | Why (backtest evidence) |
|---|---|
| A low score alone no longer means AVOID (`avoid_threshold = None`) | IPOs scoring below 55 still opened at or above issue 77 of 125 times (62%), average +0.9%: "uncertain", not "avoid" |
| V01 demand floor → gate G5 (blocks APPLY, shows SKIP) | 65% of IPOs it caught still opened at or above issue |
| V08 market breaker → gate G6 (blocks APPLY, shows SKIP) | Fired on 10 IPOs; 9 still opened at or above issue (Nifty 100 proxy, no VIX history: re-check with real VIX) |
| PRELIM snapshots skip V01–V03 and never show AVOID on demand alone; the app labels them "WAIT · early read" | QIBs mostly bid on the last day, so Day 1–2 numbers understate demand (e.g. a mega OFS on its second day) |
| Optional Balanced setting: APPLY at 65+ | 146 of 159 right (91.8%, Wilson 86.5–95.2%), worst −14.3%, 50% coverage |

AVOID is now reserved for hard red flags: V02–V07, V09–V13. Results by score band (Quick mode): below 55: 62% opened ≥ issue (avg +0.9%); 55–65: 74% (+8.3%); 65–75: 69% (+4.0%); 75–85: 88% (+16.7%); 85+: 99% (+41.2%).

## 12. Change log — model_v1.2 (18 Dec 2026): two-stage signal and gain badges

* **Stage 1 (upcoming, Day 1–2):** `stage1_signal()` scores intrinsic quality from valuation, anchor, fundamentals and macro (needs at least two of the three company pillars). V01–V03 are pending Day-3 checks. Hard non-demand vetoes (V04–V07, V09–V12) fire immediately. Badges: HARD VETO — AVOID, HIGH QUALITY PRE-OPEN (80+), QUALITY OK · WAIT FOR DAY 3 (60–80), WEAK QUALITY · CAUTION (<60), WAIT FOR DAY 3 (not enough RHP data). Not backtested: no historical RHP data has been parsed.
* **Stage 2 (closing day):** live from the morning, actionable from 14:30, final after 17:00. `action_signal()`: hard veto → HARD VETO — AVOID; otherwise the listing-gain tier, stepped down one tier when gate G3 (mega issue) or G6 (market stress) is open. The 15:15 frozen ledger row is unchanged.
* **Gain tiers, walk-forward 2021–2026 (379 IPOs):** 20%+ STRONG APPLY 143/145 opened ≥ issue (avg +45.2%, worst −6.3%); 15–20% MODERATE APPLY 21/23 (avg +14.5%); 10–15% NEUTRAL / WATCH 14/20 (avg +11.7%, worst −14.3%); below 10% AVOID · low expected gain 117/191 still opened ≥ issue but averaged +2.3% (median +0.3%, worst −39.6%, only 19% gained 10%+).
* **Profiles:** `data/ipo_profiles/<SYMBOL>.json` (auto facts from NSE + RHP block), refreshed by a background enricher every 10 minutes; recent listings pulled every 6 hours.

## 13. Change log — model_v1.3 (18 Dec 2026): one signal, listing price and profit per lot

* **One badge.** `action_signal()` returns STRONG_APPLY / APPLY_GOOD / WATCH_MODERATE / AVOID / PENDING with a one-line reason, `avoid_kind` (HARD_VETO or LOW_GAIN) and `basis` (DAY3_SUBSCRIPTION, DAY12_FLOOR, RHP_QUALITY, HARD_VETO). The dashboard no longer shows the 5-pillar verdict next to it. The frozen 15:15 ledger row and its verdict enum are unchanged.
* **Tiers.** 20% / 10% / 3% on the Day-3 estimate. AVOID needs a hard veto or an estimate below +3%, and a demand-based AVOID only from 14:30 on the closing day. Walk-forward 2021–2026: 143/145, 35/43, 45/61 and 72/130 opened at or above issue; average open +45.2%, +13.2%, +5.8%, +0.7%.
* **Early estimate (not backtested).** `early_estimate()`: Day 1–2 floor (kNN on today's partial numbers, used only above +3%) or RHP-quality estimate (typical recent gain = ½ median of last 20 listings + ½ long-run median, plus (quality − 60) × 0.5, capped ±15, band ±15). Early badges never go below WATCH except for a non-demand hard veto; RHP-only estimates are capped at APPLY / GOOD.
* **Price and profit.** `listing_outlook()`: estimated listing price = upper band × (1 + gain); profit per lot = lot × upper band × gain; likely range from the 25th–75th percentile of the neighbours (Day 3) or the early band. Derived only from subscription, valuation, anchor and market data. No GMP.
* **Feature tests (recorded in the accuracy JSON).** Adding market mood or issue size to the kNN, or a 6-feature gradient-boosting model, did not beat subscription alone (MAE 16.8–17.3 vs 17.0). Pre-open market mood and issue size alone: Spearman 0.00. Separating the mid tier further needs parsed historical RHPs (valuation, anchors).
* **UI.** Seven-column board, row stripe in the signal colour, inline drill-down, filters by status, phone card layout, past tab summary cards that double as filters.

## 14. Change log — model_v2.0 (18 Dec 2026): Model A early estimate, NII regime flag, automatic documents

* **Model A (pre-open / Day 1–2), `listing_gain.model_a_estimate`:** every open or upcoming IPO gets a median, a p25–p75 range, an estimated listing price and profit per lot. Bases: EARLY_BIDS (lower bounds from today's numbers, soft growth priors for retail and NII by bidding progress 0–3, QIB open, Reg 6(2) quota normalisation, 24-month half-life recency weights), RHP_QUALITY ((quality − 60) × 0.5 points × company pillars / 3, half weight once bids exist), BASE_RATE. Plus issue structure (−5 mega OFS, −2 pure OFS, +2 mostly fresh) and a market multiplier clip(1 + 0.4(hit − 0.70) − 0.025(VIX − 15) + 0.015 × Nifty5d, 0.60, 1.06), which reproduces the research blueprint's two worked examples (calm ×1.06 vs 1.055; sell-off ×0.685 vs 0.675). Flags: EARLY_QIB(_STRONG) at ex-anchor QIB ≥ 0.5x (≥ 1x) before the closing day; WEAK_EARLY_DEMAND when the bids estimate is below +3% from progress 1.25.
* **Early badges:** BASE_RATE stays WATCH; RHP_QUALITY is capped at APPLY / GOOD and never AVOID; EARLY_BIDS uses the full tiers but AVOID only with WEAK_EARLY_DEMAND. Not backtested. The app logs every NSE reading (`ipo_engine/sub_log.py`); `tools/calibrate_early.py` fits the growth priors once 20 logged IPOs have listed and writes `data/early_growth_priors.json`, which replaces the defaults automatically.
* **post_apr2022_nii:** regime flag (weight 1.0) in the Day-3 kNN feature space. Walk-forward 2021–2026: MAE 16.56 vs 16.99; tiers 143/145, 29/37, 49/65, 74/132 opened at or above issue. Tested and rejected: fixed 17/38 rescale (17.10), quantile mapping (17.63), flag weight 2.0 (16.43 but weaker AVOID/WATCH separation).
* **Automatic enrichment (`ipo_engine/auto_docs.py`):** document links from NSE's IPO page, host allowlist (nseindia, bseindia, sebi), pypdf text, deterministic parsers for the anchor allocation (price, allottees, shares × price check) and RHP (peer P/E table in SEBI column order, restated summary with unit detection, post-issue market cap). Stored as `auto_parser`; owner data (`manual`) always wins; each document is parsed once per URL.
* **GMP firewall:** profile writes are refused if any key or text names GMP, grey market, kostak or subject-to-sauda.

## 15. Change log — model_v2.1 (18 Dec 2026): RHP ingestion and the market-header fix

* **Bug:** `parse_indices` divided the Nifty close by `fnum(oneWeekAgo)`; on responses where that field is a date ("11-Dec-2026") `fnum` returned 11, so 25,728.55 / 11 − 1 = +233,795.9%. The market multiplier then saturated at ×1.06 for every early estimate. Fix: `num_strict` (dates are not numbers), `<field>Val` preferred, prior rejected when more than 25% (week) / 40% (month) from the current close, fallback to `ind_close_all_DDMMYYYY.csv` five sessions back (holidays skipped), and `clean_macro` bounds (VIX 5–90, Nifty 5-day ±25%, Midcap 20-day ±40%) applied at parse time, on cached data, in `evaluate_live` and inside `macro_multiplier`.
* **`rhp_fetcher.py`:** source order NSE RHP link → NSE archive naming → SEBI RoC RHP list (difflib name match ≥ 0.82); bookmark-based chapter extraction; parsers for the cover-page issue structure, EPS / P/E, plus the existing peer, financial, market-cap and anchor parsers. Checks: NSE fresh + OFS = size; RHP cover vs NSE size; computed vs stated P/E; ≥ 2 years and positive revenue (blocking for fundamentals); market cap / PAT vs price / EPS within 35% (blocking for the market cap). Saved as `auto_parser` plus a readable `rhp_summary`; summaries merge across runs; owner data wins; one parse per document URL; host allowlist and GMP firewall unchanged.
* **`live_board.evaluate_live`** loads `data/ipo_profiles/<SYMBOL>.json` itself when no profile is passed and exposes `rhp_summary` to the page.

## 16. Change log — model_v2.2 (18 Dec 2026): read-only external sentiment

* `sentiment_tracker.py` (next to `app.py` since v2.3): Google News India RSS (`"<company>" IPO when:30d`) and Reddit search (r/IndianStockMarket, r/IPO, last month), fetched in parallel with 6-second timeouts; relevance requires the company's distinctive name words; grey-market items are dropped and counted (`gmp_noise_filtered`), never stored; lexicon tone per mention; `crowd_rating_5 = clip(3 + 2(b − r)/(b + r + 2), 1, 5)`; BULLISH ≥ 3.6, BEARISH ≤ 2.4, MIXED between, NEUTRAL / LOW BUZZ under 3 mentions; divergence: crowd BULLISH while the signal is not STRONG APPLY / APPLY GOOD → HYPE WARNING; crowd BEARISH while it is → CONTRARIAN OPPORTUNITY; otherwise CONSENSUS.
* 0% weight: attached only as `result["external_sentiment"]` after `score_ipo`; PILLAR_MAX (34 / 22 / 15 / 19 / 10) and the scoring code are unchanged.
* `nse_live.pct_change(curr, prev) = (curr − prev) / prev × 100`, None for a missing or non-positive prior (used for the Nifty week and Midcap month).

## 17. Change log — model_v2.3 (18 Dec 2026): visibility and layout

* `sentiment_tracker.py` and `rhp_fetcher.py` moved next to `app.py` (they were in `ipo_engine/`); `ipo_engine.auto_docs.enrich_profile` delegates to `rhp_fetcher.ingest`.
* `streamlit run app.py` now works: it starts the dashboard server once on port 8601 and embeds it; `python app.py` is unchanged and warns when an older copy already answers on its port.
* The page shows the model version, a "Fundamental / RHP status" bar, the RHP status of every IPO row, and an "External Market & Social Sentiment (0% Weight Impact)" panel under the live table (one row per IPO), in addition to the section inside each breakdown. Scoring code and PILLAR_MAX unchanged.

## 18. Change log — model_v2.4 (18 Dec 2026): RHP reader diagnostics and broader parsing

* `rhp_fetcher.Diag` records a code per field (OK, NO_SOURCE, DOWNLOAD_FAILED, NOT_A_PDF, BAD_PDF, SCANNED_NO_TEXT, OCR_USED, SECTION_NOT_FOUND, HEADER_NOT_FOUND, ROW_NOT_FOUND, UNIT_UNKNOWN, UNIT_INFERRED, UNIT_CORRECTED, SANITY_REJECTED) with details; stored in `documents_status.rhp` (fields, problems, reason, attempts, text stats), logged to `data/logs/rhp_fetcher.log`, shown per row with a tooltip.
* Financial tables: every restated table found is parsed; the best is chosen by (years with revenue and profit, consolidated > unspecified > standalone, years, unit stated). Column headers map stub periods and fiscal years (Fiscal 2026, FY 2025-26, FY26, March 31, 2026, 31.03.2026); rows wrap; nil cells keep alignment; a "Loss for the year" row printed without brackets is negated.
* Units: stated unit first; checked with mcap / PAT vs price / EPS (corrected by 10x / 100x when that fits within ±60%); when not stated, inferred from EPS, price and issue size using SCRR Rule 19(2)(b) minimum-offer bands; otherwise UNIT_UNKNOWN and the raw table is shown but not scored.
* Partial load: issue structure, EPS (Basis for Offer Price, else the restated summary's Basic EPS row), peers (P/E column checked against price / EPS when both exist; SEBI column order for wrapped headers), market cap and anchors are saved independently. Fundamentals need one full year with revenue and profit (was two).
* OCR hook: `OCR_HOOK` or PyMuPDF + pytesseract when installed, for PDFs under ~40 characters per page.

## 19. Change log — model_v2.5 (18 Dec 2026): external sentiment switch, more RHPs read fully

* External sentiment ON/OFF switch with a weight of 5–20% (default 5%, OFF by default), saved in `data/settings.json` (`GET /api/settings`, `POST /api/settings/sentiment`). The overlay lives in `sentiment_tracker.apply_overlay`: blended score = (1 − w)·core + w·(rating − 1)/4·100; estimate = (1 − w)·median + w·(low + (rating − 1)/4·(high − low)), range shifted by the same amount; listing price and profit recomputed; the badge re-derived by `scoring_engine.action_signal` on the adjusted estimate (same rules, so hard vetoes, PENDING, early caps and the G3/G6 step-down are unchanged); the verdict rule re-run on the blended score with vetoes and gates still winning. Low buzz (< 3 mentions) or no source reachable: no adjustment. Adjusted values are returned separately (`row["adjusted"]`); the core row, PILLAR_MAX (34 / 22 / 15 / 19 / 10), the frozen FINAL_D3_1515 hash and the walk-forward accuracy are untouched. The crowd part is not backtested.
* `live_board.LiveEval.parts` keeps what the badge was built from (stage, Stage-1 signal, score result, Day-3 or early estimate, price, lot) so the overlay can re-run the same rules.
* RHP cover page: Rs./Rs/INR/₹/backtick, long clauses, [●] amounts from shares × upper band, "entirely an offer for sale" / "does not include an offer for sale"; NSE's fresh/OFS split as the fallback for the issue-structure field.
* Peer table: every section mention tried, broader P/E header (P / E, PE, P/E (x), ratio, price to earnings), extra columns (EV/EBITDA, P/B, RoCE, revenue), P/E column found as price ÷ EPS (the later column of each price/EPS pair, per the SEBI column order) when the header can't be mapped, and the Industry Peer Group P/E summary as a last resort.

