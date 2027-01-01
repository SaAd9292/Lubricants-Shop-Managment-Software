"""Headless tests: editable opening-stock baseline + safe correction.

Covers the invariant stock_qty == opening_stock_qty + net movements, that
correcting opening shifts the running count by exactly the difference (never
clobbers it), the audit trail, and that the Product History / Stock reports stay
consistent with the corrected opening (the real bug Saad hit: a mistyped +1 that
should have been -1).
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lubripos.app_context import AppContext
from lubripos.config import Config
from lubripos.services.product_service import ProductService
from lubripos.services.purchase_service import PurchaseService
from lubripos.services.report_service import ReportService
from lubripos.services.sale_service import SaleService
from lubripos.services.supplier_service import SupplierService

PASS, FAIL = "\033[92mPASS\033[0m", "\033[91mFAIL\033[0m"
_r: list[bool] = []


def check(c, label):
    _r.append(bool(c))
    print(f"  {PASS if c else FAIL}  {label}")


def main() -> int:
    tmp = Path(tempfile.mkdtemp())
    cfg = Config(data_root=tmp); cfg.ensure_dirs()
    ctx = AppContext(config=cfg)
    db = ctx.db
    products = ProductService(db, ctx.audit)
    suppliers, purchases = SupplierService(db), PurchaseService(db)
    sales, rs = SaleService(db), ReportService(db)

    print("\n[opening] create sets opening = initial stock")
    pid = products.create({"name": "ZIC X7 5W-30", "stock_qty": 1,
                           "purchase_price_minor": 35000, "sale_price_minor": 50000})
    p = products.get(pid)
    check(p["opening_stock_qty"] == 1, "opening stored as the created stock (1)")

    print("\n[opening] Saad's scenario: +1 should have been -1, then 83 in, 78 out")
    sup = suppliers.create({"name": "Khan Traders"})
    purchases.create_purchase(supplier_id=sup, supplier_invoice_no="KT-1",
                              items=[{"product_id": pid, "qty": 83,
                                      "unit_cost_minor": 35000}])
    sales.create_sale(items=[{"product_id": pid, "qty": 78}],
                      cashier_id=1, cashier_name="Saad")
    check(products.get(pid)["stock_qty"] == 6, "current stock 1+83-78 = 6 (the wrong figure)")

    res = products.correct_opening_stock(pid, -1, "Opening stock mis-entry", user_id=1)
    p = products.get(pid)
    check(res["delta"] == -2, "correction delta is -2 (from +1 to -1)")
    check(p["opening_stock_qty"] == -1, "opening now -1")
    check(p["stock_qty"] == 4, "current stock shifted by -2 -> 4 (count corrected, not clobbered)")

    print("\n[opening] purchases & sales are untouched by the correction")
    hist = rs.product_history(pid, "2000-01-01", date.today().isoformat())
    types = [r["type"] for r in hist["rows"]]
    totals = {s["label"]: s["value"] for s in hist["summary"]}
    check(totals["Total in (qty)"] == 83 and totals["Total out (qty)"] == 78,
          "history still shows 83 in / 78 out")
    check("Adjustment" not in types,
          "correction is NOT a dated movement (no spurious adjustment row)")

    print("\n[opening] reports agree with the corrected opening")
    check(hist["rows"][0]["type"] == "Opening stock" and hist["rows"][0]["balance"] == -1,
          "Product History opening row matches the stored opening (-1)")
    check(hist["rows"][-1]["balance"] == 4 == products.get(pid)["stock_qty"],
          "history closes on the real current stock (4)")
    week_ago = (date.today() - timedelta(days=7)).isoformat()
    strow = next(r for r in rs.stock(date_from=week_ago,
                                     date_to=date.today().isoformat())["rows"]
                 if r["id"] == pid)
    check(strow["opening"] == -1 and strow["qty_in"] == 83
          and strow["qty_out"] == 78 and strow["closing"] == 4,
          "Stock Report: opening -1, in 83, out 78, closing 4")

    print("\n[opening] audit trail")
    logs = ctx.audit.list_logs(action="OPENING_CORRECTION")
    check(logs["total"] == 1, "one OPENING_CORRECTION audit entry")
    d = json.loads(logs["rows"][0]["details"])
    check(d["opening_from"] == 1 and d["opening_to"] == -1 and d["delta"] == -2
          and d["stock_from"] == 6 and d["stock_to"] == 4,
          "audit records opening & stock before/after + delta")
    check("mis-entry" in d["reason"].lower(), "audit records the reason")

    print("\n[opening] no-op + negative + invariant")
    before = products.get(pid)["stock_qty"]
    noop = products.correct_opening_stock(pid, -1, "again", user_id=1)
    check(noop["delta"] == 0 and products.get(pid)["stock_qty"] == before,
          "correcting to the same value is a no-op (no stock change)")
    check(ctx.audit.list_logs(action="OPENING_CORRECTION")["total"] == 1,
          "no-op writes no extra audit row")
    p = products.get(pid)
    # invariant: stock == opening + net movements (net = 83 - 78 = 5 here)
    check(p["stock_qty"] == p["opening_stock_qty"] + (83 - 78),
          "invariant holds: stock == opening + net movements")

    print("\n[opening] backfill: migration reconstructs opening for pre-column data")
    # Simulate an old DB: drop the stored opening, rerun the backfill migration.
    from lubripos.database.migrations import _migration_37_opening_stock
    db.execute("UPDATE products SET opening_stock_qty = 99999 WHERE id = ?", (pid,))
    # force the migration to re-run its backfill by clearing the column marker is
    # not possible (column exists), so call the backfill body's logic directly:
    db.execute("ALTER TABLE products RENAME COLUMN opening_stock_qty TO _os_tmp")
    _migration_37_opening_stock(db)          # re-adds the column + backfills
    back = products.get(pid)["opening_stock_qty"]
    check(back == -1, "backfill reconstructs opening (-1) from current stock minus movements")

    ctx.shutdown()
    total, passed = len(_r), sum(_r)
    print(f"\n==== {passed}/{total} checks passed ====")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
