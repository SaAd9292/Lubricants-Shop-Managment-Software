"""Reporting engine: 8 reports, one uniform output shape.

Every method returns a dict:
  {key, title, subtitle, columns:[{key,label,align,money}], rows:[{...}], summary:[...]}
Money values are INTEGER minor units; the exporter/preview format them.
"""
from __future__ import annotations

import calendar
import json
from datetime import date
from typing import Any

from ..core.exceptions import NotFoundError
from ..core.money import format_money
from ..core.logging_config import get_logger
from ..core.packs import split_packs
from ..database.connection import Database
from .cash_service import CashService

log = get_logger(__name__)


def _col(key, label, align="left", money=False):
    return {"key": key, "label": label, "align": align, "money": money}


def _audit_stock_delta(action: str, details: str | None) -> tuple[int, str]:
    """(stock change, note) recorded by an audit row, or (0, '') if the row
    didn't change stock / predates stock values being logged."""
    try:
        d = json.loads(details or "{}")
    except (TypeError, ValueError):
        log.warning("Unreadable audit details while reading stock changes")
        return 0, ""
    if action == "ADJUST_STOCK":
        return int(d.get("delta") or 0), (d.get("reason") or "Stock adjustment")
    if "stock_from" in d and "stock_to" in d:
        return int(d["stock_to"]) - int(d["stock_from"]), "Stock edited"
    return 0, ""


