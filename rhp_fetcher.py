"""Zero-manual-entry RHP and issue ingestion into data/ipo_profiles/<SYMBOL>.json.

    python rhp_fetcher.py                      # every open and upcoming Mainboard IPO on NSE
    python rhp_fetcher.py --symbol CARLINDIA --force

The app's background job runs `ingest()` for every live IPO every 10 minutes, so nobody has to run this by hand.

Public sources only (exchange and SEBI hosts; anything else is refused):
  1. NSE /api/ipo-detail: issue-size text (fresh / offer for sale / total), price band, lot, RHP link, document
     links, and the anchor row of the subscription table when NSE shows one.
  2. The RHP (PDF or zip): the link on NSE's IPO page; else NSE's archive naming (RHP_<SYMBOL>.zip / .pdf);
     else SEBI's "Red Herring Documents filed with ROC" list, matched by company name.
  3. The anchor allocation PDF when NSE's page links one.

Parsed with deterministic rules (no LLM, Python does every calculation):
  issue structure (cross-checked NSE vs RHP cover page), restated revenue / EBITDA / PAT for up to 3 years,
  latest basic EPS, P/E at the upper band (computed from EPS and checked against the RHP's own figure),
  the peer P/E table, post-issue market cap, and the anchor roster with a summary (count, Rs crore, mutual
  fund / insurer / FPI shares, Tier-1 AMC count, anchor price vs upper band).

Saved: profile["rhp"] in the engine's own shape (source "auto_parser") and profile["rhp_summary"] with the
readable numbers, every check and the source links. The owner's own data (source "manual") is never overwritten.
Each document URL is parsed once. GMP firewall: profiles.firewall_check refuses any grey-market field or text.

Every field is parsed and checked on its own (partial load): a missing profit row does not throw away the peer
table, EPS or market cap. Each failure is recorded with a reason code (download failed, web page instead of a PDF,
scanned PDF with no text, section / header / row not found, unit unknown, sanity check) in the IPO's profile,
in data/logs/rhp_fetcher.log and on the dashboard. Scanned PDFs are OCR'd when PyMuPDF + pytesseract + Tesseract
are installed (or a custom OCR_HOOK is set).

Written against the standard SEBI layouts and tested on synthetic documents: real RHP layouts vary.
"""

from __future__ import annotations

import argparse
import difflib
import html as htmllib
import io
import json
import math
import re
import zipfile
from datetime import datetime
from statistics import median
from typing import Any

import sys
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:  # lets "python rhp_fetcher.py" find ipo_engine
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from ipo_engine import auto_docs, profiles  # noqa: E402
from ipo_engine.anchor_tiers import classify_anchor  # noqa: E402
from ipo_engine.models import (IST, AnchorBook, AnchorCategory, AnchorTier, FinancialYear,  # noqa: E402
                               Fundamentals, Peer, Valuation)
from pydantic import ValidationError  # noqa: E402

SEBI_RHP_LIST = "https://www.sebi.gov.in/sebiweb/home/HomeAction.do?doListing=yes&sid=3&ssid=15&smid=11"
NSE_RHP_ARCHIVE = ("https://nsearchives.nseindia.com/content/ipo/RHP_{sym}.zip",
                   "https://nsearchives.nseindia.com/content/ipo/RHP_{sym}.pdf")
SECTION_TITLES = (r"basis\s+for\s+(?:the\s+)?(?:offer|issue)\s+price", r"summary\s+of\s+(?:the\s+)?(?:restated|financial)",
                  r"restated\s+(?:consolidated\s+)?(?:summary|financial)", r"the\s+offer|the\s+issue", r"capital\s+structure",
                  r"objects\s+of\s+the\s+(?:offer|issue)", r"offer\s+document\s+summary|summary\s+of\s+the\s+offer\s+document")


# ------------------------------------------------------------------------------------------------ text helpers
def _unit(word: str) -> float:
    w = word.lower()
    return 1.0 if w.startswith("cr") else 0.1 if w.startswith(("mil", "mn")) else 0.01 if w.startswith(("lakh", "lac")) else 1.0


def pdf_text_sections(data: bytes, pages_per_section: int = 18, max_pages: int = 700) -> str:
    """Only the RHP chapters the parsers need, located through the PDF's bookmarks (fast on 500-page RHPs).
    Falls back to the whole text when the PDF has no usable bookmarks."""
    if data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            pdfs = sorted((i for i in z.infolist() if i.filename.lower().endswith(".pdf")), key=lambda i: i.file_size)
            if not pdfs:
                return ""
            data = z.read(pdfs[-1])
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    n = len(reader.pages)
    starts: set[int] = {0, 1, 2, 3}  # cover page: fresh / OFS amounts

    def walk(items: Any) -> None:
        for it in items or []:
            if isinstance(it, list):
                walk(it)
                continue
            try:
                title = str(it.title or "")
                if any(re.search(rx, title, re.I) for rx in SECTION_TITLES):
                    starts.add(reader.get_destination_page_number(it))
            except Exception:
                continue

    try:
        walk(reader.outline)
    except Exception:
        pass
    if len(starts) <= 4:
        pages = range(min(n, max_pages))
    else:
        pages = sorted({p for s in starts for p in range(s, min(n, s + pages_per_section))})
    out = []
    for i in pages:
        try:
            out.append(reader.pages[i].extract_text() or "")
        except Exception:
            out.append("")
    return "\f".join(out)


def _unzip_pdf(data: bytes) -> bytes:
    if data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            pdfs = sorted((i for i in z.infolist() if i.filename.lower().endswith(".pdf")), key=lambda i: i.file_size)
            return z.read(pdfs[-1]) if pdfs else b""
    return data


# ------------------------------------------------------------------------------------------------ diagnostics
# Every problem is recorded per field with one of these codes; the UI shows the plain-words text.
REASONS = {
    "OK": "read",
    "NO_SOURCE": "no RHP link on NSE, the NSE archive or SEBI's list yet",
    "DOWNLOAD_FAILED": "download failed",
    "NOT_A_PDF": "the link returned a web page, not a PDF (blocked or moved)",
    "BAD_PDF": "the PDF could not be opened",
    "SCANNED_NO_TEXT": "scanned PDF with no text layer",
    "OCR_USED": "text recovered by OCR",
    "SECTION_NOT_FOUND": "section not found",
    "HEADER_NOT_FOUND": "table header not recognised",
    "ROW_NOT_FOUND": "row not found",
    "UNIT_UNKNOWN": "unit (lakh / million / crore) not stated and could not be inferred",
    "UNIT_INFERRED": "unit inferred from EPS and issue size",
    "UNIT_CORRECTED": "unit corrected by the P/E cross-check",
    "SANITY_REJECTED": "rejected by a sanity check",
}
FIELDS = ("document", "issue_structure", "financials", "eps", "peers", "market_cap", "anchor")


class Diag:
    """Per-IPO problem log: field -> code, plus every problem with its detail."""

    def __init__(self) -> None:
        self.fields: dict[str, str] = {}
        self.problems: list[dict[str, str]] = []

    def ok(self, field: str, detail: str = "") -> None:
        self.fields[field] = "OK"
        if detail:
            self.problems.append({"field": field, "code": "OK", "detail": detail})

    def bad(self, field: str, code: str, detail: str = "") -> None:
        if self.fields.get(field) != "OK":
            self.fields[field] = code
        self.problems.append({"field": field, "code": code, "detail": detail})

    def note(self, field: str, code: str, detail: str = "") -> None:
        """Informational (e.g. unit inferred): the field stays OK."""
        self.problems.append({"field": field, "code": code, "detail": detail})

    def reason(self) -> str:
        """One line for the UI, e.g. 'Partly read. Financials: unit ... not stated; Peers: table header not recognised.'"""
        bad = [(f, c) for f, c in self.fields.items() if c != "OK"]
        good = [f for f, c in self.fields.items() if c == "OK" and f != "document"]
        if not good and not bad:
            return "not read yet"
        parts = []
        for f, c in bad:
            det = next((p["detail"] for p in reversed(self.problems) if p["field"] == f and p["code"] == c and p["detail"]), "")
            parts.append(f"{f.replace('_', ' ').capitalize()}: {REASONS.get(c, c)}" + (f" ({det})" if det else ""))
        lead = "Read" if not bad else ("Partly read" if good else "Not read")
        return lead + (". " + "; ".join(parts) if parts else "") + "."


