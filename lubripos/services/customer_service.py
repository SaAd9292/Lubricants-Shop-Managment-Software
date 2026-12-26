"""Customers: an optional directory that lets a shop look up a returning
customer's purchase history (e.g. "which engine oil did they buy last time?").

A returning customer is matched on (name, phone) per the owner's choice. Phone
is normalised to digits so "0300-1234567" and "0300 1234567" match. Attaching a
customer to a sale is always optional — walk-in sales keep customer_id NULL.
"""
from __future__ import annotations

import re
import sqlite3
from typing import Any

from ..core.dates import date_range, entry_timestamp, where_sql
from ..core.exceptions import NotFoundError, ValidationError
from ..core.logging_config import get_logger
from ..database.connection import Database
from .audit_service import AuditService

log = get_logger(__name__)


_SORT_COLUMNS = {
    "name": "c.name COLLATE NOCASE",
    "last_purchase": "last_purchase",
    "total_spent": "total_spent",
    "sales_count": "sales_count",
    "balance_owed": "balance_owed",
}
_EDITABLE = {"name", "phone", "address", "notes", "opening_debt_minor",
             "opening_debt_date"}


# customer_payments rows that are money actually received, not a return credit
_RECOVERY_ONLY = "cp.return_id IS NULL"


def _norm_phone(phone: str | None) -> str:
    return re.sub(r"\D", "", phone or "")


def _balance_owed_sql(opening: str, cid: str) -> str:
    """SINGLE source of truth for a customer's current balance owed, as a SQL
    scalar expression. Every read (the list, the list totals, balance_owed and
    the ledger) MUST derive its balance from this so they can never drift apart.

      balance = opening debt
              + unpaid 'Debt' (udhaar) sales      -> they owe more
              + payouts (cash we handed back)      -> they owe more
              - repayments / return credits        -> they owe less

    `opening` is the SQL for the opening-balance column and `cid` the SQL that
    identifies the customer in a correlated sub-query. Both are INTERNAL,
    hard-coded SQL fragments (never user input), so interpolating them here is
    not an injection surface. Used with ('c.opening_debt_minor', 'c.id') inside
    the list join, and with bound '?' placeholders in balance_owed().
    """
    return (
        f"({opening} "
        f"+ COALESCE((SELECT SUM(grand_total_minor) FROM sales "
        f"WHERE customer_id = {cid} AND status='completed' "
        f"AND payment_method='Debt'),0) "
        f"+ COALESCE((SELECT SUM(amount_minor) FROM customer_payouts "
        f"WHERE customer_id = {cid}),0) "
        f"- COALESCE((SELECT SUM(amount_minor) FROM customer_payments "
        f"WHERE customer_id = {cid}),0))"
    )


