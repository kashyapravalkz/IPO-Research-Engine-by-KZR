"""Auto-fetch live, upcoming and recently listed Mainboard IPOs from NSE's public website.

What it reads (the same JSON NSE's own IPO pages use; no login, no GMP):
  /api/ipo-current-issue                 open IPOs (+ total subscription)
  /api/all-upcoming-issues?category=ipo  forthcoming IPOs
  /api/public-past-issues                closed / listed IPOs (issue price, listing date)
  /api/ipo-detail?symbol=X&series=EQ     price band, bid lot, issue size text, category-wise subscription
  /api/allIndices                        India VIX, Nifty 50 week change, Midcap 150 30-day change
  archives bhavcopy sec_bhavdata_full    listing-day OPEN/CLOSE for listed IPOs

Run on your own computer (NSE often blocks cloud servers). Be gentle: the app caches every
response and refreshes at most every few minutes. If NSE changes its format or blocks the
request, the app says so and you can still type numbers in by hand.

    python -m ipo_engine.nse_live --probe      # prints what it can fetch right now
"""

from __future__ import annotations

import csv
import io
import json
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .models import IST

ROOT = Path(__file__).resolve().parents[1]
CACHE_DIR = ROOT / "data" / "live_cache"
BASE = "https://www.nseindia.com"
BHAV_URLS = (
    "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{d:%d%m%Y}.csv",
    "https://archives.nseindia.com/products/content/sec_bhavdata_full_{d:%d%m%Y}.csv",
)
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/market-data/all-upcoming-issues-ipo",
}


class NSEError(RuntimeError):
    """NSE could not be reached, blocked the request, or returned something unexpected."""


# ============================================================================ parsing helpers


def fnum(v: Any) -> float | None:
    if v is None:
        return None
    s = str(v).replace(",", "").strip()
    if s in ("", "-", "None", "null", "NaN"):
        return None
    m = re.search(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", s)
    try:
        return float(m.group()) if m else None
    except ValueError:
        return None


def nse_date(text: Any) -> date | None:
    t = str(text or "").strip()
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d", "%d %b %Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(t.title() if "-" in t and not t[:4].isdigit() else t, fmt).date()
        except ValueError:
            continue
    return None


def price_band(text: Any) -> tuple[float | None, float | None]:
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", str(text or ""))]
    nums = [n for n in nums if n > 0]
    if not nums:
        return None, None
    return (nums[0], nums[1]) if len(nums) >= 2 else (nums[0], nums[0])


def is_sme(*labels: Any) -> bool:
    text = " ".join(str(x or "") for x in labels).upper()
    return "SME" in text or bool(re.search(r"\b(ST|SM)\b", text))


def update_time(text: Any) -> datetime | None:
    m = re.search(r"(\d{1,2}-[A-Za-z]{3}-\d{4})\s+(\d{1,2}:\d{2}(?::\d{2})?)", str(text or ""))
    if not m:
        return None
    t = m.group(2) if m.group(2).count(":") == 2 else m.group(2) + ":00"
    try:
        return datetime.strptime(f"{m.group(1).title()} {t}", "%d-%b-%Y %H:%M:%S").replace(tzinfo=IST)
    except ValueError:
        return None


def _crore(text: str, keyword: str) -> float | None:
    """'... Fresh Issue of 25,00,000 shares aggregating up to Rs. 43.00 crore ...' -> 43.0 for keyword 'fresh'."""
    m = re.search(keyword + r"[^.;]*?(?:rs\.?|₹|inr)\s*([\d,]+(?:\.\d+)?)\s*(crore|cr\b|lakh|million)", text, re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1).replace(",", ""))
    unit = m.group(2).lower()
    return val / 100 if unit == "lakh" else val / 10 if unit == "million" else val


# ============================================================================ records


