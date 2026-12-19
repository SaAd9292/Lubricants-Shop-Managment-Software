"""Headless tests for the Product History report as one combined stock ledger."""
from __future__ import annotations

import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openpyxl import load_workbook

from lubripos.app_context import AppContext
from lubripos.config import Config
from lubripos.reports.report_exporter import to_pdf, to_xlsx
from lubripos.services.company_service import CompanyService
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
    week_ago = (date.today() - timedelta(days=7)).isoformat()
    yesterday = (date.today() - timedelta(days=1)).isoformat()

    products, suppliers = ProductService(db), SupplierService(db)
    purchases, sales, rs = PurchaseService(db), SaleService(db), ReportService(db)
    pid = products.create({"name": "ALTO VXR", "sale_price_minor": 50000,
                           "purchase_price_minor": 35000, "stock_qty": 5})
    sup = suppliers.create({"name": "Khan Traders"})

    purchases.create_purchase(supplier_id=sup, supplier_invoice_no="KT-9",
                              items=[{"product_id": pid, "qty": 10,
                                      "unit_cost_minor": 35000}])          # 15
    sale = sales.create_sale(items=[{"product_id": pid, "qty": 4}],
                             cashier_id=1, cashier_name="Saad")            # 11
    item_id = sales.get_sale(sale["id"])["items"][0]["id"]
    sales.create_return(sale["id"], [{"sale_item_id": item_id, "qty": 1}])  # 12
    purchases.create_purchase_return(supplier_id=sup, items=[
        {"product_id": pid, "qty": 2, "unit_cost_minor": 35000}])          # 10
    products.adjust_stock(pid, 9, "damaged can")                           # 9
    products.update(pid, {"stock_qty": 8})                                  # 8

    print("\n[product history] single combined ledger")
    r = rs.product_history(pid, week_ago, today)
    check(r.get("layout") != "sections" and "sections" not in r,
          "no separate sections — one flat ledger")
    rows = r["rows"]
    types = [x["type"] for x in rows]
    check(types[0] == "Opening stock" and rows[0]["balance"] == 5,
          "first row is the opening stock (5)")
    for t in ("Purchase", "Sale", "Sale return", "Purchase return", "Adjustment"):
        check(t in types, f"ledger includes a {t} row")
    check(types.count("Adjustment") == 2, "stock-take AND product-form edit both shown")
    check(rows[-1]["balance"] == 8 == products.get(pid)["stock_qty"],
          "running balance closes on the real current stock")
    pur = next(x for x in rows if x["type"] == "Purchase")
    check(pur["ref"] == "KT-9" and pur["party"] == "Khan Traders" and pur["qty_in"] == 10,
          "purchase row shows supplier ref, supplier, qty in")
    sl = next(x for x in rows if x["type"] == "Sale")
    check(sl["ref"] == sale["invoice_no"] and sl["qty_out"] == 4 and sl["amount"] == 200000,
          "sale row shows invoice, qty out, amount")
    sm = {s["label"]: s["value"] for s in r["summary"]}
    check(sm["Opening stock"] == 5 and sm["Closing stock"] == 8
          and sm["Total in (qty)"] == 11 and sm["Total out (qty)"] == 8,
          "summary opening/in/out/closing add up")

    print("\n[product history] range ending before today's movements")
    r2 = rs.product_history(pid, week_ago, yesterday)
    check(len(r2["rows"]) == 1 and r2["rows"][0]["balance"] == 5,
          "past range shows only the opening stock, computed back from today")

    print("\n[stock report] date range with opening / in / out / closing")
    other = products.create({"name": "Other", "sale_price_minor": 100,
                             "purchase_price_minor": 50, "stock_qty": 3})
    st = rs.stock(date_from=week_ago, date_to=today)
    keys = [c["key"] for c in st["columns"]]
    check(all(k in keys for k in ("opening", "qty_in", "qty_out", "closing")),
          "ranged stock report has Opening/In/Out/Closing columns")
    row = next(x for x in st["rows"] if x["id"] == pid)
    check(row["opening"] == 5 and row["qty_in"] == 11 and row["qty_out"] == 8
          and row["closing"] == 8, "ALTO row: opening 5, in 11, out 8, closing 8")
    check(row["value"] == 8 * products.get(pid)["purchase_price_minor"],
          "value follows closing stock")
    orow = next(x for x in st["rows"] if x["id"] == other)
    check(orow["opening"] == orow["closing"] == 3, "untouched product: opening = closing")
    check([x["row_no"] for x in st["rows"]] == list(range(1, len(st["rows"]) + 1)),
          "# is a running row number")
    st2 = rs.stock(date_from=week_ago, date_to=yesterday)
    row2 = next(x for x in st2["rows"] if x["id"] == pid)
    check(row2["opening"] == row2["closing"] == 5 and row2["qty_in"] == 0,
          "past range: closing is the stock back then, not today's")
    snap = rs.stock()
    check("opening" not in [c["key"] for c in snap["columns"]]
          and next(x for x in snap["rows"] if x["id"] == pid)["stock_qty"] == 8,
          "no dates -> plain snapshot as before")
    products.adjust_stock(other, -2, "oversold")
    neg = {s["label"]: s["value"] for s in rs.stock()["summary"]}
    check(neg.get("Products with negative stock") == 1, "negative stock is counted")

    print("\n[product history] exports")
    company = CompanyService(db).get_company()
    pdf, xlsx = tmp / "ph.pdf", tmp / "ph.xlsx"
    to_pdf(r, company, pdf)
    to_xlsx(r, company, xlsx)
    check(pdf.exists() and pdf.stat().st_size > 0, "PDF export works")
    ws = load_workbook(xlsx).active
    vals = [c.value for row in ws.iter_rows() for c in row]
    check("Opening stock" in vals and "Sale return" in vals, "Excel export has ledger rows")

    ctx.shutdown()
    n = sum(_r)
    print(f"\n==== {n}/{len(_r)} checks passed ====")
    return 0 if n == len(_r) else 1


if __name__ == "__main__":
    sys.exit(main())
