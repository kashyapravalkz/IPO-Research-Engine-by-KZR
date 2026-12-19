"""Issue-structure and peer P/E patterns added in v2.5, so fewer IPOs stop at "partly read".

The two warnings this targets were "issue structure: section not found" and "Peer P/E: table header not recognised".
Texts below follow the SEBI ICDR cover page and "Basis for Offer Price" layouts as pypdf extracts them."""

from __future__ import annotations

import pytest

import rhp_fetcher as R
from ipo_engine import profiles
from test_rhp_fetcher import Client, _ipo, _pdf, RHP_TXT


@pytest.fixture(autouse=True)
def _tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, "PROFILE_DIR", tmp_path)


# ------------------------------------------------------------------ issue structure (cover page)

BACKTICK_COVER = """INITIAL PUBLIC OFFER OF UP TO [●] EQUITY SHARES OF FACE VALUE OF ` 10 EACH ("EQUITY SHARES") OF UJJAIN PHARMA
LIMITED ("COMPANY") FOR CASH AT A PRICE OF ` [●] PER EQUITY SHARE (INCLUDING A SHARE PREMIUM OF ` [●] PER EQUITY SHARE)
AGGREGATING UP TO ` [●] MILLION ("OFFER") COMPRISING A FRESH ISSUE OF UP TO [●] EQUITY SHARES OF FACE VALUE OF ` 10 EACH
AGGREGATING UP TO ` 2,500.00 MILLION BY OUR COMPANY ("FRESH ISSUE") AND AN OFFER FOR SALE OF UP TO 7,500,000 EQUITY SHARES OF
FACE VALUE OF Rs. 10 EACH AGGREGATING UP TO ` [●] MILLION ("OFFERED SHARES") BY THE SELLING SHAREHOLDERS."""


@pytest.mark.parametrize("text, cap, expect", [
    # rupee sign printed as a backtick; OFS amount printed as [●] -> shares x upper band (7.5m x 200 = 150 cr)
    (BACKTICK_COVER, 200.0, {"fresh_cr": 250.0, "ofs_cr": 150.0, "total_cr": 400.0}),
    # "Rs." with a period (the old pattern stopped at the period)
    ("comprising a Fresh Issue of up to 52,63,157 Equity Shares aggregating up to Rs. 200.00 crore and an Offer for Sale of up to "
     "26,31,578 Equity Shares aggregating up to Rs. 100.00 crore", 380.0, {"fresh_cr": 200.0, "ofs_cr": 100.0, "total_cr": 300.0}),
    # INR, uppercase, and an offer that is entirely an offer for sale
    ("THE OFFER IS ENTIRELY AN OFFER FOR SALE OF UP TO 8,64,18,887 EQUITY SHARES AGGREGATING UP TO INR 3,672.80 CRORE BY THE "
     "PROMOTER SELLING SHAREHOLDER", 425.0, {"fresh_cr": 0.0, "ofs_cr": 3672.8, "total_cr": 3672.8}),
    # a long clause (over 160 characters between "fresh issue of" and the amount) and lakh units, no currency word
    ("The Offer comprises a fresh issue of up to 1,10,00,000 equity shares of face value of 5 each of our Company for cash at a price "
     "of [●] per Equity Share (including a share premium of [●] per Equity Share) to be decided by our Company in consultation with "
     "the BRLMs aggregating up to 12,000.00 lakhs. The Offer does not include an offer for sale.", 100.0,
     {"fresh_cr": 120.0, "ofs_cr": 0.0, "total_cr": 120.0}),
    # both amounts printed as [●]: worked out from the share counts
    ("A FRESH ISSUE OF 1,00,00,000 EQUITY SHARES AGGREGATING UP TO ₹[●] MILLION AND AN OFFER FOR SALE OF 50,00,000 EQUITY SHARES "
     "AGGREGATING UP TO ₹[●] MILLION", 250.0, {"fresh_cr": 250.0, "ofs_cr": 125.0, "total_cr": 375.0}),
])
def test_cover_page_variants(text, cap, expect):
    notes: list[str] = []
    assert R.parse_issue_structure(text, cap, notes) == expect
    assert notes


def test_cover_page_amounts_without_a_price_stay_unknown():
    out = R.parse_issue_structure("A FRESH ISSUE OF 1,00,00,000 EQUITY SHARES AGGREGATING UP TO ₹[●] MILLION", None)
    assert out["fresh_cr"] is None and out["total_cr"] is None  # no guessing without the price band


def test_old_fixture_still_reads_the_same():
    assert R.parse_issue_structure(RHP_TXT) == {"fresh_cr": 250.0, "ofs_cr": 150.0, "total_cr": 400.0}