@dataclass
class LiveIPO:
    symbol: str
    company: str
    status: str  # OPEN | UPCOMING | CLOSED | LISTED
    open_date: date | None = None
    close_date: date | None = None
    listing_date: date | None = None
    price_low: float | None = None
    price_high: float | None = None
    issue_price: float | None = None
    lot_size: int | None = None
    issue_size_cr: float | None = None
    issue_size_estimated: bool = False
    fresh_cr: float | None = None
    ofs_cr: float | None = None
    route_inferred: str | None = None
    qib_x: float | None = None
    nii_x: float | None = None
    bnii_x: float | None = None
    snii_x: float | None = None
    retail_x: float | None = None
    total_x: float | None = None
    subscription_as_of: datetime | None = None
    listing_open: float | None = None
    listing_close: float | None = None
    industry: str | None = None
    rhp_url: str | None = None
    documents: list[dict] = field(default_factory=list)  # [{"title", "url"}] public PDFs/zips linked on NSE's IPO page
    anchor_shares: int | None = None  # anchor portion, when NSE's subscription table lists it
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = dict(self.__dict__)
        for k, v in d.items():
            if isinstance(v, (date, datetime)):
                d[k] = v.isoformat()
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "LiveIPO":
        d = dict(d)
        for k in ("open_date", "close_date", "listing_date"):
            d[k] = date.fromisoformat(d[k]) if d.get(k) else None
        d["subscription_as_of"] = datetime.fromisoformat(d["subscription_as_of"]) if d.get("subscription_as_of") else None
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


def parse_issue_list(rows: Any, status: str) -> list[LiveIPO]:
    """Rows from ipo-current-issue / all-upcoming-issues / public-past-issues. Mainboard only."""
    out = []
    for r in rows if isinstance(rows, list) else (rows or {}).get("data", []) or []:
        if not isinstance(r, dict):
            continue
        sym = str(r.get("symbol") or "").strip().upper()
        if not sym or is_sme(r.get("series"), r.get("securityType"), r.get("segment") if status != "UPCOMING" else ""):
            continue
        sec = str(r.get("securityType") or r.get("series") or "").strip().upper()
        if status == "LISTED" and sec not in ("EQUITY", "EQ", ""):
            continue  # bonds, InvITs, REITs, re-listings
        lo, hi = price_band(r.get("issuePrice") if status != "LISTED" else (r.get("priceRange") or r.get("issuePrice")))
        ipo = LiveIPO(
            symbol=sym, company=str(r.get("companyName") or r.get("company") or sym).strip(), status=status,
            open_date=nse_date(r.get("issueStartDate") or r.get("ipoStartDate")),
            close_date=nse_date(r.get("issueEndDate") or r.get("ipoEndDate")),
            listing_date=nse_date(r.get("listingDate")), price_low=lo, price_high=hi,
            issue_price=fnum(r.get("issuePrice")) if status == "LISTED" else None,
            total_x=fnum(r.get("noOfTime")) if status == "OPEN" else None,
        )
        if status == "LISTED" and ipo.listing_date and ipo.open_date and (ipo.listing_date - ipo.open_date).days > 25:
            continue  # re-listings / old schemes, not fresh IPOs
        out.append(ipo)
    return out


_CAT_BY_SR = {"1": "qib_x", "2": "nii_x", "2.1": "bnii_x", "2.2": "snii_x", "3": "retail_x"}
_CAT_BY_NAME = (
    (r"qualified institutional", "qib_x"),
    (r"above\s*(rs\.?|₹)?\s*10\s*lakh|more than\s*(rs\.?|₹)?\s*10\s*lakh|\bbnii\b|big", "bnii_x"),
    (r"2\s*lakh\s*(and|to|-)\s*(up\s*to\s*)?(rs\.?|₹)?\s*10\s*lakh|\bsnii\b|small", "snii_x"),
    (r"^non[ -]institutional", "nii_x"),
    (r"retail individual", "retail_x"),
)


