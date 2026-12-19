"""External sentiment: read-only, 0% weight, grey-market noise removed and only counted."""

from __future__ import annotations

import json
import threading
import urllib.request

import pytest

import app
import sentiment_tracker as st
from ipo_engine.cases import LALBABA
from ipo_engine.config import LOCKED_CONFIG, PILLAR_MAX
from ipo_engine.scoring_engine import score_ipo
from ipo_engine.webform import form_from_input

RSS = b"""<?xml version="1.0"?><rss><channel>
<item><title>Lalbaba Engineering IPO subscribed 45 times, strong demand from QIBs - Mint</title><link>https://news.example/1</link>
 <pubDate>Fri, 18 Dec 2026 10:00:00 GMT</pubDate><source url="https://mint">Mint</source></item>
<item><title>Lalbaba Engineering IPO GMP jumps to Rs 60 ahead of listing</title><link>https://news.example/2</link>
 <pubDate>Fri, 18 Dec 2026 09:00:00 GMT</pubDate><source url="https://x">X</source></item>
<item><title>Lalbaba Engineering IPO: grey market premium signals bumper listing</title><link>https://news.example/3</link>
 <pubDate>Thu, 17 Dec 2026 09:00:00 GMT</pubDate><source url="https://y">Y</source></item>
<item><title>Lalbaba Engineering IPO: brokers say subscribe, attractively valued vs peers</title><link>https://news.example/4</link>
 <pubDate>Thu, 17 Dec 2026 08:00:00 GMT</pubDate><source url="https://z">ET</source></item>
<item><title>Lalbaba Engineering IPO not overvalued, profit jumps 21%</title><link>https://news.example/5</link>
 <pubDate>Wed, 16 Dec 2026 08:00:00 GMT</pubDate><source url="https://z">BS</source></item>
<item><title>Other Company IPO oversubscribed</title><link>https://news.example/6</link>
 <pubDate>Wed, 16 Dec 2026 08:00:00 GMT</pubDate><source url="https://z">BS</source></item>
</channel></rss>"""

REDDIT = json.dumps({"data": {"children": [
    {"data": {"title": "Lalbaba Engineering IPO - apply or skip?", "selftext": "Looks expensive to me, promoters selling. Avoid.",
              "permalink": "/r/IndianStockMarket/comments/a/", "created_utc": 1797580000}},
    {"data": {"title": "Lalbaba Engineering kostak rates?", "selftext": "subject to sauda 900", "permalink": "/r/x/b/", "created_utc": 1797570000}},
    {"data": {"title": "Lalbaba Engineering IPO discussion", "selftext": "Strong fundamentals, debt-free, I will apply",
              "permalink": "/r/IndianStockMarket/comments/c/", "created_utc": 1797560000}},
]}}).encode()


def fake_fetchers():
    return [("Google News", lambda c: st.parse_google_rss(RSS)),
            ("r/IndianStockMarket", lambda c: st.parse_reddit_json(REDDIT, "IndianStockMarket")),
            ("r/IPO", lambda c: [])]


def test_grey_market_items_are_counted_never_kept():
    r = st.analyse("Lalbaba Engineering Limited", "STRONG_APPLY", fetchers=fake_fetchers(), use_cache=False)
    assert r["gmp_noise_filtered"] == 3  # GMP headline, "grey market premium" headline, kostak / sauda post
    blob = json.dumps(r).lower().replace("gmp_noise_filtered", "")
    assert not st.GMP_NOISE.search(blob) and "news.example/2" not in blob and "news.example/3" not in blob


def test_counts_rating_label_and_samples():
    r = st.analyse("Lalbaba Engineering Limited", "STRONG_APPLY", fetchers=fake_fetchers(), use_cache=False)
    assert r["buzz_count"] == 5  # "Other Company" is not about this IPO
    assert (r["bullish_count"], r["bearish_count"]) == (4, 1)
    assert r["crowd_rating_5"] == pytest.approx(3 + 2 * 3 / 7, abs=0.01) and r["sentiment_label"] == "BULLISH"
    assert r["divergence"] == "CONSENSUS" and r["weight_in_score"] == 0.0
    tones = {m["title"][:40]: m["tone"] for m in r["sample_mentions"]}
    assert len(r["sample_mentions"]) <= 8 and r["sample_mentions"][0]["published"] >= r["sample_mentions"][-1]["published"]
    assert any(t == "BEARISH" for t in tones.values()) and all(set(m) == {"title", "source", "url", "published", "kind", "tone"}
                                                               for m in r["sample_mentions"])


@pytest.mark.parametrize("label, badge, expect", [
    ("BULLISH", "AVOID", "HYPE WARNING"), ("BULLISH", "WATCH_MODERATE", "HYPE WARNING"),
    ("BEARISH", "STRONG_APPLY", "CONTRARIAN OPPORTUNITY"), ("BEARISH", "AVOID", "CONSENSUS"),
    ("BULLISH", "APPLY_GOOD", "CONSENSUS"), ("NEUTRAL / LOW BUZZ", "AVOID", "CONSENSUS"), ("MIXED", "AVOID", "CONSENSUS"),
])
def test_divergence(label, badge, expect):
    assert st.divergence(label, badge, None)[0] == expect