class CustomerService:
    def __init__(self, db: Database, audit: AuditService | None = None) -> None:
        self.db = db
        self.audit = audit or AuditService(db)

    # -- find or create (used at checkout) ----------------------------
    def find_or_create(self, name: str, phone: str | None = None,
                      *, user_id: int | None = None) -> int:
        """Return the id of the customer matching (name, phone), creating one
        if needed. Requires a non-empty name."""
        name = (name or "").strip()
        phone = _norm_phone(phone)
        if not name:
            raise ValidationError("A customer name is required to save a customer.")
        row = self.db.query_one(
            "SELECT id FROM customers WHERE name = ? COLLATE NOCASE AND phone = ?",
            (name, phone))
        if row:
            return row["id"]
        cur = self.db.execute(
            "INSERT INTO customers (name, phone) VALUES (?, ?)", (name, phone))
        new_id = cur.lastrowid
        self.audit.record(action="CREATE", user_id=user_id, entity_type="customer",
                          entity_id=new_id, details={"name": name})
        log.info("Created customer id=%s name=%r", new_id, name)
        return new_id

    def create(self, data: dict[str, Any], *, user_id: int | None = None) -> int:
        """Create a NEW customer from the Add dialog, saving name, phone AND notes.
        Raises ValidationError if a customer with the same (name, phone) already
        exists, so the UI can tell the user instead of silently doing nothing."""
        name = (data.get("name") or "").strip()
        if not name:
            raise ValidationError("A customer name is required.")
        phone = _norm_phone(data.get("phone"))
        address = (data.get("address") or "").strip() or None
        notes = (data.get("notes") or "").strip() or None
        # Opening balance may be negative: a positive value = the customer owes
        # the shop (paper udhaar carried in); a negative value = the SHOP owes the
        # customer (advance / credit they'd already paid).
        opening = int(data.get("opening_debt_minor") or 0)
        # A (name, phone) pair is UNIQUE. If one already exists we must decide:
        #  - active   -> genuine duplicate, tell the user.
        #  - inactive -> this customer was 'Removed' before (soft-deleted). The
        #    row still occupies the unique key AND is hidden from the active
        #    list, so a plain INSERT would fail with "already exists" while the
        #    list shows nothing. Instead, bring them back (reactivate) so adding
        #    a previously-removed customer just works.
        opening_date = (data.get("opening_debt_date") or "").strip() or None
        existing = self.db.query_one(
            "SELECT id, is_active FROM customers "
            "WHERE name = ? COLLATE NOCASE AND phone = ?", (name, phone))
        if existing:
            if existing["is_active"]:
                raise ValidationError(
                    "A customer with this name and phone already exists.")
            self.db.execute(
                "UPDATE customers SET is_active = 1, notes = COALESCE(?, notes), "
                "address = COALESCE(?, address), "
                "opening_debt_minor = CASE WHEN ? <> 0 THEN ? ELSE opening_debt_minor END, "
                "opening_debt_date = CASE WHEN ? <> 0 THEN ? ELSE opening_debt_date END, "
                "updated_at = strftime('%Y-%m-%d %H:%M:%S','now') WHERE id = ?",
                (notes, address, opening, opening, opening, opening_date, existing["id"]))
            self.audit.record(action="UPDATE", user_id=user_id,
                              entity_type="customer", entity_id=existing["id"],
                              details={"reactivated": True})
            log.info("Reactivated previously-removed customer id=%s name=%r",
                     existing["id"], name)
            return existing["id"]
        try:
            cur = self.db.execute(
                "INSERT INTO customers (name, phone, address, notes, opening_debt_minor, "
                "opening_debt_date) VALUES (?, ?, ?, ?, ?, ?)",
                (name, phone, address, notes, opening, opening_date))
        except sqlite3.IntegrityError:
            raise ValidationError(
                "A customer with this name and phone already exists.")
        new_id = cur.lastrowid
        self.audit.record(action="CREATE", user_id=user_id, entity_type="customer",
                          entity_id=new_id, details={"name": name})
        log.info("Created customer id=%s name=%r (full add)", new_id, name)
        return new_id

    # -- reads --------------------------------------------------------
    @staticmethod
    def _list_filter(search: str, only_active: bool,
                     inactive_only: bool = False) -> tuple[str, list[str]]:
        """The WHERE behind the customer list AND its totals (must be the same).

        Three views:
          * inactive_only -> ONLY deactivated customers (the "Show inactive" tick).
          * only_active   -> active customers, PLUS any deactivated customer who
                             still carries a non-zero balance (see below).
          * neither       -> everyone (active + inactive).
        """
        clauses, params = [], []
        if inactive_only:
            clauses.append("c.is_active = 0")
        elif only_active:
            # Active customers, PLUS any deactivated customer who still carries a
            # non-zero balance. Deactivating a customer must never hide a debt or
            # silently change the "owed by customers" total (a deactivated party
            # was previously dropped from both the list and its totals). A
            # deactivated customer falls off the active view only once their
            # balance is settled to zero. Uses the single-source balance SQL so
            # the list and its totals stay in agreement.
            bal = _balance_owed_sql("c.opening_debt_minor", "c.id")
            clauses.append(f"(c.is_active = 1 OR {bal} <> 0)")
        if search:
            like = f"%{search.strip()}%"
            clauses.append("(c.name LIKE ? OR c.phone LIKE ?)")
            params += [like, like]
        return where_sql(clauses), params

    def list_customers(self, *, search: str = "", only_active: bool = True,
                       inactive_only: bool = False,
                       sort_by: str = "name", sort_dir: str = "asc",
                       limit: int = 25, offset: int = 0) -> dict[str, Any]:
        where, params = self._list_filter(search, only_active, inactive_only)
        sort_expr = _SORT_COLUMNS.get(sort_by, "c.name COLLATE NOCASE")
        direction = "DESC" if str(sort_dir).lower() == "desc" else "ASC"

        agg = ("LEFT JOIN (SELECT customer_id, COUNT(*) AS n, "
               "MAX(sale_date) AS last_date, SUM(grand_total_minor) AS spent "
               "FROM sales WHERE status='completed' AND customer_id IS NOT NULL "
               "GROUP BY customer_id) a ON a.customer_id = c.id")
        total = self.db.query_one(
            f"SELECT COUNT(*) AS n FROM customers c {where}", tuple(params))["n"]
        bal = _balance_owed_sql("c.opening_debt_minor", "c.id") + " AS balance_owed"
        rows = self.db.query(
            f"SELECT c.*, COALESCE(a.n,0) AS sales_count, a.last_date AS last_purchase, "
            f"COALESCE(a.spent,0) AS total_spent, {bal} FROM customers c {agg} {where} "
            f"ORDER BY {sort_expr} {direction}, c.id LIMIT ? OFFSET ?",
            (*params, int(limit), int(offset)))
        return {"rows": [dict(r) for r in rows], "total": total}

    def list_totals(self, *, search: str = "", only_active: bool = True,
                    inactive_only: bool = False) -> dict[str, Any]:
        """Grand totals across the WHOLE filtered set (not one page): count,
        lifetime spend, money customers owe the shop (receivable) and money the
        shop owes customers (credit). Matches the printed report's summary."""
        where, params = self._list_filter(search, only_active, inactive_only)
        bal = _balance_owed_sql("c.opening_debt_minor", "c.id")
        spent = ("COALESCE((SELECT SUM(grand_total_minor) FROM sales "
                 "WHERE customer_id = c.id AND status='completed'),0)")
        row = self.db.query_one(
            f"SELECT COUNT(*) AS count, "
            f"COALESCE(SUM({spent}),0) AS total_spent, "
            f"COALESCE(SUM(CASE WHEN {bal} > 0 THEN {bal} ELSE 0 END),0) AS receivable, "
            f"COALESCE(SUM(CASE WHEN {bal} < 0 THEN -({bal}) ELSE 0 END),0) AS credit "
            f"FROM customers c {where}", tuple(params))
        return dict(row) if row else {"count": 0, "total_spent": 0,
                                      "receivable": 0, "credit": 0}

    def get(self, customer_id: int) -> dict[str, Any]:
        row = self.db.query_one("SELECT * FROM customers WHERE id = ?", (customer_id,))
        if not row:
            raise NotFoundError(f"Customer {customer_id} not found")
        return dict(row)

    def search_min(self, term: str, limit: int = 20) -> list[dict]:
        """Lightweight lookup for the POS customer picker (name or phone)."""
        like = f"%{(term or '').strip()}%"
        rows = self.db.query(
            "SELECT id, name, phone FROM customers WHERE is_active = 1 "
            "AND (name LIKE ? OR phone LIKE ?) ORDER BY name COLLATE NOCASE, id LIMIT ?",
            (like, like, int(limit)))
        return [dict(r) for r in rows]

    def history(self, customer_id: int) -> dict[str, Any]:
        """Full history: the products this customer has bought (with qty, how
        many visits, last date, last price) plus the list of their sales."""
        cust = self.get(customer_id)
        # One row per product this customer ever bought: total qty, how many
        # visits it appeared in, and when. The correlated sub-query pulls the
        # price from that customer's MOST RECENT purchase of the product (a plain
        # GROUP BY can't pick "the price from the latest row").
        products = [dict(r) for r in self.db.query(
            """SELECT si.product_name AS product, SUM(si.qty) AS qty,
                  COUNT(DISTINCT s.id) AS visits, MAX(s.sale_date) AS last_date,
                  (SELECT si2.unit_price_minor FROM sale_items si2
                     JOIN sales s2 ON s2.id = si2.sale_id
                     WHERE s2.customer_id = ? AND si2.product_name = si.product_name
                     ORDER BY s2.sale_date DESC LIMIT 1) AS last_price
               FROM sale_items si JOIN sales s ON s.id = si.sale_id
               WHERE s.customer_id = ? AND s.status = 'completed'
               GROUP BY si.product_name ORDER BY last_date DESC""",
            (customer_id, customer_id))]
        sales = [dict(r) for r in self.db.query(
            """SELECT s.id, s.invoice_no AS invoice, substr(s.sale_date,1,16) AS date,
                  s.grand_total_minor AS total,
                  (SELECT COUNT(*) FROM sale_items x WHERE x.sale_id = s.id) AS items
               FROM sales s WHERE s.customer_id = ? AND s.status = 'completed'
               ORDER BY s.sale_date DESC""", (customer_id,))]
        total_spent = sum(x["total"] for x in sales)
        return {"customer": cust, "products": products, "sales": sales,
                "visits": len(sales), "total_spent": total_spent}

    # -- customer credit ("udhaar" / debt) ----------------------------
    def balance_owed(self, customer_id: int) -> int:
        """How much this customer currently owes: total of their unpaid 'Debt'
        sales minus everything they have repaid. Never negative in practice, but
        an overpayment would show as a negative (credit) balance."""
        # Same formula as the list / list_totals (see _balance_owed_sql): opening
        # debt + udhaar sales + payouts (cash paid back) - repayments. Bound '?'
        # placeholders fill opening, then sales, payouts, payments in that order.
        bal = _balance_owed_sql(
            "COALESCE((SELECT opening_debt_minor FROM customers WHERE id = ?),0)", "?")
        row = self.db.query_one(
            f"SELECT {bal} AS bal", (customer_id,) * 4)
        return int(row["bal"] or 0)

    def record_payment(self, customer_id: int, amount_minor: int, *,
                       method: str | None = None, account_id: int | None = None,
                       account_name: str | None = None, notes: str | None = None,
                       user_id: int | None = None, payment_date: str | None = None) -> int:
        """Record a repayment against a customer's tab. Amount is in minor units
        and must be positive; it reduces their balance_owed. account_id/name
        capture which specific account (bank / EasyPaisa) received the money.
        payment_date lets the operator back-date the recovery (default now)."""
        self.get(customer_id)  # raises NotFoundError if missing
        amount_minor = int(amount_minor)
        if amount_minor <= 0:
            raise ValidationError("Payment amount must be greater than zero.")
        cur = self.db.execute(
            "INSERT INTO customer_payments (customer_id, amount_minor, method, "
            "account_id, account_name, notes, created_by, payment_date) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (customer_id, amount_minor, (method or "").strip() or None,
             account_id, (account_name or "").strip() or None,
             (notes or "").strip() or None, user_id, entry_timestamp(payment_date, label="payment date")))
        pay_id = cur.lastrowid
        self.audit.record(action="CREATE", user_id=user_id,
                          entity_type="customer_payment", entity_id=pay_id,
                          details={"customer_id": customer_id, "amount": amount_minor})
        log.info("Recorded customer payment id=%s customer=%s amount=%s",
                 pay_id, customer_id, amount_minor)
        return pay_id

    def record_payout(self, customer_id: int, amount_minor: int, *,
                      method: str | None = None, account_id: int | None = None,
                      account_name: str | None = None, notes: str | None = None,
                      user_id: int | None = None, payout_date: str | None = None) -> int:
        """Pay a customer back (when the shop owes them — their ledger is in
        credit). Raises their balance toward zero; a cash payout leaves the till.
        Amount in minor units, must be positive."""
        self.get(customer_id)
        amount_minor = int(amount_minor)
        if amount_minor <= 0:
            raise ValidationError("Payout amount must be greater than zero.")
        cur = self.db.execute(
            "INSERT INTO customer_payouts (customer_id, amount_minor, method, "
            "account_id, account_name, notes, payout_date, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?, "
            "COALESCE(?, strftime('%Y-%m-%d %H:%M:%S','now')), ?)",
            (customer_id, amount_minor, (method or "").strip() or None,
             account_id, (account_name or "").strip() or None,
             (notes or "").strip() or None, entry_timestamp(payout_date, label="payment date")
             if payout_date else None, user_id))
        pid = cur.lastrowid
        self.audit.record(action="PAYOUT", user_id=user_id,
                          entity_type="customer", entity_id=customer_id,
                          details={"payout_id": pid, "amount": amount_minor,
                                   "method": method})
        log.info("Recorded customer payout id=%s customer=%s amount=%s",
                 pid, customer_id, amount_minor)
        return pid

    def debt_ledger(self, customer_id: int, *, date_from: str | None = None,
                    date_to: str | None = None) -> dict[str, Any]:
        """Full, date-ordered money ledger for one customer, covering EVERY kind
        of transaction:
          * Udhaar (credit) sales  -> they owe more   (debit, +)
          * Opening balance        -> + if they owed us, − if they had an
                                      advance with us (from the customer record)
          * Recoveries (payments)  -> they owe less    (credit, −)
          * Return credits         -> they owe less    (credit, −)
          * Payouts (cash back)    -> they owe more    (debit, +)  (settles our
                                      debt when they were in credit)

        date_from/date_to (YYYY-MM-DD, inclusive) narrow the listed rows and the
        period totals. Everything dated BEFORE date_from is rolled up into
        'opening_balance' (balance brought forward, which includes the opening
        balance on the customer record), so a running balance started from it
        ends at 'closing_balance'. 'balance' is always the TRUE current balance
        across all time, matching balance_owed()."""
        cust = self.get(customer_id)
        charges = [dict(r) for r in self.db.query(
            "SELECT s.id, substr(s.sale_date,1,16) AS date, s.invoice_no AS ref, "
            "COALESCE(s.notes,'') AS notes, "
            "s.grand_total_minor AS amount FROM sales s "
            "WHERE s.customer_id = ? AND s.status='completed' "
            "AND s.payment_method='Debt' ORDER BY s.sale_date", (customer_id,))]
        payments = [dict(r) for r in self.db.query(
            "SELECT id, substr(payment_date,1,16) AS date, method, notes, "
            "amount_minor AS amount, return_id FROM customer_payments "
            "WHERE customer_id = ? ORDER BY payment_date", (customer_id,))]
        payouts = [dict(r) for r in self.db.query(
            "SELECT id, substr(payout_date,1,16) AS date, method, notes, "
            "amount_minor AS amount FROM customer_payouts "
            "WHERE customer_id = ? ORDER BY payout_date", (customer_id,))]
        # The record's opening balance is a dated ledger line like any other: a
        # debt sits with the charges, an advance (negative) with the credits.
        opening = int(cust.get("opening_debt_minor") or 0)
        if opening:
            line = {"id": None,
                    "date": (cust.get("opening_debt_date")
                             or cust.get("created_at") or "")[:16],
                    "ref": "Opening balance (from paper)",
                    "notes": "", "amount": abs(opening)}
            if opening > 0:
                charges.insert(0, line)
            else:
                payments.insert(0, dict(line, method="", return_id=None))

        balance = (sum(c["amount"] for c in charges)
                   + sum(po["amount"] for po in payouts)
                   - sum(p["amount"] for p in payments))

        lo = (date_from or "")[:10] or None
        hi = (date_to or "")[:10] or None

        def _before(rows):
            return [r for r in rows if lo and (r["date"] or "")[:10] < lo]

        def _within(rows):
            return [r for r in rows
                    if not (lo and (r["date"] or "")[:10] < lo)
                    and not (hi and (r["date"] or "")[:10] > hi)]

        brought_forward = (sum(c["amount"] for c in _before(charges))
                           + sum(po["amount"] for po in _before(payouts))
                           - sum(p["amount"] for p in _before(payments)))
        charges, payments, payouts = _within(charges), _within(payments), _within(payouts)
        charged = sum(c["amount"] for c in charges)
        paid = sum(p["amount"] for p in payments)
        paid_out = sum(po["amount"] for po in payouts)
        return {"customer": cust, "charges": charges, "payments": payments,
                "payouts": payouts, "charged_total": charged, "paid_total": paid,
                "payout_total": paid_out,
                "opening_balance": brought_forward,
                "closing_balance": brought_forward + charged + paid_out - paid,
                "balance": balance}

    def sales_detail_ledger(self, customer_id: int, *, date_from: str | None = None,
                            date_to: str | None = None) -> dict[str, Any]:
        """Itemised SALES statement for one customer: every COMPLETED bill in the
        period, each broken into its product lines (qty, rate, per-line discount,
        line total) with the bill's own discount, tax and grand total.

        This is deliberately NOT the money/balance ledger (that is debt_ledger):
          * it lists BOTH cash and credit (udhaar) bills — "every sale";
          * each bill is tagged Cash or Udhaar so the grand total reads as
            turnover, never as money owed;
          * recoveries, payouts, the opening balance and refunds are NOT here
            (they belong to the money ledger), so nothing is double-counted.

        date_from/date_to (YYYY-MM-DD, inclusive by date part) narrow the bills
        listed and the period totals. Void bills are excluded. The result is safe
        to hand to the customer as a printed statement (no cost/profit)."""
        cust = self.get(customer_id)
        conds = ["s.customer_id = ?", "s.status = 'completed'"]
        params: list[Any] = [customer_id]
        lo = (date_from or "")[:10] or None
        hi = (date_to or "")[:10] or None
        if lo:
            conds.append("substr(s.sale_date,1,10) >= ?")
            params.append(lo)
        if hi:
            conds.append("substr(s.sale_date,1,10) <= ?")
            params.append(hi)
        where = " AND ".join(conds)
        sales = [dict(r) for r in self.db.query(
            f"""SELECT s.id, s.invoice_no AS invoice, substr(s.sale_date,1,16) AS date,
                   COALESCE(s.payment_method,'Cash') AS payment_method,
                   COALESCE(s.notes,'') AS notes,
                   s.subtotal_minor AS subtotal, s.discount_minor AS bill_discount,
                   s.tax_minor AS tax, s.grand_total_minor AS grand_total
               FROM sales s WHERE {where}
               ORDER BY s.sale_date, s.id""", tuple(params))]
        by_id = {s["id"]: s for s in sales}
        for s in sales:
            # 'Debt' is the udhaar/credit bill; everything else is paid at sale.
            s["credit"] = (s["payment_method"] == "Debt")
            pm = s["payment_method"] or "Cash"
            s["method_label"] = "Udhaar" if s["credit"] else (pm[:1].upper() + pm[1:])
            s["items"] = []
        if by_id:
            qmarks = ",".join("?" * len(by_id))
            ids = tuple(by_id.keys())
            for r in self.db.query(
                f"""SELECT sale_id, product_name AS product,
                       COALESCE(barcode,'') AS barcode, qty,
                       unit_price_minor AS unit_price, discount_minor AS line_discount,
                       returned_qty, line_total_minor AS line_total
                   FROM sale_items WHERE sale_id IN ({qmarks})
                   ORDER BY id""", ids):
                by_id[r["sale_id"]]["items"].append(dict(r))
        total_qty = sum(it["qty"] for s in sales for it in s["items"])
        total_amount = sum(s["grand_total"] for s in sales)
        return {"customer": cust, "sales": sales, "sale_count": len(sales),
                "total_qty": total_qty, "total_amount": total_amount,
                "date_from": lo, "date_to": hi}

    def get_payment(self, payment_id: int) -> dict[str, Any]:
        """Full detail of one repayment (for its receipt): customer, amount,
        method/account, note, date, plus the customer's balance right now."""
        row = self.db.query_one(
            "SELECT cp.*, c.name AS customer_name, c.phone AS customer_phone "
            "FROM customer_payments cp JOIN customers c ON c.id = cp.customer_id "
            "WHERE cp.id = ?", (payment_id,))
        if not row:
            raise NotFoundError(f"Payment {payment_id} not found")
        d = dict(row)
        d["balance_after"] = self.balance_owed(d["customer_id"])
        return d

    def list_recoveries(self, *, date_from: str | None = None,
                        date_to: str | None = None, limit: int = 500,
                        offset: int = 0) -> dict[str, Any]:
        """All recoveries (customer repayments), newest first, optionally within
        an inclusive date range. Each row: id, date, customer, amount, method,
        account, note. Refunds credited to an account are not recoveries (no money
        came in), so they are left out, as in the Day-Close. 'total' / 'sum_minor'
        cover the whole range, not just the rows returned."""
        conds, params = date_range("cp.payment_date", date_from, date_to)
        conds.insert(0, _RECOVERY_ONLY)
        where = where_sql(conds)
        rows = [dict(r) for r in self.db.query(
            "SELECT cp.id, substr(cp.payment_date,1,16) AS date, "
            "COALESCE(c.name,'(removed)') AS customer, cp.amount_minor AS amount, "
            "COALESCE(cp.method,'Cash') AS method, "
            "COALESCE(cp.account_name,'') AS account, COALESCE(cp.notes,'') AS notes "
            "FROM customer_payments cp LEFT JOIN customers c ON c.id = cp.customer_id "
            f"{where} ORDER BY cp.payment_date DESC, cp.id DESC LIMIT ? OFFSET ?",
            tuple(params) + (limit, offset))]
        t = self.db.query_one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(cp.amount_minor),0) AS v "
            f"FROM customer_payments cp {where}", tuple(params))
        return {"rows": rows, "total": t["n"], "sum_minor": t["v"]}

    def recoveries_min_date(self) -> str | None:
        row = self.db.query_one(
            "SELECT substr(MIN(cp.payment_date),1,10) AS d FROM customer_payments cp "
            f"WHERE {_RECOVERY_ONLY}")
        return row["d"] if row and row["d"] else None

    @staticmethod
    def _refuse_return_credit(row) -> None:
        """A credit created by a return belongs to that return. Changing or
        deleting it here would leave the return saying 'credited' while the
        customer's balance says otherwise."""
        if row["return_id"] is not None:
            raise ValidationError(
                "This is a credit from a return. Edit or reverse the return itself "
                "(Returns > history) so the stock and the balance stay in step.")

    def update_payment(self, payment_id: int, *, customer_id: int | None = None,
                       amount_minor: int | None = None, method: str | None = None,
                       account_id: int | None = None, account_name: str | None = None,
                       notes: str | None = None, payment_date: str | None = None,
                       user_id: int | None = None) -> dict[str, Any]:
        """Correct a recovery in place. Any field left as None is unchanged.
        Safe because the customer's balance and Cash-in-Hand are derived from
        this row — reassigning the customer moves the credit automatically.
        Pass account_name='' to clear the account (e.g. switching to Cash)."""
        row = self.db.query_one(
            "SELECT * FROM customer_payments WHERE id = ?", (payment_id,))
        if not row:
            raise NotFoundError(f"Payment {payment_id} not found")
        self._refuse_return_credit(row)
        old_customer = row["customer_id"]
        new_customer = old_customer if customer_id is None else int(customer_id)
        self.get(new_customer)   # validate the (possibly new) customer exists
        amt = row["amount_minor"] if amount_minor is None else int(amount_minor)
        if amt <= 0:
            raise ValidationError("Payment amount must be greater than zero.")
        new_method = row["method"] if method is None else ((method or "").strip() or None)
        # account is handled as a unit: both None -> unchanged; otherwise set as
        # given (so switching to Cash, which passes id=None + name='', clears it).
        if account_id is None and account_name is None:
            new_acct_id, new_acct_name = row["account_id"], row["account_name"]
        else:
            new_acct_id = account_id
            new_acct_name = (account_name or "").strip() or None
        new_notes = row["notes"] if notes is None else ((notes or "").strip() or None)
        new_date = row["payment_date"] if payment_date is None \
            else entry_timestamp(payment_date, label="payment date")
        self.db.execute(
            "UPDATE customer_payments SET customer_id=?, amount_minor=?, method=?, "
            "account_id=?, account_name=?, notes=?, payment_date=? WHERE id=?",
            (new_customer, amt, new_method, new_acct_id, new_acct_name,
             new_notes, new_date, payment_id))
        self.audit.record(action="EDIT_PAYMENT", user_id=user_id,
                          entity_type="customer_payment", entity_id=payment_id,
                          details={"from_customer": old_customer,
                                   "to_customer": new_customer, "amount": amt})
        log.info("Edited customer payment id=%s (customer %s->%s, amount=%s)",
                 payment_id, old_customer, new_customer, amt)
        return {"payment_id": payment_id, "customer_id": new_customer}

    def reverse_payment(self, payment_id: int, *, user_id: int | None = None) -> dict[str, Any]:
        """Undo a recovery: delete the payment row. The customer's balance and
        Cash-in-Hand both self-correct because they are derived from this ledger.
        Audited."""
        row = self.db.query_one(
            "SELECT customer_id, amount_minor, return_id FROM customer_payments "
            "WHERE id = ?", (payment_id,))
        if not row:
            raise NotFoundError(f"Payment {payment_id} not found")
        self._refuse_return_credit(row)
        self.db.execute("DELETE FROM customer_payments WHERE id = ?", (payment_id,))
        self.audit.record(action="REVERSE_PAYMENT", user_id=user_id,
                          entity_type="customer_payment", entity_id=payment_id,
                          details={"customer_id": row["customer_id"],
                                   "amount": row["amount_minor"]})
        log.warning("Customer payment id=%s reversed (deleted); balance restored",
                    payment_id)
        return {"payment_id": payment_id, "amount_minor": row["amount_minor"],
                "customer_id": row["customer_id"]}

    def list_payouts(self, *, date_from: str | None = None,
                     date_to: str | None = None, limit: int = 500,
                     offset: int = 0) -> dict[str, Any]:
        """All payouts (money paid BACK to customers), newest first, optionally
        within an inclusive date range. Each row: id, date, customer, amount,
        method, account, note."""
        conds, params = date_range("po.payout_date", date_from, date_to)
        where = where_sql(conds)
        rows = [dict(r) for r in self.db.query(
            "SELECT po.id, substr(po.payout_date,1,16) AS date, "
            "COALESCE(c.name,'(removed)') AS customer, po.amount_minor AS amount, "
            "COALESCE(po.method,'Cash') AS method, "
            "COALESCE(po.account_name,'') AS account, COALESCE(po.notes,'') AS notes "
            "FROM customer_payouts po LEFT JOIN customers c ON c.id = po.customer_id "
            f"{where} ORDER BY po.payout_date DESC, po.id DESC LIMIT ? OFFSET ?",
            tuple(params) + (limit, offset))]
        t = self.db.query_one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(po.amount_minor),0) AS v "
            f"FROM customer_payouts po {where}", tuple(params))
        return {"rows": rows, "total": t["n"], "sum_minor": t["v"]}

    def reverse_payout(self, payout_id: int, *, user_id: int | None = None) -> dict[str, Any]:
        """Undo a payout: delete the row. The customer's balance and Cash-in-Hand
        self-correct (both derived from this ledger). Audited."""
        row = self.db.query_one(
            "SELECT customer_id, amount_minor FROM customer_payouts WHERE id = ?",
            (payout_id,))
        if not row:
            raise NotFoundError(f"Payout {payout_id} not found")
        self.db.execute("DELETE FROM customer_payouts WHERE id = ?", (payout_id,))
        self.audit.record(action="REVERSE_PAYOUT", user_id=user_id,
                          entity_type="customer_payout", entity_id=payout_id,
                          details={"customer_id": row["customer_id"],
                                   "amount": row["amount_minor"]})
        log.warning("Customer payout id=%s reversed (deleted); balance restored",
                    payout_id)
        return {"payout_id": payout_id, "amount_minor": row["amount_minor"],
                "customer_id": row["customer_id"]}

    # -- writes -------------------------------------------------------
    def update(self, customer_id: int, data: dict[str, Any],
               *, user_id: int | None = None) -> None:
        self.get(customer_id)
        clean = {k: (v.strip() if isinstance(v, str) else v)
                 for k, v in data.items() if k in _EDITABLE}
        if "phone" in clean:
            clean["phone"] = _norm_phone(clean["phone"])
        if "name" in clean and not clean["name"]:
            raise ValidationError("Customer name cannot be empty.")
        if not clean:
            return
        sets = ", ".join(f"{k} = ?" for k in clean)
        self.db.execute(
            f"UPDATE customers SET {sets}, "
            f"updated_at = strftime('%Y-%m-%d %H:%M:%S','now') WHERE id = ?",
            (*clean.values(), customer_id))
        self.audit.record(action="UPDATE", user_id=user_id, entity_type="customer",
                          entity_id=customer_id, details={"fields": list(clean)})

    def set_active(self, customer_id: int, active: bool,
                   *, user_id: int | None = None) -> None:
        self.db.execute("UPDATE customers SET is_active = ? WHERE id = ?",
                        (1 if active else 0, customer_id))
        self.audit.record(action="DELETE" if not active else "UPDATE",
                          user_id=user_id, entity_type="customer",
                          entity_id=customer_id, details={"is_active": bool(active)})

    def has_history(self, customer_id: int) -> bool:
        """True if the customer has ANY financial history that a permanent delete
        would damage. 'History' = a non-zero opening balance, or any sale,
        repayment / return credit (customer_payments) or payout
        (customer_payouts).

        This matters because several of those child tables are FK
        ON DELETE CASCADE (customer_payments, customer_payouts): deleting such a
        customer would silently wipe real cash movements and change the shop's
        cash-in-hand and balances. Sale rows themselves are ON DELETE SET NULL
        (kept, unnamed), but a customer with sales still counts as history. Such
        a customer must be deactivated (set_active False), never deleted.
        """
        row = self.db.query_one(
            "SELECT 1 AS hit FROM customers WHERE id = ? AND ("
            "  COALESCE(opening_debt_minor, 0) <> 0"
            "  OR EXISTS (SELECT 1 FROM sales            WHERE customer_id = customers.id)"
            "  OR EXISTS (SELECT 1 FROM customer_payments WHERE customer_id = customers.id)"
            "  OR EXISTS (SELECT 1 FROM customer_payouts  WHERE customer_id = customers.id)"
            ")",
            (customer_id,))
        return row is not None

    def delete(self, customer_id: int, *, user_id: int | None = None) -> None:
        """Permanently delete a customer. ONLY allowed for a customer with no
        financial history (see has_history): a customer with sales, payments or
        an opening balance must be deactivated instead, so their records and the
        cash/balance totals are preserved. Past sales keep their customer_name
        snapshot; the customer_id link is set to NULL (FK ON DELETE SET NULL)."""
        self.get(customer_id)
        if self.has_history(customer_id):
            raise ValidationError(
                "This customer has transaction history (sales, payments or an "
                "opening balance) and cannot be deleted, because deleting them "
                "would erase their payments and change your cash in hand. "
                "Deactivate (Remove) them instead — their records are kept.")
        self.db.execute("DELETE FROM customers WHERE id = ?", (customer_id,))
        self.audit.record(action="DELETE", user_id=user_id, entity_type="customer",
                          entity_id=customer_id)
        log.info("Permanently deleted customer id=%s (no history)", customer_id)
