"""Headless tests for returns/refunds: lookup, partial + full returns (ledger),
stock restore, over-return guard, and net-of-returns reporting."""
from __future__ import annotations

import sys
import tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lubripos.app_context import AppContext
from lubripos.config import Config
from lubripos.core.exceptions import ValidationError
from lubripos.services.product_service import ProductService
from lubripos.services.report_service import ReportService
from lubripos.services.sale_service import SaleService

PASS, FAIL = "\033[92mPASS\033[0m", "\033[91mFAIL\033[0m"
_r: list[bool] = []


def check(c, label):
    _r.append(bool(c))
    print(f"  {PASS if c else FAIL}  {label}")


def main() -> int:
    cfg = Config(data_root=Path(tempfile.mkdtemp())); cfg.ensure_dirs()
    ctx = AppContext(config=cfg)
    today = date.today().isoformat()
    ps = ProductService(ctx.db)
    ss = SaleService(ctx.db)

    pid = ps.create({"name": "Oil", "sale_price_minor": 10000,
                     "purchase_price_minor": 6000, "stock_qty": 10})
    sale = ss.create_sale(items=[{"product_id": pid, "qty": 5}], cashier_id=1,
                          cashier_name="Saad", payment_method="Cash")
    inv = sale["invoice_no"]
    item_id = ss.get_sale(sale["id"])["items"][0]["id"]

    print("\n[returns] lookup + partial return")
    check(ss.get_by_invoice(inv)["invoice_no"] == inv, "get_by_invoice finds the sale")
    check(ss.get_by_invoice("INV-NOPE") is None, "unknown invoice -> None")
    check(ps.get(pid)["stock_qty"] == 5, "stock 5 after selling 5")
    res = ss.create_return(sale["id"], [{"sale_item_id": item_id, "qty": 2}])
    check(res["refund_minor"] == 20000, "partial refund = 2 x 10000")
    check(ps.get(pid)["stock_qty"] == 7, "2 returned to stock -> 7")
    check(ss.get_sale(sale["id"])["items"][0]["returned_qty"] == 2, "returned_qty tracked")

    print("\n[returns] over-return guard")
    try:
        ss.create_return(sale["id"], [{"sale_item_id": item_id, "qty": 4}])
        check(False, "over-return should raise")
    except ValidationError:
        check(True, "cannot return more than remaining")

    print("\n[returns] day-close nets refunds out")
    dsr = ReportService(ctx.db).daily_sales(today)
    sm = {s["label"]: s["value"] for s in dsr["summary"]}
    # gross 5x10000=50000, refunds 20000
    check(sm["Gross sales"] == 50000 and sm["Refunds"] == 20000,
          "day-close: gross 50000, refunds 20000")
    rsec = {s["name"]: s for s in dsr["sections"]}["Returns"]
    check(rsec["total"] == 20000 and len(rsec["rows"]) == 1, "day-close Returns section shows the refund")

    print("\n[returns] profit is net of returned margin")
    prof = ReportService(ctx.db).profit(today, today)
    pm = {s["label"]: s["value"] for s in prof["summary"]}
    # gross profit 5x(10000-6000)=20000; returned margin 2x4000=8000 -> net 12000
    check(pm["Refunds (returns)"] == 20000, "profit shows refunds")
    check(pm["Net profit (after returns)"] == 12000, "net profit nets the returned margin")

    print("\n[returns] full return restores all stock")
    ss.create_return(sale["id"], [{"sale_item_id": item_id, "qty": 3}])
    check(ps.get(pid)["stock_qty"] == 10, "all 5 returned -> stock back to 10")

    print("\n[returns] manual return date + history list")
    pid2 = ps.create({"name": "Grease", "sale_price_minor": 5000,
                      "purchase_price_minor": 3000, "stock_qty": 20})
    sale2 = ss.create_sale(items=[{"product_id": pid2, "qty": 4}], cashier_id=1,
                           cashier_name="Saad", payment_method="Cash")
    it2 = ss.get_sale(sale2["id"])["items"][0]["id"]
    rb = ss.create_return(sale2["id"], [{"sale_item_id": it2, "qty": 1}],
                          return_date="2026-09-15")
    hist = ss.list_returns(date_from="2026-09-01", date_to="2026-09-30")
    check(len(hist["rows"]) == 1 and hist["rows"][0]["date"].startswith("2026-09-15"),
          "back-dated return shows under its chosen date")
    check(ps.get(pid2)["stock_qty"] == 17, "1 returned -> stock 17")

    print("\n[returns] edit a return's date + method (not quantities)")
    ss.update_return(rb["return_id"], return_date="2026-08-01", method="Bank")
    aug = ss.list_returns(date_from="2026-08-01", date_to="2026-08-31")
    check(len(aug["rows"]) == 1 and aug["rows"][0]["method"] == "Bank",
          "edited return moves to its new date with the new method")
    check(len(ss.list_returns(date_from="2026-09-01", date_to="2026-09-30")["rows"]) == 0,
          "no longer under the old September date")
    check(ps.get(pid2)["stock_qty"] == 17, "editing metadata leaves stock untouched (17)")
    ss.update_return(rb["return_id"], return_date="2026-09-15")  # move back for reverse test

    print("\n[returns] reverse a return undoes stock + ledger")
    ss.reverse_return(rb["return_id"])
    check(ps.get(pid2)["stock_qty"] == 16, "reverse pulls the returned unit back -> 16")
    check(ss.get_sale(sale2["id"])["items"][0]["returned_qty"] == 0,
          "reverse clears returned_qty")
    check(len(ss.list_returns(date_from="2026-09-01", date_to="2026-09-30")["rows"]) == 0,
          "reversed return no longer listed")

    print("\n[returns] refund credited to a customer's ledger (not cash)")
    from lubripos.services.customer_service import CustomerService
    cs = CustomerService(ctx.db, ctx.audit)
    rc = cs.create({"name": "Regular Ledger"})
    rcid = rc["id"] if isinstance(rc, dict) else rc
    ss.create_sale(items=[{"product_id": pid2, "qty": 2}], cashier_id=1,
                   cashier_name="S", payment_method="Debt",
                   customer_id=rcid, customer_name="Regular Ledger")
    owed0 = cs.balance_owed(rcid)
    check(owed0 == 10000, "customer owes Rs 100 from the debt sale")
    creditret = ss.create_no_receipt_return(
        [{"product_id": pid2, "qty": 1, "refund_minor": 5000}], credit_customer_id=rcid)
    check(cs.balance_owed(rcid) == 5000, "ledger-credit return lowers the tab by Rs 50")
    ss.reverse_return(creditret["return_id"])
    check(cs.balance_owed(rcid) == 10000, "reversing the credit return restores the tab")

    print("\n[returns] cash refund leaves the till; bank refund does not")
    from lubripos.services.cash_service import CashService
    cash = CashService(ctx.db)
    pid3 = ps.create({"name": "Coolant", "sale_price_minor": 4000,
                      "purchase_price_minor": 2000, "stock_qty": 20})
    s3 = ss.create_sale(items=[{"product_id": pid3, "qty": 3}], cashier_id=1,
                        cashier_name="S", payment_method="Cash")
    it3 = ss.get_sale(s3["id"])["items"][0]["id"]
    before = cash.reconciliation("2026-09-20")["refunds"]
    ss.create_return(s3["id"], [{"sale_item_id": it3, "qty": 1}],
                     method="Cash", return_date="2026-09-20")
    after_cash = cash.reconciliation("2026-09-20")["refunds"]
    check(after_cash - before == 4000, "a CASH refund is deducted from the till (4000)")
    ss.create_return(s3["id"], [{"sale_item_id": it3, "qty": 1}],
                     method="Bank", return_date="2026-09-20")
    after_bank = cash.reconciliation("2026-09-20")["refunds"]
    check(after_bank == after_cash, "a BANK refund does NOT touch the till")


    print("\n[returns #1] refund is NET of the sale's discounts, not list price")
    pidd = ps.create({"name": "Filter", "sale_price_minor": 10000,
                      "purchase_price_minor": 6000, "stock_qty": 20})
    # per-line discount: 4 @ 10000 less Rs 80 line discount -> line total 32000
    sd1 = ss.create_sale(items=[{"product_id": pidd, "qty": 4, "discount_minor": 8000}],
                         cashier_id=1, cashier_name="S", payment_method="Cash")
    itd1 = ss.get_sale(sd1["id"])["items"][0]["id"]
    rd1 = ss.create_return(sd1["id"], [{"sale_item_id": itd1, "qty": 2}])
    # net paid = 32000/4 = 8000/unit; 2 units -> 16000 (NOT the old 2x10000=20000)
    check(rd1["refund_minor"] == 16000, "line-discounted return refunds net (16000, not 20000)")
    # bill-level discount: 4 @ 10000, Rs 40 off the whole bill -> net 36000 of 40000
    sd2 = ss.create_sale(items=[{"product_id": pidd, "qty": 4}], discount_minor=4000,
                         cashier_id=1, cashier_name="S", payment_method="Cash")
    itd2 = ss.get_sale(sd2["id"])["items"][0]["id"]
    rd2 = ss.create_return(sd2["id"], [{"sale_item_id": itd2, "qty": 2}])
    # 40000 * 36000/40000 * 2/4 = 18000
    check(rd2["refund_minor"] == 18000, "bill-discounted return refunds net (18000, not 20000)")
    # a FULL return of a discounted sale nets profit back to 0 in the report
    sd3 = ss.create_sale(items=[{"product_id": pidd, "qty": 2, "discount_minor": 4000}],
                         cashier_id=1, cashier_name="S", payment_method="Cash",
                         sale_date="2026-07-10 10:00:00")
    itd3 = ss.get_sale(sd3["id"])["items"][0]["id"]
    ss.create_return(sd3["id"], [{"sale_item_id": itd3, "qty": 2}], return_date="2026-07-10")
    pj = {s["label"]: s["value"] for s in ReportService(ctx.db).profit("2026-07-10", "2026-07-10")["summary"]}
    check(pj["Net profit (after returns)"] == 0, "full return of a discounted sale -> net profit 0")

    print("\n[dashboard #2] sales & profit are net of returns")
    from lubripos.services.dashboard_service import DashboardService
    dds = DashboardService(ctx.db)
    pidx = ps.create({"name": "Wiper", "sale_price_minor": 10000,
                      "purchase_price_minor": 6000, "stock_qty": 20})
    base = dds.summary(today, today)   # other today-dated activity already exists
    sdx = ss.create_sale(items=[{"product_id": pidx, "qty": 5}], cashier_id=1,
                         cashier_name="S", payment_method="Cash")
    itx = ss.get_sale(sdx["id"])["items"][0]["id"]
    ss.create_return(sdx["id"], [{"sale_item_id": itx, "qty": 2}])
    s = dds.summary(today, today)
    # this sale+return adds: net sales 50000-20000=30000; net profit
    # (5x4000) - (2x4000) = 12000. Assert the DELTA so other test data doesn't skew it.
    check(s["today_sales_minor"] - base["today_sales_minor"] == 30000,
          "dashboard sales net of returns (+30000)")
    check(s["today_profit_minor"] - base["today_profit_minor"] == 12000,
          "dashboard profit net of returned margin (+12000)")

    print("\n[returns #3] editing a refund across the cash<->ledger boundary is refused")
    cs2 = CustomerService(ctx.db, ctx.audit)
    lc = cs2.create({"name": "Ledger Guard"}); lcid = lc["id"] if isinstance(lc, dict) else lc
    pidl = ps.create({"name": "Belt", "sale_price_minor": 5000,
                      "purchase_price_minor": 3000, "stock_qty": 10})
    sl = ss.create_sale(items=[{"product_id": pidl, "qty": 2}], cashier_id=1,
                        cashier_name="S", payment_method="Cash")
    itl = ss.get_sale(sl["id"])["items"][0]["id"]
    lret = ss.create_return(sl["id"], [{"sale_item_id": itl, "qty": 1}],
                            credit_customer_id=lcid)  # a Ledger refund
    try:
        ss.update_return(lret["return_id"], method="Cash")
        check(False, "cross-boundary method edit should raise")
    except ValidationError:
        check(True, "cannot flip a Ledger refund to Cash via edit")
    ss.update_return(lret["return_id"], notes="typo fixed")  # same-side edit still works
    check(ss.return_detail(lret["return_id"])["method"] == "Ledger", "Ledger method preserved on a note-only edit")

    print("\n[future-date guard] entry rejected")
    from datetime import date as _date, timedelta as _td
    _fut = (_date.today() + _td(days=100)).isoformat()
    _rsale = ss.create_sale(items=[{"product_id": pid, "qty": 1}], cashier_id=1,
                            cashier_name="C")
    _rit = ss.get_sale(_rsale["id"])["items"][0]["id"]
    try:
        ss.create_return(_rsale["id"], [{"sale_item_id": _rit, "qty": 1}],
                         return_date=_fut)
        check(False, "future return date should raise")
    except ValidationError:
        check(True, "create_return rejects a future date")
    ctx.shutdown()
    n = sum(_r)
    print(f"\n==== {n}/{len(_r)} checks passed ====")
    return 0 if n == len(_r) else 1


if __name__ == "__main__":
    sys.exit(main())