def test_low_buzz_and_rating_bounds():
    r = st.analyse("Nobody Talks Limited", fetchers=[("x", lambda c: [])], use_cache=False)
    assert r["sentiment_label"] == "NEUTRAL / LOW BUZZ" and r["crowd_rating_5"] == 3.0 and r["buzz_count"] == 0
    assert st.crowd_rating(1000, 0) <= 5.0 and st.crowd_rating(0, 1000) >= 1.0 and st.crowd_rating(0, 0) == 3.0


def test_source_failures_never_raise():
    def boom(c):
        raise TimeoutError("slow")
    r = st.analyse("Lalbaba Engineering Limited", fetchers=[("Google News", boom)], use_cache=False)
    assert r["errors"] == ["Google News: TimeoutError"] and r["available"] is False and r["buzz_count"] == 0


def test_negation_flips_tone():
    assert st.tone_of("Lalbaba IPO not overvalued")[0] == "BULLISH"
    assert st.tone_of("Lalbaba IPO: no strong demand so far")[0] == "BEARISH"


def test_zero_weight_score_and_hash_unchanged():
    inp = LALBABA.engine_input
    before = score_ipo(inp, config=LOCKED_CONFIG)
    result = {"verdict": before.verdict.value, "score": before.total_score, "sha256": before.sha256_hash}
    st.attach(result, "Lalbaba Engineering Limited", "STRONG_APPLY", before.verdict.value, fetchers=fake_fetchers(), use_cache=False)
    after = score_ipo(inp, config=LOCKED_CONFIG)
    assert (after.total_score, after.verdict, after.sha256_hash) == (before.total_score, before.verdict, before.sha256_hash)
    assert set(result) == {"verdict", "score", "sha256", "external_sentiment"}
    assert PILLAR_MAX == {"subscription": 34.0, "valuation": 22.0, "anchor": 15.0, "fundamentals": 19.0, "macro": 10.0}


def test_score_form_attaches_only_when_asked(monkeypatch, tmp_path):
    monkeypatch.setattr(app, "HISTORY_DIR", tmp_path)
    monkeypatch.setattr(st, "default_fetchers", fake_fetchers)
    form = form_from_input(LALBABA.engine_input, "FULL")
    plain = app.score_form(form, save=False)
    assert "external_sentiment" not in plain
    with_s = app.score_form({**form, "with_sentiment": True}, save=False)
    assert with_s["external_sentiment"]["gmp_noise_filtered"] == 3
    for k in ("verdicts", "gain", "action", "estimate"):
        assert with_s[k] == plain[k]  # the sentiment changed nothing else


def test_sentiment_endpoint(monkeypatch):
    monkeypatch.setattr(st, "default_fetchers", fake_fetchers)
    st._cache.clear()
    httpd = app.make_server(8760)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        d = json.loads(urllib.request.urlopen(base + "/api/sentiment?company=Lalbaba%20Engineering%20Limited&badge=AVOID").read())
        assert d["ok"] and d["external_sentiment"]["divergence"] == "HYPE WARNING"
        d2 = json.loads(urllib.request.urlopen(base + "/api/sentiment?company=Lalbaba%20Engineering%20Limited&badge=STRONG_APPLY").read())
        assert d2["external_sentiment"]["from_cache"] and d2["external_sentiment"]["divergence"] == "CONSENSUS"
        assert not json.loads(urllib.request.urlopen(base + "/api/sentiment?symbol=NOPE").read())["ok"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        st._cache.clear()


def test_page_has_the_separated_section():
    html = (app.WEB_DIR / "index.html").read_text(encoding="utf-8")
    assert "External Market &amp; Social Sentiment (0% Weight Impact)" in html or "External Market & Social Sentiment (0% Weight Impact)" in html
    for label in ("Crowd Rating (1–5)", "Crowd Mood", "Bullish / Bearish", "GMP Noise Filtered", "Hype warning", "Contrarian case",
                  "Recent news and forum mentions"):
        assert label in html


def test_modules_sit_next_to_app_py():
    root = app.ROOT
    assert (root / "sentiment_tracker.py").exists() and (root / "rhp_fetcher.py").exists()
    assert not (root / "ipo_engine" / "sentiment_tracker.py").exists() and not (root / "ipo_engine" / "rhp_fetcher.py").exists()
    import rhp_fetcher
    assert app.sentiment_tracker is st and app.rhp_fetcher is rhp_fetcher


def test_main_page_shows_version_rhp_status_and_sentiment_panel():
    html = (app.WEB_DIR / "index.html").read_text(encoding="utf-8")
    assert 'id="app-version"' in html and 'id="statusbar"' in html and "Fundamental / RHP status" in html
    assert 'id="sent-board"' in html and 'id="sent-table"' in html and "loadSentimentBoard" in html
    assert app.meta()["model_version"] == app.MODEL_VERSION and "external_sentiment" in app.meta()["features"]


def test_plain_python_run_is_not_streamlit_and_old_copy_is_detected():
    assert app.running_under_streamlit() is False
    assert app.other_instance(1) is None  # nothing listens on port 1
    httpd = app.make_server(8770)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        assert app.other_instance(httpd.server_address[1]) == app.MODEL_VERSION
    finally:
        httpd.shutdown()
        httpd.server_close()
