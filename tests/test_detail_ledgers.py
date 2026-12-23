"""Headless tests for the itemised detail ledgers (customer sales statement and
supplier purchase statement).

These are the NEW per-line statements (every bill broken into its products),
distinct from the money/balance ledgers (debt_ledger / supplier_ledger). The
invariant that matters: each bill's own subtotal − bill discount + tax == its
total, so a printed statement reconciles against the real bill.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lubripos.app_context import AppContext
from lubripos.config import Config
from lubripos.controllers.customer_controller import CustomerController
from lubripos.controllers.payable_controller import PayableController
from lubripos.services.customer_service import CustomerService
from lubripos.services.payable_service import PayableService
from lubripos.services.product_service import ProductService
from lubripos.services.purchase_service import PurchaseService
from lubripos.services.sale_service import SaleService
from lubripos.services.supplier_service import SupplierService

PASS, FAIL = "\033[92mPASS\033[0m", "\033[91mFAIL\033[0m"
_r: list[bool] = []


def check(c, label):
    _r.append(bool(c))
    print(f"  {PASS if c else FAIL}  {label}")


def main() -> int:
    cfg = Config(data_root=Path(tempfile.mkdtemp())); cfg.ensure_dirs()
    ctx = AppContext(config=cfg)
    ps = ProductService(ctx.db)
    ss = SaleService(ctx.db, ctx.audit)
    cs = CustomerService(ctx.db, ctx.audit)
    sup_s = SupplierService(ctx.db, ctx.audit)
    pur = PurchaseService(ctx.db, ctx.audit)

    # products with plenty of stock so back-dated sales don't go negative
    oil = ps.create({"name": "Engine Oil 5W-30", "sale_price_minor": 100000,
                     "purchase_price_minor": 70000, "stock_qty": 1000})
    flt = ps.create({"name": "Oil Filter", "sale_price_minor": 30000,
                     "purchase_price_minor": 18000, "stock_qty": 1000})

    cust = cs.create({"name": "Workshop Ali", "phone": "0300-1112223"})

    # --- customer sales: one UDHAAR bill (Mar 10) with a per-line discount AND a
    #     whole-bill discount, one CASH bill (Mar 20), one bill OUTSIDE the range
    #     (Feb 15) to prove the date filter. ---
    s_credit = ss.create_sale(
        items=[{"product_id": oil, "qty": 2, "unit_price_minor": 100000,
                "discount_minor": 5000},                 # line discount Rs 50
               {"product_id": flt, "qty": 1, "unit_price_minor": 30000}],
        cashier_id=1, cashier_name="C", customer_id=cust, customer_name="Workshop Ali",
        payment_method="Debt", discount_minor=2500,      # bill discount Rs 25
        sale_date="2026-03-10 11:00:00", allow_negative_stock=True)
    s_cash = ss.create_sale(
        items=[{"product_id": flt, "qty": 3, "unit_price_minor": 30000}],
        cashier_id=1, cashier_name="C", customer_id=cust, customer_name="Workshop Ali",
        payment_method="cash", mark_paid_in_full=True,
        sale_date="2026-03-20 12:00:00", allow_negative_stock=True)
    ss.create_sale(
        items=[{"product_id": oil, "qty": 1, "unit_price_minor": 100000}],
        cashier_id=1, cashier_name="C", customer_id=cust, customer_name="Workshop Ali",
        payment_method="cash", mark_paid_in_full=True,
        sale_date="2026-02-15 10:00:00", allow_negative_stock=True)

    print("\n[sales ledger] all dates lists every completed bill, cash + credit")
    led = cs.sales_detail_ledger(cust)
    check(led["sale_count"] == 3, f"3 bills listed (got {led['sale_count']})")
    methods = {s["id"]: s["method_label"] for s in led["sales"]}
    check(methods[s_credit["id"]] == "Udhaar", "credit bill tagged 'Udhaar'")
    check(methods[s_cash["id"]] == "Cash", "cash bill tagged as its method, not Udhaar")
    check(all("items" in s and s["items"] for s in led["sales"]),
          "every bill carries its product lines")

    print("\n[sales ledger] each bill: subtotal − bill discount + tax == grand total")
    ok = True
    for s in led["sales"]:
        if s["subtotal"] - s["bill_discount"] + s["tax"] != s["grand_total"]:
            ok = False
    check(ok, "all bills reconcile")

    print("\n[sales ledger] the udhaar bill's lines and discounts are exact")
    cb = next(s for s in led["sales"] if s["id"] == s_credit["id"])
    lines = {it["product"]: it for it in cb["items"]}
    # 2 x 100000 − 5000 line discount = 195000
    check(lines["Engine Oil 5W-30"]["line_total"] == 195000, "oil line_total 195000 after line discount")
    check(lines["Engine Oil 5W-30"]["line_discount"] == 5000, "oil line discount 5000")
    check(lines["Oil Filter"]["line_total"] == 30000, "filter line_total 30000")
    # subtotal 225000, bill discount 2500 -> grand total 222500
    check(cb["subtotal"] == 225000 and cb["bill_discount"] == 2500
          and cb["grand_total"] == 222500, "bill subtotal/discount/total exact")

    print("\n[sales ledger] date range narrows bills AND totals (excludes Feb bill)")
    mar = cs.sales_detail_ledger(cust, date_from="2026-03-01", date_to="2026-03-31")
    check(mar["sale_count"] == 2, "only the 2 March bills listed")
    check(mar["total_amount"] == 222500 + 90000, "turnover = both March grand totals")
    check(mar["total_qty"] == 3 + 3, "qty = 3 (udhaar) + 3 (cash)")

    print("\n[sales ledger] walk-in / other customers are not mixed in")
    other = cs.create({"name": "Someone Else", "phone": "0311-0000000"})
    check(cs.sales_detail_ledger(other)["sale_count"] == 0, "a customer with no bills is empty")

    print("\n[sales ledger] controller passthrough works")
    cc = CustomerController(ctx)
    check(cc.sales_ledger(cust)["sale_count"] == 3, "controller.sales_ledger returns the statement")

    # --- supplier purchases: two bills in range + one before, with per-line and
    #     bill discounts and tax. ---
    supplier = sup_s.create({"name": "ZIC Peshawar", "phone": "091-0000000"})
    p1 = pur.create_purchase(
        supplier_id=supplier,
        items=[{"product_id": oil, "qty": 10, "unit_cost_minor": 70000,
                "discount_minor": 10000},                  # line discount Rs 100
               {"product_id": flt, "qty": 20, "unit_cost_minor": 18000}],
        purchase_date="2026-03-05 09:00:00", supplier_invoice_no="INV-900",
        discount_minor=5000, tax_minor=3000, amount_paid_minor=0)  # all on credit
    pur.create_purchase(
        supplier_id=supplier,
        items=[{"product_id": flt, "qty": 5, "unit_cost_minor": 18000}],
        purchase_date="2026-03-25 09:00:00", supplier_invoice_no="INV-950",
        amount_paid_minor=None)                            # paid in full
    pur.create_purchase(
        supplier_id=supplier,
        items=[{"product_id": oil, "qty": 1, "unit_cost_minor": 70000}],
        purchase_date="2026-02-01 09:00:00", amount_paid_minor=None)

    print("\n[purchase ledger] lists every bill with its product lines")
    pled = sup_s and PayableService(ctx.db, ctx.audit).purchase_detail_ledger(supplier)
    check(pled["purchase_count"] == 3, f"3 purchase bills listed (got {pled['purchase_count']})")
    check(all(p["items"] for p in pled["purchases"]), "every bill carries its lines")

    print("\n[purchase ledger] each bill: subtotal − discount + tax == total")
    ok = True
    for p in pled["purchases"]:
        if p["subtotal"] - p["bill_discount"] + p["tax"] != p["total"]:
            ok = False
    check(ok, "all purchase bills reconcile (subtotal computed from lines)")

    print("\n[purchase ledger] the credit bill's figures are exact")
    b1 = next(p for p in pled["purchases"] if p["id"] == p1)
    li = {it["product"]: it for it in b1["items"]}
    # oil: 10 x 70000 − 10000 = 690000 ; filter: 20 x 18000 = 360000
    check(li["Engine Oil 5W-30"]["line_total"] == 690000, "oil line_total 690000 after line discount")
    check(li["Oil Filter"]["line_total"] == 360000, "filter line_total 360000")
    # subtotal 1050000 − 5000 + 3000 = 1048000, nothing paid -> all credit
    check(b1["subtotal"] == 1050000 and b1["total"] == 1048000, "subtotal/total exact")
    check(b1["paid_at"] == 0 and b1["credit"] == 1048000, "unpaid bill shows full credit")

    print("\n[purchase ledger] date range narrows bills AND totals (excludes Feb)")
    marp = PayableService(ctx.db, ctx.audit).purchase_detail_ledger(
        supplier, date_from="2026-03-01", date_to="2026-03-31")
    check(marp["purchase_count"] == 2, "only the 2 March purchase bills listed")
    check(marp["total_amount"] == 1048000 + 90000, "total = both March bill totals")

    print("\n[purchase ledger] controller passthrough works")
    pc = PayableController(ctx)
    check(pc.purchase_ledger(supplier)["purchase_count"] == 3,
          "controller.purchase_ledger returns the statement")

    ctx.db.close()
    ok_all = all(_r)
    print(f"\n==== {sum(_r)}/{len(_r)} checks passed ====")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
