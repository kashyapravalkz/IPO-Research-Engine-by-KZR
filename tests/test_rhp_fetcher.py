"""rhp_fetcher: zero-manual-entry RHP / anchor ingestion and automatic use by the live board."""

from __future__ import annotations

import io
from datetime import date, datetime
from pathlib import Path

import pytest

import rhp_fetcher
from ipo_engine import live_board, nse_live, profiles
from ipo_engine.models import IST, AnchorBook, AnchorEntry

FX = Path(__file__).parent / "fixtures"
RHP_TXT = (FX / "rhp_excerpt.txt").read_text()
ANCHOR_TXT = (FX / "anchor_allocation.txt").read_text()


def _pdf(text: str) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    y = 800
    import textwrap
    for raw in text.replace("₹", "Rs.").splitlines():
        for line in textwrap.wrap(raw, 100) or [""]:  # long lines wrap, as on a real RHP page
            if y < 40:
                c.showPage()
                y = 800
            c.drawString(20, y, line)
            y -= 13
    c.save()
    return buf.getvalue()


class Client:
    def __init__(self, files=None, pages=None):
        self.files, self.pages, self.calls = files or {}, pages or {}, []

    def get_bytes(self, url):
        self.calls.append(url)
        return self.files.get(url)

    def get_text(self, url):
        self.calls.append(url)
        return self.pages.get(url)


def _ipo(**kw):
    base = dict(symbol="LALBABA", company="Lalbaba Engineering Limited", status="UPCOMING", open_date=date(2026, 12, 23),
                close_date=date(2026, 12, 26), price_low=190, price_high=200, lot_size=75, fresh_cr=250.0, ofs_cr=150.0,
                issue_size_cr=400.0)
    base.update(kw)
    return nse_live.LiveIPO(**base)


@pytest.fixture(autouse=True)
def _tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, "PROFILE_DIR", tmp_path)


# ------------------------------------------------------------------ parsers
def test_issue_structure_from_cover_page():
    assert rhp_fetcher.parse_issue_structure(RHP_TXT) == {"fresh_cr": 250.0, "ofs_cr": 150.0, "total_cr": 400.0}
    ofs_only = "Offer for Sale of up to 8,64,18,887 Equity Shares aggregating up to ₹ 3,672.80 crore by the Promoter"
    assert rhp_fetcher.parse_issue_structure(ofs_only) == {"fresh_cr": 0.0, "ofs_cr": 3672.8, "total_cr": 3672.8}
    mn = "Fresh Issue of up to 10,00,000 Equity Shares aggregating up to ₹ 1,500.00 million"
    assert rhp_fetcher.parse_issue_structure(mn)["fresh_cr"] == 150.0


def test_eps_and_pe():
    r = rhp_fetcher.parse_eps_pe(RHP_TXT, 200.0)
    assert (r["eps_basic"], r["eps_year"], r["pe_at_upper_band"], r["pe_stated"]) == (11.2, "FY26", 17.86, 17.86)


def test_sebi_listing_and_match():
    page = """<table><tr><td>Dec 16, 2026</td><td><a href="https://www.sebi.gov.in/filings/public-issues/dec-2026/lalbaba-engineering-limited-rhp_105511.html"
              title="x">Lalbaba Engineering Limited - RHP</a></td></tr>
              <tr><td>Dec 15, 2026</td><td><a href="/filings/public-issues/dec-2026/other-co-ltd-rhp_105500.html">Other Co Ltd - RHP</a></td></tr>
              <tr><td><a href="/filings/public-issues/dec-2026/lalbaba-drhp_1.html">Lalbaba Engineering Limited - DRHP addendum</a></td></tr></table>"""
    rows = rhp_fetcher.parse_sebi_listing(page)
    assert len(rows) == 2 and rows[1]["url"].startswith("https://www.sebi.gov.in/filings/")
    assert rhp_fetcher.match_company("Lalbaba Engineering Ltd", rows)["url"].endswith("_105511.html")
    assert rhp_fetcher.match_company("Totally Different Foods Limited", rows) is None
    filing = '<iframe src="../../../web/?file=https://www.sebi.gov.in/sebi_data/attachdocs/dec-2026/1765900000000.pdf"></iframe>'
    assert rhp_fetcher.parse_sebi_filing_page(filing) == "https://www.sebi.gov.in/sebi_data/attachdocs/dec-2026/1765900000000.pdf"