def log_attempt(symbol: str, record: dict[str, Any]) -> None:
    """Append one JSON line per attempt to data/logs/rhp_fetcher.log and print a short line to the console."""
    try:
        path = profiles.PROFILE_DIR.parent / "logs" / "rhp_fetcher.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"symbol": symbol, **record}, ensure_ascii=False) + "\n")
    except OSError:
        pass
    print(f"[rhp] {symbol}: {record.get('reason', '')}")


# ------------------------------------------------------------------------------------------------ reading the PDF
OCR_HOOK: Any = None  # optional callable(pdf_bytes, page_indices) -> text; tests and custom OCR plug in here


def _default_ocr(pdf: bytes, pages: list[int]) -> str | None:
    """OCR with PyMuPDF + Tesseract when both are installed (pip install pymupdf pytesseract, plus the Tesseract app)."""
    try:
        import fitz  # PyMuPDF
        import pytesseract
        from PIL import Image
    except ImportError:
        return None
    out = []
    try:
        doc = fitz.open(stream=pdf, filetype="pdf")
        for i in pages:
            if 0 <= i < doc.page_count:
                pix = doc[i].get_pixmap(dpi=200)
                out.append(pytesseract.image_to_string(Image.frombytes("RGB", (pix.width, pix.height), pix.samples)))
    except Exception:
        return None
    return "\f".join(out)


def read_document(data: bytes | None, diag: Diag, max_ocr_pages: int = 60) -> tuple[str | None, dict[str, Any]]:
    """Text of an RHP download with the reason when it cannot be read."""
    info: dict[str, Any] = {"bytes": len(data or b""), "pages_read": 0, "chars": 0, "ocr": False}
    if not data:
        diag.bad("document", "DOWNLOAD_FAILED")
        return None, info
    head = data[:600].lstrip().lower()
    if not (data[:4] == b"%PDF" or data[:2] == b"PK"):
        diag.bad("document", "NOT_A_PDF" if head.startswith((b"<", b"{")) else "BAD_PDF",
                 "received " + ("an HTML page" if head.startswith(b"<") else f"{len(data)} bytes of unknown type"))
        return None, info
    try:
        pdf = _unzip_pdf(data)
        if not pdf:
            diag.bad("document", "BAD_PDF", "zip has no PDF inside")
            return None, info
        text = pdf_text_sections(pdf)
    except Exception as exc:
        diag.bad("document", "BAD_PDF", f"{type(exc).__name__}")
        return None, info
    pages = text.split("\f")
    info.update(pages_read=len(pages), chars=len(text))
    if len(text.strip()) < 40 * max(1, len(pages)):  # under ~40 characters a page: images, not text
        hook = OCR_HOOK or _default_ocr
        ocr = hook(pdf, list(range(min(len(pages), max_ocr_pages))))
        if ocr and len(ocr.strip()) > 200:
            info.update(ocr=True, chars=len(ocr))
            diag.ok("document")
            diag.note("document", "OCR_USED", f"{min(len(pages), max_ocr_pages)} pages")
            return ocr, info
        diag.bad("document", "SCANNED_NO_TEXT", "install PyMuPDF, pytesseract and the Tesseract app to enable OCR"
                 if OCR_HOOK is None else "OCR returned no text")
        return None, info
    diag.ok("document")
    return text, info


# ------------------------------------------------------------------------------------------------ numbers and units
_NIL = {"-", "–", "—", "na", "n.a.", "n.a", "nil", "[●]", "●", "[•]", "•"}
UNIT_RX = re.compile(r"(?:₹|rs\.?|inr|amount|figures|all\s+amounts?)\s*(?:are\s+)?(?:in\s+)?(?:₹|rs\.?|inr)?\s*"
                     r"(lakhs?|lacs?|million|mn|crores?|cr\.?)(?![a-z])|\bin\s+(?:₹|rs\.?|inr)?\s*(lakhs?|lacs?|million|mn|crores?)(?![a-z])",
                     re.I)


def unit_factor(chunk: str) -> tuple[float | None, str | None]:
    m = UNIT_RX.search(chunk)
    if not m:
        return None, None
    word = (m.group(1) or m.group(2)).lower()
    return _unit(word), word


def _tok_value(tok: str) -> tuple[bool, float | None]:
    """(is a value cell, value). Nil markers count as cells with no value, so columns stay aligned."""
    t = tok.strip().strip("₹*#^†").replace("`", "")
    if t.lower() in _NIL:
        return True, None
    neg = t.startswith("(") and t.endswith(")")
    core = t.strip("()").replace(",", "")
    if core.startswith("-") and len(core) > 1:
        neg, core = True, core[1:]
    if re.fullmatch(r"\d+(?:\.\d+)?", core):
        v = float(core)
        return True, -v if neg else v
    return False, None


def _values_in(text: str, only_values: bool = False) -> list[float | None] | None:
    """Consecutive value cells in `text` (skipping the label words before them). only_values: the line must
    contain nothing but values (a wrapped continuation line)."""
    vals: list[float | None] = []
    for tok in text.split():
        is_val, v = _tok_value(tok)
        if is_val:
            vals.append(v)
        elif vals or only_values:
            if only_values:
                return None
            break
    return vals


def row_values(lines: list[str], label_rx: re.Pattern, exclude: re.Pattern | None = None) -> tuple[list[float | None] | None, str | None]:
    """Values of the first row whose label matches; numbers may sit on the same line or wrap onto the next lines,
    and a label may wrap before its numbers ('Restated profit / (loss) for the' + 'year 448.3 371.2')."""
    clean = [re.sub(r"(?<=[A-Za-z\)])\(\d{1,2}\)", " ", ln) for ln in lines]  # footnote markers like EBITDA(1)
    for i, line in enumerate(clean):
        cand = [line]
        if i + 1 < len(clean) and not re.search(r"\d", line):
            cand.append(line + " " + clean[i + 1])
        for text in cand:
            m = label_rx.search(text)
            if not m or (exclude and exclude.search(text)):
                continue
            vals = _values_in(text[m.end():]) or []
            j = i + (2 if text is not line else 1)
            while len(vals) < 2 and j < len(clean) and j <= i + 3:
                more = _values_in(clean[j], only_values=True)
                if not more:
                    break
                vals += more
                j += 1
            if any(v is not None for v in vals):
                return vals, m.group(0)
    return None, None


# ------------------------------------------------------------------------------------------------ financial table
FIN_SECTION_RX = re.compile(
    r"restated\s+(?:(consolidated|standalone)\s+)?(?:summary\s+)?(?:statements?\s+of\s+(?:profit|assets)|financial\s+(?:information|statements?)|summary\s+statements?)|"
    r"summary\s+of\s+(?:the\s+)?(?:restated\s+)?(consolidated|standalone)?\s*financial\s+(?:information|statements?)|"
    r"(consolidated|standalone)?\s*summary\s+financial\s+information", re.I)
STUB_RX = r"(?:six|nine|three|6|9|3)\s+months?\s+(?:period\s+)?ended[^\n]{0,30}?(?:20)?\d{2}\b|(?:period|quarter)\s+ended[^\n]{0,30}?20\d{2}"
YEAR_RX = (r"(?:fiscal|financial\s+year|f\.?y\.?)\s*(20\d{2}|\d{2})(?:\s*[-–/]\s*(20\d{2}|\d{2}))?(?!\d)|"
           r"(?:year\s+ended\s+)?march\s+31,?\s*(20\d{2})|31(?:st)?[\s.\-/]+(?:march|mar|03)[\s.\-/,]+(20\d{2}|\d{2})(?!\d)")
COL_RX = re.compile(rf"(?P<stub>{STUB_RX})|(?P<year>{YEAR_RX})", re.I)
REV_RX = re.compile(r"revenue\s+from\s+(?:contract\s+with\s+customers|operations)|income\s+from\s+operations|net\s+sales", re.I)
TOTAL_INCOME_RX = re.compile(r"total\s+(?:income|revenue)", re.I)
PAT_RX = re.compile(r"(?:restated\s+)?(?:net\s+)?(?:profit|loss)\s*(?:/\s*\(?\s*(?:loss|profit)\s*\)?)?\s*(?:after\s+tax(?:es)?)?\s*"
                    r"for\s+the\s+(?:year|period)(?:\s*/\s*(?:year|period))?|"
                    r"(?:profit|loss)\s*(?:/\s*\(?\s*(?:loss|profit)\s*\)?)?\s+after\s+tax|(?<![a-z])pat(?![a-z])|net\s+profit", re.I)
