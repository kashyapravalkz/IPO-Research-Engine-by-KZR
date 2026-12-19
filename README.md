# IPO Research Engine — Mainboard Model Research Score (model_v2.5)

Deterministic scoring engine + walk-forward backtester that replaces ALP with public, verifiable signals (subscription, peer valuation, anchor book, RHP fundamentals, macro regime) behind a hard veto gate. Mainboard only. No ALP is ever read, stored or shown.

Spec: **[docs/BLUEPRINT_v1.0.md](docs/BLUEPRINT_v1.0.md)** (locked weights, veto table, edge cases, schemas, Phase 2/3 roadmap).

## Layout
```
ipo-research-engine/
├── ipo_engine/
│   ├── config.py            # LOCKED v1.0 weights/thresholds (EngineConfig)
│   ├── models.py            # Pydantic v2 input/output contracts
│   ├── scoring_engine.py    # 5 pillars, vetoes V01-V13, gates, verdict, SHA-256 freeze, CLI
│   ├── anchor_tiers.py      # starter T1/T2/T3 anchor whitelist + fuzzy matching
│   ├── cases.py             # documented 2024-26 cases (documented vs illustrative inputs marked)
│   └── db_rows.py           # engine objects -> Supabase rows
├── backtest.py              # loader, leakage guard, haircut, walk-forward, metrics, report
├── manual_override.py       # 60-second Day-3 subscription override (NSE 403 fallback)
├── db/schema.sql            # Supabase schema: immutable hashed verdicts, RLS, heartbeat
├── db/local_test_stub.sql   # local-only stand-ins for Supabase roles/auth (never run on Supabase)
├── schemas/                 # JSON Schemas for EngineInput and ScoreResult
├── examples/                # case inputs, a real output, SYNTHETIC smoke-test data
├── tools/                   # schema export, synthetic data generator, local schema verifier
└── tests/                   # 82 pytest tests (engine + backtester)
```

