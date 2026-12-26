"""Headless tests for the customer directory + purchase history."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lubripos.app_context import AppContext
from lubripos.config import Config
from lubripos.core.exceptions import ValidationError
from lubripos.services.customer_service import CustomerService
from lubripos.services.product_service import ProductService
from lubripos.services.sale_service import SaleService

PASS, FAIL = "\033[92mPASS\033[0m", "\033[91mFAIL\033[0m"
_r: list[bool] = []


def check(c, label):
    _r.append(bool(c)); print(f"  {PASS if c else FAIL}  {label}")


def main() -> int:
    cfg = Config(data_root=Path(tempfile.mkdtemp())); cfg.ensure_dirs()
    ctx = AppContext(config=cfg)
    ps = ProductService(ctx.db); ss = SaleService(ctx.db, ctx.audit)
    cs = CustomerService(ctx.db, ctx.audit)

    print("\n[customers] schema")
    ver = int(ctx.db.query_one("SELECT value FROM app_meta WHERE key='schema_version'")["value"])
    check(ver >= 9, f"schema_version >= 9 (got {ver})")
    check(any(r["name"] == "customer_id" for r in ctx.db.query("PRAGMA table_info(sales)")),
          "sales.customer_id exists")

    print("\n[customers] find_or_create dedupes by name+phone")
    a = cs.find_or_create("Bilal Khan", "0300-1234567")
    b = cs.find_or_create("bilal khan", "0300 1234567")  # case + formatting differ
    check(a == b, "same name+phone (case/format-insensitive) reused")
    check(cs.get(a)["phone"] == "03001234567", "phone normalised to digits")
    c = cs.find_or_create("Bilal Khan", "0311-9999999")  # different phone
    check(c != a, "different phone -> different customer")
    try:
        cs.find_or_create("", "0300"); check(False, "empty name should raise")
    except ValidationError:
        check(True, "name is required")

    print("\n[customers] sale links a customer; walk-in stays NULL")
    pa = ps.create({"name": "Engine Oil", "sale_price_minor": 10000,
                    "purchase_price_minor": 6000, "stock_qty": 100})
    pb = ps.create({"name": "Gear Oil", "sale_price_minor": 8000,
                    "purchase_price_minor": 5000, "stock_qty": 100})
    s1 = ss.create_sale(items=[{"product_id": pa, "qty": 2}], cashier_id=1,
                        cashier_name="Cashier", customer_id=a, customer_name="Bilal Khan")
    row = ctx.db.query_one("SELECT customer_id, customer_name FROM sales WHERE id=?", (s1["id"],))
    check(row["customer_id"] == a and row["customer_name"] == "Bilal Khan", "sale carries customer")
    s_walkin = ss.create_sale(items=[{"product_id": pb, "qty": 1}], cashier_id=1,
                              cashier_name="Cashier")
    check(ctx.db.query_one("SELECT customer_id FROM sales WHERE id=?",
                           (s_walkin["id"],))["customer_id"] is None, "walk-in customer_id NULL")

    print("\n[customers] purchase history aggregates products")
    ss.create_sale(items=[{"product_id": pa, "qty": 1}, {"product_id": pb, "qty": 1}],
                   cashier_id=1, cashier_name="Cashier", customer_id=a, customer_name="Bilal Khan")
    hist = cs.history(a)
    prods = {p["product"]: p for p in hist["products"]}
    check(hist["visits"] == 2, "2 visits recorded")
    check(prods["Engine Oil"]["qty"] == 3 and prods["Engine Oil"]["visits"] == 2,
          "Engine Oil qty 3 across 2 visits")
    check("Gear Oil" in prods, "Gear Oil in history")
    check(hist["total_spent"] == 20000 + 18000, "total spent = 20000 + 18000")
    ctx.db.execute("UPDATE products SET is_active=0 WHERE id=?", (pb,))

    print("\n[customers] search + manage")
    check(a in [x["id"] for x in cs.search_min("Bilal")], "search by name")
    check(c in [x["id"] for x in cs.search_min("0311")], "search by phone")
    cs.update(a, {"phone": "0345-0000000"})
    check(cs.get(a)["phone"] == "03450000000", "update normalises phone")
    cs.set_active(a, False)
    check(a not in [x["id"] for x in cs.list_customers(only_active=True)["rows"]],
          "inactive hidden from active list")

    print("\n[recovery] back-dated recovery, history list + reverse")
    rc = cs.create({"name": "Udhaar Customer"})
    rcid = rc["id"] if isinstance(rc, dict) else rc
    ss.create_sale(items=[{"product_id": pa, "qty": 1}], cashier_id=1,
                   cashier_name="Cashier", payment_method="Debt",
                   customer_id=rcid, customer_name="Udhaar Customer")
    owed = cs.balance_owed(rcid)
    check(owed == 10000, "debt sale leaves Rs 100 owed")
    payid = cs.record_payment(rcid, 4000, method="Cash", payment_date="2026-09-20")
    check(cs.balance_owed(rcid) == 6000, "recovery of 4000 lowers balance to 6000")
    rlist = cs.list_recoveries(date_from="2026-09-01", date_to="2026-09-30")
    check(len(rlist["rows"]) == 1 and rlist["rows"][0]["date"].startswith("2026-09-20"),
          "recovery shows under its back-dated date")
    print("\n[recovery] edit a recovery: amount + reassign to another customer")
    # a second udhaar customer, also owing 10000
    rc2 = cs.create({"name": "Second Udhaar"})
    rcid2 = rc2["id"] if isinstance(rc2, dict) else rc2
    ss.create_sale(items=[{"product_id": pa, "qty": 1}], cashier_id=1,
                   cashier_name="Cashier", payment_method="Debt",
                   customer_id=rcid2, customer_name="Second Udhaar")
    # change the amount 4000 -> 7000 on the original recovery
    cs.update_payment(payid, amount_minor=7000)
    check(cs.balance_owed(rcid) == 3000, "amount edit (7000) lowers original balance to 3000")
    # now it was charged to the WRONG customer — move it to rcid2
    cs.update_payment(payid, customer_id=rcid2)
    check(cs.balance_owed(rcid) == 10000, "old customer's balance restored after reassign")
    check(cs.balance_owed(rcid2) == 3000, "new customer's balance reduced by the 7000")
    # put it back on the original customer for the reverse test
    cs.update_payment(payid, customer_id=rcid, amount_minor=4000)

    cs.reverse_payment(payid)
    check(cs.balance_owed(rcid) == 10000, "reverse restores the full balance")
    check(len(cs.list_recoveries(date_from="2026-09-01", date_to="2026-09-30")["rows"]) == 0,
          "reversed recovery no longer listed")

    print("\n[opening] editable opening-balance date on the ledger")
    oc = cs.create({"name": "Opening Dated", "opening_debt_minor": 200000,
                    "opening_debt_date": "2026-07-01"})
    ocid = oc["id"] if isinstance(oc, dict) else oc
    orow = [c for c in cs.debt_ledger(ocid)["charges"]
            if c["ref"].startswith("Opening")][0]
    check(orow["date"].startswith("2026-07-01"), "opening line dated to the chosen date")
    cs.update(ocid, {"opening_debt_date": "2026-04-01"})
    orow2 = [c for c in cs.debt_ledger(ocid)["charges"]
             if c["ref"].startswith("Opening")][0]
    check(orow2["date"].startswith("2026-04-01"), "editing the opening date updates the ledger")
    check(cs.balance_owed(ocid) == 200000, "changing the date leaves the balance untouched")

    print("\n[payout] pay a customer back when we owe them")
    po = cs.create({"name": "Owed Customer"})
    poid = po["id"] if isinstance(po, dict) else po
    # put them in credit: record a recovery with no debt -> balance goes negative
    cs.record_payment(poid, 5000, method="Cash")
    check(cs.balance_owed(poid) == -5000, "customer is Rs 50 in credit (we owe them)")
    pay_id = cs.record_payout(poid, 5000, method="Cash", payout_date="2026-09-10 12:00:00")
    check(cs.balance_owed(poid) == 0, "paying them back settles the credit to zero")
    lp = cs.list_payouts(date_from="2026-09-01", date_to="2026-09-30")
    check(len(lp["rows"]) == 1 and lp["rows"][0]["customer"] == "Owed Customer"
          and lp["rows"][0]["amount"] == 5000,
          "payout is listed with the customer's name and amount")
    cs.reverse_payout(pay_id)
    check(cs.balance_owed(poid) == -5000, "reversing the payout puts the credit back")
    check(len(cs.list_payouts(date_from="2026-09-01", date_to="2026-09-30")["rows"]) == 0,
          "reversed payout no longer listed")

    print("\n[ledger] customer ledger shows every transaction type + right balance")
    led = cs.debt_ledger(poid)
    # this customer has: a 5000 recovery (credit). after the payout reversal, that's it.
    cs.record_payout(poid, 2000, method="Cash", payout_date="2026-09-20 12:00:00")
    led = cs.debt_ledger(poid)
    check("payouts" in led and len(led["payouts"]) == 1 and led["payouts"][0]["amount"] == 2000,
          "ledger includes payouts")
    check(len(led["payments"]) == 1, "ledger includes the recovery")
    # balance = charged(0) + payout(2000) − paid(5000) = −3000 (we still owe 3000)
    check(led["balance"] == -3000 and led["balance"] == cs.balance_owed(poid),
          "ledger balance includes payouts and matches balance_owed")

    print("\n[ledger] opening balance brought forward for a date range")
    bf = cs.create({"name": "Brought Forward", "opening_debt_minor": 100000,
                    "opening_debt_date": "2026-01-01"})
    bfid = bf["id"] if isinstance(bf, dict) else bf
    cs.record_payment(bfid, 30000, method="Cash", payment_date="2026-02-10 10:00:00")
    cs.record_payment(bfid, 20000, method="Cash", payment_date="2026-03-15 10:00:00")
    cs.record_payout(bfid, 1000, method="Cash", payout_date="2026-03-20 10:00:00")
    allr = cs.debt_ledger(bfid)
    check(allr["opening_balance"] == 0 and allr["closing_balance"] == allr["balance"],
          "all dates: no brought-forward, closing = balance")
    mar = cs.debt_ledger(bfid, date_from="2026-03-01", date_to="2026-03-31")
    check(mar["opening_balance"] == 70000,
          "March: opening = record opening 100000 − Feb recovery 30000")
    check(len(mar["charges"]) == 0 and len(mar["payments"]) == 1
          and len(mar["payouts"]) == 1, "March: only March rows listed")
    check(mar["closing_balance"] == 51000 == mar["balance"] == cs.balance_owed(bfid),
          "March: closing 51000 matches balance_owed")
    jan = cs.debt_ledger(bfid, date_from="2026-01-01", date_to="2026-01-31")
    check(jan["opening_balance"] == 0 and len(jan["charges"]) == 1
          and jan["closing_balance"] == 100000,
          "range starting on the opening date lists it as a row instead")

    print("\n[ledger] an advance (negative opening) appears on the ledger")
    adv = cs.create({"name": "Advance Holder", "opening_debt_minor": -5000,
                     "opening_debt_date": "2026-01-01"})
    advid = adv["id"] if isinstance(adv, dict) else adv
    al = cs.debt_ledger(advid)
    check(any((p.get("ref") or "").startswith("Opening") for p in al["payments"]),
          "advance listed as a credit line")
    check(al["balance"] == -5000 == cs.balance_owed(advid),
          "ledger balance (−5000) matches balance_owed")
    check(cs.debt_ledger(advid, date_from="2026-06-01",
                         date_to="2026-06-30")["opening_balance"] == -5000,
          "advance carried into a later range's opening balance")

    print("\n[customers] future-dated recovery / payout rejected")
    from datetime import date, timedelta
    _future = (date.today() + timedelta(days=90)).isoformat()
    _fc = cs.create({"name": "FutureCust"})
    try:
        cs.record_payment(_fc, 1000, method="Cash", payment_date=_future)
        check(False, "future recovery date should raise")
    except ValidationError:
        check(True, "record_payment rejects a future date")
    try:
        cs.record_payout(_fc, 1000, method="Cash", payout_date=_future + " 12:00:00")
        check(False, "future payout date should raise")
    except ValidationError:
        check(True, "record_payout rejects a future date")

    print("\n[balance] list / totals balance includes payouts (regression)")
    # Bug: the customer list and 'Owed by customers' total omitted payouts
    # (cash paid back to the customer), so they under-reported the balance that
    # the ledger dialog showed. All reads must agree.
    pm = ps.create({"name": "Payout Oil", "sale_price_minor": 10000,
                    "purchase_price_minor": 6000, "stock_qty": 100})
    mc = cs.create({"name": "Mismatch Cust"})
    mcid = mc["id"] if isinstance(mc, dict) else mc
    ss.create_sale(items=[{"product_id": pm, "qty": 2}], cashier_id=1,
                   cashier_name="Cashier", payment_method="Debt",
                   customer_id=mcid, customer_name="Mismatch Cust")
    cs.record_payout(mcid, 5000, method="Cash", payout_date="2026-09-15 12:00:00")
    truth = cs.balance_owed(mcid)
    check(truth == 25000, "balance_owed = 20000 debt + 5000 payout")
    check(cs.debt_ledger(mcid)["balance"] == truth, "ledger balance matches balance_owed")
    lrow = [r for r in cs.list_customers(search="Mismatch Cust")["rows"]
            if r["id"] == mcid][0]
    check(lrow["balance_owed"] == truth,
          "LIST balance_owed includes payouts (matches the ledger dialog)")
    check(cs.list_totals(search="Mismatch Cust")["receivable"] == truth,
          "list_totals receivable includes payouts")

    print("\n[delete-guard] a customer with history cannot be deleted, only deactivated")
    # A permanent delete cascades customer_payments/customer_payouts (real cash
    # movements), changing cash in hand. So only a customer with NO history may
    # be hard-deleted; anyone with history must be deactivated instead.
    empty = cs.create({"name": "Deletable Empty"})
    empty_id = empty["id"] if isinstance(empty, dict) else empty
    check(cs.has_history(empty_id) is False, "brand-new customer has no history")
    cs.delete(empty_id)
    check(ctx.db.query_one("SELECT 1 FROM customers WHERE id=?", (empty_id,)) is None,
          "a customer with no history can be permanently deleted")
    hc = cs.create({"name": "Has History"})
    hcid = hc["id"] if isinstance(hc, dict) else hc
    ss.create_sale(items=[{"product_id": pa, "qty": 1}], cashier_id=1,
                   cashier_name="Cashier", payment_method="Debt",
                   customer_id=hcid, customer_name="Has History")
    check(cs.has_history(hcid) is True, "a customer with a sale has history")
    try:
        cs.delete(hcid); check(False, "deleting a customer with history should raise")
    except ValidationError:
        check(True, "delete blocked for a customer with history")
    check(ctx.db.query_one("SELECT 1 FROM customers WHERE id=?", (hcid,)) is not None,
          "the customer (and their records) survive the blocked delete")
    ob = cs.create({"name": "Opening Only", "opening_debt_minor": 5000})
    obid = ob["id"] if isinstance(ob, dict) else ob
    check(cs.has_history(obid) is True, "a non-zero opening balance counts as history")

    print("\n[deactivate] a deactivated customer with a balance stays visible + in totals")
    # hcid owes 10000. Deactivating must NOT hide the debt or change the total.
    before = cs.list_totals()["receivable"]
    cs.set_active(hcid, False)
    after = cs.list_totals()["receivable"]
    check(after == before,
          "deactivating an owing customer does NOT change the receivable total")
    actives = [r["id"] for r in cs.list_customers(only_active=True, limit=100000)["rows"]]
    check(hcid in actives,
          "a deactivated customer with a balance still shows in the active list")
    cs.record_payment(hcid, 10000, method="Cash")  # settle the debt
    check(cs.balance_owed(hcid) == 0, "balance settled to zero")
    actives = [r["id"] for r in cs.list_customers(only_active=True, limit=100000)["rows"]]
    check(hcid not in actives,
          "once settled, the deactivated customer drops off the active list")

    print("\n[show-inactive] the Show-inactive view lists ONLY deactivated customers")
    # hcid is now deactivated + settled. Add a fresh ACTIVE customer and confirm
    # the inactive-only view shows the deactivated one but not the active one.
    _a = cs.create({"name": "Still Active"}); act = _a["id"] if isinstance(_a, dict) else _a
    inact_rows = cs.list_customers(only_active=False, inactive_only=True, limit=100000)["rows"]
    inact_ids = [r["id"] for r in inact_rows]
    check(hcid in inact_ids, "deactivated customer appears under Show inactive")
    check(act not in inact_ids, "an active customer does NOT appear under Show inactive")
    check(all(r["is_active"] == 0 for r in inact_rows),
          "every row in the Show-inactive view is inactive")

    ctx.shutdown()
    n = sum(_r); print(f"\n==== {n}/{len(_r)} checks passed ====")
    return 0 if n == len(_r) else 1


if __name__ == "__main__":
    sys.exit(main())