def test_anchor_summary():
    book = AnchorBook(anchor_price=200, entries=[AnchorEntry(name="SBI Mutual Fund - SBI Small Cap Fund", amount_cr=20),
                                                 AnchorEntry(name="HDFC Mutual Fund - HDFC Mid Cap Fund", amount_cr=15),
                                                 AnchorEntry(name="Life Insurance Corporation of India", amount_cr=10),
                                                 AnchorEntry(name="Goldman Sachs (Singapore) Pte - ODI", amount_cr=15)])
    s = rhp_fetcher.anchor_summary(book, 200)
    assert s["anchors"] == 4 and s["total_cr"] == 60 and s["domestic_mf_share"] == pytest.approx(35 / 60, abs=1e-3)
    assert s["insurer_pension_share"] == pytest.approx(10 / 60, abs=1e-3) and s["tier1_mf_count"] == 2 and s["anchor_price_ratio"] == 1.0


def test_nse_anchor_row_is_read():
    import copy, json
    d = json.loads((FX / "nse_detail_matangi.json").read_text())
    d = copy.deepcopy(d)
    d["activeCat"]["dataList"].insert(1, {"srNo": "", "category": "Anchor Investors", "noOfShareOffered": "2183092", "noOfTotalMeant": "1"})
    ipo = nse_live.parse_detail(d, nse_live.LiveIPO(symbol="M", company="M", status="OPEN"))
    assert ipo.anchor_shares == 2183092 and ipo.qib_x == 86.9  # the anchor row does not replace the QIB row
    assert rhp_fetcher.nse_anchor_row(None, 172, ipo.anchor_shares)["total_cr"] == pytest.approx(37.55, abs=0.01)


# ------------------------------------------------------------------ ingestion
def test_ingest_from_nse_rhp_and_anchor_links():
    pytest.importorskip("pypdf")
    rhp, anc = "https://nsearchives.nseindia.com/content/ipo/RHP_LALBABA.pdf", "https://nsearchives.nseindia.com/content/ipo/Anchor_LALBABA.pdf"
    c = Client({rhp: _pdf(RHP_TXT), anc: _pdf(ANCHOR_TXT)})
    ipo = _ipo(rhp_url=rhp, documents=[{"title": "Anchor Allocation", "url": anc}])
    res = rhp_fetcher.ingest(ipo, c)
    s = res["summary"]
    assert res["saved"] and s["issue"] == {"fresh_cr": 250.0, "ofs_cr": 150.0, "total_cr": 400.0, "source": "RHP cover page", "fresh_pct": 62.5}
    assert [y["year"] for y in s["financials"]] == ["FY24", "FY25", "FY26"] and s["financials"][-1]["pat_cr"] == pytest.approx(44.83)
    assert s["eps_basic"] == 11.2 and s["pe_at_upper_band"] == 17.86 and s["peer_median_pe"] == pytest.approx(28.1)
    assert s["anchor"]["anchors"] == 4 and s["post_issue_mcap_cr"] == 900.0 and all(ch["ok"] for ch in s["checks"])
    prof = profiles.load_profile("LALBABA")
    assert prof["rhp"]["source"] == "auto_parser" and prof["rhp_summary"]["eps_basic"] == 11.2
    # a second run parses nothing again and keeps the summary
    n = len(c.calls)
    again = rhp_fetcher.ingest(ipo, c)
    assert len(c.calls) == n and again["summary"]["financials"] and profiles.load_profile("LALBABA")["rhp_summary"]["anchor"]


