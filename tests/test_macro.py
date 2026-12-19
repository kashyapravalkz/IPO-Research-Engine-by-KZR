"""The Nifty one-week change must never be read from a date, and bad market values must not reach the UI or the engine."""

from __future__ import annotations

import pytest

from ipo_engine import listing_gain as lg, live_board, nse_live
from ipo_engine.models import IST


def test_reported_bug_date_field_is_not_divided():
    # NSE sent the date in oneWeekAgo; 25,728.55 / 11 - 1 = +233,795.9%, exactly what the dashboard showed
    m = nse_live.parse_indices({"data": [{"index": "NIFTY 50", "last": "25,728.55", "oneWeekAgo": "11-Dec-2026"}]})
    assert m["nifty_close"] == 25728.55 and m["nifty_5d_ret_pct"] is None


def test_value_field_is_used_when_present():
    m = nse_live.parse_indices({"data": [{"index": "NIFTY 50", "last": 25728.55, "oneWeekAgo": "11-Dec-2026", "oneWeekAgoVal": "25,510.20"}]})
    assert m["nifty_5d_ret_pct"] == pytest.approx(0.856, abs=1e-3)


@pytest.mark.parametrize("prior", [0.0, 0.5, 11, 2026, 999999, "", None, "n/a"])
def test_near_zero_or_garbled_prior_is_rejected(prior):
    m = nse_live.parse_indices({"data": [{"index": "NIFTY 50", "last": 25728.55, "oneWeekAgo": prior},
                                         {"index": "NIFTY MIDCAP 150", "last": 22000, "oneMonthAgo": prior}]})
    assert m["nifty_5d_ret_pct"] is None and m["midcap150_20d_ret_pct"] is None


def test_num_strict():
    assert nse_live.num_strict("25,728.55") == 25728.55 and nse_live.num_strict(12) == 12.0
    for bad in ("11-Dec-2026", "2026-12-11", "11/12/2026", "18 Dec 2026", "abc", None, True):
        assert nse_live.num_strict(bad) is None


def test_clean_macro_drops_out_of_range_values():
    m = nse_live.clean_macro({"nifty_5d_ret_pct": 233795.9, "india_vix": 13.1, "midcap150_20d_ret_pct": -80, "nifty_close": 25728.55})
    assert m["nifty_5d_ret_pct"] is None and m["midcap150_20d_ret_pct"] is None and m["india_vix"] == 13.1
    assert set(m["dropped"]) == {"nifty_5d_ret_pct", "midcap150_20d_ret_pct"}


def test_regime_multiplier_ignores_absurd_inputs():
    assert lg.macro_multiplier(13.0, 233795.9, 0.7) == lg.macro_multiplier(13.0, None, 0.7)
    assert lg.macro_multiplier(None, 233795.9, None) is None


def test_live_board_and_engine_never_see_the_bad_value():
    from test_live import _matangi
    from datetime import datetime
    ev = live_board.evaluate_live(_matangi(), {"nifty_5d_ret_pct": 233795.9, "india_vix": 13.0}, 0.7,
                                  datetime(2026, 12, 5, 10, 0, tzinfo=IST))
    assert ev.inp.macro.nifty_5d_ret_pct is None and ev.inp.macro.india_vix == 13.0


def test_fallback_to_daily_index_close_file():
    from datetime import date

    class C:
        def __init__(self):
            self.urls = []

        def get_text(self, url):
            self.urls.append(url)
            if "ind_close_all_11122026" in url:
                return ("Index Name,Index Date,Open Index Value,High Index Value,Low Index Value,Closing Index Value\n"
                        "Nifty 50,11-12-2026,25400.1,25600.2,25350.0,25510.20\nNifty Bank,11-12-2026,1,1,1,58000\n")
            return None

    c = C()
    assert nse_live.nifty_close_sessions_ago(c, date(2026, 12, 18), 5) == 25510.20
    assert "ind_close_all_11122026" in c.urls[0]
