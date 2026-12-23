"""Headless tests for suppliers + purchases (no Qt).

Focus: supplier CRUD, atomic stock-in, total correctness, last-cost update,
transaction rollback on a bad line, and history retrieval.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lubripos.config import Config
from lubripos.core.exceptions import NotFoundError, ValidationError
from lubripos.database.connection import Database
from lubripos.database.db import init_database
from lubripos.services.product_service import ProductService
from lubripos.services.purchase_service import PurchaseService
from lubripos.services.supplier_service import SupplierService

PASS, FAIL = "\033[92mPASS\033[0m", "\033[91mFAIL\033[0m"
_results: list[bool] = []


def check(cond: bool, label: str) -> None:
    _results.append(bool(cond))
    print(f"  {PASS if cond else FAIL}  {label}")


def make_db(tmp: Path) -> Database:
    cfg = Config(data_root=tmp)
    cfg.ensure_dirs()
    db = Database(cfg.db_path)
    init_database(db)
    return db


def run(db: Database) -> None:
    suppliers = SupplierService(db)
    products = ProductService(db)
    purchases = PurchaseService(db)

    print("\n[suppliers] CRUD + search + soft delete")
    sid = suppliers.create({"name": "Khan Traders", "phone": "0300-1234567",
                            "address": "Karkhano Market", "notes": "GST registered"})
    check(suppliers.get(sid)["name"] == "Khan Traders", "create + get")
    suppliers.create({"name": "Peshawar Oil Co", "phone": "091-555000"})
    suppliers.update(sid, {"phone": "0301-0000000"})
    check(suppliers.get(sid)["phone"] == "0301-0000000", "update persists")
    check(suppliers.list_suppliers(search="Khan")["total"] == 1, "search by name")
    suppliers.set_active(sid, False)
    check(suppliers.list_suppliers()["total"] == 1, "soft-deleted supplier hidden")
    check(suppliers.list_suppliers(only_active=False)["total"] == 2, "shown when inactive included")
    suppliers.set_active(sid, True)
    try:
        suppliers.create({"name": "   "}); check(False, "empty name should raise")
    except ValidationError:
        check(True, "empty supplier name rejected")

    print("\n[purchases] atomic stock-in + total + last-cost")
    p1 = products.create({"name": "ZIC X7 4L", "sale_price_minor": 300000,
                          "purchase_price_minor": 250000, "stock_qty": 10, "min_stock_level": 3})
    p2 = products.create({"name": "Shell HX7 4L", "sale_price_minor": 270000,
                          "purchase_price_minor": 220000, "stock_qty": 5, "min_stock_level": 2})
    pur_id = purchases.create_purchase(
        supplier_id=sid,
        items=[
            {"product_id": p1, "qty": 12, "unit_cost_minor": 260000},
            {"product_id": p2, "qty": 8, "unit_cost_minor": 225000},
        ],
        supplier_invoice_no="BILL-001",
    )
    check(products.get(p1)["stock_qty"] == 22, "product 1 stock increased 10 -> 22")
    check(products.get(p2)["stock_qty"] == 13, "product 2 stock increased 5 -> 13")
    check(products.get(p1)["purchase_price_minor"] == 260000, "last-cost updates product price")
    head = purchases.get_purchase(pur_id)
    expected_total = 12 * 260000 + 8 * 225000
    check(head["total_minor"] == expected_total, "purchase total = sum of line totals")
    check(len(head["items"]) == 2, "two line items recorded")

    print("\n[purchases] transaction rollback on bad line")
    stock_before = products.get(p1)["stock_qty"]
    count_before = purchases.list_purchases()["total"]
    try:
        purchases.create_purchase(
            supplier_id=sid,
            items=[
                {"product_id": p1, "qty": 5, "unit_cost_minor": 260000},
                {"product_id": 999999, "qty": 1, "unit_cost_minor": 100},  # bad
            ],
        )
        check(False, "purchase with missing product should raise")
    except NotFoundError:
        check(True, "missing product raises NotFoundError")
    check(products.get(p1)["stock_qty"] == stock_before, "stock unchanged after rollback")
    check(purchases.list_purchases()["total"] == count_before, "no purchase row created on rollback")

    print("\n[purchases] validation + history")
    try:
        purchases.create_purchase(supplier_id=sid, items=[])
        check(False, "empty purchase should raise")
    except ValidationError:
        check(True, "empty purchase rejected")
    try:
        purchases.create_purchase(supplier_id=sid,
                                  items=[{"product_id": p1, "qty": 0, "unit_cost_minor": 1}])
        check(False, "zero qty should raise")
    except ValidationError:
        check(True, "zero quantity rejected")
    hist = purchases.list_purchases(supplier_id=sid)
    check(hist["total"] == 1 and hist["rows"][0]["supplier_name"] == "Khan Traders",
          "history lists purchase with supplier name")
    check(hist["rows"][0]["line_count"] == 2 and hist["rows"][0]["total_qty"] == 20,
          "history shows line count and total qty")

    print("\n[future-date guard] entry rejected")
    from datetime import date as _date, timedelta as _td
    _fut = (_date.today() + _td(days=100)).isoformat()
    try:
        purchases.create_purchase(supplier_id=sid, purchase_date=_fut,
            items=[{"product_id": p1, "qty": 1, "unit_cost_minor": 1000}])
        check(False, "future purchase date should raise")
    except ValidationError:
        check(True, "create_purchase rejects a future date")
    try:
        purchases.create_purchase_return(supplier_id=sid, return_date=_fut,
            items=[{"product_id": p1, "qty": 1, "unit_cost_minor": 1000}])
        check(False, "future purchase-return date should raise")
    except ValidationError:
        check(True, "create_purchase_return rejects a future date")

    _run_line_edit_tests(db, suppliers, products, purchases)


def _run_line_edit_tests(db, suppliers, products, purchases) -> None:
    """update_purchase_lines: the real 'wrong product on a sold bill' fix plus the
    qty/total, payable and supplier-return guards."""
    from datetime import date as _date
    from lubripos.services.report_service import ReportService
    from lubripos.services.sale_service import SaleService
    reports = ReportService(db)
    sales = SaleService(db)
    today = _date.today().isoformat()

    def product_audit_count() -> int:
        return db.query_one(
            "SELECT COUNT(*) AS n FROM audit_logs WHERE entity_type='product' "
            "AND action IN ('ADJUST_STOCK','UPDATE')")["n"]

    print("\n[line edit] wrong product on a bill whose stock was already sold")
    sid = suppliers.create({"name": "ZIC M Peshawar"})
    # the real item (cost deliberately different from the bill line, to prove the
    # edit does NOT overwrite a product's live cost)
    x7 = products.create({"name": "ZIC X7 5W-30 3L", "sale_price_minor": 1100000,
                          "purchase_price_minor": 950000, "stock_qty": 0})
    shell = products.create({"name": "SHELL HX7 5W-30 3L", "sale_price_minor": 1100000,
                             "purchase_price_minor": 980000, "stock_qty": 0})
    # booked wrong: 4 Shell at 9547.25, on credit (nothing paid)
    pid = purchases.create_purchase(
        supplier_id=sid, supplier_invoice_no="9713", purchase_date="2026-08-25 00:00:00",
        items=[{"product_id": shell, "qty": 4, "unit_cost_minor": 954725}],
        amount_paid_minor=0)
    check(products.get(shell)["stock_qty"] == 4, "phantom Shell booked (+4)")
    # the 4 real pieces were sold AS X7 before the bill was booked -> X7 negative
    sales.create_sale(items=[{"product_id": x7, "qty": 4}], cashier_id=None,
                      cashier_name="t", mark_paid_in_full=True,
                      allow_negative_stock=True, sale_date="2026-08-26 00:00:00")
    check(products.get(x7)["stock_qty"] == -4, "X7 oversold (-4) before fix")

    total_before = purchases.get_purchase(pid)["total_minor"]
    paid_before = purchases.get_purchase(pid)["amount_paid_minor"]
    x7_cost_before = products.get(x7)["purchase_price_minor"]
    audits_before = product_audit_count()
    sales_total_before = db.query_one("SELECT COUNT(*) AS n FROM sales")["n"]

    preview = purchases.preview_line_edit(pid, [{"product_id": x7, "qty": 4}])
    check({m["product_id"]: (m["stock_from"], m["stock_to"]) for m in preview}
          == {x7: (-4, 0), shell: (4, 0)}, "preview shows both stock changes")
    check(products.get(shell)["stock_qty"] == 4, "preview writes nothing")

    # THE FIX: re-point the single line Shell -> X7, same qty and cost
    purchases.update_purchase_lines(
        pid, supplier_id=sid, supplier_invoice_no="9713",
        purchase_date="2026-08-25 00:00:00", amount_paid_minor=0,
        items=[{"product_id": x7, "qty": 4, "unit_cost_minor": 954725}])

    check(products.get(shell)["stock_qty"] == 0, "Shell corrected 4 -> 0")
    check(products.get(x7)["stock_qty"] == 0, "X7 corrected -4 -> 0")
    head = purchases.get_purchase(pid)
    check(len(head["items"]) == 1 and head["items"][0]["product_id"] == x7,
          "line now points at X7")
    import json
    log_row = json.loads(db.query_one(
        "SELECT details FROM audit_logs WHERE action='EDIT_PURCHASE' AND entity_id=? "
        "ORDER BY id DESC LIMIT 1", (pid,))["details"])
    check((log_row["before"]["lines"][0]["product_id"],
           log_row["after"]["lines"][0]["product_id"]) == (shell, x7)
          and log_row["before"]["lines"][0]["unit_cost_minor"] == 954725,
          "audit log keeps the old and new lines")
    check(head["total_minor"] == total_before, "bill total unchanged by the swap")
    check(head["amount_paid_minor"] == paid_before, "amount paid unchanged (supplier balance safe)")
    check(products.get(x7)["purchase_price_minor"] == x7_cost_before,
          "X7 live cost NOT overwritten by the old bill")
    check(product_audit_count() == audits_before,
          "no product ADJUST_STOCK/UPDATE row written (no double-count)")
    check(db.query_one("SELECT COUNT(*) AS n FROM sales")["n"] == sales_total_before,
          "the sales on the bill were not touched")
    # the derived stock ledger now attributes the +4 to X7 exactly once, and to
    # Shell not at all
    x7_purch = [m for m in reports.product_history(x7, "2026-01-01", today)["rows"]
                if m["type"] == "Purchase"]
    shell_purch = [m for m in reports.product_history(shell, "2026-01-01", today)["rows"]
                   if m["type"] == "Purchase"]
    check(len(x7_purch) == 1 and x7_purch[0]["qty_in"] == 4,
          "product history shows the purchase on X7 once (no duplicate)")
    check(len(shell_purch) == 0, "product history shows no purchase on Shell")

    print("\n[line edit] qty change moves net stock + recomputes total")
    a = products.create({"name": "EditQty Oil", "purchase_price_minor": 10000,
                         "stock_qty": 0})
    pid2 = purchases.create_purchase(
        supplier_id=sid, items=[{"product_id": a, "qty": 2, "unit_cost_minor": 10000}],
        amount_paid_minor=None)   # paid in full
    purchases.update_purchase_lines(
        pid2, supplier_id=sid,
        items=[{"product_id": a, "qty": 5, "unit_cost_minor": 10000}],
        amount_paid_minor=5 * 10000)
    check(products.get(a)["stock_qty"] == 5, "qty 2 -> 5 moves stock by +3")
    check(purchases.get_purchase(pid2)["total_minor"] == 5 * 10000, "total recomputed")

    print("\n[line edit] guards")
    try:
        purchases.update_purchase_lines(
            pid2, supplier_id=sid,
            items=[{"product_id": a, "qty": 1, "unit_cost_minor": 10000}],
            amount_paid_minor=999999)
        check(False, "amount paid above total should raise")
    except ValidationError:
        check(True, "amount paid above the new total rejected")

    b = products.create({"name": "ReturnGuard Oil", "purchase_price_minor": 10000,
                         "stock_qty": 0})
    pid3 = purchases.create_purchase(
        supplier_id=sid, items=[{"product_id": b, "qty": 10, "unit_cost_minor": 10000}],
        amount_paid_minor=None)
    purchases.create_purchase_return(
        supplier_id=sid, purchase_id=pid3,
        items=[{"product_id": b, "qty": 4, "unit_cost_minor": 10000}])
    check(products.get(b)["stock_qty"] == 6, "stock after 10 in, 4 returned = 6")
    try:
        purchases.update_purchase_lines(
            pid3, supplier_id=sid,
            items=[{"product_id": b, "qty": 2, "unit_cost_minor": 10000}])
        check(False, "reducing below returned qty should raise")
    except ValidationError:
        check(True, "cannot reduce a line below what was already returned")
    # reducing to exactly the remaining is allowed
    purchases.update_purchase_lines(
        pid3, supplier_id=sid,
        items=[{"product_id": b, "qty": 6, "unit_cost_minor": 10000}])
    check(products.get(b)["stock_qty"] == 2, "qty 10 -> 6 (−4) after a 4 return = 2")

    print("\n[line edit] pieces already sold can be taken off; stock goes below zero")
    c = products.create({"name": "SoldGuard Oil", "purchase_price_minor": 10000,
                         "sale_price_minor": 12000, "stock_qty": 0})
    other = products.create({"name": "Other Oil", "purchase_price_minor": 10000,
                             "sale_price_minor": 12000, "stock_qty": 5})
    pid4 = purchases.create_purchase(
        supplier_id=sid, purchase_date="2026-09-01 00:00:00",
        items=[{"product_id": c, "qty": 10, "unit_cost_minor": 10000}])
    sale = sales.create_sale(
        items=[{"product_id": c, "qty": 8}, {"product_id": other, "qty": 1}],
        cashier_id=None, cashier_name="t", mark_paid_in_full=True,
        sale_date="2026-09-02 00:00:00")

    def cut_to(qty):
        purchases.update_purchase_lines(
            pid4, supplier_id=sid,
            items=[{"product_id": c, "qty": qty, "unit_cost_minor": 10000}])

    cut_to(5)
    check(products.get(c)["stock_qty"] == -3
          and purchases.get_purchase(pid4)["items"][0]["qty"] == 5,
          "10 -> 5 with 8 sold saves and leaves stock at -3")
    line = next(i for i in sales.get_sale(sale["id"])["items"] if i["product_id"] == c)
    sales.create_return(sale["id"], [{"sale_item_id": line["id"], "qty": 3}])
    check(products.get(other)["stock_qty"] == 4
          and sales.get_sale(sale["id"])["status"] == "completed",
          "reversing one product leaves the rest of the bill alone")
    check(products.get(c)["stock_qty"] == 0, "the return brings stock back to 0")
    sales.create_sale(items=[{"product_id": c, "qty": 9}], cashier_id=None,
                      cashier_name="t", mark_paid_in_full=True, allow_negative_stock=True)
    cut_to(7)
    check(products.get(c)["stock_qty"] == -7, "raising a negative product works too")

    print("\n[line edit] an edited rate drives what the supplier is owed, not prices")
    from lubripos.services.payable_service import PayableService
    pay = PayableService(db)
    sup2 = suppliers.create({"name": "Rate Supplier"})
    m = products.create({"name": "Markup Oil", "purchase_price_minor": 10000,
                         "sale_price_minor": 12000, "markup_bps": 2000, "stock_qty": 0})

    def owed():
        ledger = pay.supplier_ledger(sup2)
        return (ledger["balance"], ledger["entries"][-1]["balance"],
                next(r["balance_owed"] for r in suppliers.list_suppliers(
                    search="Rate Supplier")["rows"]),
                next(r["balance"] for r in pay.list_payables()["rows"]
                     if r["name"] == "Rate Supplier"))

    def prices():
        row = products.get(m)
        return (row["purchase_price_minor"], row["sale_price_minor"], db.query_one(
            "SELECT COUNT(*) AS n FROM product_price_history WHERE product_id=?",
            (m,))["n"])

    pid5 = purchases.create_purchase(
        supplier_id=sup2, amount_paid_minor=50000,
        items=[{"product_id": m, "qty": 10, "unit_cost_minor": 20000}])
    check(prices()[:2] == (20000, 24000), "a NEW purchase sets the product's prices")
    check(owed() == (150000,) * 4, "ledger, Suppliers list and Payables agree at first")
    before_edit = prices()
    for rate in (23000, 17000):
        purchases.update_purchase_lines(
            pid5, supplier_id=sup2, amount_paid_minor=50000,
            items=[{"product_id": m, "qty": 10, "unit_cost_minor": rate}])
        check(owed() == (10 * rate - 50000,) * 4,
              f"rate {rate}: ledger, Suppliers list and Payables all follow the edit")
    check(prices() == before_edit, "EDITING leaves cost, sale price and history alone")


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        db = make_db(Path(tmp))
        run(db)
        db.close()
    passed = sum(_results)
    print(f"\n==== {passed}/{len(_results)} checks passed ====")
    return 0 if passed == len(_results) else 1


if __name__ == "__main__":
    sys.exit(main())