def parse_detail(detail: dict[str, Any], ipo: LiveIPO) -> LiveIPO:
    """Fill lot, band, size, route and category subscription from /api/ipo-detail."""
    raw_info = {str(x.get("title") or "").strip(): str(x.get("value") or "")
                for x in ((detail.get("issueInfo") or {}).get("dataList") or []) if isinstance(x, dict)}
    info = {k: re.sub(r"<[^>]+>", " ", v).strip().strip('"') for k, v in raw_info.items()}
    lot = fnum(info.get("Bid Lot") or info.get("Minimum Bid Quantity"))
    if lot:
        ipo.lot_size = int(lot)
    if info.get("Price Range"):
        lo, hi = price_band(info["Price Range"])
        ipo.price_low, ipo.price_high = lo or ipo.price_low, hi or ipo.price_high
    size_text = info.get("Issue Size", "")
    ipo.fresh_cr = _crore(size_text, r"fresh") if size_text else None
    ipo.ofs_cr = _crore(size_text, r"offer\s+for\s+sale") if size_text else None
    total_cr = _crore(size_text, r"(?:total|aggregat\w*|issue)") if size_text else None
    if ipo.fresh_cr is None and ipo.ofs_cr is not None and "fresh" not in size_text.lower():
        ipo.fresh_cr = 0.0
    if ipo.ofs_cr is None and ipo.fresh_cr is not None and "offer for sale" not in size_text.lower():
        ipo.ofs_cr = 0.0
    if ipo.fresh_cr is not None and ipo.ofs_cr is not None and (ipo.fresh_cr + ipo.ofs_cr) > 0:
        ipo.issue_size_cr = round(ipo.fresh_cr + ipo.ofs_cr, 2)
    elif total_cr:
        ipo.issue_size_cr = total_cr
    ipo.industry = ((detail.get("metaInfo") or {}).get("industry") or None) if isinstance(detail.get("metaInfo"), dict) else None
    m = re.search(r"https?://[^\s'\"<>]+", raw_info.get("Red Herring Prospectus", ""))
    ipo.rhp_url = m.group() if m else None
    docs = []
    for title, value in raw_info.items():
        for url in re.findall(r"https?://[^\s'\"<>]+", value):
            if re.search(r"\.(pdf|zip)(\?|$)", url, re.I) and not any(x["url"] == url for x in docs):
                docs.append({"title": title, "url": url})
    for x in detail.get("documents") or detail.get("issueDocuments") or []:  # tolerate other shapes NSE may use
        if isinstance(x, dict):
            url = str(x.get("url") or x.get("link") or x.get("path") or "")
            if url.startswith("http") and not any(d["url"] == url for d in docs):
                docs.append({"title": str(x.get("title") or x.get("name") or ""), "url": url})
    ipo.documents = docs

    act = detail.get("activeCat") or {}
    offered: dict[str, float] = {}
    got: dict[str, float] = {}
    for r in act.get("dataList") or []:
        if not isinstance(r, dict):
            continue
        name = str(r.get("category") or "").strip()
        if name.lower() == "category":
            continue  # header row
        if re.search(r"anchor", name, re.I):
            sh = fnum(r.get("noOfShareOffered"))
            ipo.anchor_shares = int(sh) if sh else None
            continue
        x = fnum(r.get("noOfTotalMeant"))
        sr = str(r.get("srNo") or "").strip()
        key = _CAT_BY_SR.get(sr)
        if key is None and name.lower() == "total":
            key = "total_x"
        if key is None:
            low = name.lower()
            key = next((k for rx, k in _CAT_BY_NAME if re.search(rx, low)), None)
        if key and x is not None and key not in got:
            got[key] = x
            off = fnum(r.get("noOfShareOffered"))
            if off:
                offered[key] = off
    if "total_x" not in got:
        for r in detail.get("bidDetails") or []:
            if isinstance(r, dict) and str(r.get("category") or "").strip().lower() == "total":
                x = fnum(r.get("noOfTime"))
                if x is not None:
                    got["total_x"] = x
    if any(v for v in got.values()):  # an all-zero table means "not started", not 0x
        for k, v in got.items():
            setattr(ipo, k, round(v, 2))
        ipo.subscription_as_of = update_time(act.get("updateTime")) or update_time((detail.get("demandGraph") or {}).get("timestamp"))
    # Reg 6(2) issuers reserve >= 75% for QIBs: ex-anchor QIB share ~55% vs ~29% under Reg 6(1)
    qo = offered.get("qib_x")
    tot = sum(offered.get(k, 0.0) for k in ("qib_x", "nii_x", "retail_x"))
    if qo and tot:
        ipo.route_inferred = "REG_6_2" if qo / tot > 0.45 else "REG_6_1"
    if ipo.issue_size_cr is None and ipo.price_high and tot:
        ipo.issue_size_cr = round(tot * ipo.price_high / 1e7 / 0.7, 2)  # add back a typical anchor slice
        ipo.issue_size_estimated = True
    return ipo


_DATE_LIKE = re.compile(r"\d{1,2}[-/ ][A-Za-z]{3,9}[-/ ]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}[-/]\d{1,2}[-/]\d{2,4}")
# Plausible ranges for the market inputs. Anything outside is treated as missing, never shown or used.
MACRO_BOUNDS = {"india_vix": (5.0, 90.0), "nifty_close": (1_000.0, 1_000_000.0),
                "nifty_5d_ret_pct": (-25.0, 25.0), "midcap150_20d_ret_pct": (-40.0, 40.0)}