PAT_EXCLUDE = re.compile(r"before\s+tax|non[- ]controlling|other\s+comprehensive|margin|%", re.I)
EBITDA_RX = re.compile(r"(?<![a-z])ebitda(?![a-z])|earnings\s+before\s+interest,?\s+tax(?:es)?,?\s+depreciation", re.I)
EBITDA_EXCLUDE = re.compile(r"margin|%|adjusted", re.I)
EPS_ROW_RX = re.compile(r"basic\s+(?:eps|earnings\s+per\s+(?:equity\s+)?share)|eps\s*[-–(:]?\s*basic|earnings\s+per\s+(?:equity\s+)?share\s*[-–:(]?\s*basic|^\s*basic\b", re.I)


def column_labels(head: str) -> list[Any]:
    """Ordered column labels from a table header: 'stub' or the fiscal year (two digits)."""
    cols: list[Any] = []
    for m in COL_RX.finditer(head):
        if m.group("stub"):
            cols.append("stub")
            continue
        a, b, c, d = m.groups()[2:6]
        y = (b or a) if a else (c or d)
        if not y:
            continue
        cols.append(int(str(y)[-2:]))
    seen, out = set(), []
    for c in cols:  # a year printed twice in a header is one column
        if c == "stub" or c not in seen:
            out.append(c)
            if c != "stub":
                seen.add(c)
    return out


def _map_columns(vals: list[float | None], cols: list[Any]) -> dict[Any, float | None] | None:
    if cols and len(vals) == len(cols):
        return dict(zip(range(len(cols)), vals))
    if cols and len(vals) == len(cols) + 1:  # a leading note-number column
        return dict(zip(range(len(cols)), vals[1:]))
    return None


def parse_fin_chunk(chunk: str, basis: str) -> tuple[dict[str, Any] | None, list[tuple[str, str]]]:
    """One restated table -> {"basis", "unit", "years": {yy: {revenue, pat, ebitda, eps}}, ...} and problems."""
    probs: list[tuple[str, str]] = []
    lines = [" ".join(x.split()) for x in chunk.splitlines() if x.strip()]
    factor, unit_word = unit_factor(chunk[:3000])
    first_row = min([i for i, ln in enumerate(lines) if REV_RX.search(ln) or TOTAL_INCOME_RX.search(ln)] or [len(lines)])
    cols = column_labels(" ".join(lines[: first_row]))
    rev, rev_label = row_values(lines, REV_RX)
    if rev is None:
        rev, rev_label = row_values(lines, TOTAL_INCOME_RX)
        if rev is not None:
            probs.append(("note", "revenue taken from 'Total income' (no 'Revenue from operations' row)"))
    if rev is None:
        return None, [("ROW_NOT_FOUND", "no 'Revenue from operations' or 'Total income' row")]
    pat, pat_label = row_values(lines, PAT_RX, PAT_EXCLUDE)
    if pat and pat_label and re.match(r"(?:restated\s+)?(?:net\s+)?loss", pat_label, re.I) and all(v is None or v >= 0 for v in pat):
        pat = [None if v is None else -v for v in pat]  # a "Loss for the year" row printed without brackets
        probs.append(("note", "'Loss for the year' row read as negative profit"))
    ebitda, _ = row_values(lines, EBITDA_RX, EBITDA_EXCLUDE)
    eps, _ = row_values(lines, EPS_ROW_RX)
    year_cols = [c for c in cols if c != "stub"]
    if not year_cols:
        probs.append(("HEADER_NOT_FOUND", "no fiscal-year header; assumed latest year first"))
    years: dict[int, dict[str, float | None]] = {}

    def put(name: str, vals: list[float | None] | None) -> None:
        if not vals:
            return
        mapped = _map_columns(vals, cols)
        if mapped is not None:
            for idx, v in mapped.items():
                if cols[idx] != "stub":
                    years.setdefault(cols[idx], {})[name] = v
            return
        # no usable header: latest year first; with 4+ values the first is usually a stub period
        vv = vals[1:] if len(vals) >= 4 and (not cols or "stub" in cols) else vals
        labels = year_cols if len(year_cols) == len(vv) else list(range(len(vv), 0, -1))
        for lab, v in zip(labels, vv):
            years.setdefault(lab, {})[name] = v

    for name, vals in (("revenue", rev), ("pat", pat), ("ebitda", ebitda), ("eps", eps)):
        put(name, vals)
    if pat is None:
        probs.append(("ROW_NOT_FOUND", "no profit / (loss) for the year row"))
    real_years = all(isinstance(k, int) and k >= 10 for k in years)
    return ({"basis": basis, "unit_factor": factor, "unit": unit_word, "years": years, "labels_known": real_years,
             "revenue_label": (rev_label or "").lower()}, probs)


def extract_financials(text: str, diag: Diag) -> dict[str, Any] | None:
    """Best restated table: consolidated preferred over standalone, more complete over less."""
    found = list(FIN_SECTION_RX.finditer(text))
    if not found:
        diag.bad("financials", "SECTION_NOT_FOUND", "no 'Restated ... financial information' heading")
        return None
    best, best_key, problems = None, None, []
    for m in found:
        heading = m.group(0).lower()
        around = text[max(0, m.start() - 120): m.end() + 200].lower()
        basis = "consolidated" if "consolidated" in heading or "consolidated" in around else \
            "standalone" if "standalone" in heading or "standalone" in around else "unspecified"
        cand, probs = parse_fin_chunk(text[m.start(): m.start() + 9000], basis)
        problems.extend(probs)
        if not cand:
            continue
        n_pat = sum(1 for y in cand["years"].values() if y.get("pat") is not None and y.get("revenue") is not None)
        key = (n_pat, {"consolidated": 2, "unspecified": 1, "standalone": 0}[basis], len(cand["years"]), cand["unit_factor"] is not None)
        if best_key is None or key > best_key:
            best, best_key = cand, key
    if best is None:
        code, det = next(((c, d) for c, d in problems if c != "note"), ("ROW_NOT_FOUND", "rows not found"))
        diag.bad("financials", code, det)
        return None
    for c, d in problems:
        if c == "note":
            diag.note("financials", "OK", d)
    return best


def scrr_plausible(issue_cr: float, mcap_est_cr: float) -> bool:
    """Is an issue of `issue_cr` consistent with a company worth about `mcap_est_cr` at the upper band?
    Uses SCRR Rule 19(2)(b) minimum public offer (25% up to Rs 1,600 cr; Rs 400 cr up to Rs 4,000 cr; 10% up to
    Rs 1 lakh cr; smaller above) with 20% slack, because the estimate uses pre-issue EPS."""
    if mcap_est_cr <= 0 or issue_cr <= 0 or issue_cr > 1.25 * mcap_est_cr:
        return False
    frac = issue_cr / mcap_est_cr
    if mcap_est_cr <= 1600:
        return frac >= 0.20
    if mcap_est_cr <= 4000:
        return issue_cr >= 320
    if mcap_est_cr <= 50_000:
        return frac >= 0.08
    if mcap_est_cr <= 100_000:
        return frac >= 0.04
    return frac >= 0.02


