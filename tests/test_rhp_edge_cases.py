"""RHP reader edge cases: reasons per field, units, header variants, standalone vs consolidated, partial load, OCR hook."""

from __future__ import annotations

import io
import json
import textwrap
from datetime import date
from pathlib import Path

import pytest

import rhp_fetcher as R
from ipo_engine import nse_live, profiles

FX = Path(__file__).parent / "fixtures"
RHP_TXT = (FX / "rhp_excerpt.txt").read_text()


def _pdf(text: str, blank: bool = False) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    if blank:  # a "scanned" page: drawing only, no text layer
        c.rect(50, 50, 400, 600)
        c.showPage()
        c.rect(60, 60, 300, 300)
    else:
        y = 800
        for raw in text.replace("₹", "Rs.").splitlines():
            for line in textwrap.wrap(raw, 100) or [""]:
                if y < 40:
                    c.showPage()
                    y = 800
                c.drawString(20, y, line)
                y -= 13
    c.save()
    return buf.getvalue()


class Client:
    def __init__(self, files=None, errors=None, pages=None):
        self.files, self.errors, self.pages, self.calls, self.last_error = files or {}, errors or {}, pages or {}, [], None

    def get_bytes(self, url):
        self.calls.append(url)
        self.last_error = self.errors.get(url)
        return self.files.get(url)

    def get_text(self, url):
        self.calls.append(url)
        return self.pages.get(url)


RHP_URL = "https://nsearchives.nseindia.com/content/ipo/RHP_UJINPHARMA.pdf"


def _ipo(**kw):
    base = dict(symbol="UJINPHARMA", company="Ujjain Pharma Limited", status="OPEN", open_date=date(2026, 12, 17),
                close_date=date(2026, 12, 19), price_low=190, price_high=200, lot_size=75, fresh_cr=250.0, ofs_cr=150.0,
                issue_size_cr=400.0, rhp_url=RHP_URL)
    base.update(kw)
    return nse_live.LiveIPO(**base)


@pytest.fixture(autouse=True)
def _tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, "PROFILE_DIR", tmp_path / "profiles")
    monkeypatch.setattr(R, "OCR_HOOK", None)


CONSOLIDATED_LAKH = """RESTATED STANDALONE SUMMARY STATEMENT OF PROFIT AND LOSS
(₹ in lakhs)
Particulars Six months ended September 30, 2026 FY 2025-26 FY 2024-25 FY 2023-24
Total Income 21,000.00 40,500.00 34,200.00 29,000.00
Profit/(loss) for the period 2,100.00 4,400.00 3,700.00 2,900.00

RESTATED CONSOLIDATED SUMMARY STATEMENT OF PROFIT AND LOSS
(Amount in ₹ lakh, unless otherwise stated)
Particulars Six months ended September 30, 2026 Fiscal 2026 Fiscal 2025 Fiscal 2024
Revenue from operations 20,500.00 40,050.20 34,201.00 29,000.00
EBITDA(1) 4,100.00 8,204.00 6,900.00 5,603.00
Restated profit / (loss) for the
period / year 2,240.00 4,483.00 3,712.00 2,961.00
Basic EPS (₹) 5.60 11.20 9.30 7.40
"""


# ------------------------------------------------------------------ table parsing
def test_consolidated_preferred_lakhs_stub_wrapped_label_footnote():
    d = R.Diag()
    fin = R.extract_financials(CONSOLIDATED_LAKH, d)
    assert fin["basis"] == "consolidated" and fin["unit"] == "lakh" and sorted(fin["years"]) == [24, 25, 26]
    assert fin["years"][26] == {"revenue": 40050.2, "pat": 4483.0, "ebitda": 8204.0, "eps": 11.2}  # stub column dropped
    f = R.resolve_units(fin, 11.2, 200, 400, 900, d)
    fu, table = R.build_fundamentals(fin, f, d)
    assert f == 0.01 and [(y.label, y.revenue_cr, y.pat_cr) for y in fu.years][-1] == ("FY26", 400.502, 44.83)
    assert d.fields == {"financials": "OK"}


def test_standalone_only_and_total_income_header():
    only = CONSOLIDATED_LAKH.split("RESTATED CONSOLIDATED")[0]
    d = R.Diag()
    fin = R.extract_financials(only, d)
    assert fin["basis"] == "standalone" and fin["years"][26]["revenue"] == 40500.0 and fin["years"][26]["pat"] == 4400.0
    assert any("Total income" in p["detail"] for p in d.problems)


@pytest.mark.parametrize("unit_line, factor", [("(₹ in lakhs)", 0.01), ("(₹ in million)", 0.1), ("(Rs. in Crores)", 1.0),
                                               ("(Amount in ₹ lakh, unless otherwise stated)", 0.01), ("(in ₹ crore)", 1.0),
                                               ("(₹ in lacs)", 0.01), ("All amounts in ₹ million", 0.1)])