def num_strict(v: Any) -> float | None:
    """A number, or None. Unlike fnum, a date such as '11-Dec-2026' is NOT read as 11."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if v == v else None
    s = str(v).replace(",", "").strip()
    if not s or _DATE_LIKE.search(s):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _prior_value(row: dict, base: str, last: float | None, max_move: float) -> float | None:
    """Index value `base` ago. NSE puts the value in '<base>Val' and a date in '<base>' on some responses."""
    if not last:
        return None
    for key in (base + "Val", base + "Value", base):
        x = num_strict(row.get(key))
        if x and x > 0 and abs(last / x - 1) <= max_move:  # a near-zero or garbled prior is rejected
            return x
    return None


def pct_change(curr: float | None, prev: float | None) -> float | None:
    """((curr - prev) / prev) * 100 on two closing prices; None for a missing or non-positive prior."""
    if curr is None or prev is None or prev <= 0 or curr <= 0:
        return None
    return round((curr - prev) / prev * 100.0, 3)


def clean_macro(macro: dict[str, Any] | None) -> dict[str, Any]:
    """Drop out-of-range market values (e.g. a +233,795% 'weekly' move from a mis-read prior)."""
    out = dict(macro or {})
    dropped = []
    for k, (lo, hi) in MACRO_BOUNDS.items():
        v = out.get(k)
        if v is None:
            continue
        x = num_strict(v)
        if x is None or not (lo <= x <= hi):
            out[k] = None
            dropped.append(k)
        else:
            out[k] = x
    if dropped:
        out["dropped"] = sorted(set(out.get("dropped") or []) | set(dropped))
    return out


def parse_indices(payload: Any) -> dict[str, float | None]:
    """VIX, Nifty 50 5-day change and Midcap 150 ~20-session change from /api/allIndices."""
    rows = (payload or {}).get("data") if isinstance(payload, dict) else payload
    by = {str(r.get("index") or r.get("indexSymbol") or "").strip().upper(): r for r in rows or [] if isinstance(r, dict)}
    out: dict[str, Any] = {"india_vix": None, "nifty_close": None, "nifty_5d_ret_pct": None, "midcap150_20d_ret_pct": None}
    vix = by.get("INDIA VIX")
    if vix:
        out["india_vix"] = num_strict(vix.get("last"))
    n50 = by.get("NIFTY 50")
    if n50:
        last = num_strict(n50.get("last"))
        out["nifty_close"] = last
        week = _prior_value(n50, "oneWeekAgo", last, 0.25)
        if last and week:
            out["nifty_5d_ret_pct"] = pct_change(last, week)
    mid = by.get("NIFTY MIDCAP 150")
    if mid:
        last = num_strict(mid.get("last"))
        month = _prior_value(mid, "oneMonthAgo", last, 0.40)
        if last and month:
            out["midcap150_20d_ret_pct"] = pct_change(last, month)
        elif num_strict(mid.get("perChange30d")) is not None:
            out["midcap150_20d_ret_pct"] = num_strict(mid.get("perChange30d"))
    return clean_macro(out)


def parse_bhavcopy(text: str) -> dict[str, tuple[float, float]]:
    rows: dict[str, tuple[float, float]] = {}
    for r in csv.DictReader(io.StringIO(text), skipinitialspace=True):
        r = {str(k).strip(): str(v or "").strip() for k, v in r.items() if k}
        if r.get("SERIES") in ("EQ", "BE") and (r.get("SYMBOL") not in rows or r.get("SERIES") == "EQ"):
            o, c = fnum(r.get("OPEN_PRICE")), fnum(r.get("CLOSE_PRICE"))
            if o and c:
                rows[r["SYMBOL"]] = (o, c)
    return rows


# ============================================================================ HTTP client


class NSEClient:
    def __init__(self, timeout: float = 25.0, pause: float = 0.7):
        self.timeout, self.pause = timeout, pause
        self._warm = False
        try:
            from curl_cffi import requests as cr  # Chrome TLS fingerprint: what NSE expects

            self.session = cr.Session(impersonate="chrome")
            self.backend = "curl_cffi"
        except Exception:
            try:
                import requests  # type: ignore

                self.session = requests.Session()
                self.backend = "requests"
            except Exception as exc:  # pragma: no cover
                raise NSEError("Install curl_cffi:  python -m pip install curl_cffi") from exc
        self.session.headers.update(HEADERS)

    def warm(self) -> None:
        for url in (BASE + "/", BASE + "/market-data/all-upcoming-issues-ipo"):
            try:
                self.session.get(url, timeout=self.timeout)
            except Exception:
                pass
            time.sleep(self.pause)
        self._warm = True

    def get_json(self, path: str, tries: int = 3) -> Any:
        if not self._warm:
            self.warm()
        last = "no response"
        for i in range(tries):
            try:
                r = self.session.get(BASE + path, timeout=self.timeout)
                if r.status_code == 200:
                    try:
                        return r.json()
                    except ValueError:
                        last = "NSE returned a web page instead of data (blocked or changed)"
                else:
                    last = f"HTTP {r.status_code}"
            except Exception as exc:
                last = f"{type(exc).__name__}: {exc}"
            time.sleep(1.5 * (i + 1))
            self.warm()
        raise NSEError(f"{path}: {last}")

    def get_bytes(self, url: str, max_bytes: int = 120_000_000) -> bytes | None:
        """Download a public document (RHP zip/PDF, anchor circular). None on failure; the reason is kept in
        self.last_error so the RHP reader can show it."""
        if not self._warm:
            self.warm()
        self.last_error = None
        try:
            r = self.session.get(url, timeout=max(self.timeout, 180))
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {str(exc)[:120]}"
            return None
        if r.status_code != 200:
            self.last_error = f"HTTP {r.status_code}"
            return None
        if not r.content:
            self.last_error = "empty response"
            return None
        if len(r.content) > max_bytes:
            self.last_error = f"file too large ({len(r.content) // 1_000_000} MB)"
            return None
        return r.content

    def get_text(self, url: str) -> str | None:
        try:
            r = self.session.get(url, timeout=self.timeout)
            return r.text if r.status_code == 200 else None
        except Exception:
            return None


# ============================================================================ high-level fetch with cache


def _cache_path(name: str) -> Path:
    return CACHE_DIR / f"{name}.json"


def _load_cache(name: str, max_age_s: float) -> Any | None:
    p = _cache_path(name)
    try:
        blob = json.loads(p.read_text(encoding="utf-8"))
        if time.time() - blob["saved"] <= max_age_s:
            return blob["data"]
    except (OSError, ValueError, KeyError):
        return None
    return None


def _save_cache(name: str, data: Any) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _cache_path(name).write_text(json.dumps({"saved": time.time(), "data": data}, ensure_ascii=False), encoding="utf-8")


INDEX_CLOSE_URLS = (
    "https://nsearchives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv",
    "https://archives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv",
)


def parse_index_close(text: str, index_name: str = "Nifty 50") -> float | None:
    """Closing value of one index from NSE's daily ind_close_all CSV."""
    for r in csv.DictReader(io.StringIO(text), skipinitialspace=True):
        r = {str(k).strip().lower(): str(v or "").strip() for k, v in r.items() if k}
        if r.get("index name", "").lower() == index_name.lower():
            return num_strict(r.get("closing index value"))
    return None


