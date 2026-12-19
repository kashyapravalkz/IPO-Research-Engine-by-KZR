"""Automatic RHP and anchor-book enrichment from public exchange documents (no manual entry, no GMP).

Flow (run by the app's background enricher every 10 minutes):
  1. NSE's IPO page lists public documents (RHP zip/PDF, sometimes the anchor allocation). Only links on
     exchange / SEBI hosts are followed (ALLOWED_HOSTS).
  2. The document text is extracted with pypdf (deterministic, no LLM).
  3. Deterministic parsers pull:
       anchor allocation  -> anchor price + every allottee and amount (AnchorBook)
       RHP                -> peer P/E table ("Basis for Offer Price"), restated revenue / EBITDA / PAT, post-issue
                             market cap at the upper band
     with accounting checks (shares x price must match the stated amounts; at least two full years; positive
     revenue). Anything that fails a check is not saved.
  4. Results go into data/ipo_profiles/<SYMBOL>.json with source "auto_parser". The owner's own RHP data
     (source "manual") is never overwritten.

GMP firewall: links outside ALLOWED_HOSTS are refused, and nothing whose keys or text values mention grey
market premium, kostak or subject-to-sauda can be written to a profile (profiles.firewall_check).

These parsers were written against the standard SEBI formats and tested on synthetic documents. Real RHP layouts
vary; when a parse fails, the IPO simply keeps its subscription-based estimate.
"""

from __future__ import annotations

import io
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import ValidationError

from .models import IST, AnchorBook, AnchorEntry, FinancialYear, Fundamentals, Peer, Valuation

ROOT = Path(__file__).resolve().parents[1]
DOC_CACHE = ROOT / "data" / "doc_cache"
ALLOWED_HOSTS = ("nseindia.com", "nseindia.in", "bseindia.com", "sebi.gov.in")
NUM = r"-?\(?[\d,]*\d(?:\.\d+)?\)?"


def allowed_url(url: str) -> bool:
    try:
        u = urlparse(url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme in ("http", "https") and any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)


def classify_documents(docs: list[dict], rhp_url: str | None = None) -> dict[str, str | None]:
    out: dict[str, str | None] = {"rhp": None, "anchor": None}
    for d in docs or []:
        title, url = str(d.get("title") or "").lower(), str(d.get("url") or "")
        if not allowed_url(url):
            continue
        if out["anchor"] is None and ("anchor" in title or "anchor" in url.lower()):
            out["anchor"] = url
        elif out["rhp"] is None and ("red herring" in title or re.search(r"\brhp", title + " " + url.lower())):
            out["rhp"] = url
    if out["rhp"] is None and rhp_url and allowed_url(rhp_url):
        out["rhp"] = rhp_url
    return out


def _num(tok: str) -> float | None:
    t = tok.strip().replace(",", "")
    neg = t.startswith("(") and t.endswith(")")
    t = t.strip("()")
    try:
        v = float(t)
    except ValueError:
        return None
    return -v if neg else v


def pdf_text(data: bytes, max_pages: int = 700) -> str:
    """Text of a PDF, or of the largest PDF inside a zip (NSE ships RHPs as zips). Pages joined by form feeds."""
    if data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            pdfs = sorted((i for i in z.infolist() if i.filename.lower().endswith(".pdf")), key=lambda i: i.file_size)
            if not pdfs:
                return ""
            data = z.read(pdfs[-1])
    from pypdf import PdfReader  # imported lazily: optional dependency

    reader = PdfReader(io.BytesIO(data))
    pages = []
    for page in reader.pages[:max_pages]:
        try:
            pages.append(page.extract_text() or "")
        except Exception:
            pages.append("")
    return "\f".join(pages)


# ------------------------------------------------------------------------------------------------ anchor book

_PRICE_RX = re.compile(
    r"(?:allocation\s+price|anchor\s+investor\s+(?:offer\s+|issue\s+)?price|price\s+of)[^\d₹\n]{0,40}?"
    r"(?:rs\.?|inr|₹|`)\s*([\d,]+(?:\.\d+)?)", re.I)