def resolve_units(fin: dict[str, Any], eps: float | None, cap: float | None, issue_cr: float | None,
                  mcap_cr: float | None, diag: Diag) -> float | None:
    """Unit factor to crore. Stated unit first, checked with the P/E cross-check; inferred when not stated."""
    yrs = fin["years"]
    latest = max((k for k in yrs if yrs[k].get("pat") not in (None, 0)), default=None)
    pat_raw = yrs[latest]["pat"] if latest is not None else None

    def pe_gap(f: float) -> float | None:
        if not (pat_raw and pat_raw > 0 and eps and eps > 0 and cap):
            return None
        pe_eps = cap / eps
        if mcap_cr:
            return abs(math.log((mcap_cr / (pat_raw * f)) / pe_eps))
        if issue_cr:  # SCRR 19(2)(b): the offer must be a minimum share of the post-issue company
            mcap_est = pat_raw * f * pe_eps
            return 0.0 if scrr_plausible(issue_cr, mcap_est) else math.log(3)
        return None

    stated = fin.get("unit_factor")
    if stated is not None:
        g = pe_gap(stated)
        if g is not None and g > math.log(1.6):
            for f in (stated * 10, stated / 10, stated * 100, stated / 100):
                g2 = pe_gap(f)
                if g2 is not None and g2 < math.log(1.6):
                    diag.note("financials", "UNIT_CORRECTED", f"table says {fin.get('unit')}, numbers fit x{f / stated:g}")
                    return f
        return stated
    scores = {f: pe_gap(f) for f in (1.0, 0.1, 0.01)}
    good = [f for f, g in scores.items() if g is not None and g < math.log(1.6)]
    if len(good) == 1:
        diag.note("financials", "UNIT_INFERRED", {1.0: "crore", 0.1: "million", 0.01: "lakh"}[good[0]])
        return good[0]
    diag.bad("financials", "UNIT_UNKNOWN", "no '(₹ in lakh / million / crore)' line and EPS / issue size could not settle it"
             if not good else "two units fit equally well")
    return None


def build_fundamentals(fin: dict[str, Any], factor: float, diag: Diag) -> tuple[Fundamentals | None, list[dict]]:
    """Fundamentals from the years that have both revenue and PAT. The table is kept for display either way."""
    table = []
    for k in sorted(fin["years"]):
        y = fin["years"][k]
        lab = f"FY{k:02d}" if isinstance(k, int) and k >= 10 else f"Y-{k}"
        cr = lambda v: None if v is None else round(v * factor, 4)  # noqa: E731
        table.append({"year": lab, "revenue_cr": cr(y.get("revenue")), "ebitda_cr": cr(y.get("ebitda")),
                      "pat_cr": cr(y.get("pat")), "eps": y.get("eps")})
    full = [t for t in table if t["revenue_cr"] is not None and t["pat_cr"] is not None]
    if not full:
        diag.bad("financials", "ROW_NOT_FOUND", "revenue found but no profit row: shown, not scored")
        return None, table
    if any(t["revenue_cr"] <= 0 for t in full):
        diag.bad("financials", "SANITY_REJECTED", "revenue is zero or negative in a year")
        return None, table
    if any(t["pat_cr"] > t["revenue_cr"] * 1.05 for t in full):
        diag.bad("financials", "SANITY_REJECTED", "profit larger than revenue: columns or rows misread")
        return None, table
    years = [FinancialYear(label=t["year"] if t["year"].startswith("FY") else f"Y{i}", revenue_cr=t["revenue_cr"],
                           pat_cr=t["pat_cr"], ebitda_cr=t["ebitda_cr"]) for i, t in enumerate(full)]
    try:
        f = Fundamentals(years=years[-5:])
    except ValidationError as exc:
        diag.bad("financials", "SANITY_REJECTED", f"{exc.errors()[0].get('msg', 'invalid')}")
        return None, table
    detail = f"{len(full)} year(s), {fin['basis']}, unit {fin.get('unit') or 'inferred'}"
    if len(full) < 2:
        detail += "; one year only, growth not scored"
    diag.ok("financials", detail)
    return f, table


# ------------------------------------------------------------------------------------------------ cover page, EPS, peers, market cap
_CUR = r"(?:₹|rs\.?|inr|`|\u20b9)?"
_AMT_RX = re.compile(rf"aggregating\s+(?:up\s+)?to\s+{_CUR}\s*(\[\s*[●•]\s*\]|[●•]|[\d,]+(?:\.\d+)?)\s*(crores?|cr\.?|million|mn|lakhs?|lacs?)?",
                     re.I | re.S)
_SHARES_RX = re.compile(r"(?:up\s+to\s+)?([\d,]{4,}|\[\s*[●•]\s*\])\s+(?:fully\s+paid[- ]up\s+)?equity\s+shares", re.I)
_FRESH_START = r"fresh\s+issue\s+of"
_OFS_START = r"offer\s+for\s+sale\s+of"


def _clauses(text: str, start_rx: str, stop_rx: str, limit: int = 8):
    """Text from each 'fresh issue of ...' / 'offer for sale of ...' mention to the start of the next clause."""
    for i, m in enumerate(re.finditer(start_rx, text, re.I)):
        if i >= limit:
            break
        seg = text[m.start(): m.start() + 900]
        stop = re.search(stop_rx, seg[15:], re.I)
        yield seg[: 15 + stop.start()] if stop else seg


def _amount(seg: str, cap_price: float | None) -> tuple[float | None, str | None]:
    a = _AMT_RX.search(seg)
    if a and re.match(r"[\d,]", a.group(1)) and a.group(2):
        return round(float(a.group(1).replace(",", "")) * _unit(a.group(2)), 2), "amount stated"
    sh = _SHARES_RX.search(seg)  # amount printed as [●]: shares x upper band
    if sh and re.match(r"\d", sh.group(1)) and cap_price:
        return round(int(sh.group(1).replace(",", "")) * cap_price / 1e7, 2), "shares x upper band"
    return None, None


def parse_issue_structure(text: str, cap_price: float | None = None, notes: list | None = None) -> dict[str, float | None]:
    """Fresh issue and offer-for-sale amounts from the RHP cover page.

    Handles 'aggregating up to Rs X crore / million / lakh' with Rs, Rs., INR, the rupee sign or the backtick
    many RHP fonts extract it as; long clauses ('of face value of Rs 10 each ... by our Company'); and amounts
    printed as [●] (common for the offer for sale), which are then worked out as shares x upper band."""
    out: dict[str, float | None] = {"fresh_cr": None, "ofs_cr": None, "total_cr": None}
    for seg in _clauses(text, _FRESH_START, r"offer\s+for\s+sale|selling\s+shareholders?|employee\s+reservation"):
        v, how = _amount(seg, cap_price)
        if v is not None:
            out["fresh_cr"] = v
            if notes is not None:
                notes.append(f"fresh issue: {how}")
            break
    for seg in _clauses(text, _OFS_START, r"fresh\s+issue|employee\s+reservation|net\s+offer|the\s+offer\s+(?:shall|will)\s+constitute"):
        v, how = _amount(seg, cap_price)
        if v is not None:
            out["ofs_cr"] = v
            if notes is not None:
                notes.append(f"offer for sale: {how}")
            break
    head = text[:30000]
    neg = r"(?:does\s+not\s+(?:include|comprise|have)|\bno|without)\s+(?:an?\s+|any\s+)?"
    no_ofs = (not re.search(r"offer\s+for\s+sale", head, re.I)
              or re.search(r"(?:only|entirely|solely)\s+(?:of\s+)?(?:a\s+)?fresh\s+issue", head, re.I)
              or re.search(neg + r"offer\s+for\s+sale", head, re.I))
    no_fresh = (not re.search(r"fresh\s+issue", head, re.I)
                or re.search(r"(?:only|entirely|purely|solely)\s+(?:of\s+)?(?:an\s+)?offer\s+for\s+sale", head, re.I)
                or re.search(neg + r"fresh\s+issue", head, re.I))
    if out["fresh_cr"] is not None and out["ofs_cr"] is None and no_ofs:
        out["ofs_cr"] = 0.0
    if out["ofs_cr"] is not None and out["fresh_cr"] is None and no_fresh:
        out["fresh_cr"] = 0.0
    if out["fresh_cr"] is not None and out["ofs_cr"] is not None:
        out["total_cr"] = round(out["fresh_cr"] + out["ofs_cr"], 2)
    return out


_YEAR_ROW = re.compile(r"^\s*(?:(?:fiscal|fy|f\.y\.|financial\s+year)(?:\s+ended\s+march\s+31,)?\s*(?:20\d{2}\s*[-–]\s*)?(?:20)?(\d{2})"
                       r"|(?:year\s+ended\s+)?march\s+31,?\s*20(\d{2}))(?!\d)(.*)$", re.I)


