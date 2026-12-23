"""End to end: what deleting or editing a purchase does to ALL the books at once.

One set of books is read before and after each action: stock, supplier ledger,
Suppliers list, Payables, cash in hand, profit, product prices, and the stock and
product history reports. Anything an action should not touch must not move.
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lubripos.config import Config
from lubripos.database.connection import Database
from lubripos.database.db import init_database
from lubripos.services.cash_service import CashService
from lubripos.services.payable_service import PayableService
from lubripos.services.product_service import ProductService
from lubripos.services.purchase_service import PurchaseService
from lubripos.services.report_service import ReportService
from lubripos.services.sale_service import SaleService
from lubripos.services.supplier_service import SupplierService

PASS, FAIL = "\033[92mPASS\033[0m", "\033[91mFAIL\033[0m"
_r: list[bool] = []

BILL_DAY, SALE_DAY = "2026-08-25", "2026-08-26"
FROM, TO = "2026-08-01", date.today().isoformat()


def check(c, label):
    _r.append(bool(c))
    print(f"  {PASS if c else FAIL}  {label}")


def same(got, want, label):
    check(got == want, label + ("" if got == want else f"  got {got}, want {want}"))


class Shop:
    """A fresh database with one supplier, a wrong product and a right one."""

    def __init__(self) -> None:
        cfg = Config(data_root=Path(tempfile.mkdtemp()))
        cfg.ensure_dirs()
        self.db = Database(cfg.db_path)
        init_database(self.db)
        self.products = ProductService(self.db)
        self.purchases = PurchaseService(self.db)
        self.sales = SaleService(self.db)
        self.suppliers = SupplierService(self.db)
        self.supplier = self.suppliers.create({"name": "ZIC M"})
        self.zic = self.product("ZIC X7", 950000, 1100000)
        self.shell = self.product("SHELL HX7", 980000, 1200000)

    def product(self, name, cost, price):
        return self.products.create({"name": name, "purchase_price_minor": cost,
                                     "sale_price_minor": price, "stock_qty": 0})

    def sell(self, product, qty):
        return self.sales.create_sale(
            items=[{"product_id": product, "qty": qty}], cashier_id=None,
            cashier_name="t", mark_paid_in_full=True, allow_negative_stock=True,
            sale_date=f"{SALE_DAY} 12:00:00")

    def buy(self, *lines, paid):
        return self.purchases.create_purchase(
            supplier_id=self.supplier, supplier_invoice_no="9713",
            purchase_date=f"{BILL_DAY} 00:00:00", amount_paid_minor=paid,
            items=[{"product_id": p, "qty": q, "unit_cost_minor": c}
                   for p, q, c in lines])

    def edit(self, purchase, *lines, paid):
        self.purchases.update_purchase_lines(
            purchase, supplier_id=self.supplier, amount_paid_minor=paid,
            items=[{"product_id": p, "qty": q, "unit_cost_minor": c}
                   for p, q, c in lines])

    def owed(self):
        """What we owe, from every screen that shows it; one number if they agree."""
        pay = PayableService(self.db)
        ledger = pay.supplier_ledger(self.supplier)
        got = {ledger["balance"], ledger["closing_balance"],
               ledger["entries"][-1]["balance"],
               self.suppliers.list_suppliers()["rows"][0]["balance_owed"]}
        got |= {r["balance"] for r in pay.list_payables()["rows"]}
        return got.pop() if len(got) == 1 else f"screens disagree: {sorted(got)}"

    def prices(self, product):
        p = self.products.get(product)
        n = self.db.query_one("SELECT COUNT(*) AS n FROM product_price_history "
                              "WHERE product_id=?", (product,))["n"]
        return p["purchase_price_minor"], p["sale_price_minor"], n

    def profit(self):
        rep = ReportService(self.db).profit(FROM, TO)
        return [(r["product_name"], r["qty"], r["revenue"], r["cost"], r["profit"])
                for r in rep["rows"]] + [s["value"] for s in rep["summary"]]

    def stock(self, product):
        """(stock now, stock report opening/in/out/closing, history purchases).
        The two reports must agree with each other and with the stored stock."""
        rep = ReportService(self.db)
        now = self.products.get(product)["stock_qty"]
        row = next(r for r in rep.stock(date_from=FROM, date_to=TO)["rows"]
                   if r["id"] == product)
        hist = rep.product_history(product, FROM, TO)["rows"]
        if not hist[0]["balance"] == row["opening"] == 0:
            return "opening stock is not 0"
        if not hist[-1]["balance"] == row["closing"] == now:
            return "reports disagree with the stored stock"
        return now, row["qty_in"], row["qty_out"], [
            m["qty_in"] for m in hist if m["type"] == "Purchase"]

    def cash(self, day=None):
        return CashService(self.db).balance_as_of(day)

    def audit(self, action):
        return json.loads(self.db.query_one(
            "SELECT details FROM audit_logs WHERE action=? ORDER BY id DESC LIMIT 1",
            (action,))["details"])


def delete_and_reenter() -> None:
    print("\n[delete] a purchase whose stock was sold, then entered again")
    s = Shop()
    bill = [(s.zic, 10, 900000), (s.shell, 5, 990000)]
    total = 10 * 900000 + 5 * 990000
    pid = s.buy(*bill, paid=1000000)
    s.sell(s.zic, 8)
    profit, prices = s.profit(), (s.prices(s.zic), s.prices(s.shell))
    before = (s.stock(s.zic), s.stock(s.shell), s.owed(), s.cash(), s.cash(BILL_DAY))
    same(before[0], (2, 10, 8, [10]), "before: 10 bought, 8 sold, 2 left")
    same(before[2], total - 1000000, "before: every screen shows the unpaid part")

    s.purchases.delete_purchase(pid)
    same(s.stock(s.zic), (-8, 0, 8, []), "sold product goes to -8, purchase gone from reports")
    same(s.stock(s.shell), (0, 0, 0, []), "unsold product goes back to 0")
    same(s.owed(), 0, "ledger, Suppliers list and Payables all drop to 0")
    same(s.cash(), before[3] + 1000000, "paid amount returns to cash in hand")
    same(s.profit(), profit, "past profit does not move")
    same((s.prices(s.zic), s.prices(s.shell)), prices, "prices and price history do not move")

    kept = s.audit("DELETE_PURCHASE")["deleted"]
    same([(ln["product_id"], ln["qty"], ln["unit_cost_minor"]) for ln in kept["lines"]],
         bill, "the audit log has every line needed to enter the bill again")
    # the product was repriced since, as months later it would be
    s.products.update(s.zic, {"purchase_price_minor": 1000000})
    s.buy(*[(ln["product_id"], ln["qty"], ln["unit_cost_minor"]) for ln in kept["lines"]],
          paid=kept["amount_paid_minor"])
    same((s.stock(s.zic), s.stock(s.shell), s.owed(), s.cash(), s.cash(BILL_DAY)),
         before, "entering it again restores stock, balances, cash and reports")
    same(s.profit(), profit, "past profit still does not move")
    same(s.prices(s.zic)[0], 900000, "KNOWN: re-entry resets the product to the old bill's cost")


def swap_like_bill_26() -> None:
    print("\n[edit] wrong product on the bill, right one already sold (bill #26)")
    s = Shop()
    other = s.product("ZIC X5", 540000, 600000)
    s.sell(s.zic, 4)
    pid = s.buy((other, 30, 546800), (s.shell, 4, 954725), paid=2000000)
    same((s.stock(s.zic), s.stock(s.shell)), ((-4, 0, 4, []), (4, 4, 0, [4])),
         "before: ZIC at -4, 4 Shell that don't exist")
    still = (s.stock(other), s.owed(), s.cash(), s.cash(BILL_DAY), s.profit(),
             s.prices(s.zic), s.prices(s.shell), s.prices(other))

    s.edit(pid, (other, 30, 546800), (s.zic, 4, 954725), paid=2000000)
    same(s.stock(s.zic), (0, 4, 4, [4]), "ZIC back to 0, bought once in both reports")
    same(s.stock(s.shell), (0, 0, 0, []), "Shell back to 0, gone from both reports")
    same((s.stock(other), s.owed(), s.cash(), s.cash(BILL_DAY), s.profit(),
          s.prices(s.zic), s.prices(s.shell), s.prices(other)), still,
         "other lines, balances, cash, profit and prices do not move")
    same(s.purchases.get_purchase(pid)["purchase_date"], f"{BILL_DAY} 00:00:00",
         "the bill keeps its date")


def change_rate_qty_paid() -> None:
    print("\n[edit] rate, quantity and paid amount")
    s = Shop()
    pid = s.buy((s.zic, 10, 900000), paid=1000000)
    s.sell(s.zic, 8)
    profit, prices, cash = s.profit(), s.prices(s.zic), s.cash()

    s.edit(pid, (s.zic, 10, 870000), paid=1000000)
    same((s.owed(), s.stock(s.zic), s.cash()),
         (10 * 870000 - 1000000, (2, 10, 8, [10]), cash), "a new rate moves only what is owed")
    s.edit(pid, (s.zic, 6, 870000), paid=1000000)
    same((s.owed(), s.stock(s.zic), s.cash()),
         (6 * 870000 - 1000000, (-2, 6, 8, [6]), cash),
         "taking off sold pieces saves; stock goes below zero")
    s.edit(pid, (s.zic, 6, 870000), paid=1500000)
    same((s.owed(), s.cash(), s.cash(BILL_DAY)),
         (6 * 870000 - 1500000, cash - 500000, -1500000),
         "a new paid amount moves cash from the bill's date, and what is owed")
    same((s.profit(), s.prices(s.zic)), (profit, prices), "profit and prices never moved")


def main() -> int:
    delete_and_reenter()
    swap_like_bill_26()
    change_rate_qty_paid()
    print(f"\n==== {sum(_r)}/{len(_r)} checks passed ====")
    return 0 if all(_r) else 1


if __name__ == "__main__":
    sys.exit(main())