def nifty_close_sessions_ago(client: Any, today: date, sessions: int = 5, max_tries: int = 6) -> float | None:
    """Nifty 50 close `sessions` weekday sessions before today, skipping exchange holidays (missing files)."""
    d, n = today, 0
    while n < sessions:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    for _ in range(max_tries):
        for tpl in INDEX_CLOSE_URLS:
            text = client.get_text(tpl.format(d=d))
            if text and "Index Name" in text:
                v = parse_index_close(text)
                if v:
                    return v
        d -= timedelta(days=1)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
    return None


def fetch_live(client: NSEClient | None = None, max_age_s: float = 300) -> dict[str, Any]:
    """Open + upcoming + closed-not-listed Mainboard IPOs with category subscription. Cached."""
    cached = _load_cache("live", max_age_s)
    if cached is not None:
        return {**cached, "from_cache": True}
    client = client or NSEClient()
    errors: list[str] = []
    ipos: dict[str, LiveIPO] = {}
    for path, status in (("/api/ipo-current-issue", "OPEN"), ("/api/all-upcoming-issues?category=ipo", "UPCOMING")):
        try:
            for ipo in parse_issue_list(client.get_json(path), status):
                ipos.setdefault(ipo.symbol, ipo)
        except NSEError as exc:
            errors.append(str(exc))
    today = datetime.now(IST).date()
    # NSE's current list can keep an IPO for a day after it closes; mark it
    for ipo in ipos.values():
        if ipo.status == "OPEN" and ipo.close_date and ipo.close_date < today:
            ipo.status = "CLOSED"
    for ipo in list(ipos.values()):
        try:
            parse_detail(client.get_json(f"/api/ipo-detail?symbol={ipo.symbol}&series=EQ"), ipo)
        except NSEError as exc:
            ipo.notes.append(f"detail unavailable ({exc})")
        time.sleep(client.pause)
    macro: dict[str, Any] = {}
    try:
        macro = parse_indices(client.get_json("/api/allIndices"))
    except NSEError as exc:
        errors.append(str(exc))
    if macro.get("nifty_close") and macro.get("nifty_5d_ret_pct") is None:
        week = nifty_close_sessions_ago(client, today, 5)
        if week:
            macro["nifty_5d_ret_pct"] = pct_change(macro["nifty_close"], week)
            macro = clean_macro(macro)
    data = {"fetched_at": datetime.now(IST).isoformat(), "backend": client.backend, "errors": errors,
            "ipos": [i.to_dict() for i in ipos.values()], "macro": macro}
    if ipos or not errors:
        _save_cache("live", data)
    return {**data, "from_cache": False}