class ReportService:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ---- 1. Daily Sales Report (day-close grid) --------------------
    def daily_sales(self, day: str) -> dict[str, Any]:
        """End-of-day close sheet. Returns a multi-section (layout='day_close')
        report: every sale LINE (each sale on its own row), the day's expenses,
        and the money received split BY PAYMENT METHOD (cash / bank / EasyPaisa
        / JazzCash), plus an overall summary. Rendered as a grid on screen and
        as a one-page sheet in PDF/Excel."""
        like = f"{day}%"

        # -- section 1: every sale LINE (each sale on its own row, even when
        #    the same product is sold across several invoices). We also carry the
        #    payment method + customer so the sheet can SPLIT cash-paid lines from
        #    udhaar (credit) lines — credit sales are NOT cash and must sit in
        #    their own section so cash-in-hand reads cleanly.
        line_rows = [dict(r) for r in self.db.query(
            """SELECT s.invoice_no AS invoice, substr(s.sale_date,12,5) AS time,
                  COALESCE(p.name, si.product_name) AS product, si.qty AS qty,
                  si.unit_price_minor AS price, si.line_total_minor AS amount,
                  s.payment_method AS method,
                  COALESCE(NULLIF(TRIM(s.customer_name),''), '—') AS customer
               FROM sale_items si JOIN sales s ON s.id = si.sale_id
               LEFT JOIN products p ON p.id = si.product_id
               WHERE s.status='completed' AND s.sale_date LIKE ?
               ORDER BY s.id, si.id""", (like,))]
        # credit (udhaar) sales also totalled BY BILL — one row per customer's
        # bill (net of discount), the same way cash sales are now shown.
        credit_bill_rows = [dict(r) for r in self.db.query(
            """SELECT invoice_no AS invoice, substr(sale_date,12,5) AS time,
                  COALESCE(NULLIF(TRIM(customer_name),''),'(no name)') AS customer,
                  grand_total_minor AS amount
               FROM sales WHERE status='completed' AND sale_date LIKE ?
                 AND payment_method = 'Debt' ORDER BY id""", (like,))]
        credit_bills_total = sum(r["amount"] for r in credit_bill_rows)

        # Per-BILL totals (one row per invoice, net of its discount) — this is how
        # the shop counts the drawer: by the bill's final amount, not line by line.
        # The discount is already inside each grand_total, so these sum to the real
        # cash collected (no separate discount line to reconcile).
        cash_bill_rows = [dict(r) for r in self.db.query(
            """SELECT invoice_no AS invoice, substr(sale_date,12,5) AS time,
                  COALESCE(NULLIF(TRIM(customer_name),''),'Walk-in') AS customer,
                  grand_total_minor AS amount
               FROM sales WHERE status='completed' AND sale_date LIKE ?
                 AND payment_method != 'Debt' ORDER BY id""", (like,))]
        cash_bills_total = sum(r["amount"] for r in cash_bill_rows)

        # -- section 2: expenses for the day --
        exp_rows = [dict(r) for r in self.db.query(
            """SELECT category, COALESCE(description, '') AS description,
                  amount_minor AS amount
               FROM expenses WHERE expense_date LIKE ?
               ORDER BY amount_minor DESC""", (like,))]
        expense_total = sum(r["amount"] for r in exp_rows)

        # -- returns / refunds for the day --
        ret_rows = [dict(r) for r in self.db.query(
            """SELECT COALESCE(p.name, sri.product_name) AS product, sri.qty AS qty,
                  sri.line_total_minor AS amount,
                  COALESCE(sr.method, 'Cash') AS method
               FROM sale_return_items sri JOIN sale_returns sr ON sr.id = sri.return_id
               LEFT JOIN products p ON p.id = sri.product_id
               WHERE sr.return_date LIKE ?
               ORDER BY sr.id DESC, sri.id""", (like,))]
        # mark each return line Paid (cash/bank went out) vs Not paid (the refund
        # was credited to the customer's account — method 'Ledger' — so no money
        # left the till; the shop now owes that customer).
        for r in ret_rows:
            r["paid"] = "Not paid" if r["method"] == "Ledger" else "Paid"
        refunds_total = sum(r["amount"] for r in ret_rows)

        # -- section 3: money received (real cash/bank IN today) --
        # Money IN = non-Debt SALES + debt REPAYMENTS, grouped by method and by
        # the SPECIFIC account it landed in. Debt sales are not money in (they go
        # on the customer's tab). This gives the owner the total, the cash-vs-bank
        # split, and exactly how much reached each bank / EasyPaisa / JazzCash
        # account.
        _order = {"Cash": 0, "Bank": 1, "EasyPaisa": 2, "JazzCash": 3}
        buckets: dict[tuple[str, str], dict[str, int]] = {}

        def _add(method, account, amount, count):
            key = (method or "Other", account or "")
            b = buckets.setdefault(key, {"amount": 0, "count": 0})
            b["amount"] += int(amount or 0)
            b["count"] += int(count or 0)

        for r in self.db.query(
            """SELECT payment_method AS method,
                  COALESCE(payment_account_name, '') AS account,
                  COUNT(*) AS n, SUM(grand_total_minor) AS amount
               FROM sales WHERE status='completed' AND sale_date LIKE ?
                 AND payment_method != 'Debt'
               GROUP BY payment_method, payment_account_name""", (like,)):
            r = dict(r); _add(r["method"], r["account"], r["amount"], r["n"])
        for r in self.db.query(
            """SELECT COALESCE(method,'Cash') AS method,
                  COALESCE(account_name, '') AS account,
                  COUNT(*) AS n, SUM(amount_minor) AS amount
               FROM customer_payments WHERE payment_date LIKE ?
                 AND return_id IS NULL
               GROUP BY method, account_name""", (like,)):
            r = dict(r); _add(r["method"], r["account"], r["amount"], r["n"])

        # per-method totals (for the cards + the cash/bank split)
        method_totals: dict[str, int] = {}
        for (method, _a), b in buckets.items():
            method_totals[method] = method_totals.get(method, 0) + b["amount"]
        total_received = sum(method_totals.values())

        # detail rows: each method, its per-account lines, and a method subtotal
        # when that method has more than one account.
        pay_detail_rows = []
        for method in sorted({m for m, _ in buckets},
                             key=lambda m: (_order.get(m, 9), m)):
            accts = sorted([(a, b) for (m, a), b in buckets.items() if m == method],
                           key=lambda x: -x[1]["amount"])
            for account, b in accts:
                label = f"{method} — {account}" if account else method
                pay_detail_rows.append(
                    {"method": label, "sales": b["count"], "amount": b["amount"]})
            if len(accts) > 1:
                pay_detail_rows.append(
                    {"method": f"{method} — total", "sales": "",
                     "amount": method_totals[method]})

        debt_today = self.db.query_one(
            "SELECT COALESCE(SUM(grand_total_minor),0) v FROM sales "
            "WHERE status='completed' AND sale_date LIKE ? "
            "AND payment_method='Debt'", (like,))["v"]
        # Recoveries = real money customers paid against their udhaar. A refund
        # that was CREDITED to a customer's account (a return credit) is also
        # stored in customer_payments, but it is NOT money collected — the shop
        # now owes that customer. Those carry a return_id, so they are excluded
        # here (they already appear under Returns and in the customer's balance).
        repay_today = self.db.query_one(
            "SELECT COALESCE(SUM(amount_minor),0) v FROM customer_payments "
            "WHERE payment_date LIKE ? AND return_id IS NULL", (like,))["v"]
        # customer debt repayments today, itemised by WHO paid (separate from sales)
        repay_rows = [dict(r) for r in self.db.query(
            """SELECT substr(cp.payment_date,12,5) AS time,
                  COALESCE(c.name, '(removed)') AS customer,
                  COALESCE(cp.method, 'Cash') AS method,
                  cp.amount_minor AS amount
               FROM customer_payments cp
               LEFT JOIN customers c ON c.id = cp.customer_id
               WHERE cp.payment_date LIKE ? AND cp.return_id IS NULL
               ORDER BY cp.id""", (like,))]

        # supplier payments today, itemised by WHO was paid (each on its own row,
        # then summed) — mirrors the debt-repayments section. No account columns so
        # it works on older DBs.
        sup_pay_rows = [dict(r) for r in self.db.query(
            """SELECT substr(sp.payment_date,12,5) AS time,
                  COALESCE(s.name,'(removed)') AS supplier,
                  COALESCE(sp.method,'Cash') AS method,
                  sp.amount_minor AS amount
               FROM supplier_payments sp
               LEFT JOIN suppliers s ON s.id = sp.supplier_id
               WHERE sp.payment_date LIKE ? ORDER BY sp.id""", (like,))]
        sup_pay_total = sum(r["amount"] for r in sup_pay_rows)

        # customer payouts today — money paid BACK to a customer (shop owed them),
        # itemised by WHO was paid. Cash ones leave the till (the cash drawer
        # already deducts them); listed here so the day shows who got paid.
        payout_rows = [dict(r) for r in self.db.query(
            """SELECT substr(po.payout_date,12,5) AS time,
                  COALESCE(c.name,'(removed)') AS customer,
                  COALESCE(po.method,'Cash') AS method,
                  po.amount_minor AS amount
               FROM customer_payouts po
               LEFT JOIN customers c ON c.id = po.customer_id
               WHERE po.payout_date LIKE ? ORDER BY po.id""", (like,))]
        payout_total = sum(r["amount"] for r in payout_rows)

        # purchases received today (stock in) — supplier, bill no, total, what was
        # paid at purchase, and what's left on credit. Cash paid at purchase is a
        # separate cash-drawer line; this section is the stock-in record.
        purchase_rows = [dict(r) for r in self.db.query(
            """SELECT substr(p.purchase_date,12,5) AS time,
                  COALESCE(s.name,'(no supplier)') AS supplier,
                  COALESCE(p.supplier_invoice_no,'') AS invoice,
                  p.total_minor AS total, p.amount_paid_minor AS paid,
                  (p.total_minor - p.amount_paid_minor) AS credit
               FROM purchases p
               LEFT JOIN suppliers s ON s.id = p.supplier_id
               WHERE p.purchase_date LIKE ? ORDER BY p.id""", (like,))]
        purchase_total = sum(r["total"] for r in purchase_rows)

        # money moved between cash and bank/wallet accounts today. These are
        # INTERNAL moves (total money unchanged); shown so the owner can see the
        # evening "sweep" (e.g. JazzCash -> cash) on the sheet. 'Cash' is the NULL
        # side. Only the cash leg hits the drawer (added below); this section is
        # the full record of both-direction moves.
        transfer_rows = [dict(r) for r in self.db.query(
            """SELECT substr(t.transfer_date,12,5) AS time,
                  COALESCE(af.name,'Cash') AS from_name,
                  COALESCE(at.name,'Cash') AS to_name,
                  t.amount_minor AS amount
               FROM money_transfers t
               LEFT JOIN payment_accounts af ON af.id = t.from_account_id
               LEFT JOIN payment_accounts at ON at.id = t.to_account_id
               WHERE t.transfer_date LIKE ? ORDER BY t.id""", (like,))]
        transfer_total = sum(r["amount"] for r in transfer_rows)

        # header-level aggregates (grand totals include tax, net of discount)
        agg = self.db.query_one(
            """SELECT COUNT(*) n, COALESCE(SUM(subtotal_minor),0) sub,
                  COALESCE(SUM(discount_minor),0) disc, COALESCE(SUM(tax_minor),0) tax,
                  COALESCE(SUM(grand_total_minor),0) total
               FROM sales WHERE status='completed' AND sale_date LIKE ?""", (like,))
        gross = agg["total"]

        # Cash in hand is now a RUNNING drawer balance that carries across days
        # (opening float + every cash movement since), not a same-day figure.
        # CashService is the single source of truth; here we pull the day's
        # reconciliation so the sheet reads opening -> movements -> closing.
        recon = CashService(self.db).reconciliation(day)
        cash_in_hand = recon["closing"]        # cash in the drawer at day end

        # Cash-drawer section. THIS DAY'S movements first (out-flows negative),
        # then today's net, THEN yesterday's carried-over balance added at the
        # end -> closing. This keeps "the day's money" readable on its own,
        # instead of mixing the opening balance into every line.
        cash_rows = []
        for label, key, sign in (
            ("Cash sales", "cash_sales", 1),
            ("Recoveries (cash)", "repayments", 1),
            ("Refunds paid (cash)", "refunds", -1),
            ("Expenses", "expenses", -1),
            ("Purchase payments", "purchase_payments", -1),
            ("Supplier payments", "supplier_payments", -1),
            ("Customer payouts", "customer_payouts", -1),
            ("Transfers into cash (from accounts)", "transfers_in", 1),
            ("Transfers out of cash (to accounts)", "transfers_out", -1),
        ):
            if recon.get(key):
                cash_rows.append({"item": label, "amount": sign * recon[key]})
        day_net = recon["cash_in"] - recon["cash_out"]
        cash_rows.append({"item": "Today's cash (in − out)", "amount": day_net})
        cash_rows.append({"item": "+ Opening balance (carried from previous day)",
                          "amount": recon["opening"]})

        # per-method map so the UI can show a card per channel even at zero
        by_method = method_totals

        return {
            "key": "daily_sales", "title": "Daily Sales Report (Day Close)",
            "subtitle": day, "layout": "day_close",
            # generic fallback (sales-by-product) so any single-table consumer
            # still works; the day_close renderer/exporter use `sections`.
            "columns": [
                _col("invoice", "Invoice"), _col("time", "Time"),
                _col("product", "Product"), _col("qty", "Qty", "right"),
                _col("price", "Price", "right", True),
                _col("amount", "Amount", "right", True),
            ],
            "rows": line_rows,
            "sections": [
                {"name": "Cash & paid sales (by bill)",
                 "columns": [_col("invoice", "Invoice"), _col("time", "Time"),
                             _col("customer", "Customer"),
                             _col("amount", "Bill total", "right", True)],
                 "rows": cash_bill_rows,
                 "total_label": "Paid sales total (net of discount)",
                 "total": cash_bills_total},
                {"name": "Udhaar (credit sales) — not in cash",
                 "columns": [_col("invoice", "Invoice"), _col("time", "Time"),
                             _col("customer", "Customer"),
                             _col("amount", "Bill total", "right", True)],
                 "rows": credit_bill_rows,
                 "total_label": "Total given on udhaar", "total": credit_bills_total},
                {"name": "Expenses",
                 "columns": [_col("category", "Category"), _col("description", "Description"),
                             _col("amount", "Amount", "right", True)],
                 "rows": exp_rows,
                 "total_label": "Total expenses", "total": expense_total},
                {"name": "Returns",
                 "columns": [_col("product", "Product"), _col("qty", "Qty", "right"),
                             _col("paid", "Paid?"),
                             _col("amount", "Refund", "right", True)],
                 "rows": ret_rows,
                 "total_label": "Total refunds", "total": refunds_total},
                {"name": "Recoveries (udhaar collected)",
                 "columns": [_col("time", "Time"), _col("customer", "Customer"),
                             _col("method", "Method"),
                             _col("amount", "Amount", "right", True)],
                 "rows": repay_rows,
                 "total_label": "Total recoveries", "total": repay_today},
                {"name": "Supplier payments",
                 "columns": [_col("time", "Time"), _col("supplier", "Supplier"),
                             _col("method", "Method"),
                             _col("amount", "Amount", "right", True)],
                 "rows": sup_pay_rows,
                 "total_label": "Total supplier payments", "total": sup_pay_total},
                {"name": "Customer payouts (paid back)",
                 "columns": [_col("time", "Time"), _col("customer", "Customer"),
                             _col("method", "Method"),
                             _col("amount", "Amount", "right", True)],
                 "rows": payout_rows,
                 "total_label": "Total customer payouts", "total": payout_total},
                {"name": "Purchases (stock received)",
                 "columns": [_col("time", "Time"), _col("supplier", "Supplier"),
                             _col("invoice", "Bill no"),
                             _col("total", "Total", "right", True),
                             _col("paid", "Paid now", "right", True),
                             _col("credit", "On credit", "right", True)],
                 "rows": purchase_rows,
                 "total_label": "Total purchases", "total": purchase_total},
                {"name": "Account transfers (cash ↔ bank/wallet)",
                 "columns": [_col("time", "Time"), _col("from_name", "From"),
                             _col("to_name", "To"),
                             _col("amount", "Amount", "right", True)],
                 "rows": transfer_rows,
                 "total_label": "Total moved", "total": transfer_total},
                {"name": "Money received",
                 "columns": [_col("method", "Account"), _col("sales", "Sales", "right"),
                             _col("amount", "Amount", "right", True)],
                 "rows": pay_detail_rows,
                 "total_label": "Total received", "total": total_received},
                {"name": "Cash drawer",
                 "columns": [_col("item", "Cash drawer"),
                             _col("amount", "Amount", "right", True)],
                 "rows": cash_rows,
                 "total_label": "Closing cash in hand", "total": recon["closing"]},
            ],
            "payments": by_method,
            "summary": [
                {"label": "Invoices", "value": agg["n"], "money": False},
                {"label": "Gross sales", "value": gross, "money": True},
                {"label": "Paid sales (cash/bank)", "value": gross - debt_today,
                 "money": True},
                {"label": "Udhaar given (credit)", "value": debt_today, "money": True},
                {"label": "Discounts", "value": agg["disc"], "money": True},
                {"label": "Tax collected", "value": agg["tax"], "money": True},
                {"label": "Expenses", "value": expense_total, "money": True},
                {"label": "Refunds", "value": refunds_total, "money": True},
                {"label": "Money received", "value": total_received, "money": True},
                {"label": "Opening cash", "value": recon["opening"], "money": True},
                {"label": "Today's cash (net)",
                 "value": recon["cash_in"] - recon["cash_out"], "money": True},
                {"label": "Cash in hand", "value": cash_in_hand, "money": True},
                {"label": "Recoveries", "value": repay_today, "money": True},
            ],
        }

    # ---- Cash in Hand Ledger (cash book) ---------------------------
    def cash_ledger(self, date_from: str, date_to: str) -> dict[str, Any]:
        """A printable cash book: opening balance, every individual cash movement
        in the range (cash sales & recoveries IN; refunds, expenses, purchase &
        supplier payments OUT), and a running balance that closes to the current
        Cash in Hand. Debit/Credit here are 'Cash In' / 'Cash Out'."""
        df, dt = date_from[:10], date_to[:10]
        cash = CashService(self.db)
        opening = cash.opening_before(df)
        moves = cash.movements(df, dt)

        crow = self.db.query_one(
            "SELECT currency_symbol s, currency_minor_units mu "
            "FROM company_settings WHERE id = 1")
        sym = (crow["s"] if crow else None) or "Rs"
        mu = (crow["mu"] if crow else None) or 100

        def fmt(v):
            return format_money(int(v or 0), sym, mu)

        rows = [{"date": df, "details": "Opening balance",
                 "cash_in": "", "cash_out": "", "balance": fmt(opening)}]
        running = opening
        total_in = total_out = 0
        for mv in moves:
            running += mv["cash_in"] - mv["cash_out"]
            total_in += mv["cash_in"]
            total_out += mv["cash_out"]
            rows.append({
                "date": (mv["date"] or "")[:16],
                "details": mv["details"],
                "cash_in": fmt(mv["cash_in"]) if mv["cash_in"] else "",
                "cash_out": fmt(mv["cash_out"]) if mv["cash_out"] else "",
                "balance": fmt(running),
            })

        return {
            "key": "cash_ledger", "title": "Cash in Hand Ledger",
            "subtitle": f"{df} to {dt}", "orientation": "portrait",
            "columns": [
                _col("date", "Date"), _col("details", "Details"),
                _col("cash_in", "Cash In", "right"),
                _col("cash_out", "Cash Out", "right"),
                _col("balance", "Balance", "right"),
            ],
            "rows": rows,
            "summary": [
                {"label": "Opening balance", "value": opening, "money": True},
                {"label": "Total cash in", "value": total_in, "money": True},
                {"label": "Total cash out", "value": total_out, "money": True},
                {"label": "Closing (Cash in Hand)", "value": running, "money": True},
            ],
        }

    # ---- Daily Cash Book (one row per day: in / out / net) ---------
    def daily_cash_ledger(self, date_from: str, date_to: str) -> dict[str, Any]:
        """A day-by-day cash book straight from each day's close: for every day
        with cash movement, its total Cash In, Cash Out, the day's Net, and the
        running Cash-in-Hand balance at day end. Opening balance shown first."""
        from datetime import date as _date, timedelta as _td
        df, dt = date_from[:10], date_to[:10]
        cash = CashService(self.db)
        opening = cash.opening_before(df)

        crow = self.db.query_one(
            "SELECT currency_symbol s, currency_minor_units mu "
            "FROM company_settings WHERE id = 1")
        sym = (crow["s"] if crow else None) or "Rs"
        mu = (crow["mu"] if crow else None) or 100

        def fmt(v):
            return format_money(int(v or 0), sym, mu)

        rows = [{"date": df, "cash_in": "", "cash_out": "",
                 "net": "Opening", "balance": fmt(opening)}]
        total_in = total_out = 0
        try:
            d0, d1 = _date.fromisoformat(df), _date.fromisoformat(dt)
        except ValueError:
            d0 = d1 = _date.today()
        cur = d0
        while cur <= d1:
            ds = cur.isoformat()
            recon = cash.reconciliation(ds)
            cin, cout = recon["cash_in"], recon["cash_out"]
            if cin or cout:
                total_in += cin
                total_out += cout
                rows.append({
                    "date": ds,
                    "cash_in": fmt(cin) if cin else "",
                    "cash_out": fmt(cout) if cout else "",
                    "net": fmt(cin - cout),
                    "balance": fmt(recon["closing"]),
                })
            cur += _td(days=1)
        closing = cash.balance_as_of(dt)

        return {
            "key": "daily_cash_ledger", "title": "Daily Cash Book",
            "subtitle": f"{df} to {dt}  ·  cash in / out per day", "orientation": "portrait",
            "columns": [
                _col("date", "Date"),
                _col("cash_in", "Cash In", "right"),
                _col("cash_out", "Cash Out", "right"),
                _col("net", "Net (day)", "right"),
                _col("balance", "Balance", "right"),
            ],
            "rows": rows,
            "summary": [
                {"label": "Opening balance", "value": opening, "money": True},
                {"label": "Total cash in", "value": total_in, "money": True},
                {"label": "Total cash out", "value": total_out, "money": True},
                {"label": "Closing (Cash in Hand)", "value": closing, "money": True},
            ],
        }

    # ---- 2. Monthly Sales Report (by day + by product) -------------
    def monthly_sales(self, year: int, month: int) -> dict[str, Any]:
        """Multi-section (layout='sections'): a per-DAY summary plus a per-
        PRODUCT breakdown for the month, sharing one overall summary."""
        like = f"{year:04d}-{month:02d}%"
        day_rows = [dict(r) for r in self.db.query(
            """SELECT substr(sale_date,1,10) AS day, COUNT(*) AS sales,
                  SUM(subtotal_minor) sub, SUM(discount_minor) disc,
                  SUM(tax_minor) tax, SUM(grand_total_minor) total
               FROM sales WHERE status='completed' AND sale_date LIKE ?
               GROUP BY day ORDER BY day""", (like,))]
        prod_rows = [dict(r) for r in self.db.query(
            """SELECT COALESCE(p.name, si.product_name) AS product, SUM(si.qty) AS qty,
                  SUM(si.line_total_minor) AS revenue
               FROM sale_items si JOIN sales s ON s.id = si.sale_id
               LEFT JOIN products p ON p.id = si.product_id
               WHERE s.status='completed' AND s.sale_date LIKE ?
               GROUP BY COALESCE(p.name, si.product_name) ORDER BY revenue DESC""", (like,))]
        items_subtotal = sum(r["revenue"] for r in prod_rows)
        agg = self.db.query_one(
            """SELECT COUNT(*) n, COALESCE(SUM(subtotal_minor),0) sub,
                  COALESCE(SUM(discount_minor),0) disc, COALESCE(SUM(tax_minor),0) tax,
                  COALESCE(SUM(grand_total_minor),0) total
               FROM sales WHERE status='completed' AND sale_date LIKE ?""", (like,))
        label = f"{calendar.month_name[month]} {year}"
        return {
            "key": "monthly_sales", "title": "Monthly Sales Report",
            "subtitle": label, "layout": "sections",
            # generic fallback = the per-day table
            "columns": [
                _col("day", "Date"), _col("sales", "Sales", "right"),
                _col("sub", "Subtotal", "right", True), _col("disc", "Discount", "right", True),
                _col("tax", "Tax", "right", True), _col("total", "Total", "right", True),
            ],
            "rows": day_rows,
            "sections": [
                {"name": "By day",
                 "columns": [_col("day", "Date"), _col("sales", "Sales", "right"),
                             _col("sub", "Subtotal", "right", True),
                             _col("disc", "Discount", "right", True),
                             _col("tax", "Tax", "right", True),
                             _col("total", "Total", "right", True)],
                 "rows": day_rows,
                 "total_label": "Month total", "total": agg["total"]},
                {"name": "By product",
                 "columns": [_col("product", "Product"), _col("qty", "Qty Sold", "right"),
                             _col("revenue", "Revenue", "right", True)],
                 "rows": prod_rows,
                 "total_label": "Items subtotal", "total": items_subtotal},
            ],
            "summary": [
                {"label": "Number of sales", "value": agg["n"], "money": False},
                {"label": "Subtotal", "value": agg["sub"], "money": True},
                {"label": "Discounts", "value": agg["disc"], "money": True},
                {"label": "Tax", "value": agg["tax"], "money": True},
                {"label": "Grand Total", "value": agg["total"], "money": True},
            ],
        }

    # ---- 3. Profit Report ------------------------------------------
    def profit(self, date_from: str, date_to: str) -> dict[str, Any]:
        # hi appends 23:59:59 so the BETWEEN range includes the whole end day
        # (dates without a time would otherwise stop at 00:00:00 of date_to).
        lo, hi = date_from, date_to + " 23:59:59"
        # Profit uses the cost SNAPSHOTTED on each sale line (si.unit_cost_minor),
        # not the product's current cost — so historical profit never shifts when
        # a product is repriced later. Gross profit = revenue - COGS per product.
        rows = self.db.query(
            """SELECT COALESCE(p.name, si.product_name) AS product_name,
                  SUM(si.qty) qty,
                  SUM(si.line_total_minor) revenue,
                  SUM(si.unit_cost_minor*si.qty) cost,
                  SUM(si.line_total_minor - si.unit_cost_minor*si.qty) profit
               FROM sale_items si JOIN sales s ON s.id=si.sale_id
               LEFT JOIN products p ON p.id = si.product_id
               WHERE s.status='completed' AND s.sale_date BETWEEN ? AND ?
               GROUP BY COALESCE(p.name, si.product_name) ORDER BY profit DESC""", (lo, hi))
        data = [dict(r) for r in rows]
        totals = self.db.query_one(
            """SELECT COALESCE(SUM(si.line_total_minor),0) revenue,
                  COALESCE(SUM(si.unit_cost_minor*si.qty),0) cost
               FROM sale_items si JOIN sales s ON s.id=si.sale_id
               WHERE s.status='completed' AND s.sale_date BETWEEN ? AND ?""", (lo, hi))
        sales_agg = self.db.query_one(
            """SELECT COALESCE(SUM(discount_minor),0) disc, COALESCE(SUM(tax_minor),0) tax
               FROM sales WHERE status='completed' AND sale_date BETWEEN ? AND ?""", (lo, hi))
        # Discounts and tax live on the SALES header, not the line items, so they
        # are summed separately. Net profit subtracts whole-sale discounts from
        # gross; tax is pass-through (collected for the govt, not income) so it is
        # reported but NOT subtracted from profit.
        revenue = totals["revenue"]
        cost = totals["cost"]
        gross = revenue - cost
        discounts = sales_agg["disc"]
        # Returns in the range reduce both revenue and its COGS, so the profit
        # impact is the returned MARGIN. Net profit and margin are shown net of it.
        ret = self.db.query_one(
            """SELECT COALESCE(SUM(sri.line_total_minor),0) AS rev,
                  COALESCE(SUM(sri.unit_cost_minor * sri.qty),0) AS cost
               FROM sale_return_items sri JOIN sale_returns sr ON sr.id = sri.return_id
               WHERE sr.return_date BETWEEN ? AND ?""", (lo, hi))
        ret_rev, ret_cost = ret["rev"], ret["cost"]
        net = gross - discounts - (ret_rev - ret_cost)
        return {
            "key": "profit", "title": "Profit Report", "subtitle": f"{date_from} to {date_to}",
            "columns": [
                _col("product_name", "Product"), _col("qty", "Qty Sold", "right"),
                _col("revenue", "Revenue", "right", True), _col("cost", "Cost", "right", True),
                _col("profit", "Gross Profit", "right", True),
            ],
            "rows": data,
            "summary": [
                {"label": "Revenue (item totals)", "value": revenue, "money": True},
                {"label": "Cost of goods sold", "value": cost, "money": True},
                {"label": "Gross profit", "value": gross, "money": True},
                {"label": "Discounts given", "value": discounts, "money": True},
                {"label": "Refunds (returns)", "value": ret_rev, "money": True},
                {"label": "Net profit (after returns)", "value": net, "money": True},
                {"label": "Tax collected (pass-through)", "value": sales_agg["tax"], "money": True},
            ],
        }

    # ---- 4. Stock Report (filterable by brand / product) -----------
    def stock(self, brand_id: int | None = None, product_id: int | None = None,
              date_from: str | None = None,
              date_to: str | None = None) -> dict[str, Any]:
        """Stock per active product. With no dates it is a snapshot of today's
        stock. With a date range it adds Opening / In / Out / Closing columns:
        opening = stock at the start of `date_from`, closing = stock at the end
        of `date_to`, and the carton/loose/value columns follow the closing stock.
        Values always use TODAY's cost and sale prices."""
        # Build the WHERE incrementally so the optional brand/product filters are
        # applied only when supplied. Always starts from active products.
        clauses, params = ["p.is_active=1"], []
        if brand_id:
            clauses.append("p.brand_id = ?")
            params.append(brand_id)
        if product_id:
            clauses.append("p.id = ?")
            params.append(product_id)
        where = "WHERE " + " AND ".join(clauses)
        # Heading reflects the filter: a brand shows "<Brand> Stock Report", and
        # no brand filter (all brands) shows "Total Stock Report". This title is
        # used verbatim on screen and in the PDF/Excel exports.
        if brand_id:
            brow = self.db.query_one("SELECT name FROM brands WHERE id = ?", (brand_id,))
            bname = (brow["name"] if brow else "").strip()
            title = f"{bname} Stock Report" if bname else "Stock Report"
        else:
            title = "Total Stock Report"
        # sort_order is numbered PER BRAND, so group by brand first (same order
        # as the Products screen); '#' is then a plain running row number.
        rows = self.db.query(
            f"""SELECT p.id, p.name, b.name AS brand, c.name AS category, p.stock_qty,
                  p.units_per_carton, p.purchase_price_minor, p.sale_price_minor
               FROM products p
               LEFT JOIN brands b ON b.id=p.brand_id
               LEFT JOIN categories c ON c.id=p.category_id
               {where}
               ORDER BY COALESCE(b.name,'~') COLLATE NOCASE, p.sort_order, p.id""",
            tuple(params))
        data = [dict(r) for r in rows]

        ranged = bool(date_from and date_to)
        flows = (self._stock_flows(date_from, date_to + " 23:59:59")
                 if ranged else {})
        for n, r in enumerate(data, start=1):
            r["row_no"] = n
            if ranged:
                f = flows.get(r["id"], (0, 0, 0))
                closing = r["stock_qty"] - f[2]          # undo what happened after
                r["opening"] = closing - f[0] + f[1]
                r["qty_in"], r["qty_out"], r["closing"] = f[0], f[1], closing
            qty = r["closing"] if ranged else r["stock_qty"]
            r["value"] = qty * r["purchase_price_minor"]
            r["sale_value"] = qty * r["sale_price_minor"]
            # split each piece count into cartons + loose pieces for a familiar view
            r["cartons"], r["loose"] = split_packs(qty, r.get("units_per_carton"))

        head = [_col("row_no", "#", "right"),
                _col("name", "Product"), _col("brand", "Brand"),
                _col("category", "Category"),
                _col("units_per_carton", "Pcs/CTR", "right")]
        if ranged:
            head += [_col("opening", "Opening", "right"),
                     _col("qty_in", "In", "right"), _col("qty_out", "Out", "right"),
                     _col("closing", "Closing", "right")]
        head += [_col("cartons", "Cartons", "right"), _col("loose", "Loose", "right")]
        if not ranged:
            head.append(_col("stock_qty", "Total Pcs", "right"))
        head += [_col("purchase_price_minor", "Unit Cost", "right", True),
                 _col("value", "Value (cost)", "right", True),
                 _col("sale_price_minor", "Sale Price", "right", True),
                 _col("sale_value", "Value (sale)", "right", True)]

        val = sum(r["value"] for r in data)
        sale_val = sum(r["sale_value"] for r in data)
        negative = sum(1 for r in data if (r["closing"] if ranged else r["stock_qty"]) < 0)
        summary = [{"label": "Active products", "value": len(data), "money": False}]
        if ranged:
            summary += [
                {"label": "Opening (pcs)", "value": sum(r["opening"] for r in data),
                 "money": False},
                {"label": "In (pcs)", "value": sum(r["qty_in"] for r in data),
                 "money": False},
                {"label": "Out (pcs)", "value": sum(r["qty_out"] for r in data),
                 "money": False},
                {"label": "Closing (pcs)", "value": sum(r["closing"] for r in data),
                 "money": False}]
        summary += [
            {"label": "Total stock value (at cost)", "value": val, "money": True},
            {"label": "Total stock value (at sale)", "value": sale_val, "money": True}]
        if negative:
            summary.append({"label": "Products with negative stock", "value": negative,
                            "money": False})
        return {
            "key": "stock", "title": title,
            "subtitle": (f"{date_from} to {date_to}" if ranged
                         else date.today().isoformat()),
            "columns": head, "rows": data, "summary": summary,
        }

    def _stock_flows(self, lo: str,
                     hi: str) -> dict[int, tuple[int, int, int]]:
        """Per product: (pieces in during [lo, hi], pieces out during [lo, hi],
        net change AFTER hi up to now). Sources: purchases, purchase returns,
        completed sales, sale returns, and manual stock changes in the audit log
        — the same movements the Product History ledger shows."""
        acc: dict[int, list[int]] = {}

        def add(pid, ts, delta):
            if pid is None or not delta:
                return
            a = acc.setdefault(pid, [0, 0, 0])
            if ts > hi:
                a[2] += delta
            elif delta > 0:
                a[0] += delta
            else:
                a[1] -= delta

        for r in self.db.query(
                """SELECT pi.product_id pid, p.purchase_date ts, pi.qty q
                     FROM purchase_items pi JOIN purchases p ON p.id = pi.purchase_id
                    WHERE p.purchase_date >= ?
                   UNION ALL
                   SELECT pri.product_id, pr.return_date, -pri.qty
                     FROM purchase_return_items pri
                     JOIN purchase_returns pr ON pr.id = pri.return_id
                    WHERE pr.return_date >= ?
                   UNION ALL
                   SELECT si.product_id, s.sale_date, -si.qty
                     FROM sale_items si JOIN sales s ON s.id = si.sale_id
                    WHERE s.status = 'completed' AND s.sale_date >= ?
                   UNION ALL
                   SELECT sri.product_id, sr.return_date, sri.qty
                     FROM sale_return_items sri
                     JOIN sale_returns sr ON sr.id = sri.return_id
                    WHERE sr.return_date >= ?""", (lo, lo, lo, lo)):
            add(r["pid"], r["ts"] or "", r["q"])
        for r in self.db.query(
                """SELECT entity_id pid, created_at ts, action, details FROM audit_logs
                   WHERE entity_type = 'product' AND action IN ('ADJUST_STOCK','UPDATE')
                     AND created_at >= ?""", (lo,)):
            delta, _ = _audit_stock_delta(r["action"], r["details"])
            add(r["pid"], r["ts"] or "", delta)
        return {k: (v[0], v[1], v[2]) for k, v in acc.items()}

    # ---- 5. Low Stock Report ---------------------------------------
    def low_stock(self) -> dict[str, Any]:
        rows = self.db.query(
            """SELECT p.sort_order, p.name, b.name AS brand, p.stock_qty, p.min_stock_level,
                  (p.min_stock_level - p.stock_qty) AS shortfall
               FROM products p LEFT JOIN brands b ON b.id=p.brand_id
               WHERE p.is_active=1 AND p.min_stock_level > 0 AND p.stock_qty <= p.min_stock_level
               ORDER BY p.sort_order, p.id""")
        data = [dict(r) for r in rows]
        return {
            "key": "low_stock", "title": "Low Stock Report", "subtitle": date.today().isoformat(),
            "columns": [
                _col("sort_order", "#", "right"),
                _col("name", "Product"), _col("brand", "Brand"),
                _col("stock_qty", "In Stock", "right"),
                _col("min_stock_level", "Min Level", "right"),
                _col("shortfall", "Shortfall", "right"),
            ],
            "rows": data,
            "summary": [{"label": "Products at/below minimum", "value": len(data), "money": False}],
        }

    # ---- Product History (one product, one combined stock ledger) ---
    # order of same-timestamp rows: stock coming in before stock going out
    _PH_ORDER = {"Purchase": 0, "Sale return": 1, "Adjustment": 2,
                 "Sale": 3, "Purchase return": 4}

    def _product_movements(self, product_id: int, lo: str,
                           hi: str | None) -> list[dict[str, Any]]:
        """Every stock movement of ONE product from `lo` (inclusive) to `hi`
        (inclusive, None = up to now), oldest first. Each row carries `ts`,
        `type`, `ref`, `party`, `qty_in`/`qty_out` (pieces, None when not that
        direction), `rate`, `disc` and `amount` (minor units)."""
        top = hi or "9999-12-31 23:59:59"
        moves: list[dict[str, Any]] = []

        for r in self.db.query(
                """SELECT p.purchase_date AS ts, p.id AS pid, p.supplier_invoice_no AS ref,
                      COALESCE(s.name,'') AS party, pi.qty AS qty,
                      pi.unit_cost_minor AS rate, pi.discount_minor AS disc,
                      pi.line_total_minor AS amount
                   FROM purchase_items pi JOIN purchases p ON p.id = pi.purchase_id
                   LEFT JOIN suppliers s ON s.id = p.supplier_id
                   WHERE pi.product_id = ? AND p.purchase_date BETWEEN ? AND ?""",
                (product_id, lo, top)):
            moves.append({"ts": r["ts"], "type": "Purchase",
                          "ref": r["ref"] or f"PUR-{r['pid']}", "party": r["party"],
                          "qty_in": r["qty"], "qty_out": None, "rate": r["rate"],
                          "disc": r["disc"], "amount": r["amount"],
                          "src_type": "purchase", "src_id": r["pid"]})

        for r in self.db.query(
                """SELECT pr.return_date AS ts, pr.id AS rid, COALESCE(s.name,'') AS party,
                      pri.qty AS qty, pri.unit_cost_minor AS rate,
                      pri.line_total_minor AS amount
                   FROM purchase_return_items pri
                   JOIN purchase_returns pr ON pr.id = pri.return_id
                   LEFT JOIN suppliers s ON s.id = pr.supplier_id
                   WHERE pri.product_id = ? AND pr.return_date BETWEEN ? AND ?""",
                (product_id, lo, top)):
            moves.append({"ts": r["ts"], "type": "Purchase return",
                          "ref": f"PRET-{r['rid']}", "party": r["party"],
                          "qty_in": None, "qty_out": r["qty"], "rate": r["rate"],
                          "disc": 0, "amount": r["amount"],
                          "src_type": "purchase_return", "src_id": r["rid"]})

        for r in self.db.query(
                """SELECT s.sale_date AS ts, s.id AS sid, s.invoice_no AS ref,
                      COALESCE(s.customer_name,'') AS party, si.qty AS qty,
                      si.unit_price_minor AS rate, si.discount_minor AS disc,
                      si.line_total_minor AS amount
                   FROM sale_items si JOIN sales s ON s.id = si.sale_id
                   WHERE si.product_id = ? AND s.status = 'completed'
                     AND s.sale_date BETWEEN ? AND ?""",
                (product_id, lo, top)):
            moves.append({"ts": r["ts"], "type": "Sale", "ref": r["ref"],
                          "party": r["party"], "qty_in": None, "qty_out": r["qty"],
                          "rate": r["rate"], "disc": r["disc"], "amount": r["amount"],
                          "src_type": "sale", "src_id": r["sid"]})

        for r in self.db.query(
                """SELECT sr.return_date AS ts, sr.id AS rid, s.invoice_no AS inv,
                      COALESCE(s.customer_name,'') AS party, sri.qty AS qty,
                      sri.unit_price_minor AS rate, sri.line_total_minor AS amount
                   FROM sale_return_items sri
                   JOIN sale_returns sr ON sr.id = sri.return_id
                   LEFT JOIN sales s ON s.id = sr.sale_id
                   WHERE sri.product_id = ? AND sr.return_date BETWEEN ? AND ?""",
                (product_id, lo, top)):
            ref = f"RET-{r['rid']}" + (f" ({r['inv']})" if r["inv"] else "")
            moves.append({"ts": r["ts"], "type": "Sale return", "ref": ref,
                          "party": r["party"], "qty_in": r["qty"], "qty_out": None,
                          "rate": r["rate"], "disc": 0, "amount": r["amount"],
                          "src_type": "sale_return", "src_id": r["rid"]})

        # manual stock changes live only in the audit log: stock-take
        # adjustments (ADJUST_STOCK) and stock edited on the product form (UPDATE
        # rows that carry stock_from/stock_to; older edits didn't record it)
        for r in self.db.query(
                """SELECT created_at AS ts, action, details FROM audit_logs
                   WHERE entity_type = 'product' AND entity_id = ?
                     AND action IN ('ADJUST_STOCK','UPDATE')
                     AND created_at BETWEEN ? AND ?""",
                (product_id, lo, top)):
            delta, note = _audit_stock_delta(r["action"], r["details"])
            if not delta:
                continue
            moves.append({"ts": r["ts"], "type": "Adjustment", "ref": "",
                          "party": note, "qty_in": delta if delta > 0 else None,
                          "qty_out": -delta if delta < 0 else None,
                          "rate": None, "disc": None, "amount": None,
                          "src_type": None, "src_id": None})

        moves.sort(key=lambda m: ((m["ts"] or ""), self._PH_ORDER[m["type"]]))
        return moves

    def product_history(self, product_id: int, date_from: str,
                        date_to: str) -> dict[str, Any]:
        """Everything that happened to ONE product in a date range as a single
        chronological stock ledger: purchases, purchase returns, sales, sale
        returns and manual adjustments, with a running stock balance that starts
        from the opening stock and closes on the stock as of `date_to`."""
        lo, hi = date_from, date_to + " 23:59:59"
        prod = self.db.query_one(
            "SELECT name, stock_qty FROM products WHERE id = ?", (product_id,))
        if prod is None:
            raise NotFoundError(f"Product {product_id} not found")
        name = prod["name"]

        # Work BACKWARDS from today's stock so the ledger always closes on the
        # real figure: opening = current stock - every movement since date_from.
        since = self._product_movements(product_id, lo, None)
        net_since = sum((m["qty_in"] or 0) - (m["qty_out"] or 0) for m in since)
        opening = prod["stock_qty"] - net_since
        moves = [m for m in since if (m["ts"] or "") <= hi]

        rows: list[dict[str, Any]] = [{
            "date": date_from, "type": "Opening stock", "ref": "", "party": "",
            "qty_in": None, "qty_out": None, "rate": None, "disc": None,
            "amount": None, "balance": opening}]
        bal = opening
        tot = {t: [0, 0] for t in self._PH_ORDER}   # type -> [qty, value]
        for m in moves:
            bal += (m["qty_in"] or 0) - (m["qty_out"] or 0)
            q = m["qty_in"] if m["qty_in"] is not None else -(m["qty_out"] or 0)
            tot[m["type"]][0] += q
            tot[m["type"]][1] += m["amount"] or 0
            rows.append({**{k: v for k, v in m.items() if k != "ts"},
                         "date": (m["ts"] or "")[:10], "balance": bal})

        # gross profit on the sales in range (line total - snapshot cost), net of
        # the margin on anything returned
        sale_margin = self.db.query_one(
            """SELECT COALESCE(SUM(si.line_total_minor - si.unit_cost_minor*si.qty),0) m
               FROM sale_items si JOIN sales s ON s.id = si.sale_id
               WHERE si.product_id = ? AND s.status='completed'
                 AND s.sale_date BETWEEN ? AND ?""", (product_id, lo, hi))["m"]
        ret_margin = self.db.query_one(
            """SELECT COALESCE(SUM(sri.line_total_minor - sri.unit_cost_minor*sri.qty),0) m
               FROM sale_return_items sri JOIN sale_returns sr ON sr.id = sri.return_id
               WHERE sri.product_id = ? AND sr.return_date BETWEEN ? AND ?""",
            (product_id, lo, hi))["m"]
        total_in = sum(m["qty_in"] or 0 for m in moves)
        total_out = sum(m["qty_out"] or 0 for m in moves)

        return {
            "key": "product_history",
            "title": f"Product History — {name}",
            "subtitle": f"{date_from} to {date_to}",
            "columns": [
                _col("date", "Date"), _col("type", "Type"), _col("ref", "Ref / Invoice"),
                _col("party", "Party / Note"),
                _col("qty_in", "Qty In", "right"), _col("qty_out", "Qty Out", "right"),
                _col("rate", "Rate", "right", True), _col("disc", "Disc", "right", True),
                _col("amount", "Amount", "right", True),
                _col("balance", "Stock", "right"),
            ],
            "rows": rows,
            "summary": [
                {"label": "Opening stock", "value": opening, "money": False},
                {"label": "Total in (qty)", "value": total_in, "money": False},
                {"label": "Total out (qty)", "value": total_out, "money": False},
                {"label": "Closing stock", "value": bal, "money": False},
                {"label": "Purchased (value)", "value": tot["Purchase"][1], "money": True},
                {"label": "Sold (revenue)", "value": tot["Sale"][1], "money": True},
                {"label": "Refunded", "value": tot["Sale return"][1], "money": True},
                {"label": "Gross profit on sales", "value": sale_margin - ret_margin,
                 "money": True},
                {"label": "Current stock (now)", "value": prod["stock_qty"],
                 "money": False},
            ],
        }

    # ---- 6. Purchase Report (itemized) -----------------------------
    def purchases(self, date_from: str, date_to: str,
                  brand_id: int | None = None) -> dict[str, Any]:
        # One row per purchased line item so the report records WHAT was bought
        # and AT WHAT price, not just a per-purchase total. Product name is
        # joined from products (COALESCE guards a removed product). Optional
        # brand filter narrows to that brand's products. Each row also carries
        # its purchase_id (not a visible column) so the screen can open the
        # full purchase on double-click.
        lo, hi = date_from, date_to + " 23:59:59"
        where = "p.purchase_date BETWEEN ? AND ?"
        params: list[Any] = [lo, hi]
        if brand_id:
            where += " AND pr.brand_id = ?"
            params.append(brand_id)
        rows = self.db.query(
            f"""SELECT p.id AS purchase_id,
                  substr(p.purchase_date,1,10) AS date,
                  COALESCE(s.name, '—') AS supplier,
                  COALESCE(pr.name, '(removed product)') AS product,
                  pi.qty AS qty,
                  pi.unit_cost_minor AS unit_cost,
                  pi.line_total_minor AS line_total
               FROM purchase_items pi
               JOIN purchases p ON p.id = pi.purchase_id
               LEFT JOIN suppliers s ON s.id = p.supplier_id
               LEFT JOIN products pr ON pr.id = pi.product_id
               WHERE {where}
               ORDER BY p.purchase_date DESC, p.id DESC, pi.id""",
            tuple(params))
        data = [dict(r) for r in rows]
        agg = self.db.query_one(
            f"""SELECT COUNT(*) n, COALESCE(SUM(pi.qty),0) qty,
                  COALESCE(SUM(pi.line_total_minor),0) total
               FROM purchase_items pi JOIN purchases p ON p.id = pi.purchase_id
               LEFT JOIN products pr ON pr.id = pi.product_id
               WHERE {where}""", tuple(params))
        title = "Purchase Report"
        if brand_id:
            brow = self.db.query_one("SELECT name FROM brands WHERE id = ?", (brand_id,))
            bname = (brow["name"] if brow else "").strip()
            if bname:
                title = f"{bname} Purchase Report"
        return {
            "key": "purchases", "title": title, "subtitle": f"{date_from} to {date_to}",
            "columns": [
                _col("date", "Date"), _col("supplier", "Supplier"),
                _col("product", "Product"), _col("qty", "Qty", "right"),
                _col("unit_cost", "Unit Cost", "right", True),
                _col("line_total", "Line Total", "right", True),
            ],
            "rows": data,
            "summary": [
                {"label": "Line items", "value": agg["n"], "money": False},
                {"label": "Total qty purchased", "value": agg["qty"], "money": False},
                {"label": "Total purchased", "value": agg["total"], "money": True},
            ],
        }

    # ---- 7. Expense Report -----------------------------------------
    def expenses(self, date_from: str, date_to: str) -> dict[str, Any]:
        lo, hi = date_from, date_to + " 23:59:59"
        rows = self.db.query(
            """SELECT category, COUNT(*) AS count, SUM(amount_minor) AS amount
               FROM expenses WHERE expense_date BETWEEN ? AND ?
               GROUP BY category ORDER BY amount DESC""", (lo, hi))
        data = [dict(r) for r in rows]
        agg = self.db.query_one(
            "SELECT COUNT(*) n, COALESCE(SUM(amount_minor),0) total FROM expenses "
            "WHERE expense_date BETWEEN ? AND ?", (lo, hi))
        return {
            "key": "expenses", "title": "Expense Report", "subtitle": f"{date_from} to {date_to}",
            "columns": [
                _col("category", "Category"), _col("count", "Entries", "right"),
                _col("amount", "Amount", "right", True),
            ],
            "rows": data,
            "summary": [
                {"label": "Expense entries", "value": agg["n"], "money": False},
                {"label": "Total expenses", "value": agg["total"], "money": True},
            ],
        }

    # ---- 8. Tax / GST Report ---------------------------------------
    def tax(self, date_from: str, date_to: str) -> dict[str, Any]:
        lo, hi = date_from, date_to + " 23:59:59"
        # Title/columns reflect the shop's configured tax label (e.g. "GST").
        cfg = self.db.query_one(
            "SELECT tax_label, tax_rate_bps FROM tax_settings WHERE id = 1")
        label = (cfg["tax_label"] if cfg and cfg["tax_label"] else "Tax")
        rate_txt = f"{(cfg['tax_rate_bps'] / 100.0) if cfg else 0:g}%"
        rows = self.db.query(
            """SELECT substr(sale_date,1,10) AS day, COUNT(*) AS sales,
                  SUM(subtotal_minor - discount_minor) AS taxable, SUM(tax_minor) AS tax
               FROM sales WHERE status='completed' AND sale_date BETWEEN ? AND ?
               GROUP BY day ORDER BY day""", (lo, hi))
        data = [dict(r) for r in rows]
        agg = self.db.query_one(
            """SELECT COALESCE(SUM(subtotal_minor - discount_minor),0) taxable,
                  COALESCE(SUM(tax_minor),0) tax
               FROM sales WHERE status='completed' AND sale_date BETWEEN ? AND ?""", (lo, hi))
        return {
            "key": "tax", "title": f"{label} Report",
            "subtitle": f"{date_from} to {date_to}    \u2022    {label} @ {rate_txt}",
            "columns": [
                _col("day", "Date"), _col("sales", "Sales", "right"),
                _col("taxable", "Taxable Amount", "right", True),
                _col("tax", f"{label} Collected", "right", True),
            ],
            "rows": data,
            "summary": [
                {"label": "Taxable amount", "value": agg["taxable"], "money": True},
                {"label": "Total tax collected", "value": agg["tax"], "money": True},
                {"label": f"{label} rate", "value": rate_txt, "money": False},
            ],
        }


    # ---- 9. Product / Price List (per-brand, printable) ------------
    def product_list(self, brand_id: int | None = None,
                     as_of: str | None = None) -> dict[str, Any]:
        """Printable product/price list. Products are grouped by brand and each
        brand is numbered INDEPENDENTLY from 1, following the shop's custom order
        (products.sort_order). Optionally filtered to a single brand.

        as_of (yyyy-mm-dd): show the purchase/sale prices that were in effect on
        that date, reconstructed from product_price_history. None = live prices."""
        clauses, params = ["p.is_active = 1"], []
        subtitle = "All brands"
        if brand_id:
            clauses.append("p.brand_id = ?")
            params.append(brand_id)
            row = self.db.query_one("SELECT name FROM brands WHERE id = ?", (brand_id,))
            subtitle = row["name"] if row else "Brand"

        if as_of:
            bound = f"{as_of} 23:59:59"
            # historical price = the most recent history row on/before `bound`
            pp = ("(SELECT h.purchase_price_minor FROM product_price_history h "
                  "WHERE h.product_id = p.id AND h.changed_at <= ? "
                  "ORDER BY h.changed_at DESC, h.id DESC LIMIT 1)")
            sp = ("(SELECT h.sale_price_minor FROM product_price_history h "
                  "WHERE h.product_id = p.id AND h.changed_at <= ? "
                  "ORDER BY h.changed_at DESC, h.id DESC LIMIT 1)")
            select_params = [bound, bound]
            # only products that already existed on that date
            clauses.append("EXISTS (SELECT 1 FROM product_price_history h2 "
                           "WHERE h2.product_id = p.id AND h2.changed_at <= ?)")
            params.append(bound)
            subtitle += f"  ·  prices as of {as_of}"
        else:
            pp, sp = "p.purchase_price_minor", "p.sale_price_minor"
            select_params = []

        where = "WHERE " + " AND ".join(clauses)
        raw = self.db.query(
            f"""SELECT COALESCE(b.name, '(no brand)') AS brand, p.name AS name,
                   COALESCE(p.barcode, '') AS barcode,
                   COALESCE(c.name, '') AS category,
                   {pp} AS purchase_price_minor, {sp} AS sale_price_minor, p.stock_qty
               FROM products p
               LEFT JOIN brands b     ON b.id = p.brand_id
               LEFT JOIN categories c ON c.id = p.category_id
               {where}
               ORDER BY b.name, p.sort_order, p.id""",
            tuple(select_params + params))
        rows = []
        cur_brand, n = None, 0
        for r in raw:
            r = dict(r)
            if r["brand"] != cur_brand:   # restart numbering at each new brand
                cur_brand, n = r["brand"], 0
            n += 1
            r["num"] = n
            rows.append(r)
        return {
            "key": "product_list",
            "title": "Product Price List",
            "subtitle": subtitle,
            "columns": [
                _col("num", "#", "right"),
                _col("brand", "Brand"),
                _col("name", "Product"),
                _col("barcode", "Barcode"),
                _col("category", "Category"),
                _col("purchase_price_minor", "Purchase", "right", True),
                _col("sale_price_minor", "Sale", "right", True),
            ],
            "rows": rows,
            "summary": [{"label": "Products", "value": len(rows), "money": False}],
        }