def test_ingest_falls_back_to_sebi_list():
    pytest.importorskip("pypdf")
    filing = "https://www.sebi.gov.in/filings/public-issues/dec-2026/lalbaba-engineering-limited-rhp_105511.html"
    pdf = "https://www.sebi.gov.in/sebi_data/attachdocs/dec-2026/1765900000000.pdf"
    c = Client(files={pdf: _pdf(RHP_TXT)},
               pages={rhp_fetcher.SEBI_RHP_LIST: f'<a href="{filing}">Lalbaba Engineering Limited - RHP</a>',
                      filing: f'<embed src="{pdf}">'})
    res = rhp_fetcher.ingest(_ipo(), c)
    assert res["saved"] and res["status"]["rhp"]["via"] == "SEBI RoC list" and res["summary"]["eps_basic"] == 11.2
    assert c.calls[:2] == [t.format(sym="LALBABA") for t in rhp_fetcher.NSE_RHP_ARCHIVE]  # NSE archive tried first


def test_bad_financials_are_not_used(monkeypatch):
    pytest.importorskip("pypdf")
    broken = RHP_TXT.replace("Revenue from operations 4,050.20 3,420.10 2,900.00", "Revenue from operations 4,050.20 3,420.10 -2,900.00")
    rhp = "https://nsearchives.nseindia.com/content/ipo/RHP_LALBABA.pdf"
    res = rhp_fetcher.ingest(_ipo(rhp_url=rhp), Client({rhp: _pdf(broken)}))
    assert "fundamentals" not in (profiles.load_profile("LALBABA").get("rhp") or {})
    assert res["summary"]["financials"] == [] and res["summary"]["peer_pe"]  # peers still saved


def test_only_exchange_and_sebi_hosts_are_fetched():
    c = Client()
    rhp_fetcher.ingest(_ipo(rhp_url="https://www.investorgain.com/rhp.pdf",
                            documents=[{"title": "Anchor Allocation", "url": "https://grey.example/anchor.pdf"}]), c)
    assert all(any(h in u for h in ("nseindia.com", "sebi.gov.in")) for u in c.calls)


# ------------------------------------------------------------------ live board uses the saved profile on its own
def test_live_board_loads_saved_profile_automatically():
    pytest.importorskip("pypdf")
    rhp = "https://nsearchives.nseindia.com/content/ipo/RHP_LALBABA.pdf"
    rhp_fetcher.ingest(_ipo(rhp_url=rhp), Client({rhp: _pdf(RHP_TXT)}))
    up = _ipo()
    ev = live_board.evaluate_live(up, {"india_vix": 13.0}, 0.7, datetime(2026, 12, 21, 10, 0, tzinfo=IST))  # no profile passed
    r = ev.row
    assert r["mode"] == "FULL" and r["profile"]["has_fundamentals"] and r["profile"]["has_valuation"]
    assert r["stage1"]["intrinsic_quality_score"] is not None and r["estimate"]["basis"] == "RHP_QUALITY"
    assert r["rhp_summary"]["eps_basic"] == 11.2 and r["estimate"]["components"]["quality_shift_pct"] != 0
    # once bids arrive the estimate uses both bids and the RHP quality
    opened = _ipo(status="OPEN", open_date=date(2026, 12, 21), close_date=date(2026, 12, 23), qib_x=0.4, nii_x=2.5, retail_x=1.8,
                  total_x=1.5, subscription_as_of=datetime(2026, 12, 22, 15, 0, tzinfo=IST))
    ev2 = live_board.evaluate_live(opened, {}, 0.7, datetime(2026, 12, 22, 15, 0, tzinfo=IST))
    assert ev2.row["estimate"]["basis"] == "EARLY_BIDS" and ev2.row["estimate"]["components"]["quality_shift_pct"] != 0


def test_inconsistent_market_cap_is_not_used():
    pytest.importorskip("pypdf")
    bad = RHP_TXT.replace("₹ 900.00 crore", "₹ 2,000.00 crore")  # 2000 / 44.83 = 44.6x vs 200 / 11.20 = 17.9x
    rhp = "https://nsearchives.nseindia.com/content/ipo/RHP_LALBABA.pdf"
    res = rhp_fetcher.ingest(_ipo(rhp_url=rhp), Client({rhp: _pdf(bad)}))
    assert "post_issue_mcap_cr" not in profiles.load_profile("LALBABA")["rhp"]
    assert "Market cap / PAT close to price / EPS" in res["summary"]["not_used_because"]