def test_issue_structure_falls_back_to_nse_when_the_cover_has_no_amounts():
    pytest.importorskip("pypdf")
    rhp = "https://nsearchives.nseindia.com/content/ipo/RHP_LALBABA.pdf"
    no_cover = "\n".join(ln for ln in RHP_TXT.splitlines() if "aggregating" not in ln.lower())
    res = R.ingest(_ipo(rhp_url=rhp), Client({rhp: _pdf(no_cover)}))
    fields = res["status"]["rhp"]["fields"]
    assert fields["issue_structure"] == "OK" and res["summary"]["issue"]["source"] == "NSE issue page"
    assert res["summary"]["issue"]["total_cr"] == 400.0


# ------------------------------------------------------------------ peer P/E table

RISK_FIRST = """RISK FACTORS
Our EBITDA margin is lower than that of our listed industry peers, and we compete with them for raw materials.
TABLE OF CONTENTS
Comparison with listed industry peers ......................... 112
"""


def _table(pe_header: str, extra_header: str = "EV/EBITDA (x)") -> str:
    return f"""BASIS FOR OFFER PRICE
Comparison of accounting ratios with listed industry peers
Name of the
company
Face value
(₹ per share)
Closing price on
December 10, 2026 (₹)
Revenue from
operations (₹ million)
EPS (₹)
Basic
Diluted
NAV (₹ per share)
{pe_header}
{extra_header}
RoNW (%)
Ujjain Pharma Limited 10 NA 4,050.2 11.20 11.20 61.40 NA NA 18.20
Alpha Drugs Limited 2 1,328.20 18,450.1 42.30 42.10 280.50 31.40 19.2 15.10
Beta Labs Limited 10 634.90 9,870.0 25.60 25.60 190.20 24.80 14.1 13.40
Notes: closing prices from NSE.
"""


@pytest.mark.parametrize("pe_header", ["P/E (x)", "P/E Ratio", "P / E", "PE", "Price Earnings Ratio", "Price to Earnings (x)",
                                       "P/E (times)", "Price/Earnings Ratio"])
def test_peer_pe_header_variants(pe_header):
    d = R.Diag()
    v = R.extract_peers(RISK_FIRST + _table(pe_header), "Ujjain Pharma Limited", d)
    assert v is not None, d.problems
    assert [(p.name, p.pe) for p in v.peers] == [("Alpha Drugs Limited", 31.4), ("Beta Labs Limited", 24.8)]
    assert d.problems[-1]["code"] == "OK"


def test_unknown_extra_column_found_by_price_over_eps():
    d = R.Diag()
    v = R.extract_peers(_table("P/E (x)", "Revenue CAGR FY24-26 (%)"), "Ujjain Pharma Limited", d)
    assert [p.pe for p in v.peers] == [31.4, 24.8] and "price / EPS" in d.problems[-1]["detail"]


def test_first_mention_in_risk_factors_is_skipped():
    """v2.4 read only the first 'listed industry peers' mention, often a sentence in the risk factors."""
    d = R.Diag()
    assert R.extract_peers(RISK_FIRST + _table("P/E (x)"), "Ujjain Pharma Limited", d) is not None


def test_industry_pe_summary_is_used_when_no_table_is_readable():
    text = RISK_FIRST + """BASIS FOR OFFER PRICE
(c) Industry Peer Group P/E ratio
Particulars P/E Ratio Name of the company
Highest 45.60 Alpha Drugs Limited
Lowest 20.10 Gamma Pharma Limited
Industry Average 30.20
"""
    d = R.Diag()
    v = R.extract_peers(text, "Ujjain Pharma Limited", d)
    assert sorted(p.pe for p in v.peers) == [20.1, 30.2, 45.6]
    assert "Industry Peer Group P/E" in d.problems[-1]["detail"]


def test_missing_table_still_reports_a_reason():
    d = R.Diag()
    assert R.extract_peers("BASIS FOR OFFER PRICE\nThere are no listed companies in India comparable to our Company.", "X Ltd", d) is None
    assert d.problems[-1]["code"] == "SECTION_NOT_FOUND"
    d = R.Diag()
    assert R.extract_peers(RISK_FIRST, "X Ltd", d) is None
    assert d.problems[-1]["code"] in ("HEADER_NOT_FOUND", "ROW_NOT_FOUND")


def test_a_lone_ratio_is_not_mistaken_for_pe():
    """price / EPS = P/E also means price / P/E = EPS; the later column of the pair is the P/E (SEBI order)."""
    rows = [("Alpha Drugs Limited", [2, 1328.20, 18450.1, 42.30, 42.10, 280.50, 31.40, 19.2, 15.10]),
            ("Beta Labs Limited", [10, 634.90, 9870.0, 25.60, 25.60, 190.20, 24.80, 14.1, 13.40])]
    assert R._pe_by_ratio(rows) == (9, 6)
    assert R._pe_by_ratio([("Solo Ltd", [10, 500.0, 25.0, 20.0])]) == (4, 3)
    assert R._pe_by_ratio([("Odd Ltd", [10, 51.0, 7.0, 3.3])]) is None  # nothing divides cleanly
