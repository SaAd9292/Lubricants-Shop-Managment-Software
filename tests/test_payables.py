"""Headless tests for supplier payables: balances, credit purchases, payments,
guards, and the per-supplier ledger."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lubripos.app_context import AppContext
from lubripos.config import Config
from lubripos.core.exceptions import ValidationError
from lubripos.services.payable_service import PayableService
from lubripos.services.product_service import ProductService
from lubripos.services.purchase_service import PurchaseService
from lubripos.services.supplier_service import SupplierService

PASS, FAIL = "\033[92mPASS\033[0m", "\033[91mFAIL\033[0m"
_r: list[bool] = []


def check(c, label):
    _r.append(bool(c)); print(f"  {PASS if c else FAIL}  {label}")


def _bal(pay, sid):
    return {r["id"]: r for r in pay.list_payables(only_outstanding=False)["rows"]}[sid]


def main() -> int:
    cfg = Config(data_root=Path(tempfile.mkdtemp())); cfg.ensure_dirs()
    ctx = AppContext(config=cfg)
    ps = ProductService(ctx.db); sup_s = SupplierService(ctx.db)
    pu = PurchaseService(ctx.db); pay = PayableService(ctx.db)

    print("\n[payables] schema present")
    ver = ctx.db.query_one("SELECT value FROM app_meta WHERE key='schema_version'")["value"]
    check(int(ver) >= 8, f"schema_version >= 8 (got {ver})")
    check(any(r["name"] == "amount_paid_minor"
              for r in ctx.db.query("PRAGMA table_info(purchases)")),
          "purchases.amount_paid_minor exists")

    pid = ps.create({"name": "Oil", "sale_price_minor": 10000,
                     "purchase_price_minor": 6000, "stock_qty": 0})
    sid = sup_s.create({"name": "Khan Oil Store"})

    print("\n[payables] fully-paid purchase -> zero balance")
    pu.create_purchase(supplier_id=sid,
                       items=[{"product_id": pid, "qty": 10, "unit_cost_minor": 6000}])
    b = _bal(pay, sid)
    check(b["purchased"] == 60000 and b["paid"] == 60000 and b["balance"] == 0,
          "purchased 60000, paid in full, balance 0")

    print("\n[payables] credit purchase creates a payable")
    pu.create_purchase(supplier_id=sid,
                       items=[{"product_id": pid, "qty": 10, "unit_cost_minor": 4000}],
                       amount_paid_minor=15000)  # total 40000, paid 15000
    b = _bal(pay, sid)
    check(b["purchased"] == 100000 and b["paid"] == 75000 and b["balance"] == 25000,
          "balance owed 25000 after partial payment")

    print("\n[payables] recording a later payment reduces the balance")
    pay.record_payment(sid, 10000, method="Cash")
    check(_bal(pay, sid)["balance"] == 15000, "balance 15000 after paying 10000")
    check(pay.list_payables()["total_balance"] == 15000, "total owed = 15000")
    ids = [r["id"] for r in pay.list_payables(only_outstanding=True)["rows"]]
    check(sid in ids, "supplier appears in only-outstanding view")

    print("\n[payables] guards")
    try:
        pay.record_payment(sid, 0); check(False, "zero payment should raise")
    except ValidationError:
        check(True, "zero/negative payment rejected")
    try:
        pu.create_purchase(supplier_id=sid,
                           items=[{"product_id": pid, "qty": 1, "unit_cost_minor": 5000}],
                           amount_paid_minor=999999)
        check(False, "overpay-at-purchase should raise")
    except ValidationError:
        check(True, "amount paid cannot exceed total")
    try:
        pu.create_purchase(supplier_id=None,
                           items=[{"product_id": pid, "qty": 1, "unit_cost_minor": 5000}],
                           amount_paid_minor=0)
        check(False, "credit purchase without supplier should raise")
    except ValidationError:
        check(True, "credit purchase requires a supplier")

    print("\n[payables] supplier ledger")
    led = pay.supplier_ledger(sid)
    check(len(led["purchases"]) == 2, "ledger lists both purchases")
    check(len(led["payments"]) == 1, "ledger lists the payment")
    check(led["balance"] == 15000, "ledger balance 15000")

    print("\n[payables] ledger date filter narrows lists but keeps the true balance")
    # both purchases were created 'now'; filter to an old window -> empty lists,
    # but the balance must still be the real all-time balance.
    led_old = pay.supplier_ledger(sid, date_from="2000-01-01", date_to="2000-12-31")
    check(len(led_old["purchases"]) == 0 and led_old["purchased"] == 0,
          "no purchases in the out-of-range window")
    check(led_old["balance"] == 15000, "balance stays all-time (15000) despite the filter")
    led_now = pay.supplier_ledger(sid, date_from="2000-01-01")  # open-ended to today
    check(len(led_now["purchases"]) == 2, "open-ended range includes today's purchases")

    print("\n[payables] ledger opening balance brought forward")
    so = sup_s.create({"name": "Opening Co", "opening_debt_minor": 50000})
    pay.record_payment(so, 10000, method="Cash", payment_date="2026-01-05")
    pay.record_payment(so, 5000, method="Cash", payment_date="2026-02-10")
    all_led = pay.supplier_ledger(so)
    check(all_led["opening_balance"] == 50000,
          "all dates: opening balance = the record's opening (50000)")
    check(all_led["closing_balance"] == all_led["balance"] == 35000,
          "all dates: closing = current balance (35000)")
    feb = pay.supplier_ledger(so, date_from="2026-02-01", date_to="2026-02-28")
    check(feb["opening_balance"] == 40000,
          "Feb: opening = record opening − January payment (40000)")
    check(len(feb["payments"]) == 1 and feb["closing_balance"] == 35000,
          "Feb: only the Feb payment listed, closing 35000")
    jan = pay.supplier_ledger(so, date_from="2026-01-01", date_to="2026-01-31")
    check(jan["opening_balance"] == 50000 and jan["closing_balance"] == 40000,
          "Jan: closing (40000) is Feb's opening")
    check(jan["balance"] == 35000, "headline balance stays all-time")

    print("\n[payables] ledger is one combined statement with a running balance")
    ent = feb["entries"]
    check(ent[0]["kind"] == "opening" and ent[0]["balance"] == 40000,
          "first entry is the opening balance (40000)")
    check([e["kind"] for e in ent[1:]] == ["payment"] and ent[-1]["balance"] == 35000,
          "Feb entries: the payment, running balance closes at 35000")
    allent = all_led["entries"]
    check([e["kind"] for e in allent] == ["opening", "payment", "payment"],
          "all dates: opening then both payments, oldest first")
    check(allent[-1]["balance"] == all_led["closing_balance"],
          "running balance ends on the closing balance")

    print("\n[payables] edit a purchase header (amount paid / supplier)")
    sid2 = sup_s.create({"name": "Reassign Co"})
    p_id = pu.create_purchase(supplier_id=sid, amount_paid_minor=0,
                              items=[{"product_id": pid, "qty": 5, "unit_cost_minor": 2000}])
    # owes 10000 to sid now; pay 4000 -> owes 6000
    pu.update_purchase(p_id, amount_paid_minor=4000)
    check(_bal(pay, sid)["balance"] == 15000 + 10000 - 4000, "amount-paid edit lowers the payable")
    before_stock = ps.get(pid)["stock_qty"]
    pu.update_purchase(p_id, supplier_id=sid2)
    check(_bal(pay, sid2)["balance"] == 6000, "reassigning the purchase moves the payable")
    check(ps.get(pid)["stock_qty"] == before_stock, "editing the header leaves stock untouched")

    print("\n[payables] advance tax is added to the bill total")
    sid3 = sup_s.create({"name": "Zain Enterprises"})
    # subtotal 50000, bill discount 2000, advance tax 500 -> total 48500
    pt = pu.create_purchase(supplier_id=sid3, amount_paid_minor=0,
                            discount_minor=2000, tax_minor=500,
                            items=[{"product_id": pid, "qty": 10, "unit_cost_minor": 5000}])
    head = pu.get_purchase(pt)
    check(head["total_minor"] == 48500, f"total = subtotal - disc + tax = 48500 (got {head['total_minor']})")
    check(head["tax_minor"] == 500, "tax_minor stored")
    check(_bal(pay, sid3)["balance"] == 48500, "payable reflects the taxed total")
    # cost basis must ignore the bill-level tax (unit cost stays 5000)
    check(ps.get(pid)["purchase_price_minor"] == 5000, "advance tax does not change unit cost")

    print("\n[payables] editing tax / discount recomputes the total")
    pu.update_purchase(pt, tax_minor=1500, discount_minor=0)
    head = pu.get_purchase(pt)
    check(head["total_minor"] == 51500, f"edit -> 50000 - 0 + 1500 = 51500 (got {head['total_minor']})")
    check(_bal(pay, sid3)["balance"] == 51500, "payable follows the edited total")
    try:
        pu.update_purchase(pt, discount_minor=60000)  # > subtotal 50000
        check(False, "over-subtotal discount should raise")
    except ValidationError:
        check(True, "bill discount cannot exceed subtotal on edit")

    print("\n[payables] purchase return (debit note) lowers the balance + stock")
    sidr = sup_s.create({"name": "Return Co"})
    ps.create({"name": "RetOil"})  # ensure a product with stock via a purchase
    rpid = ps.create({"name": "Drum X", "sale_price_minor": 9000,
                      "purchase_price_minor": 5000, "stock_qty": 0})
    pu.create_purchase(supplier_id=sidr, amount_paid_minor=0,
                       items=[{"product_id": rpid, "qty": 20, "unit_cost_minor": 5000}])
    check(_bal(pay, sidr)["balance"] == 100000, "owe 100000 after a 20×5000 credit purchase")
    check(ps.get(rpid)["stock_qty"] == 20, "stock 20 after purchase")
    # return 4 units @5000 -> debit note 20000; stock 20->16; balance 100000->80000
    rr = pu.create_purchase_return(supplier_id=sidr,
                                   items=[{"product_id": rpid, "qty": 4, "unit_cost_minor": 5000}])
    check(_bal(pay, sidr)["balance"] == 80000, "return lowers payable to 80000")
    check(ps.get(rpid)["stock_qty"] == 16, "return reduces stock to 16")
    led2 = pay.supplier_ledger(sidr)
    check(led2["returned"] == 20000 and len(led2["returns"]) == 1, "ledger shows the return")
    check(led2["balance"] == 80000, "ledger balance reflects the return")
    kinds = [e["kind"] for e in led2["entries"]]
    check(kinds == ["opening", "purchase", "return"]
          and led2["entries"][-1]["balance"] == 80000,
          "combined ledger: purchase then return, balance 80000")
    pe = led2["entries"][1]
    check(pe["purchased"] == 100000 and pe["paid"] is None,
          "credit purchase row: purchased 100000, nothing paid")
    # REGRESSION (2026-12-23): the Suppliers list (supplier_service.list_suppliers)
    # must subtract purchase returns too, so it agrees with the Payables list and
    # the ledger dialog. It previously omitted returns, overstating owed by the
    # returned amount (e.g. LEPPON FILTER list 17,309.98 vs ledger 259.98).
    srow = {r["id"]: r for r in
            sup_s.list_suppliers(only_active=False, limit=1000)["rows"]}[sidr]
    check(srow["balance_owed"] == 80000,
          "Suppliers list balance_owed subtracts the return (80000)")
    check(srow["balance_owed"] == _bal(pay, sidr)["balance"] == led2["balance"],
          "Suppliers list == Payables list == ledger balance (single source of truth)")
    try:
        pu.create_purchase_return(supplier_id=sidr,
                                  items=[{"product_id": rpid, "qty": 999, "unit_cost_minor": 5000}])
        check(False, "returning more than stock should raise")
    except ValidationError:
        check(True, "can't return more than is in stock")
    # get + edit the return header (date/note) without touching stock/payable
    det = pu.get_purchase_return(rr["return_id"])
    check(det["total_minor"] == 20000 and len(det["items"]) == 1,
          "get_purchase_return returns the header + items")
    pu.update_purchase_return(rr["return_id"], return_date="2026-07-01 12:00:00",
                              notes="damaged")
    det2 = pu.get_purchase_return(rr["return_id"])
    check(det2["notes"] == "damaged" and det2["return_date"][:10] == "2026-07-01",
          "editing a return updates date/note only")
    check(_bal(pay, sidr)["balance"] == 80000 and ps.get(rpid)["stock_qty"] == 16,
          "editing the header leaves stock + payable unchanged")
    pu.reverse_purchase_return(rr["return_id"])
    check(_bal(pay, sidr)["balance"] == 100000 and ps.get(rpid)["stock_qty"] == 20,
          "reversing the return restores balance and stock")

    print("\n[payables] edit + reverse a supplier payment")
    pay2 = pay.record_payment(sid, 5000, method="Cash", payment_date="2026-09-10")
    check(_bal(pay, sid)["balance"] == 10000, "balance 10000 after paying 5000")
    lp = pay.list_payments(date_from="2026-09-01", date_to="2026-09-30")
    check(len(lp["rows"]) == 1 and lp["rows"][0]["id"] == pay2,
          "payment listed with its id in the date range")
    pay.update_payment(pay2, amount_minor=8000, method="Bank")
    check(_bal(pay, sid)["balance"] == 7000, "amount edit (8000) lowers balance to 7000")
    check(pay.get_payment(pay2)["method"] == "Bank", "method edit (Bank) persisted")
    pay.reverse_payment(pay2)
    check(_bal(pay, sid)["balance"] == 15000, "reverse restores balance to 15000")
    check(len(pay.list_payments(date_from="2026-09-01", date_to="2026-09-30")["rows"]) == 0,
          "reversed payment no longer listed")

    print("\n[payables] a future-dated payment is rejected")
    from datetime import date, timedelta
    future = (date.today() + timedelta(days=120)).isoformat()
    sfd = sup_s.create({"name": "Future Co"})
    try:
        pay.record_payment(sfd, 1000, method="Cash", payment_date=future)
        check(False, "future payment date should raise")
    except ValidationError:
        check(True, "record_payment rejects a future date")
    pdok = pay.record_payment(sfd, 1000, method="Cash", payment_date=date.today().isoformat())
    check(isinstance(pdok, int), "today's date is accepted")
    try:
        pay.update_payment(pdok, payment_date=future)
        check(False, "editing to a future date should raise")
    except ValidationError:
        check(True, "update_payment rejects a future date")

    print("\n[payables] manual balance adjustment (signed, no cash/stock impact)")
    sida = sup_s.create({"name": "Adjust Co"})
    pu.create_purchase(supplier_id=sida, amount_paid_minor=0,
                       items=[{"product_id": pid, "qty": 10, "unit_cost_minor": 5000}])
    check(_bal(pay, sida)["balance"] == 50000, "owe 50000 before any adjustment")
    stock_before = ps.get(pid)["stock_qty"]
    # decrease what we owe by 12000 (negative)
    pay.record_adjustment(sida, -12000, reason="Reconcile to statement")
    check(_bal(pay, sida)["balance"] == 38000, "negative adjustment lowers owed to 38000")
    # increase what we owe by 2000 (positive)
    pay.record_adjustment(sida, 2000, reason="Opening balance correction")
    check(_bal(pay, sida)["balance"] == 40000, "positive adjustment raises owed to 40000")
    check(ps.get(pid)["stock_qty"] == stock_before, "adjustment never touches stock")
    # single source of truth: Suppliers list == Payables list == ledger
    srow = {r["id"]: r for r in
            sup_s.list_suppliers(only_active=False, limit=1000)["rows"]}[sida]
    leda = pay.supplier_ledger(sida)
    check(srow["balance_owed"] == _bal(pay, sida)["balance"] == leda["balance"] == 40000,
          "Suppliers list == Payables list == ledger balance after adjustments")
    check(leda["adjusted"] == -10000 and len(leda["adjustments"]) == 2,
          "ledger exposes signed net adjustment (-10000) and both rows")
    kinds = [e["kind"] for e in leda["entries"]]
    check(kinds.count("adjustment") == 2 and leda["entries"][-1]["balance"] == 40000,
          "combined ledger shows both adjustment rows, running balance 40000")
    # a decrease shows under paid, an increase under purchased
    adj_rows = [e for e in leda["entries"] if e["kind"] == "adjustment"]
    check(any(e["paid"] == 12000 for e in adj_rows)
          and any(e["purchased"] == 2000 for e in adj_rows),
          "decrease lands in paid (12000), increase in purchased (2000)")
    # closing_balance accounts for the adjustment
    check(leda["closing_balance"] == 40000, "closing balance includes the adjustment")
    # guards
    try:
        pay.record_adjustment(sida, 0, reason="x"); check(False, "zero adjustment should raise")
    except ValidationError:
        check(True, "zero adjustment rejected")
    try:
        pay.record_adjustment(sida, 1000, reason="   "); check(False, "blank reason should raise")
    except ValidationError:
        check(True, "adjustment requires a reason")
    try:
        pay.record_adjustment(sida, 1000, reason="late", adjust_date=future)
        check(False, "future-dated adjustment should raise")
    except ValidationError:
        check(True, "adjustment rejects a future date")
    # date-window brought-forward: an old adjustment lands in the opening balance
    pay.record_adjustment(sida, 5000, reason="Historical", adjust_date="2020-01-15 12:00:00")
    win = pay.supplier_ledger(sida, date_from="2024-01-01")
    # only the 2020 +5000 predates the window; the 2026 purchase/adjustments are IN it
    check(win["opening_balance"] == 5000,
          "pre-window adjustment (+5000) is carried into the opening balance")
    check(win["closing_balance"] == 45000 and win["balance"] == 45000,
          "window closing + all-time balance = 45000 after historical +5000")

    print("\n[delete-guard] a supplier with history cannot be deleted, only deactivated")
    # A permanent delete cascades supplier_payments/supplier_adjustments (real
    # cash movements), changing cash in hand. Only a supplier with NO history may
    # be hard-deleted; anyone with history must be deactivated instead.
    empty_sup = sup_s.create({"name": "Deletable Supplier"})
    check(sup_s.has_history(empty_sup) is False, "brand-new supplier has no history")
    sup_s.delete(empty_sup)
    check(ctx.db.query_one("SELECT 1 FROM suppliers WHERE id=?", (empty_sup,)) is None,
          "a supplier with no history can be permanently deleted")
    check(sup_s.has_history(sid) is True, "a supplier with purchases has history")
    try:
        sup_s.delete(sid); check(False, "deleting a supplier with history should raise")
    except ValidationError:
        check(True, "delete blocked for a supplier with history")
    check(ctx.db.query_one("SELECT 1 FROM suppliers WHERE id=?", (sid,)) is not None,
          "the supplier (and their records) survive the blocked delete")
    ob_sup = sup_s.create({"name": "Opening Sup", "opening_debt_minor": 3000})
    check(sup_s.has_history(ob_sup) is True, "a non-zero opening balance counts as history")

    print("\n[deactivate] a deactivated supplier we still owe stays in Payables + its total")
    sid_bal = _bal(pay, sid)["balance"]
    check(sid_bal > 0, "the supplier still has an outstanding balance to test with")
    before = pay.list_payables()["total_balance"]
    sup_s.set_active(sid, False)
    after = pay.list_payables()["total_balance"]
    check(after == before,
          "deactivating an owed supplier does NOT change the payables total")
    check(sid in [r["id"] for r in pay.list_payables()["rows"]],
          "a deactivated supplier with a balance still shows in Payables")
    check(sid in [r["id"] for r in sup_s.list_suppliers(only_active=True, limit=1000)["rows"]],
          "a deactivated supplier with a balance still shows in the active Suppliers list")
    pay.record_payment(sid, sid_bal, method="Cash")  # settle what we owe
    check(sid not in [r["id"] for r in pay.list_payables()["rows"]],
          "once settled, the deactivated supplier drops off Payables")
    check(sid not in [r["id"] for r in sup_s.list_suppliers(only_active=True, limit=1000)["rows"]],
          "once settled, the deactivated supplier drops off the active Suppliers list")

    print("\n[show-inactive] the Show-inactive view lists ONLY deactivated suppliers")
    # `sid` is deactivated + settled. Add a fresh active supplier and confirm the
    # inactive-only view shows the deactivated one but not the active one.
    act_sup = sup_s.create({"name": "Still Active Supplier"})
    inact_rows = sup_s.list_suppliers(only_active=False, inactive_only=True, limit=9999)["rows"]
    inact_ids = [r["id"] for r in inact_rows]
    check(sid in inact_ids, "deactivated supplier appears under Show inactive")
    check(act_sup not in inact_ids, "an active supplier does NOT appear under Show inactive")
    check(all(r["is_active"] == 0 for r in inact_rows),
          "every row in the Show-inactive view is inactive")

    ctx.shutdown()
    n = sum(_r); print(f"\n==== {n}/{len(_r)} checks passed ====")
    return 0 if n == len(_r) else 1


if __name__ == "__main__":
    sys.exit(main())
