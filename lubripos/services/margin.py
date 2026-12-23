"""Sales margin and returned amounts for a period.

The dashboard cards, the Profit Report and the Product History all quote these
figures, so they are computed here once and cannot drift apart. lo / hi are
inclusive timestamps ('YYYY-MM-DD[ HH:MM:SS]'); all money is in minor units.
"""
from __future__ import annotations

from ..database.connection import Database


def sales_margin(db: Database, lo: str, hi: str, *,
                 product_id: int | None = None) -> int:
    """Line totals less snapshot cost on completed sales, before whole-bill
    discounts and before returns."""
    only = " AND si.product_id = ?" if product_id is not None else ""
    return int(db.query_one(
        "SELECT COALESCE(SUM(si.line_total_minor - si.unit_cost_minor*si.qty),0) AS m "
        "FROM sale_items si JOIN sales s ON s.id = si.sale_id "
        "WHERE s.status='completed' AND s.sale_date BETWEEN ? AND ?" + only,
        (lo, hi) if product_id is None else (lo, hi, product_id))["m"])


def returned_totals(db: Database, lo: str, hi: str, *,
                    product_id: int | None = None) -> tuple[int, int]:
    """(revenue refunded, cost of the goods taken back) for returns dated in the
    period. The profit impact of a return is revenue - cost."""
    only = " AND sri.product_id = ?" if product_id is not None else ""
    r = db.query_one(
        "SELECT COALESCE(SUM(sri.line_total_minor),0) AS rev, "
        "COALESCE(SUM(sri.unit_cost_minor*sri.qty),0) AS cost "
        "FROM sale_return_items sri JOIN sale_returns sr ON sr.id = sri.return_id "
        "WHERE sr.return_date BETWEEN ? AND ?" + only,
        (lo, hi) if product_id is None else (lo, hi, product_id))
    return int(r["rev"]), int(r["cost"])