## Run the web app (Spyder or Command Prompt)
```bash
pip install -r requirements.txt
python app.py            # opens http://127.0.0.1:8501 in your browser
```
* **Spyder:** open `app.py`, press **F5**. The browser opens by itself; stop with the red stop button or restart the console.
* **Windows:** double-click `start_app.bat`.
* **External sentiment ON/OFF switch (model_v2.5):** the status bar has a switch and a weight selector (5, 10, 15 or 20%; default 5%). OFF (the default) is the 5-pillar model alone, exactly as before. ON adds the crowd to what you see, marked "incl. crowd X%" on every changed number: score shown = (1 − w) × 5-pillar score + w × crowd score, where crowd score = (rating − 1) / 4 × 100; the estimate moves toward a crowd point inside the model's own likely range, (1 − w) × median + w × [low + (rating − 1)/4 × (high − low)], and the range moves with it; the listing price, profit per lot and badge are recomputed with the same badge rules (a hard veto stays AVOID, PENDING stays PENDING, early-stage caps and the G3/G6 step-down still apply). IPOs with fewer than 3 relevant mentions, or when news and Reddit can't be reached, are not adjusted. The 5-pillar score, its frozen hash and the accuracy table are never changed; the crowd part has not been tested against listings. The choice is saved in `data/settings.json`. API: `GET /api/settings`, `POST /api/settings/sentiment {"enabled": true, "weight": 10}`; `/api/live` rows then carry `adjusted`, as do `/api/live/detail` and `/api/score`.
* **More RHPs read fully (model_v2.5):** the cover-page reader now accepts Rs., Rs, INR, ₹ and the backtick many RHP fonts turn the rupee sign into, long clauses, lakh / million / crore, "entirely an offer for sale" or "does not include an offer for sale", and amounts printed as [●] (worked out as shares × upper band); if the RHP cover still has no amounts, NSE's fresh / OFS split is used. The peer reader tries every "comparison with listed industry peers" mention (the first is usually a sentence in the risk factors or the contents page), accepts P/E, P / E, PE, P/E (x), P/E ratio, Price to earnings, Price/Earnings, extra columns (EV/EBITDA, P/B, RoCE, revenue), finds the P/E column as price ÷ EPS when the header can't be mapped, and falls back to the "Industry Peer Group P/E ratio – highest / lowest / average" summary.
* **RHP reader diagnostics (model_v2.4):** every IPO's RHP status shows the exact reason per field (document, issue structure, financials, EPS, peer P/E, market cap, anchor book): download failed (with the HTTP error and every URL tried), web page instead of a PDF, scanned PDF with no text layer, section / table header / row not found, unit unknown, or a sanity-check rejection. Hover the RHP line on the dashboard for the full detail; every attempt is also appended to `data/logs/rhp_fetcher.log`. The financial-table parser now handles "Revenue from operations" / "Total income", "Profit / (loss) for the year / period", "Loss for the year", "Basic EPS" rows, ₹ lakh / million / crore (and infers or corrects the unit with the P/E cross-check and SEBI's minimum-offer rule), stub-period columns, labels and numbers that wrap across lines, nil cells, and prefers consolidated over standalone tables. Fields are saved one by one (partial load); financials that cannot be scored are still shown as read. Scanned RHPs are OCR'd when PyMuPDF, pytesseract and the Tesseract app are installed.
* **How to run and how to tell you have the new version (model_v2.3):** `python app.py` (recommended) or `streamlit run app.py` (a Streamlit page that embeds the same dashboard, served on port 8601). The header shows the version badge (e.g. `model_v2.3`); the status bar under the filters shows "Fundamental / RHP status" and the "External sentiment" switch (v2.5); the "External Market & Social Sentiment (0% Weight Impact)" panel sits right below the live table. If you see none of these, an older copy is still running: close every other Python / Spyder / Streamlit window. `python app.py` also prints a warning when an older copy already answers on port 8501.
* **External Market & Social Sentiment, 0% weight (`sentiment_tracker.py` next to `app.py`, model_v2.2):** after scoring, the app reads Google News India RSS and Reddit (r/IndianStockMarket, r/IPO) for the IPO, drops every grey-market item (ALP, grey/gray market, kostak, subject-to-sauda, unofficial premium) and keeps only their count, tags each remaining mention bullish / bearish / neutral with a financial lexicon (with simple negation), and reports `crowd_rating_5` (3 + 2(bull − bear)/(bull + bear + 2), 1–5), `sentiment_label` (BULLISH / MIXED / BEARISH / NEUTRAL / LOW BUZZ under 3 mentions), counts, `divergence` vs the model's signal (HYPE WARNING / CONTRARIAN OPPORTUNITY / CONSENSUS) and up to 8 recent mentions. It lives only under `result["external_sentiment"]`; the five pillars, vetoes, estimate and badge never read it (a test checks the score and hash are identical). Shown in its own dashed section at the bottom of every breakdown, loaded after the breakdown; cached 30 minutes. Not tested against listing outcomes. API: `/api/sentiment?symbol=SYM`, or `?sentiment=1` on `/api/live/detail`, or `"with_sentiment": true` on `/api/score`.
* **RHP ingestion, no typing (`rhp_fetcher.py` next to `app.py`, model_v2.1):** for every open and upcoming IPO the background job finds the RHP (NSE's link, then NSE's RHP_<SYMBOL> archive name, then SEBI's "Red Herring Documents filed with ROC" list matched by company name) and the anchor allocation, reads only the chapters it needs through the PDF bookmarks, and saves to `data/ipo_profiles/<SYMBOL>.json`: issue size with fresh vs offer for sale (cross-checked against NSE), 3 years of restated revenue / EBITDA / PAT, latest basic EPS, P/E at the upper band (checked against the RHP's own figure), peer P/E table and median, post-issue market cap (checked against PAT and EPS; dropped if inconsistent), and an anchor summary (count, Rs crore, mutual fund / insurer / FPI shares, top-10 AMCs, anchor price vs band). `live_board` loads these profiles on its own, so open and upcoming IPOs get a full five-pillar score and an RHP-backed early estimate. Run it by hand with `python rhp_fetcher.py [--symbol SYM] [--force]`.
* **Market header fix:** NSE puts a date in `oneWeekAgo` on some responses; it was being read as the number 11, which produced "+233,795.9%". The parser now reads only real numbers (`oneWeekAgoVal` first), rejects a prior more than 25% away from today's close, falls back to NSE's daily index-close file from five sessions back, and every market value is range-checked (`nse_live.clean_macro`) before the page, the engine or the market multiplier sees it.
* **Every open and upcoming IPO has an estimate (model_v2.0, "Model A"):** estimated listing price, gain %, likely range and profit per lot are never blank. Before the closing day the estimate is labelled early and comes from, in order of strength: bids so far (past IPOs whose final subscription was at least today's numbers, weighted by how much retail and NII demand usually still arrives at this stage; QIB is left open because institutions bid on the last day; Reg 6(2) quotas normalised), RHP quality (when the profile has RHP data), or the recency-weighted typical listing (no bids, no RHP yet). Then small issue-structure adjustments (100% OFS, mega OFS, mostly fresh) and a market multiplier (India VIX, Nifty week, last-10 hit rate). Early QIB above 0.5x is flagged "institutions bidding early"; near-zero demand from late morning of Day 2 gives AVOID with "weak so far". Not backtested: no day-wise history exists, so the app now logs every NSE reading to `data/subscription_log/` and `python tools/calibrate_early.py` fits the growth priors once 20 logged IPOs have listed.
* **post_apr2022_nii:** the Day-3 kNN carries a regime flag for the April-2022 NII lottery/RBI-cap break. Walk-forward MAE 16.99 → 16.56 points. The fixed 17/38 rescale was tested and was slightly worse (17.10).
* **Automatic documents:** the background job follows RHP and anchor-allocation links on NSE's IPO page (exchange and SEBI hosts only), reads them with pypdf and parses the anchor allottees and price, the peer P/E table, restated revenue/EBITDA/PAT and post-issue market cap, with accounting checks. Parsed data is stored with source `auto_parser` and never overwrites the owner's own numbers. Written against the standard SEBI layouts and tested on synthetic documents; real layouts vary.
* **ALP firewall:** `profiles.firewall_check` refuses to store any field or text naming grey-market premium, kostak or subject-to-sauda; document links outside nseindia/bseindia/sebi hosts are refused.
* **One signal per IPO (model_v1.3):** STRONG APPLY, APPLY / GOOD, WATCH / MODERATE, AVOID (or PENDING when NSE has no numbers yet), each with a one-line reason. The 5-pillar score is still computed and frozen, but it now sits inside the drill-down instead of a second, conflicting column.
  * *Closing day (validated):* the badge follows the estimated listing gain from subscription: 20%+ STRONG APPLY, 10–20% APPLY / GOOD, 3–10% WATCH / MODERATE, below +3% AVOID. Firm from 14:30; before that it is marked "live". A hard veto overrides any badge; the mega-issue and market-stress gates move a badge down one tier (never into AVOID).
  * *Upcoming and Day 1–2 (early, not backtested):* an estimate is shown only when there is something company-specific: today's partial bids once they already point above +3% (subscription only grows, so this is a cautious floor), or the RHP quality score when the profile has RHP data (typical recent listing gain shifted by (quality − 60) × 0.5 points, capped at ±15). Early signals can rise but never fall to AVOID, except for a non-demand hard veto (governance, debt bailout, loss-making exit, hollow anchors, insider pricing, litigation, cash-flow divergence). An RHP-only estimate is capped at APPLY / GOOD.
  * *Dashboard columns:* IPO and status, dates, issue price and lot, live subscription (QIB / NII / retail / total), estimated listing price and gain %, estimated profit per lot, signal. No horizontal scrolling at 1024 px and wider; on phones each IPO becomes a card.
  * *Accuracy (walk-forward 2021–2026, 379 IPOs):* STRONG APPLY 143/145 opened at or above issue (avg +45.2%), APPLY / GOOD 35/43 (+13.2%), WATCH / MODERATE 45/61 (+5.8%), AVOID 72/130 (+0.7%; 29% lost 5% or more).
  * *What did not help:* market mood (median of the last 15 listings), issue size and issue price add nothing on top of subscription (MAE 17.0 → 16.8–17.3 points), and alone they do not predict the listing gain. Recorded in `data/listing_gain_accuracy.json` → `feature_tests`.
* **Profiles:** `data/ipo_profiles/<SYMBOL>.json` is filled automatically from NSE; RHP numbers in it (from the Phase-2 parser, or saved once by the owner) are merged into the board without anyone typing.
* **Live & upcoming tab (opens first):** fetches every open, upcoming and just-closed Mainboard IPO from nseindia.com: price band, lot, issue size, category subscription (QIB, NII, bNII, sNII, retail, total), India VIX and index moves. Each IPO is scored automatically and shows an estimated listing gain. It refreshes every 5 minutes; click a row for the full breakdown (estimated price, profit per lot, company quality, closing-day demand, 5-pillar score).
* **Past IPOs tab:** every Mainboard IPO since 2021 with what the model would have said at the time vs the actual listing open. "Update recent listings from NSE" adds IPOs listed after the bundled history, with listing-day prices from the NSE bhavcopy.
* **Score manually tab:** type numbers yourself, or add RHP data (financials, peers, anchors) for a Full-mode score. NSE fetching runs from your own computer; if NSE blocks it, this tab still works. Check with `python -m ipo_engine.nse_live --probe`.
* Manual scoring: type the IPO's numbers, press **Score this IPO**. You get the verdict (DEFAULT + SNIPER), any veto, the estimated listing-day open gain % with a range, rupees on your application (default lot x price, else Rs 15,000), allotment chance (about 1 / retail x), and the measured accuracy. Every scored IPO is saved in `data/app_history/` and can be reloaded from the page.
* **Strict / Balanced switch** (top right of the page): APPLY at 75+ (right 96% in the backtest) or 65+ (right 92%, about 16% more APPLYs). AVOID now appears only for hard red flags; open issues show WAIT until 15:15 on the closing day. See the v1.1 change log at the end of `docs/BLUEPRINT_v1.0.md`.
* **Quick mode** = subscription + market only: the backtested setup (2022 to May 2026, out-of-sample: APPLY right 131 of 137 times, 95.6%, range 90.8-98.0%, worst open -5.5%; SNIPER 70 of 71). It cannot see debt traps or valuation: on the Skyways example it says APPLY while Full mode vetoes it.
* **Full mode** = all five pillars under the locked live rules. Not yet backtested.
* **Listing-gain estimate** = median open gain of the 25 most similar past Mainboard IPOs by QIB/NII/retail subscription. Tested on 389 IPOs (2021-2026): typical miss about +/-16.6 points; actual inside the shown range 76% of the time; when the estimate was +20% or more, 143 of 145 opened at or above issue.
* History file: `data/listing_history_mainboard.csv`, built by `tools/build_listing_history.py` from two public GitHub repos (amansingh2116/ipo_analysis Mainboard list to May 2026; bebhuvan/ipo-performance-verification bhavcopy opens). Re-run that script and `python -m ipo_engine.listing_gain --evaluate` to refresh.

## Quick start (Python 3.12+)
```bash
pip install -r requirements.txt            # pydantic, pandas, numpy, pytest  (optional: rapidfuzz)
python -m pytest -q                        # 96 tests
python -m ipo_engine.scoring_engine --selftest
python -m ipo_engine.scoring_engine examples/skyways_air_services_input.json --all-modes
```

### Backtest
```bash
# 1. real labels: bhavcopy-verified outcomes (GitHub)
git clone --depth 1 https://github.com/bebhuvan/ipo-performance-verification ext/bebhuvan
python backtest.py baseline --data ext/bebhuvan/data/verified/ipo_cohort_verified.csv

# 2. walk-forward: your QIB/NII/retail file + verified outcomes + index closes (date,close CSVs)
python backtest.py run --data your_subscription_history.csv \
  --outcomes ext/bebhuvan/data/verified/ipo_cohort_verified.csv \
  --index midcap150=ext/bebhuvan/data/inputs/indices/nifty_midcap150_price.csv \
  --index nifty50=nifty50.csv --index vix=india_vix.csv --out reports/real
#   unknown headers?  --column-map my_map.json   e.g. {"QIB (x)": "qib_x", "Listing Day Open": "listing_open"}

# 3. pipeline smoke test on SYNTHETIC data (numbers are meaningless)
python tools/make_synthetic_dataset.py --out examples
python backtest.py run --data examples/SYNTHETIC_ipo_dataset.csv \
  --index nifty50=examples/SYNTHETIC_indices/nifty50.csv --index vix=examples/SYNTHETIC_indices/vix.csv \
  --index midcap150=examples/SYNTHETIC_indices/midcap150.csv --out reports/synthetic
```
Category-level subscription (QIB/NII/retail) is not in the bebhuvan or kredfit files; you need a Kaggle-style or self-compiled history for it. Until Phase 2 backfills RHP + anchor data (`--inputs-jsonl`), the backtest can only validate subscription, macro and vetoes V01–V03/V08.

### Manual override (NSE returning HTTP 403 on Day 3)
```bash
python manual_override.py --ipo-id SKYWAYS-2026 --qib 139.69 --nii 87.24 --retail 25.4 --total 71.25 \
  --rescore examples/skyways_air_services_input.json --final --decision-at 2026-09-10T15:15:00
```

### Verify the SQL schema locally (needs a local PostgreSQL 15+)
```bash
pip install "psycopg[binary]"
python tools/verify_schema_local.py --dsn "host=/tmp/pg port=55432 user=postgres"
```

Personal research tool for an invite-only, unpaid group of ≤ 15. Not investment advice.
