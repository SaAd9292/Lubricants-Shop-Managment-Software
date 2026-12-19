"""Headless tests for the reporting engine + exporters."""
from __future__ import annotations

import sys
import tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openpyxl import load_workbook

from lubripos.app_context import AppContext
from lubripos.config import Config
from lubripos.reports.report_exporter import to_pdf, to_xlsx
from lubripos.services.company_service import CompanyService
from lubripos.services.expense_service import ExpenseService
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
    today = date.today().isoformat()

    company = CompanyService(db)
    products = ProductService(db)
    suppliers = SupplierService(db)
    purchases = PurchaseService(db)
    sales = SaleService(db)
    expenses = ExpenseService(db)
    rs = ReportService(db)

    company.update_tax({"tax_enabled": 1, "tax_rate_bps": 1700, "tax_inclusive": 0})
    a = products.create({"name": "Prod A", "sale_price_minor": 30000,
                         "purchase_price_minor": 25000, "stock_qty": 100})
    b = products.create({"name": "Prod B", "sale_price_minor": 27000,
                         "purchase_price_minor": 22000, "stock_qty": 100})

    # sale today: A x2 + B x1 -> subtotal 87000, tax 14790, grand 101790
    sales.create_sale(items=[{"product_id": a, "qty": 2}, {"product_id": b, "qty": 1}],
                      cashier_id=1, cashier_name="Saad")
    # purchase AFTER sale (so sale cost snapshot stays 25000)
    sid = suppliers.create({"name": "Khan Traders"})
    purchases.create_purchase(supplier_id=sid,
                              items=[{"product_id": a, "qty": 10, "unit_cost_minor": 24000}])
    expenses.create({"expense_date": today + " 00:00:00", "category": "Rent",
                     "amount_minor": 500000, "description": "rent"}, user_id=1)

    print("\n[report] daily sales (day close)")
    d = rs.daily_sales(today)
    check(d.get("layout") == "day_close", "daily report uses day-close layout")
    sm = {s["label"]: s["value"] for s in d["summary"]}
    check(sm["Invoices"] == 1 and sm["Gross sales"] == 101790 and sm["Tax collected"] == 14790,
          "day-close summary totals")
    secs = {s["name"]: s for s in d["sections"]}
    cps = secs["Cash & paid sales (by bill)"]
    check(cps["total"] == 101790, "paid sales totalled BY BILL = bill grand total (incl tax)")
    check(len(cps["rows"]) == 1 and "invoice" in cps["rows"][0]
          and "amount" in cps["rows"][0],
          "DSR lists one row per bill (not per product)")
    check("Udhaar (credit sales) — not in cash" in secs,
          "DSR has a separate udhaar (credit) section")
    check(secs["Money received"]["total"] == 101790, "money received total 101790")
    check(secs["Expenses"]["total"] == 500000, "expenses section total 500000")
    check("Purchases (stock received)" in secs, "DSR has a Purchases section")
    check(secs["Purchases (stock received)"]["total"] == 10 * 24000
          and len(secs["Purchases (stock received)"]["rows"]) == 1,
          "purchases section lists today's purchase with its total")

    print("\n[report] monthly sales (by day + by product)")
    m = rs.monthly_sales(int(today[:4]), int(today[5:7]))
    check(m.get("layout") == "sections", "monthly report uses sections layout")
    msm = {s["label"]: s["value"] for s in m["summary"]}
    check(msm["Grand Total"] == 101790, "monthly grand total matches")
    msec = {s["name"]: s for s in m["sections"]}
    check(msec["By day"]["total"] == 101790, "monthly by-day total 101790")
    check(msec["By product"]["total"] == 87000
          and any(r["product"] == "Prod A" for r in msec["By product"]["rows"]),
          "monthly by-product breakdown includes product names")

    print("\n[report] profit")
    p = rs.profit(today, today)
    psm = {s["label"]: s["value"] for s in p["summary"]}
    check(psm["Revenue (item totals)"] == 87000, "revenue = item totals")
    check(psm["Cost of goods sold"] == 2 * 25000 + 22000, "COGS uses snapshot cost (72000)")
    check(psm["Gross profit"] == 87000 - 72000, "gross profit 15000")

    print("\n[report] tax")
    t = rs.tax(today, today)
    tsm = {s["label"]: s["value"] for s in t["summary"]}
    check(tsm["Taxable amount"] == 87000 and tsm["Total tax collected"] == 14790, "tax totals")

    print("\n[report] purchases")
    pr = rs.purchases(today, today)
    prsm = {s["label"]: s["value"] for s in pr["summary"]}
    check(prsm["Line items"] == 1 and prsm["Total qty purchased"] == 10
          and prsm["Total purchased"] == 10 * 24000, "purchase totals")
    prow = pr["rows"][0]
    check(prow["qty"] == 10 and prow["unit_cost"] == 24000
          and prow["line_total"] == 10 * 24000 and prow["product"],
          "purchase report is itemized (product + unit cost + line total)")
    check(prow.get("purchase_id"), "each purchase line carries its purchase_id (for drill-down)")


    print("\n[report] expenses")
    e = rs.expenses(today, today)
    esm = {s["label"]: s["value"] for s in e["summary"]}
    check(esm["Total expenses"] == 500000, "expense total")

    print("\n[report] stock + low stock")
    st = rs.stock()
    stsm = {s["label"]: s["value"] for s in st["summary"]}
    # A: stock 100-2+10=108 @24000 ; B: 99 @22000
    check(stsm["Total stock value (at cost)"] == 108 * 24000 + 99 * 22000, "stock value correct")
    ls = rs.low_stock()
    check(ls["summary"][0]["value"] == 0, "no low-stock items (min=0)")

    print("\n[export] PDF + Excel for daily report")
    comp = company.get_company()
    pdf = to_pdf(d, comp, tmp / "daily.pdf")
    check(Path(pdf).is_file() and Path(pdf).stat().st_size > 1000, "PDF generated")
    xlsx = to_xlsx(d, comp, tmp / "daily.xlsx")
    check(Path(xlsx).is_file(), "XLSX generated")
    wb = load_workbook(xlsx)
    ws = wb.active
    found = None
    for row in ws.iter_rows(values_only=True):
        if row and row[0] == "Gross sales":
            found = row[1]
    check(abs((found or 0) - 1017.90) < 0.001, "XLSX day-close Gross sales == 1017.90 (major units)")

    print("\n[product_list] per-brand price list + shape")
    from lubripos.services.taxonomy_service import TaxonomyService
    tax = TaxonomyService(db)
    shell = tax.add_brand("Shell"); kixx = tax.add_brand("Kixx")
    products.create({"name": "Shell A", "brand_id": shell, "sale_price_minor": 1000})
    products.create({"name": "Shell B", "brand_id": shell, "sale_price_minor": 1000})
    products.create({"name": "Kixx A", "brand_id": kixx, "sale_price_minor": 1200})
    pl = rs.product_list()
    by_brand = {}
    for r in pl["rows"]:
        by_brand.setdefault(r["brand"], []).append(r["num"])
    check(by_brand.get("Shell") == [1, 2] and by_brand.get("Kixx") == [1],
          "each brand numbered independently from 1")
    one = rs.product_list(brand_id=kixx)
    check(one["subtitle"] == "Kixx" and [r["num"] for r in one["rows"]] == [1],
          "single-brand list filters + numbers from 1")
    check(pl["key"] == "product_list" and any(c["money"] for c in pl["columns"]),
          "report shape ok (money columns present for the exporter)")

    print("\n[price_list] price-list as of a past date")
    hp = products.create({"name": "History Oil", "brand_id": shell,
                          "purchase_price_minor": 3000, "sale_price_minor": 5000})
    db.execute("INSERT INTO product_price_history (product_id,purchase_price_minor,"
               "sale_price_minor,changed_at) VALUES (?,?,?,?)", (hp, 1000, 1500, "2026-01-01 10:00:00"))
    db.execute("INSERT INTO product_price_history (product_id,purchase_price_minor,"
               "sale_price_minor,changed_at) VALUES (?,?,?,?)", (hp, 2000, 2500, "2026-06-01 10:00:00"))

    def hprice(d):
        return [(r["purchase_price_minor"], r["sale_price_minor"])
                for r in rs.product_list(as_of=d)["rows"] if r["name"] == "History Oil"]
    check(hprice("2026-03-01") == [(1000, 1500)], "as-of shows the price in effect then")
    check(hprice("2026-07-01") == [(2000, 2500)], "as-of picks the latest change on/before the date")
    check(hprice("2025-01-01") == [], "product excluded from a date before it existed")

    print("\n[report] return credited to a customer is NOT counted as a recovery")
    from lubripos.services.customer_service import CustomerService
    cust_s = CustomerService(db)
    cid = cust_s.create({"name": "Rahim"})
    # a REAL cash recovery (money actually collected)
    cust_s.record_payment(cid, 5000, method="Cash", payment_date=today + " 10:00:00",
                          user_id=1)
    # a return CREDITED to the customer's account (store credit, NOT money in):
    # stored as a customer_payment with a return_id + method 'Return credit'
    sales.create_no_receipt_return(
        [{"product_id": a, "qty": 1, "refund_minor": 30000}],
        method="Ledger", credit_customer_id=cid,
        return_date=today + " 11:00:00", user_id=1)
    # a cash refund return (money actually went out) -> should read "Paid"
    sales.create_no_receipt_return(
        [{"product_id": b, "qty": 1, "refund_minor": 20000}],
        method="Cash", return_date=today + " 11:30:00", user_id=1)
    d2 = rs.daily_sales(today)
    s2 = {s["name"]: s for s in d2["sections"]}
    rec = s2["Recoveries (udhaar collected)"]
    check(rec["total"] == 5000, f"recoveries = the cash collected only, not the return credit (got {rec['total']})")
    check(all(r["method"] != "Return credit" for r in rec["rows"]),
          "return credit is not listed as a recovery")
    mr = s2["Money received"]
    check(all("Return credit" not in str(r["method"]) for r in mr["rows"]),
          "return credit is not listed under money received")
    ret_row = next(r for r in s2["Returns"]["rows"] if r.get("amount") == 30000)
    check("Not paid" in ret_row.get("paid", ""),
          "credited return is marked 'Not paid' in the Returns section")
    cash_ret = next(r for r in s2["Returns"]["rows"] if r.get("amount") == 20000)
    check(cash_ret.get("paid", "").startswith("Paid"),
          "cash return is marked 'Paid' in the Returns section")
    # the customer's ledger still reflects the credit (shop owes them): both the
    # 5000 cash payment and the 30000 return credit reduce their debt.
    bal = cust_s.balance_owed(cid)
    check(bal == -(5000 + 30000), f"customer ledger shows the credit: balance {bal} (shop owes them 35000)")

    print("\n[report] paying a customer back shows in the DSR + reduces cash")
    cust_s.record_payout(cid, 4000, method="Cash", account_id=None, account_name=None,
                         notes="", payout_date=today + " 15:00:00", user_id=1)
    d3 = rs.daily_sales(today)
    s3 = {s["name"]: s for s in d3["sections"]}
    check("Customer payouts (paid back)" in s3, "DSR has a Customer payouts section")
    po = s3["Customer payouts (paid back)"]
    check(po["total"] == 4000 and any(r["amount"] == 4000 for r in po["rows"]),
          "the payout is itemised with its amount")
    drawer = {r["item"]: r["amount"] for r in s3["Cash drawer"]["rows"]}
    check(drawer.get("Customer payouts") == -4000, "cash drawer deducts the cash payout")

    ctx.shutdown()
    print("\n[report] purchases — brand filter")
    zic = db.execute("INSERT INTO brands(name) VALUES ('ZIC-T')").lastrowid
    shell = db.execute("INSERT INTO brands(name) VALUES ('SHELL-T')").lastrowid
    db.execute("UPDATE products SET brand_id=? WHERE id=?", (zic, a))
    db.execute("UPDATE products SET brand_id=? WHERE id=?", (shell, b))
    purchases.create_purchase(supplier_id=sid,
                              items=[{"product_id": b, "qty": 4, "unit_cost_minor": 21000}])
    allp = rs.purchases(today, today)
    check(len(allp["rows"]) == 2 and allp["title"] == "Purchase Report",
          "no brand: all lines, plain title")
    zp = rs.purchases(today, today, brand_id=zic)
    zsm = {s["label"]: s["value"] for s in zp["summary"]}
    check([r["product"] for r in zp["rows"]] == ["Prod A"], "ZIC filter keeps only ZIC lines")
    check(zsm["Line items"] == 1 and zsm["Total purchased"] == 10 * 24000,
          "brand-filtered totals only count that brand")
    check(zp["title"] == "ZIC-T Purchase Report", "title names the brand")
    sp = rs.purchases(today, today, brand_id=shell)
    ssm = {s["label"]: s["value"] for s in sp["summary"]}
    check(ssm["Total qty purchased"] == 4 and ssm["Total purchased"] == 4 * 21000,
          "other brand's totals")

    n = sum(_r)
    print(f"\n==== {n}/{len(_r)} checks passed ====")
    return 0 if n == len(_r) else 1


if __name__ == "__main__":
    sys.exit(main())
