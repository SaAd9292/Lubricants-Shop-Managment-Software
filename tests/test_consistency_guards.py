"""Headless regression tests for the rules that keep stock, cash and balances
consistent: one bill with two prices, voids after returns, repeated lines,
purchase guards, return credits, and the shared money/date helpers."""
from __future__ import annotations

import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lubripos.app_context import AppContext
from lubripos.config import Config
from lubripos.controllers.sale_controller import SaleController
from lubripos.core.dates import date_range
from lubripos.core.exceptions import LubriPosError
from lubripos.core.money import div_half_up, split_carton_price
from lubripos.core.session import CurrentUser, current_session
from lubripos.services.customer_service import CustomerService
from lubripos.services.product_service import ProductService
from lubripos.services.purchase_service import PurchaseService
from lubripos.services.report_service import ReportService
from lubripos.services.sale_service import SaleService
from lubripos.services.supplier_service import SupplierService

PASS, FAIL = "\033[92mPASS\033[0m", "\033[91mFAIL\033[0m"
_r: list[bool] = []


def check(c, label):
    _r.append(bool(c)); print(f"  {PASS if c else FAIL}  {label}")


def refused(fn) -> bool:
    try:
        fn()
    except LubriPosError:
        return True
    return False


def main() -> int:
    cfg = Config(data_root=Path(tempfile.mkdtemp())); cfg.ensure_dirs()
    db = AppContext(config=cfg).db
    sales, products = SaleService(db), ProductService(db)
    customers, purchases = CustomerService(db), PurchaseService(db)
    supplier = SupplierService(db).create({"name": "Supplier"})
    today = date.today().isoformat()

    def product(name, stock=100):
        return products.create({"name": name, "sale_price_minor": 10000,
                                "purchase_price_minor": 6000, "stock_qty": stock,
                                "units_per_carton": 12})

    def stock(pid):
        return products.get(pid)["stock_qty"]

    def sell(pid, qty, **kw):
        return sales.create_sale(items=[{"product_id": pid, "qty": qty}],
                                 cashier_id=None, cashier_name="x", **kw)

    def first_line(sale):
        return sales.get_sale(sale["id"])["items"][0]["id"]

    print("\n[sale] one product at two prices")
    p = product("Two prices")
    sale = sales.create_sale(
        items=[{"product_id": p, "qty": 12, "unit_price_minor": 9000},
               {"product_id": p, "qty": 1, "unit_price_minor": 10000}],
        cashier_id=None, cashier_name="x")
    check(sale["grand_total_minor"] == 12 * 9000 + 10000,
          "carton price and loose price are both charged as entered")
    check(stock(p) == 87, "stock falls by both lines")
    p = product("Split oversell", 5)
    check(refused(lambda: sales.create_sale(
        items=[{"product_id": p, "qty": 3, "unit_price_minor": 9000},
               {"product_id": p, "qty": 3, "unit_price_minor": 10000}],
        cashier_id=None, cashier_name="x")) and stock(p) == 5,
        "stock is checked on the product's total, not line by line")

    print("\n[returns] void and repeated lines")
    p = product("Void")
    sale = sell(p, 5)
    line = first_line(sale)
    sales.create_return(sale["id"], [{"sale_item_id": line, "qty": 2}])
    check(refused(lambda: sales.void_sale(sale["id"])) and stock(p) == 97,
          "a sale with a return can't be voided (would restock twice)")
    check(refused(lambda: sales.create_return(
        sale["id"], [{"sale_item_id": line, "qty": 2}, {"sale_item_id": line, "qty": 2}]))
        and stock(p) == 97, "repeated lines can't return more than was sold")

    print("\n[purchases] repeated lines can't push stock negative")
    p = product("Debit note", 5)
    twice = [{"product_id": p, "qty": 4, "unit_cost_minor": 100}] * 2
    check(refused(lambda: purchases.create_purchase_return(
        supplier_id=supplier, items=twice)) and stock(p) == 5, "purchase return refused")
    p = product("Delete purchase", 0)
    pur = purchases.create_purchase(supplier_id=supplier, items=[
        {"product_id": p, "qty": 4, "unit_cost_minor": 100}] * 2)
    sell(p, 3)
    check(refused(lambda: purchases.delete_purchase(pur)) and stock(p) == 5,
          "deleting a part-sold purchase refused")

    print("\n[products] price history and permanent delete")
    p = product("History")
    purchases.create_purchase(supplier_id=supplier, items=[
        {"product_id": p, "qty": 4, "unit_cost_minor": 7777}])
    dated = {r["name"]: r for r in ReportService(db).product_list(as_of=today)["rows"]}
    check(dated["History"]["purchase_price_minor"] == 7777,
          "a cost changed by a purchase shows in the as-of-date price list")
    purchases.create_purchase_return(supplier_id=supplier, items=[
        {"product_id": p, "qty": 1, "unit_cost_minor": 7777}])
    p2 = product("Only returned", 5)
    purchases.create_purchase_return(supplier_id=supplier, items=[
        {"product_id": p2, "qty": 1, "unit_cost_minor": 100}])
    products.set_active(p2, False)
    check(refused(lambda: products.hard_delete(p2)),
          "a product on a purchase return can't be permanently deleted")

    print("\n[customers] return credits are not recoveries")
    c = customers.create({"name": "Customer"})
    p = product("Credit")
    sale = sell(p, 5, payment_method="Debt", customer_id=c)
    ret = sales.create_return(sale["id"], [{"sale_item_id": first_line(sale), "qty": 1}],
                              credit_customer_id=c)
    check(customers.list_recoveries()["sum_minor"] == 0,
          "the credit is not in the recovery history")
    credit = customers.debt_ledger(c)["payments"][0]
    owed = customers.balance_owed(c)
    check(refused(lambda: customers.reverse_payment(credit["id"]))
          and customers.balance_owed(c) == owed,
          "the credit can only be undone from its return")
    sales.update_return(ret["return_id"], return_date="2026-01-05")
    check(customers.debt_ledger(c)["payments"][0]["date"][:10] == "2026-01-05",
          "moving the return's date moves the ledger entry")
    for _ in range(3):
        customers.record_payment(c, 1000)
    page = customers.list_recoveries(limit=2)
    check(len(page["rows"]) == 2 and page["sum_minor"] == 3000,
          "the recovery total covers every row, not only those listed")

    old = customers.create({"name": "Back again"})
    customers.set_active(old, False)
    customers.create({"name": "Back again", "opening_debt_minor": 100,
                      "opening_debt_date": "2026-02-02"})
    check((customers.get(old)["opening_debt_date"] or "")[:10] == "2026-02-02",
          "reactivating a customer keeps the new opening-balance date")

    print("\n[customers] a saved customer picked at the counter")
    ctx = AppContext(config=cfg)
    current_session.login(CurrentUser(id=None, username="admin", full_name="Admin",
                                      role="admin"))
    saved = customers.create({"name": "Has Phone", "phone": "0300-1234567"})
    pos = SaleController(ctx)
    ok, _, bill = pos.checkout(
        lines=[{"product_id": p, "qty": 1, "unit_price": 100}], payment_method="Debt",
        customer_id=saved, customer_name="has phone")
    same = [r for r in customers.search_min("has phone")]
    check(ok and len(same) == 1 and customers.balance_owed(saved) == 10000,
          "the udhaar goes on their account, no second account is opened")

    print("\n[pos] sale date")
    cart = [{"product_id": p, "qty": 1, "unit_price": 100}]

    def sold_on(result):
        return sales.get_sale(result[2]["id"])["sale_date"] if result[0] else ""

    now = datetime.now()
    stamp = sold_on(pos.checkout(lines=cart))
    check(abs((datetime.fromisoformat(stamp) - now).total_seconds()) < 60,
          "a sale without a date is stamped now, on the shop's clock")
    past = (date.today() - timedelta(days=3)).isoformat()
    check(sold_on(pos.checkout(lines=cart, sale_date=past)) == f"{past} 12:00:00",
          "an admin can put a sale on an earlier day")
    future = (date.today() + timedelta(days=1)).isoformat()
    check(not pos.checkout(lines=cart, sale_date=future)[0], "a future date is refused")
    check(not pos.checkout(lines=cart, sale_date="2026-02-31")[0], "a bad date is refused")
    current_session.login(CurrentUser(id=None, username="c", full_name="C", role="cashier"))
    before = stock(p)
    check(not pos.checkout(lines=cart, sale_date=past)[0] and stock(p) == before,
          "a cashier can't back-date a sale")
    check(pos.checkout(lines=cart, sale_date=today)[0], "a cashier can sell today")
    current_session.logout()

    print("\n[helpers] shared money and date maths")
    check([div_half_up(5, 2), div_half_up(7, 3), div_half_up(1, 2)] == [3, 2, 1],
          "div_half_up rounds halves up")
    qty, piece, disc = split_carton_price(2_690_400, 12 * 3 + 1, 2)
    check(qty == 74 and qty * piece - disc == 2 * 2_690_400,
          "carton lines total exactly cartons x carton price")
    conds, params = date_range("d", "2026-01-01", "2026-01-31")
    db.execute("CREATE TEMP TABLE t (d TEXT)")
    for d in ("2025-12-31 23:59:59", "2026-01-01", "2026-01-31 23:59:59", "2026-02-01"):
        db.execute("INSERT INTO t VALUES (?)", (d,))
    n = db.query_one(f"SELECT COUNT(*) n FROM t WHERE {' AND '.join(conds)}", params)["n"]
    check(n == 2, "date_range includes the whole first and last day")

    n = sum(_r)
    print(f"\n==== {n}/{len(_r)} checks passed ====")
    return 0 if n == len(_r) else 1


if __name__ == "__main__":
    sys.exit(main())
