"""Read-only external sentiment and a 1-5 crowd rating. 0% weight: it never changes the score or the signal.

Lives next to app.py. Run on its own:  python sentiment_tracker.py "Carlsberg India Limited"

Runs after scoring_engine.score_ipo() and is attached only to result["external_sentiment"]. The five pillars
(weights in config.py), the vetoes, the listing-gain estimate and the action badge are computed before it and
never read it.

Sources (public, read-only):
  * Google News India RSS search for "<company> IPO" (last 30 days)
  * Reddit search in r/IndianStockMarket and r/IPO (last month)

Grey-market firewall: any headline or post that mentions GMP, grey/gray market, kostak, subject-to-sauda or
an unofficial/unlisted premium is dropped before scoring. Only the COUNT of dropped items is kept
(gmp_noise_filtered); their text, numbers and links are never stored or shown.

Scoring: each remaining mention gets a tone from a small bullish/bearish financial lexicon (with simple negation:
"not overvalued" counts as bullish). The crowd rating is 3 + 2 x (bullish - bearish) / (bullish + bearish + 2),
so a handful of mentions cannot push it to the extremes. Fewer than 3 relevant mentions -> "NEUTRAL / LOW BUZZ".
This is a mood gauge, not a forecast: it has not been tested against listing outcomes.

Optional overlay (model v2.5, OFF by default; the dashboard's "External sentiment" switch turns it on):
  * weight w is 5% by default, at most 20% (DEFAULT_WEIGHT, MAX_WEIGHT)
  * score shown  = (1 - w) x 5-pillar score + w x crowd score, crowd score = (rating - 1) / 4 x 100
  * estimate shown = (1 - w) x model median + w x a crowd point inside the model's own likely range
    (low + (rating - 1) / 4 x (high - low)); the range moves with it and keeps its width
  * the badge is then re-derived from the shown estimate with the SAME rules (scoring_engine.action_signal), so a
    hard veto stays AVOID, PENDING stays PENDING, early-stage caps and the G3/G6 step-down still apply
  * fewer than 3 relevant mentions, or no source reachable: nothing changes for that IPO
  The 5-pillar score, the frozen FINAL_D3_1515 hash and the backtested accuracy are never touched; adjusted values
  are returned separately (row["adjusted"]) and labelled "incl. crowd x%".
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable

GOOGLE_NEWS_RSS = "https://news.google.com/rss/search?q={q}&hl=en-IN&gl=IN&ceid=IN:en"
REDDIT_SEARCH = "https://www.reddit.com/r/{sub}/search.json?q={q}&restrict_sr=1&sort=new&t=month&limit=25"
SUBREDDITS = ("IndianStockMarket", "IPO")
USER_AGENT = "ipo-research-engine/2.5 (private research tool; read-only)"
TIMEOUT_S = 6.0
MAX_BYTES = 2_000_000
CACHE_TTL_S = 1800
MAX_SAMPLES = 8
MIN_BUZZ = 3

GMP_NOISE = re.compile(
    r"(?<![a-z])(gmp|grey[\s-]*market|gray[\s-]*market|kostak|subject[\s-]*to[\s-]*sauda|sauda\s+rate|"
    r"unlisted\s+premium|unofficial\s+(?:market\s+)?premium|premium\s+in\s+the\s+(?:grey|gray|unofficial)\s+market)(?![a-z])",
    re.I)

BULLISH = (
    r"oversubscribed", r"over-subscribed", r"strong demand", r"robust demand", r"bumper", r"blockbuster", r"stellar",
    r"strong response", r"fully subscribed", r"subscribed \d+(?:\.\d+)? times", r"attractive(?:ly)? (?:valu|pric)\w*",
    r"reasonabl[ey] (?:valu|pric)\w*", r"undervalued", r"discount to peers", r"marquee investors?", r"strong anchor",
    r"profit (?:jumps|rises|grows|surges|doubles)", r"revenue (?:jumps|rises|grows|surges)", r"strong (?:growth|fundamentals|financials)",
    r"debt[- ]free", r"market leader", r"subscribe", r"apply", r"positive", r"upbeat", r"bullish", r"strong listing",
    r"lists? at (?:a )?premium", r"surges?", r"soars?", r"rall(?:y|ies)", r"gains?", r"multibagger", r"recommend(?:ed)? subscribe",
)
BEARISH = (
    r"undersubscribed", r"under-subscribed", r"tepid", r"muted", r"lukewarm", r"weak (?:demand|response|listing|debut|financials)",
    r"poor response", r"overvalued", r"over-valued", r"expensive", r"pricey", r"rich valuation", r"steep valuation",
    r"premium to peers", r"avoid", r"skip", r"bearish", r"negative", r"red flags?", r"concerns?", r"risks?", r"caution",
    r"losses", r"loss-making", r"net loss", r"debt[- ]laden", r"high debt", r"litigation", r"probe", r"penalty", r"fraud",
    r"declines?", r"falls?", r"slumps?", r"plunges?", r"crash(?:es)?", r"tanks?", r"lists? at (?:a )?discount",
    r"below (?:the )?issue price", r"offer for sale only", r"entirely an offer for sale", r"promoters? (?:exit|selling|cash(?:ing)? out)",
)
_BULL = [re.compile(r"(?<![a-z])" + p + r"(?![a-z])", re.I) for p in BULLISH]
_BEAR = [re.compile(r"(?<![a-z])" + p + r"(?![a-z])", re.I) for p in BEARISH]
_NEG = re.compile(r"(?<![a-z])(not|no|never|without|isn't|aren't|wasn't|don't|doesn't)\s+(?:\w+\s+)?$", re.I)

_cache: dict[str, tuple[float, dict]] = {}
_lock = threading.Lock()


# ------------------------------------------------------------------------------------------------ fetching
def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:  # noqa: S310 - fixed https hosts above
        return r.read(MAX_BYTES)


def company_core(company: str) -> str:
    n = re.sub(r"\(.*?\)", " ", company)
    n = re.sub(r"\b(limited|ltd\.?|private|pvt\.?|the)\b", " ", n, flags=re.I)
    return " ".join(n.split()).strip(" .,-")


def parse_google_rss(xml_bytes: bytes) -> list[dict[str, Any]]:
    out = []
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return out
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        src = item.find("source")
        when = None
        try:
            when = parsedate_to_datetime(item.findtext("pubDate") or "").astimezone(timezone.utc).isoformat()
        except (TypeError, ValueError):
            pass
        out.append({"kind": "news", "title": title, "text": title, "url": (item.findtext("link") or "").strip(),
                    "source": (src.text or "").strip() if src is not None else "Google News", "published": when})
    return out


def parse_reddit_json(raw: bytes, sub: str) -> list[dict[str, Any]]:
    out = []
    try:
        data = json.loads(raw)
    except ValueError:
        return out
    for ch in ((data or {}).get("data") or {}).get("children") or []:
        d = ch.get("data") or {}
        created = d.get("created_utc")
        out.append({"kind": "reddit", "title": str(d.get("title") or "").strip(),
                    "text": f"{d.get('title') or ''} {d.get('selftext') or ''}"[:4000],
                    "url": "https://www.reddit.com" + str(d.get("permalink") or ""), "source": f"r/{sub}",
                    "published": datetime.fromtimestamp(created, timezone.utc).isoformat() if created else None})
    return out


def fetch_google_news(company: str) -> list[dict[str, Any]]:
    q = urllib.parse.quote(f'"{company_core(company)}" IPO when:30d')
    return parse_google_rss(_get(GOOGLE_NEWS_RSS.format(q=q)))


def fetch_reddit(company: str, sub: str) -> list[dict[str, Any]]:
    q = urllib.parse.quote(f'"{company_core(company)}"')
    return parse_reddit_json(_get(REDDIT_SEARCH.format(sub=sub, q=q)), sub)


def default_fetchers() -> list[tuple[str, Callable[[str], list[dict]]]]:
    return [("Google News", fetch_google_news)] + [(f"r/{s}", (lambda c, s=s: fetch_reddit(c, s))) for s in SUBREDDITS]


# ------------------------------------------------------------------------------------------------ scoring
def is_relevant(item: dict, company: str) -> bool:
    """The mention must name the company (its first one or two distinctive words), not just 'IPO'."""
    words = [w for w in re.findall(r"[a-z0-9&]+", company_core(company).lower()) if w not in ("india", "and", "of")]
    if not words:
        return False
    key = " ".join(words[:2]) if len(words) >= 2 and len(words[0]) < 6 else words[0]
    return key in re.sub(r"[^a-z0-9& ]", " ", item.get("text", "").lower())


def _hits(rxs: list[re.Pattern], text: str) -> int:
    n = 0
    for rx in rxs:
        for m in rx.finditer(text):
            if not _NEG.search(text[max(0, m.start() - 30): m.start()]):
                n += 1
    return n


def _negated_hits(rxs: list[re.Pattern], text: str) -> int:
    return sum(1 for rx in rxs for m in rx.finditer(text) if _NEG.search(text[max(0, m.start() - 30): m.start()]))


def tone_of(text: str) -> tuple[str, int, int]:
    """(BULLISH | BEARISH | NEUTRAL, bullish hits, bearish hits). A negated cue counts for the other side."""
    bull = _hits(_BULL, text) + _negated_hits(_BEAR, text)
    bear = _hits(_BEAR, text) + _negated_hits(_BULL, text)
    return ("BULLISH" if bull > bear else "BEARISH" if bear > bull else "NEUTRAL"), bull, bear


def crowd_rating(bullish: int, bearish: int) -> float:
    return round(min(5.0, max(1.0, 3.0 + 2.0 * (bullish - bearish) / (bullish + bearish + 2))), 2)


def divergence(label: str, core_badge: str | None, core_verdict: str | None) -> tuple[str, str]:
    core_pos = core_badge in ("STRONG_APPLY", "APPLY_GOOD") or (core_badge is None and core_verdict == "HIGH_CONFIDENCE_APPLY")
    core_neg = core_badge == "AVOID" or (core_badge is None and core_verdict == "AVOID")
    if label == "BULLISH" and not core_pos:
        return "HYPE WARNING", ("The crowd is bullish but the model's signal is not positive" +
                                (" (AVOID)." if core_neg else " (WATCH or pending)."))
    if label == "BEARISH" and core_pos:
        return "CONTRARIAN OPPORTUNITY", "The crowd is bearish while the model's signal is positive."
    if label == "NEUTRAL / LOW BUZZ":
        return "CONSENSUS", "Too little discussion to compare with the model."
    return "CONSENSUS", "Crowd mood and the model's signal do not conflict."


def analyse(company: str, core_badge: str | None = None, core_verdict: str | None = None,
            fetchers: list[tuple[str, Callable[[str], list[dict]]]] | None = None, use_cache: bool = True) -> dict[str, Any]:
    """External sentiment for one IPO. Never raises: failures are reported inside the result."""
    key = company_core(company).lower()
    if use_cache and fetchers is None:
        with _lock:
            hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_TTL_S:
            res = dict(hit[1])
            res["divergence"], res["divergence_note"] = divergence(res["sentiment_label"], core_badge, core_verdict)
            res["from_cache"] = True
            return res
    fetchers = fetchers if fetchers is not None else default_fetchers()
    items: list[dict] = []
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, len(fetchers))) as pool:
        futs = [(name, pool.submit(fn, company)) for name, fn in fetchers]
        for name, fut in futs:
            try:
                items.extend(fut.result(timeout=TIMEOUT_S + 2))
            except Exception as exc:
                errors.append(f"{name}: {type(exc).__name__}")
    seen: set[str] = set()
    gmp_filtered = 0
    kept: list[dict] = []
    for it in items:
        sig = re.sub(r"\W+", " ", it.get("title", "").lower()).strip()[:90]
        if not sig or sig in seen:
            continue
        seen.add(sig)
        if not is_relevant(it, company):
            continue
        if GMP_NOISE.search(it.get("text", "")) or GMP_NOISE.search(it.get("title", "")):
            gmp_filtered += 1  # counted, never kept
            continue
        tone, b, r = tone_of(it.get("text", ""))
        kept.append({**it, "tone": tone, "bull_hits": b, "bear_hits": r})
    bullish = sum(1 for k in kept if k["tone"] == "BULLISH")
    bearish = sum(1 for k in kept if k["tone"] == "BEARISH")
    buzz = len(kept)
    if buzz < MIN_BUZZ:
        label, rating = "NEUTRAL / LOW BUZZ", 3.0
    else:
        rating = crowd_rating(bullish, bearish)
        label = "BULLISH" if rating >= 3.6 else "BEARISH" if rating <= 2.4 else "MIXED"
    kept.sort(key=lambda k: k.get("published") or "", reverse=True)
    samples = [{"title": k["title"][:160], "source": k["source"], "url": k["url"], "published": k["published"],
                "kind": k["kind"], "tone": k["tone"]} for k in kept[:MAX_SAMPLES]]
    div, note = divergence(label, core_badge, core_verdict)
    res = {"available": bool(items) or not errors, "company_query": company_core(company), "crowd_rating_5": rating,
           "sentiment_label": label, "bullish_count": bullish, "bearish_count": bearish,
           "neutral_count": buzz - bullish - bearish, "buzz_count": buzz, "gmp_noise_filtered": gmp_filtered,
           "divergence": div, "divergence_note": note, "sample_mentions": samples, "errors": errors,
           "sources": [n for n, _ in fetchers], "weight_in_score": 0.0,
           "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "from_cache": False,
           "method": "lexicon tone per mention; rating = 3 + 2(bull - bear)/(bull + bear + 2); not tested against listings"}
    for s in samples:  # belt and braces: nothing grey-market can leave this module
        assert not GMP_NOISE.search(s["title"])
    if use_cache and not errors:
        with _lock:
            _cache[key] = (time.time(), res)
    return res


# ----------------------------------------------------------------------------- optional overlay (OFF by default)

DEFAULT_WEIGHT = 0.05
MAX_WEIGHT = 0.20
WEIGHT_CHOICES = (0.05, 0.10, 0.15, 0.20)


def normalise_weight(w: Any) -> float:
    """0.05 or 5 (percent) -> 0.05. Raises ValueError outside (0, MAX_WEIGHT]."""
    try:
        v = float(w)
    except (TypeError, ValueError):
        raise ValueError("weight must be a number") from None
    if v != v:  # NaN
        raise ValueError("weight must be a number")
    if v > 1:
        v /= 100.0
    if not 0 < v <= MAX_WEIGHT + 1e-9:
        raise ValueError(f"weight must be above 0% and at most {MAX_WEIGHT:.0%}")
    return round(v, 4)


def crowd_score_100(rating: float) -> float:
    """1-5 crowd rating on the 0-100 scale of the 5-pillar score (3 -> 50)."""
    return max(0.0, min(100.0, (float(rating) - 1.0) / 4.0 * 100.0))


def counts_in_score(sent: dict[str, Any] | None) -> tuple[bool, str]:
    """Whether this sentiment read is used at all when the overlay is on, and why not."""
    if not sent:
        return False, "no sentiment read"
    if not sent.get("available"):
        return False, "news and Reddit could not be reached"
    if (sent.get("buzz_count") or 0) < MIN_BUZZ or sent.get("sentiment_label") == "NEUTRAL / LOW BUZZ":
        return False, f"low buzz (fewer than {MIN_BUZZ} relevant mentions)"
    return True, ""


def blend_score(core: float | None, rating: float, weight: float) -> float | None:
    if core is None:
        return None
    return round((1 - weight) * float(core) + weight * crowd_score_100(rating), 2)


def adjust_estimate(median: float | None, low: float | None, high: float | None, rating: float,
                    weight: float) -> dict[str, float | None] | None:
    """Move the estimate toward the crowd, but only inside the model's own likely range."""
    if median is None:
        return None
    if low is None or high is None or high < low:
        return {"median_pct": round(median, 2), "low_pct": low, "high_pct": high, "shift_pct": 0.0, "crowd_point_pct": None}
    point = low + (float(rating) - 1.0) / 4.0 * (high - low)
    new = (1 - weight) * median + weight * point
    shift = new - median
    return {"median_pct": round(new, 2), "low_pct": round(low + shift, 2), "high_pct": round(high + shift, 2),
            "shift_pct": round(shift, 2), "crowd_point_pct": round(point, 2)}


