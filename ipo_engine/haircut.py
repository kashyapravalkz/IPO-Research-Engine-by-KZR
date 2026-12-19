"""Day-3 visibility haircut shared by the backtester and the local web app."""

from __future__ import annotations

from .models import Route

# Share of the ex-anchor bid book by category, used to re-derive a haircut total.
ROUTE_BOOK_WEIGHTS: dict[Route, tuple[float, float, float]] = {
    Route.REG_6_1: (20 / 70, 15 / 70, 35 / 70),  # QIB 50% (60% of it anchor), NII 15%, retail 35%
    Route.REG_6_2: (30 / 55, 15 / 55, 10 / 55),  # QIB 75% (60% of it anchor), NII 15%, retail 10%
}


def apply_visibility_haircut(qib: float, nii: float | None, bnii: float | None, snii: float | None,
                             retail: float | None, total: float, h: float, route: Route) -> dict[str, float | None]:
    """Scale FINAL QIB/NII by h; re-derive total from the route's bid-book weights. Retail is unchanged."""
    hq = qib * h
    hn = None if nii is None else nii * h
    hb = None if bnii is None else bnii * h
    hs = None if snii is None else snii * h
    nii_eff = nii if nii is not None else (
        (2 / 3) * bnii + (1 / 3) * snii if bnii is not None and snii is not None else (bnii if bnii is not None else snii)
    )
    wq, wn, wr = ROUTE_BOOK_WEIGHTS[route]
    if nii_eff is not None and retail is not None:
        den = wq * qib + wn * nii_eff + wr * retail
        num = wq * qib * h + wn * nii_eff * h + wr * retail
        ht = total * num / den if den > 0 else total * h
    else:
        ht = total * h
    return {"qib_x": hq, "nii_x": hn, "bnii_x": hb, "snii_x": hs, "retail_x": retail, "total_x": ht}