def parse_eps_pe(text: str, cap_price: float | None) -> dict[str, Any]:
    """Latest basic EPS from 'Basis for Offer Price', P/E at the upper band (computed) and the RHP's stated P/E."""
    out: dict[str, Any] = {"eps_basic": None, "eps_year": None, "pe_at_upper_band": None, "pe_stated": None}
    m = re.search(r"basis\s+for\s+(?:the\s+)?(?:offer|issue)\s+price", text, re.I)
    if not m:
        return out
    chunk = text[m.end(): m.end() + 12000]
    stop = re.search(r"price\s*/\s*earning|p\s*/\s*e\s+ratio", chunk, re.I)
    eps_part = chunk[: stop.start() if stop else len(chunk)]
    best = None
    for ln in eps_part.splitlines():
        if re.search(r"weighted|average", ln, re.I):
            continue
        mm = _YEAR_ROW.match(" ".join(ln.split()))
        if not mm:
            continue
        year = int(mm.group(1) or mm.group(2))
        vals = [v for ok, v in (_tok_value(t) for t in mm.group(3).split()) if ok and v is not None]
        if vals and (best is None or year > best[0]):
            best = (year, vals[0])
    if best:
        out["eps_year"], out["eps_basic"] = f"FY{best[0]:02d}", best[1]
        if cap_price and best[1] > 0:
            out["pe_at_upper_band"] = round(cap_price / best[1], 2)
    pm = re.search(r"(?:upper\s+end|cap\s+price|higher\s+end)[^\n]{0,160}?(\d{1,4}(?:\.\d+)?)\s*(?:x|times)?\s*$",
                   chunk, re.I | re.M)
    if pm:
        out["pe_stated"] = float(pm.group(1))
    return out


PEER_SECTION_RX = re.compile(r"comparison\s+(?:of\s+(?:key\s+)?accounting\s+ratios\s+)?with\s+(?:the\s+)?(?:listed\s+)?(?:industry\s+)?peers|"
                             r"peer\s+group\s+comparison|comparison\s+with\s+(?:listed\s+)?(?:industry\s+)?peer\s+group|"
                             r"(?:listed\s+)?industry\s+peers|peer\s+comparison", re.I)
PE_HEADER_RX = re.compile(r"p\s*/\s*e(?![a-z])|(?<![a-z])p\.?\s?e\.?\s*(?:ratio|\(x\)|\(times\)|multiple)|price\s*[/-]?\s*(?:to\s*)?earnings?|"
                          r"(?<![a-z/])pe(?![a-z/])", re.I)
PEER_COLS = [("face", r"face\s*value"), ("close", r"closing\s*(?:market\s*)?price|market\s*price|\bcmp\b|share\s*price"),
             ("revenue", r"revenue\s*from\s*operations|revenue(?!\s*cagr)"), ("income", r"total\s*income"),
             ("basic", r"basic"), ("diluted", r"diluted"), ("nav", r"\bnav\b|net\s*asset\s*value|book\s*value\s*per"),
             ("pe", PE_HEADER_RX.pattern), ("pb", r"p\s*/\s*b(?![a-z])|price\s*[/-]?\s*(?:to\s*)?book"),
             ("ev_ebitda", r"ev\s*/\s*ebitda"), ("ronw", r"ronw|return\s*on\s*(?:average\s*)?net\s*worth|\broe\b"),
             ("roce", r"\broce\b"), ("mcap", r"market\s*cap")]
SEBI_PEER_ORDER = ["face", "close", "revenue", "income", "basic", "diluted", "nav", "pe", "pb", "ev_ebitda", "ronw", "roce", "mcap"]
IND_PE_RX = re.compile(r"industry\s+(?:peer\s+group\s+)?p\s*/\s*e(?:\s+ratio)?|peer\s+group\s+p\s*/\s*e", re.I)


def _peer_lines(chunk: str) -> list[str]:
    raw = [" ".join(x.split()) for x in chunk.splitlines() if x.strip()]
    lines: list[str] = []
    for ln in raw:  # numbers that wrapped onto their own line belong to the row above
        if lines and re.fullmatch(r"(?:[\d,().\-–]+%?\s*)+", ln) and not re.search(r"[A-Za-z]", ln):
            lines[-1] += " " + ln
        else:
            lines.append(ln)
    return lines


def _pe_by_ratio(rows: list[tuple[str, list]]) -> tuple[int, int] | None:
    """(row length, column) of the value that equals price / EPS, using the SAME three columns in every peer row
    (two or more rows; a single row needs a 1% match). Finds the P/E column when the header cannot be mapped."""
    by_len: dict[int, list[list]] = {}
    for _name, vals in rows:
        by_len.setdefault(len(vals), []).append(vals)
    best = None
    for n, group in by_len.items():
        tol = 0.015 if len(group) >= 2 else 0.01
        common: set[tuple[int, int, int]] | None = None
        for vals in group:
            trip = set()
            for k, v in enumerate(vals):
                if v is None or not 1 <= v <= 400:
                    continue
                for i, c in enumerate(vals):
                    if i == k or c is None or c < 2 * v:  # a share price is well above its P/E for most listed peers
                        continue
                    for j, e in enumerate(vals):
                        if j in (i, k) or e is None or e <= 0.05:
                            continue
                        if abs(c / e - v) / v < tol:
                            trip.add((k, i, j))
            common = trip if common is None else common & trip
        if common:
            # price / P/E = EPS too, so each match comes as a pair (P/E, EPS); EPS comes before P/E in every RHP peer
            # table (SEBI ICDR format), so the later column of each pair is the P/E
            ks = {max(k, j) for k, _i, j in common}
            if len(ks) == 1 and (best is None or len(group) > best[2]):
                best = (n, ks.pop(), len(group))
    return (best[0], best[1]) if best else None


def industry_pe_summary(text: str) -> Valuation | None:
    """'Industry Peer Group P/E ratio: Highest 45.6, Lowest 20.1, Average 30.2' (a standard Basis for Offer Price item)."""
    for m in IND_PE_RX.finditer(text):
        win = text[m.end(): m.end() + 900]
        got = {}
        for key, rx in (("highest", r"highest"), ("lowest", r"lowest"), ("average", r"(?:industry\s+)?average|mean")):
            mm = re.search(r"(?:" + rx + r")[^\d\n]{0,60}?(\d{1,4}(?:\.\d+)?)", win, re.I)
            if mm:
                v = float(mm.group(1))
                if 0.5 <= v <= 500:
                    got[key] = v
        if "average" in got or ("highest" in got and "lowest" in got):
            return Valuation(peers=[Peer(name=f"Industry P/E ({k})", pe=v) for k, v in got.items()])
    return None


def _peers_in_window(lines: list[str], company: str) -> tuple[Valuation | None, str, str]:
    header_txt, start, pe_line = "", None, ""
    for i, ln in enumerate(lines[:40]):
        header_txt += " " + ln.lower()
        if PE_HEADER_RX.search(ln) and not re.search(r"\d{3,}", ln):
            start, pe_line = i + 1, ln.lower()
            while start < len(lines) and start <= i + 4 and not re.search(r"\d", lines[start]):
                header_txt += " " + lines[start].lower()  # header cells continuing on the next lines
                start += 1
            break
    own = re.sub(r"\b(limited|ltd|private|pvt)\b\.?", "", company.lower()).strip()
    rows = []
    for ln in lines[(start or 0): (start or 0) + 45]:
        if re.search(r"^(notes?|source|\*|#)\b", ln, re.I):
            break
        toks = ln.split(" ")
        nums: list[str] = []
        while toks and (_tok_value(toks[-1].rstrip("%"))[0]):
            nums.insert(0, toks.pop())
        name = " ".join(toks).strip(" *#:|")
        low = name.lower()
        if not name or len(nums) < 3 or "our company" in low or (own and own[:12] in low) or not re.search(r"[a-z]{3}", low):
            continue
        rows.append((name, [_tok_value(x.rstrip("%"))[1] for x in nums]))
    if not rows:
        return None, ("ROW_NOT_FOUND" if start else "HEADER_NOT_FOUND"), \
            "no peer rows under the header" if start else "no P/E column in the peer table header"

    choice = None
    if start:
        present = {k for k, rx in PEER_COLS if re.search(rx, header_txt)}
        if {"basic", "diluted"} & present:
            present.discard("eps")
        by_pos = [k for _, k in sorted((re.search(rx, header_txt).start(), k) for k, rx in PEER_COLS if k in present)]
        canon = [k for k in SEBI_PEER_ORDER if k in present]
        single_line = all(re.search(rx, pe_line) for k, rx in PEER_COLS if k in present)
        orders = (by_pos, canon) if single_line else (canon, by_pos)
        for order in orders:  # strongest test: P/E = price / EPS
            if {"pe", "close", "basic"} <= set(order):
                pe_i, c_i, b_i, n = order.index("pe"), order.index("close"), order.index("basic"), len(order)
                ok = [r for r in rows if len(r[1]) == n and r[1][pe_i] and r[1][c_i] and r[1][b_i] and r[1][b_i] > 0]
                if ok and all(abs(r[1][c_i] / r[1][b_i] / r[1][pe_i] - 1) < 0.15 for r in ok):
                    choice = (pe_i, n, "checked against price / EPS")
                    break
    if choice is None and start:
        def plausible(j: int, n: int) -> bool:
            vals = [r[1][j] for r in rows if len(r[1]) == n and r[1][j] is not None]
            return bool(vals) and all(1 <= v <= 500 for v in vals)
        for order, how in ((orders[0], "header order" if single_line else "SEBI column order"),
                           (orders[1], "SEBI column order" if single_line else "header order")):
            if "pe" in order and plausible(order.index("pe"), len(order)):
                choice = (order.index("pe"), len(order), how)
                break
    if choice is None:  # header columns could not be mapped (extra or unknown columns): find P/E as price / EPS
        hit = _pe_by_ratio(rows)
        if hit:
            choice = (hit[1], hit[0], "the column equal to price / EPS")
    if choice is None:
        return None, "HEADER_NOT_FOUND", "P/E column could not be matched to the rows" if start else "no P/E column in the header"
    pe_i, n, how = choice
    peers = [Peer(name=name, pe=vals[pe_i]) for name, vals in rows if len(vals) == n and vals[pe_i] and 0 < vals[pe_i] <= 500]
    if not peers:
        return None, "ROW_NOT_FOUND", "peer rows have a different number of columns than the header"
    return Valuation(peers=peers), "OK", f"{len(peers)} peers, P/E column by {how}"