def adjusted_verdict(core: dict[str, Any], blended: float | None) -> str | None:
    """The engine's verdict rule (scoring_engine.score_ipo) run on the blended score. Vetoes always win."""
    verdict = core.get("verdict")
    if verdict is None or blended is None or core.get("vetoes"):
        return verdict
    if core.get("avoid_threshold") is not None and not core.get("prelim") and blended < core["avoid_threshold"]:
        return "AVOID"
    if blended >= float(core.get("apply_threshold") or 75.0) and not core.get("gates"):
        return "HIGH_CONFIDENCE_APPLY"
    return "NEUTRAL_SKIP"


def apply_overlay(core: dict[str, Any], sent: dict[str, Any] | None, weight: float,
                  rebadge: Callable[[dict[str, Any] | None], dict[str, Any]] | None = None,
                  outlook: Callable[[float, float | None, float | None], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Score, verdict, estimate and badge with the crowd counted at `weight`.

    core: {"score", "verdict", "vetoes", "gates", "apply_threshold", "avoid_threshold", "prelim",
           "estimate": {"median_pct", "low_pct", "high_pct", ...}, "action": {...}}
    rebadge(adjusted_estimate) -> action dict, using the same badge rules as the core model.
    outlook(median, low, high) -> est. listing price / profit per lot fields.
    The input dicts are not modified."""
    weight = normalise_weight(weight)
    used, why = counts_in_score(sent)
    est0 = core.get("estimate") or None
    out: dict[str, Any] = {
        "on": True, "weight": weight, "weight_pct": round(weight * 100, 1), "counted": used, "why_not": why or None,
        "crowd_rating_5": (sent or {}).get("crowd_rating_5"), "sentiment_label": (sent or {}).get("sentiment_label"),
        "core_score": core.get("score"), "score": core.get("score"), "core_verdict": core.get("verdict"),
        "verdict": core.get("verdict"), "estimate": dict(est0) if est0 else None, "action": dict(core.get("action") or {}),
        "changed": False, "badge_changed": False, "label": f"incl. crowd {weight * 100:.0f}%",
    }
    if not used:
        out["label"] = f"crowd not counted: {why}"
        return out
    rating = float(sent["crowd_rating_5"])
    out["score"] = blend_score(core.get("score"), rating, weight)
    out["verdict"] = adjusted_verdict(core, out["score"])
    if est0 and est0.get("median_pct") is not None:
        adj = adjust_estimate(est0.get("median_pct"), est0.get("low_pct"), est0.get("high_pct"), rating, weight)
        new_est = {**est0, **adj}
        if outlook is not None:
            new_est.update(outlook(adj["median_pct"], adj["low_pct"], adj["high_pct"]))
        out["estimate"] = new_est
    if rebadge is not None:
        out["action"] = rebadge(out["estimate"])
    core_badge = (core.get("action") or {}).get("badge")
    out["badge_changed"] = out["action"].get("badge") != core_badge
    out["changed"] = (out["badge_changed"] or out["score"] != core.get("score") or out["verdict"] != core.get("verdict")
                      or (out["estimate"] or {}).get("median_pct") != (est0 or {}).get("median_pct"))
    return out


def attach(result: dict[str, Any], company: str, core_badge: str | None = None, core_verdict: str | None = None,
           **kw: Any) -> dict[str, Any]:
    """Add result["external_sentiment"]. Touches no other key of the result."""
    result["external_sentiment"] = analyse(company, core_badge, core_verdict, **kw)
    return result


if __name__ == "__main__":
    import sys

    name = " ".join(sys.argv[1:]) or "Carlsberg India Limited"
    print(json.dumps(analyse(name, use_cache=False), indent=2, ensure_ascii=False))
