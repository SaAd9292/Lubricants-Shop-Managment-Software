"""Supplier payables: what the shop owes each supplier, and the payments that
settle it.

Money model (all INTEGER minor units):
  * Every purchase is a liability of `purchases.total_minor`.
  * `purchases.amount_paid_minor` is what was paid AT purchase time.
  * `supplier_payments` records payments made LATER.
  * `purchase_returns` (debit notes) lower what is owed, like a payment.
  * `supplier_adjustments` are signed manual corrections (+ owe more / - owe less).
  * balance = opening + purchases - paid at purchase - payments - returns
    (the formula lives in supplier_service.supplier_balance_sql)

Payables are intentionally NOT part of the P&L reports: buying stock is not an
expense (it becomes COGS when the item sells) and paying a supplier is a cash
movement, not a cost. This module is the standalone payables ledger.
"""
from __future__ import annotations

from typing import Any

from ..core.dates import date_range, ensure_not_future, midday_timestamp, where_sql
from ..core.exceptions import NotFoundError, ValidationError
from ..core.logging_config import get_logger
from ..database.connection import Database
from .audit_service import AuditService
from .supplier_service import supplier_balance_sql

log = get_logger(__name__)


def _supplier_range(supplier_id: int, col: str, date_from: str | None,
                    date_to: str | None) -> tuple[str, list[Any]]:
    """WHERE body + params for one supplier's rows within the period."""
    conds, params = date_range(col, date_from, date_to)
    return " AND ".join(["supplier_id = ?", *conds]), [supplier_id, *params]