def parse_anchor_allocation(text: str, cap_price: float | None = None) -> AnchorBook | None:
    """Allottee rows: serial, investor (or scheme) name, shares allotted, [% of anchor portion], amount (Rs)."""
    m = _PRICE_RX.search(text)
    price = _num(m.group(1)) if m else None
    if price is None or price <= 0:
        price = cap_price
    if not price:
        return None
    entries: list[AnchorEntry] = []
    for raw in text.splitlines():
        line = " ".join(raw.split())
        mm = re.match(r"^(\d{1,3})[\.\)]?\s+(.*)$", line)
        if not mm or re.search(r"\btotal\b", line, re.I):
            continue
        toks = mm.group(2).split(" ")
        nums: list[str] = []
        while toks and re.fullmatch(NUM + r"%?", toks[-1]):
            nums.insert(0, toks.pop())
        name = " ".join(toks).strip(" -:|")
        if len(nums) < 2 or len(name) < 3 or not re.search(r"[A-Za-z]{3}", name):
            continue
        shares = _num(nums[0].rstrip("%"))
        if shares is None or shares < 100 or shares != int(shares):
            continue
        amount_cr = shares * price / 1e7
        stated = _num(nums[-1].rstrip("%"))
        if stated and stated > shares:  # amount column in rupees: must agree with shares x price within 1%
            if abs(stated / 1e7 - amount_cr) > 0.01 * amount_cr + 0.01:
                continue
        entries.append(AnchorEntry(name=name, amount_cr=round(amount_cr, 4)))
    if not entries or sum(e.amount_cr for e in entries) < 1.0:
        return None
    return AnchorBook(has_anchor_portion=True, anchor_price=price, entries=entries)


# ------------------------------------------------------------------------------------------------ RHP

_UNIT = (("crore", 1.0), ("cr.", 1.0), ("million", 0.1), ("mn", 0.1), ("lakh", 0.01), ("lac", 0.01))


def _unit_factor(chunk: str) -> float | None:
    m = re.search(r"(?:in|₹|rs\.?|inr)\s*(?:in\s*)?(crore|cr\.|million|mn|lakhs?|lacs?)\b", chunk, re.I)
    if not m:
        return None
    word = m.group(1).lower()
    return next(f for k, f in _UNIT if word.startswith(k.rstrip(".")))


_PEER_HEADERS = [("face", r"face\s*value"), ("income", r"total\s*income|revenue"), ("basic", r"basic"),
                 ("diluted", r"diluted"), ("nav", r"nav|net\s*asset\s*value|book\s*value"),
                 ("pe", r"p\s*/\s*e|price\s*/?\s*earning"), ("ronw", r"ronw|return\s*on\s*net\s*worth"),
                 ("close", r"closing\s*price|market\s*price"), ("mcap", r"market\s*cap")]


def parse_peer_table(text: str, company: str = "") -> Valuation | None:
    m = re.search(r"comparison\s+(?:of\s+accounting\s+ratios\s+)?with\s+(?:the\s+)?listed\s+industry\s+peers|"
                  r"peer\s+group\s+comparison|comparison\s+with\s+listed\s+peers", text, re.I)
    if not m:
        return None
    chunk = text[m.end(): m.end() + 6000]
    lines = [" ".join(x.split()) for x in chunk.splitlines() if x.strip()]
    header_txt, start = "", None
    for i, ln in enumerate(lines[:25]):
        header_txt += " " + ln.lower()
        if re.search(r"p\s*/\s*e|price\s*/?\s*earning", ln, re.I):
            start = i + 1
            # header may continue on the next line (e.g. "Basic Diluted" under "EPS")
            if i + 1 < len(lines) and not re.search(r"\d", lines[i + 1]):
                header_txt += " " + lines[i + 1].lower()
                start = i + 2
            break
    if start is None:
        return None
    # SEBI's format fixes the column order; headers often wrap over two lines, so use that order, not text position
    cols = [key for key, rx in _PEER_HEADERS if re.search(rx, header_txt)]
    if "pe" not in cols:
        return None
    pe_idx = cols.index("pe")
    own = re.sub(r"\b(limited|ltd|private|pvt)\b\.?", "", company.lower()).strip()
    peers: list[Peer] = []
    for ln in lines[start: start + 30]:
        if re.search(r"^(notes?|source|\*|#)\b", ln, re.I):
            break
        toks = ln.split(" ")
        nums: list[str] = []
        while toks and re.fullmatch(NUM + r"%?|\[?●\]?|n\.?a\.?|-", toks[-1], re.I):
            nums.insert(0, toks.pop())
        name = " ".join(toks).strip(" *#:|")
        low = name.lower()
        if not name or "our company" in low or (own and own[:12] in low) or len(nums) != len(cols):
            continue
        v = _num(nums[pe_idx].rstrip("%"))
        if v is not None and 0 < v <= 500:
            peers.append(Peer(name=name, pe=v))
    return Valuation(peers=peers) if peers else None