def fetch_recent_listed(after: date, client: NSEClient | None = None, limit: int = 60, max_age_s: float = 6 * 3600) -> dict[str, Any]:
    """Mainboard IPOs listed after `after`: subscription from ipo-detail, open/close from bhavcopy. Cached."""
    cached = _load_cache("recent_listed", max_age_s)
    if cached is not None:
        return {**cached, "from_cache": True}
    client = client or NSEClient()
    errors: list[str] = []
    try:
        past = parse_issue_list(client.get_json("/api/public-past-issues"), "LISTED")
    except NSEError as exc:
        return {"fetched_at": datetime.now(IST).isoformat(), "errors": [str(exc)], "ipos": [], "from_cache": False}
    today = datetime.now(IST).date()
    past = sorted((p for p in past if p.listing_date and after < p.listing_date <= today),
                  key=lambda p: p.listing_date, reverse=True)[:limit]
    bhav: dict[date, dict[str, tuple[float, float]]] = {}
    old = {d["symbol"]: d for d in ((_load_cache("recent_listed", 10**9) or {}).get("ipos") or [])}
    out = []
    for p in past:
        if p.symbol in old and old[p.symbol].get("listing_open") and old[p.symbol].get("qib_x") is not None:
            out.append(old[p.symbol])  # already complete: no need to ask NSE again
            continue
        try:
            parse_detail(client.get_json(f"/api/ipo-detail?symbol={p.symbol}&series=EQ"), p)
        except NSEError as exc:
            p.notes.append(f"detail unavailable ({exc})")
        if p.listing_date not in bhav:
            text = None
            for url in BHAV_URLS:
                text = client.get_text(url.format(d=p.listing_date))
                if text and "SYMBOL" in text[:200]:
                    break
            bhav[p.listing_date] = parse_bhavcopy(text) if text and "SYMBOL" in text[:200] else {}
        oc = bhav[p.listing_date].get(p.symbol)
        if oc:
            p.listing_open, p.listing_close = oc
        else:
            p.notes.append("listing-day prices not found in bhavcopy")
        out.append(p.to_dict())
        time.sleep(client.pause)
    data = {"fetched_at": datetime.now(IST).isoformat(), "errors": errors, "ipos": out}
    _save_cache("recent_listed", data)
    return {**data, "from_cache": False}


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="Probe NSE IPO data from this computer")
    ap.add_argument("--probe", action="store_true")
    args = ap.parse_args()
    if not args.probe:
        ap.print_help()
        return
    c = NSEClient()
    print(f"HTTP backend: {c.backend}")
    live = fetch_live(c, max_age_s=0)
    print("errors:", live["errors"] or "none")
    for i in live["ipos"]:
        print(f"{i['status']:9s} {i['symbol']:12s} {i['company'][:40]:40s} band {i['price_low']}-{i['price_high']} lot {i['lot_size']} "
              f"QIB {i['qib_x']} NII {i['nii_x']} Retail {i['retail_x']} Total {i['total_x']} as of {i['subscription_as_of']}")
    print("market:", live["macro"])


if __name__ == "__main__":
    main()