def test_unit_statements(unit_line, factor):
    assert R.unit_factor(f"Particulars\n{unit_line}\nRevenue")[0] == factor


@pytest.mark.parametrize("header, years", [
    ("Particulars Fiscal 2026 Fiscal 2025 Fiscal 2024", [26, 25, 24]),
    ("Particulars FY 2025-26 FY 2024-25 FY 2023-24", [26, 25, 24]),
    ("Particulars FY26 FY25 FY24", [26, 25, 24]),
    ("Particulars March 31, 2026 March 31, 2025 March 31, 2024", [26, 25, 24]),
    ("Particulars 31.03.2026 31.03.2025", [26, 25]),
    ("Particulars Nine months ended December 31, 2025 Fiscal 2025 Fiscal 2024 Fiscal 2023", ["stub", 25, 24, 23]),
])
def test_column_headers(header, years):
    assert R.column_labels(header) == years


def test_loss_years_in_brackets_and_unbracketed_loss_rows():
    t = """RESTATED CONSOLIDATED FINANCIAL INFORMATION
(₹ in million)
Particulars March 31, 2026 March 31, 2025 March 31, 2024
Revenue from operations 1,250.5 980.0 640.2
Restated loss for the year (120.4) (210.0) (305.9)
"""
    for text in (t, t.replace("(120.4) (210.0) (305.9)", "120.4 210.0 305.9")):
        fin = R.extract_financials(text, R.Diag())
        assert [fin["years"][k]["pat"] for k in (26, 25, 24)] == [-120.4, -210.0, -305.9]


def test_nil_cells_keep_columns_aligned():
    t = """RESTATED CONSOLIDATED FINANCIAL INFORMATION
(₹ in crore)
Particulars Fiscal 2026 Fiscal 2025 Fiscal 2024
Revenue from operations 405.0 342.0 290.0
EBITDA 82.0 - 56.0
Restated profit for the year 44.8 37.1 29.6
"""
    fin = R.extract_financials(t, R.Diag())
    assert fin["years"][25]["ebitda"] is None and fin["years"][24]["ebitda"] == 56.0


def test_unit_inferred_from_eps_and_issue_size_when_not_stated():
    t = CONSOLIDATED_LAKH.split("RESTATED CONSOLIDATED")[1].replace("(Amount in ₹ lakh, unless otherwise stated)\n", "")
    d = R.Diag()
    fin = R.extract_financials("RESTATED CONSOLIDATED" + t, d)
    assert fin["unit_factor"] is None
    assert R.resolve_units(fin, 11.2, 200, 400, None, d) == 0.01
    assert any(p["code"] == "UNIT_INFERRED" for p in d.problems)


def test_unit_unknown_when_nothing_settles_it():
    t = "RESTATED CONSOLIDATED FINANCIAL INFORMATION\nParticulars Fiscal 2026 Fiscal 2025\nRevenue from operations 4,050 3,420\nRestated profit for the year 448 371\n"
    d = R.Diag()
    fin = R.extract_financials(t, d)
    assert R.resolve_units(fin, None, 200, None, None, d) is None and d.fields["financials"] == "UNIT_UNKNOWN"


def test_mislabelled_unit_is_corrected_by_pe_cross_check():
    d = R.Diag()
    fin = R.extract_financials(CONSOLIDATED_LAKH.replace("(Amount in ₹ lakh, unless otherwise stated)", "(₹ in crore)"), d)
    assert R.resolve_units(fin, 11.2, 200, 400, 900, d) == 0.01
    assert d.problems[-1]["code"] == "UNIT_CORRECTED"


def test_scrr_minimum_offer_rule():
    assert R.scrr_plausible(400, 800) and not R.scrr_plausible(400, 8000) and not R.scrr_plausible(400, 80_000)
    assert R.scrr_plausible(500, 3500) and R.scrr_plausible(3000, 30_000) and not R.scrr_plausible(900, 500)


def test_peer_table_single_line_header_checked_against_price_over_eps():
    t = """Comparison with listed industry peers
Name of the company Face value Closing price Total income Basic EPS Diluted EPS NAV P/E RoNW (%)
Our Company 10 NA 412.0 11.2 11.2 61.4 [●] 18.2
Alpha Forgings Limited 2 1,328.2 1,845.0 42.3 42.1 280.5 31.4 15.1
Beta Gears Limited 10 634.9 987.0 25.6 25.6 190.2 24.8 13.4
"""
    d = R.Diag()
    v = R.extract_peers(t, "Ujjain Pharma Limited", d)
    assert [(p.name, p.pe) for p in v.peers] == [("Alpha Forgings Limited", 31.4), ("Beta Gears Limited", 24.8)]
    assert "price / EPS" in d.problems[-1]["detail"]


def test_peer_numbers_wrapped_onto_next_line():
    t = """Comparison with listed industry peers
Name Face value Total income Basic Diluted NAV P/E RoNW
Alpha Forgings Limited
2 1,845.0 42.3 42.1 280.5 31.4 15.1
"""
    v = R.extract_peers(t, "X Limited", R.Diag())
    assert v.peers[0].pe == 31.4