class PayableService:
    def __init__(self, db: Database, audit: AuditService | None = None) -> None:
        self.db = db
        self.audit = audit or AuditService(db)

    # -- reads --------------------------------------------------------
    def list_payables(self, *, only_outstanding: bool = False,
                      search: str = "") -> dict[str, Any]:
        """One row per active supplier with purchased / paid / balance totals.
        Sorted by balance owed (largest first)."""
        # Active suppliers, PLUS any deactivated supplier with a non-zero balance:
        # deactivating a supplier we still owe must NOT drop their debt out of the
        # Payables list or its total. Uses the single-source balance SQL so this
        # matches the Suppliers list and the ledger. They fall off only once the
        # balance reaches zero.
        clauses = [f"(s.is_active = 1 OR {supplier_balance_sql('s.opening_debt_minor', 's.id')} <> 0)"]
        params: list[Any] = []
        if search:
            clauses.append("s.name LIKE ?")
            params.append(f"%{search.strip()}%")
        where = "WHERE " + " AND ".join(clauses)
        rows = self.db.query(
            f"""
            SELECT s.id, s.name, s.phone,
                   {supplier_balance_sql("s.opening_debt_minor", "s.id")} AS balance,
                   COALESCE(pu.purchased, 0)  AS purchased,
                   COALESCE(pu.paid_at, 0)    AS paid_at_purchase,
                   COALESCE(pm.paid_later, 0) AS paid_later
            FROM suppliers s
            LEFT JOIN (SELECT supplier_id,
                              SUM(total_minor)       AS purchased,
                              SUM(amount_paid_minor) AS paid_at
                       FROM purchases WHERE supplier_id IS NOT NULL
                       GROUP BY supplier_id) pu ON pu.supplier_id = s.id
            LEFT JOIN (SELECT supplier_id, SUM(amount_minor) AS paid_later
                       FROM supplier_payments GROUP BY supplier_id) pm
                   ON pm.supplier_id = s.id
            {where}
            ORDER BY s.name COLLATE NOCASE
            """,
            tuple(params),
        )
        out = []
        for r in rows:
            r = dict(r)
            paid = r["paid_at_purchase"] + r["paid_later"]
            balance = r["balance"]
            if only_outstanding and balance <= 0:
                continue
            out.append({"id": r["id"], "name": r["name"], "phone": r["phone"],
                        "purchased": r["purchased"], "paid": paid,
                        "balance": balance})
        out.sort(key=lambda x: x["balance"], reverse=True)
        total_balance = sum(x["balance"] for x in out)
        return {"rows": out, "total_balance": total_balance}

    def supplier_ledger(self, supplier_id: int, *, date_from: str | None = None,
                        date_to: str | None = None) -> dict[str, Any]:
        """Full history for one supplier: purchases, payments and returns.

        date_from/date_to (YYYY-MM-DD, inclusive) filter only the listed rows and
        the per-period subtotals. The headline 'balance' is always the TRUE current
        balance across ALL time — a date filter changes what you see, never what is
        owed.

        'opening_balance' is what was owed at the start of the period: the opening
        balance on the supplier record (carried in from paper, so it counts as
        before every transaction) plus everything dated before date_from.
        'closing_balance' = opening_balance + purchased − paid − returned, i.e.
        what was owed at the end of the period."""
        sup = self.db.query_one(
            "SELECT id, name, phone, COALESCE(opening_debt_minor,0) AS opening "
            "FROM suppliers WHERE id = ?", (supplier_id,))
        if not sup:
            raise NotFoundError(f"Supplier {supplier_id} not found")

        pw, pp = _supplier_range(supplier_id, "purchase_date", date_from, date_to)
        purchases = [dict(r) for r in self.db.query(
            f"""SELECT id, substr(purchase_date,1,10) AS date,
                  COALESCE(supplier_invoice_no,'') AS invoice,
                  total_minor AS total, amount_paid_minor AS paid_at,
                  (total_minor - amount_paid_minor) AS credit
               FROM purchases WHERE {pw}
               ORDER BY purchase_date DESC, id DESC""", tuple(pp))]
        mw, mp = _supplier_range(supplier_id, "payment_date", date_from, date_to)
        payments = [dict(r) for r in self.db.query(
            f"""SELECT id, substr(payment_date,1,10) AS date, amount_minor AS amount,
                  COALESCE(method,'') AS method, COALESCE(notes,'') AS notes
               FROM supplier_payments WHERE {mw}
               ORDER BY payment_date DESC, id DESC""", tuple(mp))]
        rw, rp = _supplier_range(supplier_id, "return_date", date_from, date_to)
        returns = [dict(r) for r in self.db.query(
            f"""SELECT id, substr(return_date,1,10) AS date, total_minor AS amount,
                  COALESCE(notes,'') AS notes
               FROM purchase_returns WHERE {rw}
               ORDER BY return_date DESC, id DESC""", tuple(rp))]
        aw, ap = _supplier_range(supplier_id, "adjust_date", date_from, date_to)
        adjustments = [dict(r) for r in self.db.query(
            f"""SELECT id, substr(adjust_date,1,10) AS date, amount_minor AS amount,
                  COALESCE(reason,'') AS reason, COALESCE(notes,'') AS notes
               FROM supplier_adjustments WHERE {aw}
               ORDER BY adjust_date DESC, id DESC""", tuple(ap))]

        # per-period subtotals (what's shown)
        purchased = sum(p["total"] for p in purchases)
        paid = sum(p["paid_at"] for p in purchases) + sum(p["amount"] for p in payments)
        returned = sum(r["amount"] for r in returns)
        adjusted = sum(a["amount"] for a in adjustments)   # signed: +owe more / -owe less

        # TRUE current balance across all time (unaffected by the date filter)
        opening = sup["opening"]
        balance = self.db.query_one(
            f"SELECT {supplier_balance_sql('s.opening_debt_minor', 's.id')} AS b "
            "FROM suppliers s WHERE s.id = ?", (supplier_id,))["b"]

        # balance brought forward: record opening + all activity before date_from
        brought_forward = opening
        if date_from:
            lo = date_from[:10]
            pre_purch = self.db.query_one(
                "SELECT COALESCE(SUM(total_minor - amount_paid_minor),0) a "
                "FROM purchases WHERE supplier_id = ? AND substr(purchase_date,1,10) < ?",
                (supplier_id, lo))["a"]
            pre_pay = self.db.query_one(
                "SELECT COALESCE(SUM(amount_minor),0) a FROM supplier_payments "
                "WHERE supplier_id = ? AND substr(payment_date,1,10) < ?",
                (supplier_id, lo))["a"]
            pre_ret = self.db.query_one(
                "SELECT COALESCE(SUM(total_minor),0) a FROM purchase_returns "
                "WHERE supplier_id = ? AND substr(return_date,1,10) < ?",
                (supplier_id, lo))["a"]
            pre_adj = self.db.query_one(
                "SELECT COALESCE(SUM(amount_minor),0) a FROM supplier_adjustments "
                "WHERE supplier_id = ? AND substr(adjust_date,1,10) < ?",
                (supplier_id, lo))["a"]
            brought_forward += pre_purch - pre_pay - pre_ret + pre_adj

        return {"supplier": dict(sup), "purchases": purchases, "payments": payments,
                "returns": returns, "adjustments": adjustments,
                "purchased": purchased, "paid": paid,
                "returned": returned, "adjusted": adjusted, "opening": opening,
                "opening_balance": brought_forward,
                "closing_balance": brought_forward + purchased - paid - returned
                                   + adjusted,
                "balance": balance,
                "entries": self._ledger_entries(supplier_id, date_from, date_to,
                                                brought_forward)}

    def _ledger_entries(self, supplier_id: int, date_from: str | None,
                        date_to: str | None, opening: int) -> list[dict[str, Any]]:
        """The supplier ledger as ONE chronological statement (oldest first):
        an 'Opening balance' row, then every purchase, payment and return in the
        period with a running balance owed. `purchased` raises what we owe;
        `paid` (paid at purchase, later payments, returns/debit notes) lowers it.
        Each row keeps `kind` + `id` so the screen can open the source record."""
        moves: list[tuple[str, int, dict[str, Any]]] = []
        w, p = _supplier_range(supplier_id, "purchase_date", date_from, date_to)
        for r in self.db.query(
                f"""SELECT id, purchase_date AS ts, COALESCE(supplier_invoice_no,'') AS inv,
                      total_minor AS total, amount_paid_minor AS paid_at,
                      COALESCE(notes,'') AS notes
                   FROM purchases WHERE {w}""", tuple(p)):
            details = "Purchase" + (f" — Inv {r['inv']}" if r["inv"] else f" #{r['id']}")
            if r["paid_at"]:
                details += " (part paid at purchase)" if r["paid_at"] < r["total"] \
                    else " (paid at purchase)"
            moves.append((r["ts"] or "", 0, {
                "kind": "purchase", "id": r["id"], "details": details,
                "notes": r["notes"], "purchased": r["total"],
                "paid": r["paid_at"] or None}))
        w, p = _supplier_range(supplier_id, "payment_date", date_from, date_to)
        for r in self.db.query(
                f"""SELECT id, payment_date AS ts, amount_minor AS amount,
                      COALESCE(method,'Cash') AS method, COALESCE(notes,'') AS notes
                   FROM supplier_payments WHERE {w}""", tuple(p)):
            moves.append((r["ts"] or "", 1, {
                "kind": "payment", "id": r["id"], "details": f"Payment ({r['method']})",
                "notes": r["notes"], "purchased": None, "paid": r["amount"]}))
        w, p = _supplier_range(supplier_id, "return_date", date_from, date_to)
        for r in self.db.query(
                f"""SELECT id, return_date AS ts, total_minor AS amount,
                      COALESCE(notes,'') AS notes
                   FROM purchase_returns WHERE {w}""", tuple(p)):
            moves.append((r["ts"] or "", 2, {
                "kind": "return", "id": r["id"], "details": "Return (debit note)",
                "notes": r["notes"], "purchased": None, "paid": r["amount"]}))
        w, p = _supplier_range(supplier_id, "adjust_date", date_from, date_to)
        for r in self.db.query(
                f"""SELECT id, adjust_date AS ts, amount_minor AS amount,
                      COALESCE(reason,'') AS reason, COALESCE(notes,'') AS notes
                   FROM supplier_adjustments WHERE {w}""", tuple(p)):
            amt = r["amount"]
            det = "Adjustment" + (f" — {r['reason']}" if r["reason"] else "")
            # signed: +amount raises what we owe (like a purchase); -amount lowers it
            moves.append((r["ts"] or "", 3, {
                "kind": "adjustment", "id": r["id"], "details": det,
                "notes": r["notes"],
                "purchased": amt if amt > 0 else None,
                "paid": (-amt) if amt < 0 else None}))
        moves.sort(key=lambda m: (m[0], m[1], m[2]["id"]))

        rows = [{"kind": "opening", "id": None,
                 "date": (date_from or "")[:10], "details": "Opening balance",
                 "notes": "", "purchased": None, "paid": None, "balance": opening}]
        bal = opening
        for ts, _, e in moves:
            bal += (e["purchased"] or 0) - (e["paid"] or 0)
            rows.append({**e, "date": ts[:10], "balance": bal})
        return rows

    def purchase_detail_ledger(self, supplier_id: int, *,
                               date_from: str | None = None,
                               date_to: str | None = None) -> dict[str, Any]:
        """Itemised PURCHASE statement for one supplier: every purchase bill in
        the period, each broken into its product lines (qty, unit cost, per-line
        discount, line total) with the bill's own discount, tax and total, plus
        what was paid at purchase and what was left on credit.

        The twin of CustomerService.sales_detail_ledger, for the buying side.
        This is a stock/purchase statement, NOT the payables money ledger
        (supplier_ledger): later payments and debit-note returns are not listed
        here, so nothing is double-counted. The bill subtotal is computed from the
        lines (purchases store only the net total), so subtotal − discount + tax
        == total for every bill.

        date_from/date_to (YYYY-MM-DD, inclusive by date part) narrow the bills
        listed and the period totals."""
        sup = self.db.query_one(
            "SELECT id, name, phone FROM suppliers WHERE id = ?", (supplier_id,))
        if not sup:
            raise NotFoundError(f"Supplier {supplier_id} not found")
        conds = ["p.supplier_id = ?"]
        params: list[Any] = [supplier_id]
        lo = (date_from or "")[:10] or None
        hi = (date_to or "")[:10] or None
        if lo:
            conds.append("substr(p.purchase_date,1,10) >= ?")
            params.append(lo)
        if hi:
            conds.append("substr(p.purchase_date,1,10) <= ?")
            params.append(hi)
        where = " AND ".join(conds)
        purchases = [dict(r) for r in self.db.query(
            f"""SELECT p.id, COALESCE(p.supplier_invoice_no,'') AS invoice,
                   substr(p.purchase_date,1,16) AS date, COALESCE(p.notes,'') AS notes,
                   p.discount_minor AS bill_discount, p.tax_minor AS tax,
                   p.total_minor AS total, p.amount_paid_minor AS paid_at,
                   (p.total_minor - p.amount_paid_minor) AS credit
               FROM purchases p WHERE {where}
               ORDER BY p.purchase_date, p.id""", tuple(params))]
        by_id = {p["id"]: p for p in purchases}
        for p in purchases:
            p["items"] = []
            p["subtotal"] = 0
        if by_id:
            qmarks = ",".join("?" * len(by_id))
            ids = tuple(by_id.keys())
            for r in self.db.query(
                f"""SELECT pi.purchase_id,
                       COALESCE(pr.name, '(deleted product)') AS product,
                       pi.qty, pi.unit_cost_minor AS unit_cost,
                       pi.discount_minor AS line_discount,
                       pi.line_total_minor AS line_total
                   FROM purchase_items pi
                   LEFT JOIN products pr ON pr.id = pi.product_id
                   WHERE pi.purchase_id IN ({qmarks})
                   ORDER BY pi.id""", ids):
                row = dict(r)
                by_id[row["purchase_id"]]["items"].append(row)
                by_id[row["purchase_id"]]["subtotal"] += row["line_total"]
        total_qty = sum(it["qty"] for p in purchases for it in p["items"])
        total_amount = sum(p["total"] for p in purchases)
        return {"supplier": dict(sup), "purchases": purchases,
                "purchase_count": len(purchases), "total_qty": total_qty,
                "total_amount": total_amount, "date_from": lo, "date_to": hi}

    def list_payments(self, *, date_from: str | None = None,
                      date_to: str | None = None) -> dict[str, Any]:
        """Every payment made to suppliers, newest first, optionally within a
        date range (inclusive, by date part). Returns {rows, total}."""
        conds, params = date_range("sp.payment_date", date_from, date_to)
        where = where_sql(conds)
        rows = [dict(r) for r in self.db.query(
            "SELECT sp.id AS id, sp.payment_date AS payment_date_full, "
            "substr(sp.payment_date,1,16) AS date, "
            "COALESCE(s.name,'(removed)') AS supplier, sp.supplier_id AS supplier_id, "
            "sp.amount_minor AS amount, "
            "COALESCE(sp.method,'Cash') AS method, COALESCE(sp.notes,'') AS notes "
            "FROM supplier_payments sp LEFT JOIN suppliers s ON s.id = sp.supplier_id "
            f"{where} ORDER BY sp.payment_date DESC, sp.id DESC", tuple(params))]
        total = sum(r["amount"] for r in rows)
        return {"rows": rows, "total": total}

    def payments_min_date(self) -> str | None:
        """Earliest supplier-payment date (YYYY-MM-DD), for a sensible default
        'from' on the payments list; None if there are no payments yet."""
        row = self.db.query_one(
            "SELECT substr(MIN(payment_date),1,10) AS d FROM supplier_payments")
        return row["d"] if row and row["d"] else None

    # -- writes -------------------------------------------------------
    def get_payment(self, payment_id: int) -> dict[str, Any]:
        """One supplier payment's editable fields (no account columns, so this
        works on older DBs that predate them)."""
        row = self.db.query_one(
            "SELECT sp.id, sp.supplier_id, COALESCE(s.name,'(removed)') AS supplier_name, "
            "sp.amount_minor, COALESCE(sp.method,'Cash') AS method, "
            "COALESCE(sp.notes,'') AS notes, sp.payment_date "
            "FROM supplier_payments sp LEFT JOIN suppliers s ON s.id = sp.supplier_id "
            "WHERE sp.id = ?", (payment_id,))
        if not row:
            raise NotFoundError(f"Payment {payment_id} not found")
        return dict(row)

    def reverse_payment(self, payment_id: int, *, user_id: int | None = None) -> dict[str, Any]:
        """Undo a payment made to a supplier: delete the row. The supplier's
        payable and Cash-in-Hand both self-correct (derived from this ledger).
        Audited."""
        row = self.db.query_one(
            "SELECT supplier_id, amount_minor FROM supplier_payments WHERE id = ?",
            (payment_id,))
        if not row:
            raise NotFoundError(f"Payment {payment_id} not found")
        self.db.execute("DELETE FROM supplier_payments WHERE id = ?", (payment_id,))
        self.audit.record(action="REVERSE_PAYMENT", user_id=user_id,
                          entity_type="supplier", entity_id=row["supplier_id"],
                          details={"payment_id": payment_id,
                                   "amount_minor": row["amount_minor"]})
        log.warning("Supplier payment id=%s reversed (deleted); payable restored",
                    payment_id)
        return {"payment_id": payment_id, "amount_minor": row["amount_minor"],
                "supplier_id": row["supplier_id"]}

    def update_payment(self, payment_id: int, *, supplier_id: int | None = None,
                       amount_minor: int | None = None, method: str | None = None,
                       notes: str | None = None, payment_date: str | None = None,
                       user_id: int | None = None) -> dict[str, Any]:
        """Correct a supplier payment in place (supplier, amount, method, date,
        note). Any field left None is unchanged. Safe because the payable and
        cash are derived. Account columns are intentionally not touched so this
        works on older DBs."""
        row = self.db.query_one(
            "SELECT id, supplier_id, amount_minor, method, notes, payment_date "
            "FROM supplier_payments WHERE id = ?", (payment_id,))
        if not row:
            raise NotFoundError(f"Payment {payment_id} not found")
        new_sup = row["supplier_id"] if supplier_id is None else int(supplier_id)
        if not self.db.query_one("SELECT id FROM suppliers WHERE id = ?", (new_sup,)):
            raise NotFoundError(f"Supplier {new_sup} not found")
        amt = row["amount_minor"] if amount_minor is None else int(amount_minor)
        if amt <= 0:
            raise ValidationError("Payment amount must be greater than zero.")
        new_method = row["method"] if method is None else ((method or "").strip() or None)
        new_notes = row["notes"] if notes is None else ((notes or "").strip() or None)
        if payment_date is None:
            new_date = row["payment_date"]
        else:
            new_date = midday_timestamp(payment_date, label="payment date")
        self.db.execute(
            "UPDATE supplier_payments SET supplier_id=?, amount_minor=?, method=?, "
            "notes=?, payment_date=? WHERE id=?",
            (new_sup, amt, new_method, new_notes, new_date, payment_id))
        self.audit.record(action="EDIT_PAYMENT", user_id=user_id,
                          entity_type="supplier", entity_id=new_sup,
                          details={"payment_id": payment_id, "amount_minor": amt,
                                   "method": new_method})
        log.info("Edited supplier payment id=%s (supplier=%s, amount=%s, method=%s)",
                 payment_id, new_sup, amt, new_method)
        return {"payment_id": payment_id, "supplier_id": new_sup}

    def record_payment(self, supplier_id: int, amount_minor: int, *,
                       method: str | None = None, notes: str | None = None,
                       payment_date: str | None = None,
                       purchase_id: int | None = None,
                       user_id: int | None = None) -> int:
        """Record a payment made to a supplier. amount must be positive."""
        sup = self.db.query_one(
            "SELECT id FROM suppliers WHERE id = ?", (supplier_id,))
        if not sup:
            raise NotFoundError(f"Supplier {supplier_id} not found")
        amount_minor = int(amount_minor)
        if amount_minor <= 0:
            raise ValidationError("Payment amount must be greater than zero.")
        ensure_not_future(payment_date, label="payment date")
        cur = self.db.execute(
            "INSERT INTO supplier_payments (supplier_id, purchase_id, amount_minor, "
            "method, notes, payment_date) "
            "VALUES (?,?,?,?,?,COALESCE(?, strftime('%Y-%m-%d %H:%M:%S','now')))",
            (supplier_id, purchase_id, amount_minor,
             (method or None), (notes or None), payment_date),
        )
        pay_id = cur.lastrowid
        self.audit.record(action="PAYMENT", user_id=user_id, entity_type="supplier",
                          entity_id=supplier_id,
                          details={"payment_id": pay_id, "amount_minor": amount_minor,
                                   "method": method})
        log.info("Recorded supplier payment id=%s supplier=%s amount=%s",
                 pay_id, supplier_id, amount_minor)
        return pay_id

    def record_adjustment(self, supplier_id: int, amount_minor: int, *,
                          reason: str, notes: str | None = None,
                          adjust_date: str | None = None,
                          user_id: int | None = None) -> int:
        """Record a manual balance correction for a supplier. amount_minor is
        SIGNED: positive raises what we owe, negative lowers it. A non-empty
        reason is mandatory. Does NOT touch cash, stock or profit — it only
        moves the payable balance. Returns the new adjustment id."""
        sup = self.db.query_one(
            "SELECT id FROM suppliers WHERE id = ?", (supplier_id,))
        if not sup:
            raise NotFoundError(f"Supplier {supplier_id} not found")
        amount_minor = int(amount_minor)
        if amount_minor == 0:
            raise ValidationError("Adjustment amount cannot be zero.")
        reason = (reason or "").strip()
        if not reason:
            raise ValidationError("An adjustment needs a reason.")
        ensure_not_future(adjust_date, label="adjustment date")
        cur = self.db.execute(
            "INSERT INTO supplier_adjustments (supplier_id, amount_minor, reason, "
            "notes, adjust_date, created_by) "
            "VALUES (?,?,?,?,COALESCE(?, strftime('%Y-%m-%d %H:%M:%S','now')),?)",
            (supplier_id, amount_minor, reason, (notes or None),
             adjust_date, user_id),
        )
        adj_id = cur.lastrowid
        self.audit.record(action="SUPPLIER_ADJUST", user_id=user_id,
                          entity_type="supplier", entity_id=supplier_id,
                          details={"adjustment_id": adj_id,
                                   "amount_minor": amount_minor, "reason": reason})
        log.info("Recorded supplier adjustment id=%s supplier=%s amount=%s (%s)",
                 adj_id, supplier_id, amount_minor, reason)
        return adj_id