def _row_values(text: str, label_rx: str) -> list[float] | None:
    m = re.search(r"^[^\n]*?(?:" + label_rx + r")[^\n\d(-]*((?:\s+" + NUM + r"){2,5})\s*$", text, re.I | re.M)
    if not m:
        return None
    vals = [_num(t) for t in m.group(1).split()]
    return [v for v in vals if v is not None] or None


def parse_financials(text: str) -> Fundamentals | None:
    """Restated summary: revenue / EBITDA / PAT rows, latest year first as printed in Indian RHPs."""
    m = re.search(r"summary\s+of\s+(?:the\s+)?restated|restated\s+(?:consolidated\s+)?summary\s+statement|"
                  r"summary\s+financial\s+information", text, re.I)
    if not m:
        return None
    chunk = text[m.start(): m.start() + 8000]
    factor = _unit_factor(chunk[:1500])
    if factor is None:
        return None
    rev = _row_values(chunk, r"revenue\s+from\s+operations")
    pat = _row_values(chunk, r"restated\s+profit(?:\s*/\s*\(loss\))?\s+(?:after\s+tax\s+)?for\s+the\s+(?:year|period)|"
                             r"profit(?:\s*/\s*\(loss\))?\s+after\s+tax|net\s+profit")
    ebitda = _row_values(chunk, r"\bebitda\b")
    if not rev or not pat:
        return None
    labels = re.findall(r"(?:fiscal|fy|financial\s+year)\s*(?:20)?(\d{2})\b", chunk[:1500], re.I)
    n = min(len(rev), len(pat))
    if n < 2:
        return None
    # tables usually list a stub period first when one exists: keep the last 3 columns, which are full years
    rev, pat = rev[-3:] if len(rev) > 3 else rev, pat[-3:] if len(pat) > 3 else pat
    ebitda = (ebitda[-len(rev):] if ebitda and len(ebitda) >= len(rev) else None)
    n = min(len(rev), len(pat))
    yrs = sorted({int(x) for x in labels}, reverse=True)[:n] if len(set(labels)) >= n else list(range(n, 0, -1))
    years = []
    for i in range(n):
        if rev[i] <= 0:
            return None
        years.append(FinancialYear(label=f"FY{yrs[i]:02d}" if len(set(labels)) >= n else f"Y-{i}",
                                   revenue_cr=round(rev[i] * factor, 4), pat_cr=round(pat[i] * factor, 4),
                                   ebitda_cr=round(ebitda[i] * factor, 4) if ebitda else None))
    try:
        return Fundamentals(years=list(reversed(years)))  # engine wants oldest -> latest
    except ValidationError:
        return None


def parse_post_issue_mcap(text: str) -> float | None:
    m = re.search(r"market\s+capitali[sz]ation[^\n.]{0,120}?(?:upper\s+end|cap\s+price|offer\s+price)[^\n]{0,120}?"
                  r"(?:rs\.?|₹|inr)\s*([\d,]+(?:\.\d+)?)\s*(crore|cr\.?|million|lakhs?)", text, re.I)
    if not m:
        return None
    v = _num(m.group(1))
    factor = next(f for k, f in _UNIT if m.group(2).lower().startswith(k.rstrip(".")))
    return round(v * factor, 2) if v else None


def parse_rhp(text: str, company: str = "") -> dict[str, Any]:
    return {"valuation": parse_peer_table(text, company), "fundamentals": parse_financials(text),
            "post_issue_mcap_cr": parse_post_issue_mcap(text)}


# ------------------------------------------------------------------------------------------------ enrichment


def enrich_profile(ipo: Any, client: Any, force: bool = False) -> dict[str, Any]:
    """Kept for compatibility: the full ingestion lives in rhp_fetcher.py next to app.py."""
    from rhp_fetcher import ingest

    return ingest(ipo, client, force=force)