def extract_peers(text: str, company: str, diag: Diag) -> Valuation | None:
    """Peer P/E table. Tries every 'comparison with listed industry peers' mention (the first is often a sentence in
    the risk factors or the table of contents), then the 'Industry Peer Group P/E' summary."""
    best_fail = ("SECTION_NOT_FOUND", "no 'comparison with listed industry peers' table")
    rank = {"SECTION_NOT_FOUND": 0, "HEADER_NOT_FOUND": 1, "ROW_NOT_FOUND": 2}
    for i, m in enumerate(PEER_SECTION_RX.finditer(text)):
        if i >= 25:
            break
        val, code, detail = _peers_in_window(_peer_lines(text[m.end(): m.end() + 7000]), company)
        if val:
            diag.ok("peers", detail)
            return val
        if rank.get(code, 0) >= rank.get(best_fail[0], 0):
            best_fail = (code, detail)
    summary = industry_pe_summary(text)
    if summary:
        diag.ok("peers", "from the 'Industry Peer Group P/E' summary (highest / lowest / average); no peer table read")
        return summary
    diag.bad("peers", *best_fail)
    return None


def parse_market_cap(text: str) -> float | None:
    m = re.search(r"(?:post[- ]issue\s+|post[- ]offer\s+)?market\s+capitali[sz]ation[^\n.]{0,160}?(?:upper\s+end|upper\s+band|cap\s+price|offer\s+price|"
                  r"higher\s+end)[^\n]{0,120}?(?:rs\.?|₹|inr)\s*([\d,]+(?:\.\d+)?)\s*(crores?|cr\.?|million|mn|lakhs?|lacs?)", text, re.I)
    if not m:
        return None
    v = auto_docs._num(m.group(1))
    return round(v * _unit(m.group(2)), 2) if v else None


# ------------------------------------------------------------------------------------------------ SEBI fallback
def parse_sebi_listing(page: str) -> list[dict[str, str]]:
    rows = []
    for m in re.finditer(r"<a[^>]+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", page, re.I | re.S):
        title = htmllib.unescape(re.sub(r"<[^>]+>", " ", m.group(2))).strip()
        url = htmllib.unescape(m.group(1))
        if re.search(r"\b(rhp|red\s+herring)\b", title, re.I) and "filings" in url:
            rows.append({"title": " ".join(title.split()), "url": url if url.startswith("http") else "https://www.sebi.gov.in" + url})
    return rows


def parse_sebi_filing_page(page: str) -> str | None:
    m = re.search(r"https?://www\.sebi\.gov\.in/sebi_data/attachdocs/[^\"'\s<>]+?\.pdf", htmllib.unescape(page), re.I)
    return m.group() if m else None


def _norm_company(name: str) -> str:
    n = re.sub(r"\(.*?\)", " ", name.lower())
    n = re.sub(r"\b(limited|ltd|private|pvt|the|rhp|red|herring|prospectus|india)\b|[^a-z0-9 ]", " ", n)
    return " ".join(n.split())


def match_company(company: str, rows: list[dict[str, str]], min_ratio: float = 0.82) -> dict[str, str] | None:
    target = _norm_company(company)
    best, score = None, 0.0
    for r in rows:
        s = difflib.SequenceMatcher(None, target, _norm_company(r["title"])).ratio()
        if s > score:
            best, score = r, s
    return best if score >= min_ratio else None


# ------------------------------------------------------------------------------------------------ anchors
def anchor_summary(book: AnchorBook | None, cap_price: float | None) -> dict[str, Any] | None:
    if book is None or not book.entries:
        return None
    total = sum(e.amount_cr for e in book.entries)
    by_cat: dict[str, float] = {}
    t1_mf = set()
    for e in book.entries:
        c = classify_anchor(e.name)
        by_cat[c.category.value] = by_cat.get(c.category.value, 0.0) + e.amount_cr
        if c.category == AnchorCategory.MF and c.tier == AnchorTier.T1:
            t1_mf.add(c.family)
    share = lambda *cats: round(sum(by_cat.get(k, 0.0) for k in cats) / total, 3)  # noqa: E731
    return {"anchors": len(book.entries), "total_cr": round(total, 2),
            "domestic_mf_share": share("MF"), "insurer_pension_share": share("INSURER", "PENSION"),
            "patient_core_share": share("MF", "INSURER", "PENSION", "SOVEREIGN"), "fpi_share": share("FPI"),
            "aif_body_corporate_share": share("AIF", "BODY_CORPORATE"), "tier1_mf_count": len(t1_mf),
            "anchor_price": book.anchor_price,
            "anchor_price_ratio": round(book.anchor_price / cap_price, 3) if book.anchor_price and cap_price else None}


def nse_anchor_row(detail: dict | None, price: float | None, anchor_shares: int | None = None) -> dict[str, Any] | None:
    """Aggregate anchor portion from NSE's subscription table when it lists an 'Anchor' row."""
    if anchor_shares and price:
        return {"anchor_shares": int(anchor_shares), "total_cr": round(anchor_shares * price / 1e7, 2), "roster": False}
    for r in ((detail or {}).get("activeCat") or {}).get("dataList") or []:
        if isinstance(r, dict) and re.search(r"anchor", str(r.get("category") or ""), re.I):
            shares = auto_docs._num(str(r.get("noOfShareOffered") or ""))
            if shares and price:
                return {"anchor_shares": int(shares), "total_cr": round(shares * price / 1e7, 2), "roster": False}
    return None


# ------------------------------------------------------------------------------------------------ ingestion
BLOCKING = ("At least one full year of restated results", "Revenue is positive in every year")
MCAP_CHECK = "Market cap / PAT close to price / EPS"


def rhp_candidates(ipo: Any) -> list[str]:
    links = auto_docs.classify_documents(getattr(ipo, "documents", []) or [], getattr(ipo, "rhp_url", None))
    out = [links["rhp"]] if links["rhp"] else []
    out += [t.format(sym=ipo.symbol) for t in NSE_RHP_ARCHIVE]
    return [u for i, u in enumerate(out) if u and auto_docs.allowed_url(u) and u not in out[:i]]


def _check(checks: list[dict], name: str, ok: bool | None, detail: str) -> None:
    if ok is not None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})