def test_peer_header_without_pe_is_reported():
    d = R.Diag()
    assert R.extract_peers("Comparison with listed industry peers\nName Face value EPS NAV\nA Ltd 1 2 3\n", "X", d) is None
    assert d.fields["peers"] == "HEADER_NOT_FOUND"


# ------------------------------------------------------------------ documents: reasons recorded per IPO
def test_download_failure_reason_is_kept_and_shown():
    c = Client(errors={RHP_URL: "HTTP 403"})
    res = R.ingest(_ipo(), c, use_sebi=False)
    st = res["status"]["rhp"]
    assert st["fields"]["document"] == "DOWNLOAD_FAILED" and "HTTP 403" in st["reason"]
    assert st["attempts"][0] == {"url": RHP_URL, "result": "HTTP 403"}
    log = (profiles.PROFILE_DIR.parent / "logs" / "rhp_fetcher.log").read_text().splitlines()
    assert json.loads(log[-1])["symbol"] == "UJINPHARMA" and "DOWNLOAD_FAILED" in log[-1]


def test_web_page_instead_of_pdf():
    c = Client({RHP_URL: b"<!DOCTYPE html><html><body>Access denied</body></html>"})
    st = R.ingest(_ipo(), c, use_sebi=False)["status"]["rhp"]
    assert st["fields"]["document"] == "NOT_A_PDF" and "web page" in st["reason"]


def test_scanned_pdf_without_text_and_ocr_hook(monkeypatch):
    pytest.importorskip("pypdf")
    scanned = _pdf("", blank=True)
    st = R.ingest(_ipo(), Client({RHP_URL: scanned}), use_sebi=False)["status"]["rhp"]
    assert st["fields"]["document"] == "SCANNED_NO_TEXT" and "OCR" in st["reason"]
    # with an OCR engine plugged in, the same file is read
    monkeypatch.setattr(R, "OCR_HOOK", lambda pdf, pages: RHP_TXT)
    res = R.ingest(_ipo(), Client({RHP_URL: scanned}), use_sebi=False, force=True)
    st2 = res["status"]["rhp"]
    assert st2["fields"]["document"] == "OK" and st2["text"]["ocr"] is True and res["summary"]["eps_basic"] == 11.2
    assert any(p["code"] == "OCR_USED" for p in st2["problems"])


def test_partial_load_keeps_good_fields():
    pytest.importorskip("pypdf")
    no_profit = "\n".join(ln for ln in RHP_TXT.splitlines() if not ln.startswith("Restated profit"))
    res = R.ingest(_ipo(), Client({RHP_URL: _pdf(no_profit)}), use_sebi=False)
    st, s = res["status"]["rhp"], res["summary"]
    assert st["fields"]["peers"] == "OK" and st["fields"]["eps"] == "OK" and st["fields"]["financials"] == "ROW_NOT_FOUND"
    assert res["saved"] and s["peer_median_pe"] and s["eps_basic"] == 11.2 and s["financials"] == []
    assert [r["revenue_cr"] for r in s["financials_parsed"]] == pytest.approx([290.0, 342.01, 405.02])  # shown, not scored
    prof = profiles.load_profile("UJINPHARMA")
    assert "valuation" in prof["rhp"] and "fundamentals" not in prof["rhp"]
    assert st["reason"].startswith("Partly read") and "Financials: row not found" in st["reason"]


def test_full_read_has_every_field_ok():
    pytest.importorskip("pypdf")
    res = R.ingest(_ipo(), Client({RHP_URL: _pdf(RHP_TXT)}), use_sebi=False)
    f = res["status"]["rhp"]["fields"]
    assert {k: f[k] for k in ("document", "issue_structure", "financials", "eps", "peers", "market_cap")} == \
        {k: "OK" for k in ("document", "issue_structure", "financials", "eps", "peers", "market_cap")}
    assert res["status"]["rhp"]["reason"] == "Read."


def test_no_source_anywhere():
    c = Client(pages={R.SEBI_RHP_LIST: "<html>no matching filings</html>"})
    st = R.ingest(_ipo(rhp_url=None), c)["status"]["rhp"]
    assert st["fields"]["document"] == "NO_SOURCE" and st["reason"].startswith("Not read")
    assert any("SEBI" in a["result"] or a["url"] == R.SEBI_RHP_LIST for a in st["attempts"])


def test_page_shows_reasons_and_tooltip():
    import app
    html = (app.WEB_DIR / "index.html").read_text(encoding="utf-8")
    for s in ("function rhpTooltip", "function rhpShort", "RHP not read:", "Partly read:", "rhp_fetcher.log", "SCANNED_NO_TEXT",
              "UNIT_UNKNOWN", "Hover an IPO's RHP line for the exact reason"):
        assert s in html
