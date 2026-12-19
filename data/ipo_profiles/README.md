# IPO profiles (one JSON per NSE symbol)

`<SYMBOL>.json` is created and refreshed automatically by the app's background enricher:

```json
{
  "symbol": "CARLSBERG", "company": "Carlsberg India Limited", "updated_at": "...",
  "auto": {"industry": "...", "rhp_url": "...", "fresh_cr": 0, "ofs_cr": 3672.8, "lot_size": 35, "...": "..."},
  "rhp":  {"fundamentals": {...}, "valuation": {...}, "anchor": {...}, "post_issue_mcap_cr": 42000, "source": "manual|parser"}
}
```

* `auto` is rewritten from NSE on every refresh.
* `rhp` holds the engine's own JSON (`ipo_engine.models.Fundamentals`, `Valuation`, `AnchorBook`). It is never
  overwritten by the enricher. It is filled by the Phase-2 RHP parser, or once by the app owner from the
  "Score manually" tab ("Save valuation / fundamentals / anchors"). End users never type anything.
* With valuation + fundamentals present, the IPO gets a Stage-1 pre-open quality score and a Full-mode score.