def _fetch_rhp(ipo: Any, client: Any, status: dict, force: bool, use_sebi: bool, diag: Diag,
               now: Any) -> tuple[str | None, dict[str, Any]]:
    """Try every RHP source in order; returns (text, info) and records each attempt."""
    attempts: list[dict[str, str]] = []
    prev = status.get("rhp") or {}
    for url in rhp_candidates(ipo):
        if prev.get("url") == url and prev.get("ok") and not force:
            return None, {"skipped": "already parsed", "url": url}
        data = client.get_bytes(url)
        if not data:
            attempts.append({"url": url, "result": getattr(client, "last_error", None) or "no file"})
            continue
        sub = Diag()
        text, info = read_document(data, sub)
        attempts.append({"url": url, "result": "ok" if text else sub.fields.get("document", "unreadable")})
        if text:
            diag.fields.update(sub.fields)
            diag.problems.extend(sub.problems)
            return text, {**info, "url": url, "via": "NSE", "attempts": attempts}
        diag.problems.extend(sub.problems)
        diag.fields["document"] = sub.fields.get("document", "BAD_PDF")
    if use_sebi and attempts:
        page = client.get_text(SEBI_RHP_LIST)
        hit = match_company(ipo.company, parse_sebi_listing(page or ""))
        if hit and auto_docs.allowed_url(hit["url"]):
            pdf_url = parse_sebi_filing_page(client.get_text(hit["url"]) or "")
            if pdf_url and auto_docs.allowed_url(pdf_url):
                if prev.get("url") == pdf_url and prev.get("ok") and not force:
                    return None, {"skipped": "already parsed", "url": pdf_url}
                data = client.get_bytes(pdf_url)
                sub = Diag()
                text, info = read_document(data, sub) if data else (None, {})
                attempts.append({"url": pdf_url, "result": "ok" if text else (getattr(client, "last_error", None) or
                                                                              sub.fields.get("document", "no file"))})
                if text:
                    diag.fields.update(sub.fields)
                    diag.problems.extend(sub.problems)
                    return text, {**info, "url": pdf_url, "via": "SEBI RoC list", "attempts": attempts}
                diag.problems.extend(sub.problems)
                if sub.fields.get("document"):
                    diag.fields["document"] = sub.fields["document"]
        else:
            attempts.append({"url": SEBI_RHP_LIST, "result": "company not found in SEBI's RHP list" if page else
                             (getattr(client, "last_error", None) or "SEBI list unavailable")})
    if attempts and diag.fields.get("document") in (None, "DOWNLOAD_FAILED"):
        # a real link that failed is a download problem; only guessed archive names failing means no RHP yet
        real = auto_docs.classify_documents(getattr(ipo, "documents", []) or [], getattr(ipo, "rhp_url", None))["rhp"]
        real_failed = any(a["url"] == real for a in attempts) or any("sebi_data" in a["url"] for a in attempts)
        code = "DOWNLOAD_FAILED" if real_failed else "NO_SOURCE"
        diag.bad("document", code, "; ".join(f"{a['url'].rsplit('/', 1)[-1][:40]}: {a['result']}" for a in attempts[-4:]))
    return None, {"attempts": attempts}


def ingest(ipo: Any, client: Any, detail: dict | None = None, force: bool = False,
           use_sebi: bool = True) -> dict[str, Any]:
    """Fetch, parse and save one IPO's public RHP / anchor data, field by field.

    Every field that passes its own checks is saved even when others fail (partial load). The reason for each
    failed field is stored in profile["auto"]["documents_status"]["rhp"] (fields / problems / reason), appended to
    data/logs/rhp_fetcher.log and shown on the dashboard. Returns {"saved", "status", "summary"}.
    """
    prof = profiles.load_profile(ipo.symbol)
    if (prof.get("rhp") or {}).get("source") == "manual" and not force:
        return {"saved": False, "skipped": "owner's own RHP data is in the profile"}
    status: dict[str, Any] = dict((prof.get("auto") or {}).get("documents_status") or {})
    now = lambda: datetime.now(IST).isoformat(timespec="seconds")  # noqa: E731
    cap = ipo.price_high or getattr(ipo, "issue_price", None)
    diag = Diag()
    found: dict[str, Any] = {}

    rhp_text, info = _fetch_rhp(ipo, client, status, force, use_sebi, diag, now)
    skipped = bool(info.get("skipped"))

    rhp_struct: dict[str, Any] = {}
    eps: dict[str, Any] = {}
    fin_table: list[dict] = []
    if rhp_text:
        how: list[str] = []
        rhp_struct = parse_issue_structure(rhp_text, cap, how)
        if rhp_struct.get("total_cr"):
            diag.ok("issue_structure", "; ".join(how))
        elif ipo.fresh_cr is not None and ipo.ofs_cr is not None and ipo.issue_size_cr:
            diag.ok("issue_structure", "from NSE's issue page (RHP cover amounts not found)")
        else:
            diag.bad("issue_structure", "SECTION_NOT_FOUND",
                     "no 'fresh issue / offer for sale ... aggregating up to' amounts on the RHP cover or NSE's page")
        eps = parse_eps_pe(rhp_text, cap)
        mcap = parse_market_cap(rhp_text)
        val = extract_peers(rhp_text, ipo.company, diag)
        if val:
            found["valuation"] = val
        fin = extract_financials(rhp_text, diag)
        if eps.get("eps_basic") is None and fin:  # fall back to the restated summary's Basic EPS row
            latest = max((k for k, y in fin["years"].items() if y.get("eps")), default=None)
            if latest is not None and isinstance(latest, int):
                eps.update(eps_basic=fin["years"][latest]["eps"], eps_year=f"FY{latest:02d}")
                if cap and eps["eps_basic"] > 0:
                    eps["pe_at_upper_band"] = round(cap / eps["eps_basic"], 2)
                diag.note("eps", "OK", "from the restated summary's Basic EPS row")
        if eps.get("eps_basic") is not None:
            diag.ok("eps")
        else:
            diag.bad("eps", "ROW_NOT_FOUND", "no Basic EPS in 'Basis for Offer Price' or the restated summary")
        if fin:
            issue_cr = rhp_struct.get("total_cr") or ipo.issue_size_cr
            factor = resolve_units(fin, eps.get("eps_basic"), cap, issue_cr, mcap, diag)
            if factor is not None:
                fundamentals, fin_table = build_fundamentals(fin, factor, diag)
                if fundamentals:
                    found["fundamentals"] = fundamentals
            else:
                _f, fin_table = build_fundamentals(fin, 1.0, Diag())
                fin_table = [{**t, "unit": "unknown (raw numbers)"} for t in fin_table]
        if mcap:
            found["post_issue_mcap_cr"] = mcap
            diag.ok("market_cap")
        else:
            diag.bad("market_cap", "SECTION_NOT_FOUND", "no 'market capitalisation at the upper end' sentence")

    # ---- anchors
    links = auto_docs.classify_documents(getattr(ipo, "documents", []) or [], None)
    anchor_url = links["anchor"]
    if anchor_url and (force or status.get("anchor", {}).get("url") != anchor_url):
        data = client.get_bytes(anchor_url)
        book, note = None, None
        if not data:
            note = getattr(client, "last_error", None) or "download failed"
        else:
            try:
                book = auto_docs.parse_anchor_allocation(auto_docs.pdf_text(data), cap)
                note = None if book else "no allottee rows matched shares x price"
            except Exception as exc:
                note = f"could not read: {type(exc).__name__}"
        status["anchor"] = {"url": anchor_url, "ok": book is not None, "entries": len(book.entries) if book else 0,
                            "note": note, "at": now()}
        if book:
            found["anchor"] = book
            diag.ok("anchor", f"{len(book.entries)} anchors")
        else:
            diag.bad("anchor", "ROW_NOT_FOUND" if data else "DOWNLOAD_FAILED", note or "")

    # ---- cross-checks on what was parsed in this run
    checks: list[dict] = []
    nse = {"fresh_cr": ipo.fresh_cr, "ofs_cr": ipo.ofs_cr, "total_cr": ipo.issue_size_cr}
    if nse["fresh_cr"] is not None and nse["ofs_cr"] is not None and nse["total_cr"]:
        _check(checks, "NSE fresh + OFS = issue size",
               abs(nse["fresh_cr"] + nse["ofs_cr"] - nse["total_cr"]) <= 0.02 * nse["total_cr"] + 0.01,
               f"{nse['fresh_cr']} + {nse['ofs_cr']} vs {nse['total_cr']}")
    if rhp_struct.get("total_cr") and nse["total_cr"]:
        _check(checks, "RHP cover matches NSE issue size",
               abs(rhp_struct["total_cr"] - nse["total_cr"]) <= 0.02 * nse["total_cr"] + 0.01,
               f"RHP {rhp_struct['total_cr']} vs NSE {nse['total_cr']} crore")
    if eps.get("pe_at_upper_band") and eps.get("pe_stated"):
        _check(checks, "P/E from EPS matches the RHP's stated P/E", abs(eps["pe_at_upper_band"] / eps["pe_stated"] - 1) <= 0.05,
               f"computed {eps['pe_at_upper_band']} vs stated {eps['pe_stated']}")
    fund_new = found.get("fundamentals")
    if fund_new is not None:
        _check(checks, BLOCKING[0], len(fund_new.years) >= 1, f"{len(fund_new.years)} year(s)")
        _check(checks, BLOCKING[1], all(y.revenue_cr > 0 for y in fund_new.years), "revenue of every year")
    mcap_bad: list[dict] = []
    if eps.get("pe_at_upper_band") and found.get("post_issue_mcap_cr") and fund_new is not None and fund_new.years[-1].pat_cr > 0:
        implied = found["post_issue_mcap_cr"] / fund_new.years[-1].pat_cr
        _check(checks, MCAP_CHECK, abs(implied / eps["pe_at_upper_band"] - 1) <= 0.35,
               f"{implied:.1f} vs {eps['pe_at_upper_band']:.1f} (the fresh issue's dilution explains small gaps)")
        mcap_bad = [c for c in checks if not c["ok"] and c["check"] == MCAP_CHECK]
        if mcap_bad:  # a mis-read market cap would distort the valuation pillar and can fire false vetoes
            found.pop("post_issue_mcap_cr", None)
            diag.bad("market_cap", "SANITY_REJECTED", mcap_bad[0]["detail"])
    failed = [c for c in checks if not c["ok"] and c["check"] in BLOCKING]
    if failed:
        found.pop("fundamentals", None)
        diag.bad("financials", "SANITY_REJECTED", ", ".join(c["check"] for c in failed))

    saved = False
    if found:
        profiles.save_rhp(ipo.symbol, ipo.company, found.get("fundamentals"), found.get("valuation"), found.get("anchor"),
                          "auto_parser", found.get("post_issue_mcap_cr"))
        saved = True

    # ---- document status with the exact reasons
    if not skipped and (rhp_text or info.get("attempts")):
        status["rhp"] = {"url": info.get("url"), "via": info.get("via"), "ok": any(c == "OK" for f, c in diag.fields.items() if f != "document"),
                         "fields": {f: c for f, c in diag.fields.items()}, "problems": diag.problems[-20:],
                         "parsed": sorted(f for f, c in diag.fields.items() if c == "OK" and f not in ("document", "anchor")),
                         "reason": diag.reason(), "note": diag.reason(), "attempts": info.get("attempts", [])[-6:],
                         "text": {k: info.get(k) for k in ("pages_read", "chars", "ocr", "bytes")}, "at": now()}
        log_attempt(ipo.symbol, {"at": now(), "url": info.get("url"), "reason": diag.reason(), "fields": diag.fields,
                                 "problems": diag.problems[-20:], "attempts": info.get("attempts", [])[-6:]})

    # ---- summary from the merged profile, so a later run never erases earlier results
    prof = profiles.load_profile(ipo.symbol)
    prev = prof.get("rhp_summary") or {}
    fund, val, book, _notes = profiles.engine_parts(prof)
    rhp_block = prof.get("rhp") or {}
    if rhp_struct.get("total_cr"):
        issue = {**{k: rhp_struct[k] for k in ("fresh_cr", "ofs_cr", "total_cr")}, "source": "RHP cover page"}
    elif (prev.get("issue") or {}).get("source") == "RHP cover page":
        issue = prev["issue"]
    else:
        issue = {**nse, "source": "NSE issue page"}
    if issue.get("fresh_cr") is not None and issue.get("total_cr"):
        issue["fresh_pct"] = round(100 * issue["fresh_cr"] / issue["total_cr"], 1)
    eps_now = eps if eps.get("eps_basic") is not None else {k: prev.get(k) for k in ("eps_basic", "eps_year", "pe_at_upper_band", "pe_stated")}
    if eps_now.get("eps_basic") and cap and eps_now["eps_basic"] > 0:
        eps_now["pe_at_upper_band"] = round(cap / eps_now["eps_basic"], 2)  # follows the current upper band
    peers = val.peers if val else []
    ran = bool(rhp_text or found)
    summary = {
        "issue": issue,
        "financials": [{"year": y.label, "revenue_cr": y.revenue_cr, "ebitda_cr": y.ebitda_cr, "pat_cr": y.pat_cr}
                       for y in fund.years] if fund else [],
        "financials_parsed": fin_table if ran else prev.get("financials_parsed", []),
        "eps_basic": eps_now.get("eps_basic"), "eps_year": eps_now.get("eps_year"),
        "pe_at_upper_band": eps_now.get("pe_at_upper_band"), "pe_stated": eps_now.get("pe_stated"),
        "peer_pe": [{"name": x.name, "pe": x.pe} for x in peers if x.pe],
        "peer_median_pe": round(median(x.pe for x in peers if x.pe), 2) if any(x.pe for x in peers) else None,
        "post_issue_mcap_cr": None if mcap_bad else rhp_block.get("post_issue_mcap_cr"),
        "anchor": anchor_summary(book, cap) or nse_anchor_row(detail, cap, getattr(ipo, "anchor_shares", None)),
        "checks": checks if ran else prev.get("checks", []),
        "fields": (status.get("rhp") or {}).get("fields", {}), "reason": (status.get("rhp") or {}).get("reason"),
        "sources": {k: v.get("url") for k, v in status.items() if isinstance(v, dict)},
        "engine_source": rhp_block.get("source"),
        "parsed_at": now() if ran else prev.get("parsed_at"),
    }
    if failed or mcap_bad:
        summary["not_used_because"] = [c["check"] for c in failed + mcap_bad]
    prof.update({"symbol": ipo.symbol.upper(), "company": prof.get("company") or ipo.company})
    prof.setdefault("auto", {})["documents_status"] = status
    has_content = summary["financials"] or summary["financials_parsed"] or summary["eps_basic"] or summary["peer_pe"] \
        or summary["anchor"] or issue.get("source") == "RHP cover page"
    if has_content:
        prof["rhp_summary"] = summary
    profiles._write(ipo.symbol, prof)  # the GMP firewall runs inside
    return {"saved": saved, "status": status, "summary": summary if has_content else prev}


def main(argv: list[str] | None = None) -> int:
    from ipo_engine import nse_live

    ap = argparse.ArgumentParser(description="Fetch and parse public RHP / anchor data into data/ipo_profiles/")
    ap.add_argument("--symbol", action="append", help="NSE symbol (repeatable); default: every open and upcoming IPO")
    ap.add_argument("--force", action="store_true", help="parse again even if the document was parsed before")
    ap.add_argument("--no-sebi", action="store_true", help="do not search SEBI's RoC list")
    args = ap.parse_args(argv)
    client = nse_live.NSEClient()
    live = nse_live.fetch_live(client, max_age_s=0)
    ipos = [nse_live.LiveIPO.from_dict(d) for d in live.get("ipos", [])]
    if args.symbol:
        want = {s.upper() for s in args.symbol}
        ipos = [i for i in ipos if i.symbol.upper() in want]
    if not ipos:
        print("No matching open or upcoming Mainboard IPOs on NSE right now.", live.get("errors") or "")
        return 1
    for ipo in ipos:
        res = ingest(ipo, client, force=args.force, use_sebi=not args.no_sebi)
        s = res.get("summary") or {}
        print(f"{ipo.symbol:12s} saved={res.get('saved')} {res.get('skipped', '')}")
        print("   issue:", s.get("issue"), "| EPS", s.get("eps_basic"), "| P/E", s.get("pe_at_upper_band"),
              "| peers median P/E", s.get("peer_median_pe"), "| anchor", (s.get("anchor") or {}).get("total_cr"))
        for c in s.get("checks", []):
            print(f"   {'ok ' if c['ok'] else 'FAIL'} {c['check']}: {c['detail']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
