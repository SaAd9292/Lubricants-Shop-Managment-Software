"""Suppliers: CRUD with search, sort, pagination, and soft delete.

Suppliers are referenced by purchases, so deletion is soft (is_active = 0)
to preserve purchase history. The supplier FK on purchases is ON DELETE SET
NULL as an extra safety net.
"""
from __future__ import annotations

from typing import Any

from ..core.exceptions import NotFoundError, ValidationError
from ..core.logging_config import get_logger
from ..database.connection import Database
from .audit_service import AuditService

log = get_logger(__name__)

_SORT_COLUMNS = {
    "name": "name",
    "phone": "phone",
    "created_at": "created_at",
}
_EDITABLE = {"name", "phone", "address", "notes", "opening_debt_minor"}


def supplier_balance_sql(opening: str, sid: str) -> str:
    """SINGLE source of truth for a supplier's current balance owed (what WE owe
    the supplier), as a SQL scalar expression. Every read that shows a supplier
    balance (the Suppliers list here, the Payables list and the supplier ledger in
    payable_service) uses this one expression so they can never drift apart, the
    way customer balances share customer_service._balance_owed_sql.

      balance = opening debt (carried in from paper)
              + unpaid purchases (total - paid at purchase)    -> we owe more
              - later supplier payments                         -> we owe less
              - purchase returns / debit notes                  -> we owe less
              + manual adjustments (signed)                     -> +/- correction

    `opening` is the SQL for the opening-balance column and `sid` the SQL that
    identifies the supplier in a correlated sub-query. Both are INTERNAL,
    hard-coded SQL fragments (never user input), so interpolating them here is
    not an injection surface.
    """
    return (
        f"({opening} "
        f"+ COALESCE((SELECT SUM(total_minor - amount_paid_minor) FROM purchases "
        f"WHERE supplier_id = {sid}),0) "
        f"- COALESCE((SELECT SUM(amount_minor) FROM supplier_payments "
        f"WHERE supplier_id = {sid}),0) "
        f"- COALESCE((SELECT SUM(total_minor) FROM purchase_returns "
        f"WHERE supplier_id = {sid}),0) "
        f"+ COALESCE((SELECT SUM(amount_minor) FROM supplier_adjustments "
        f"WHERE supplier_id = {sid}),0))"
    )


class SupplierService:
    def __init__(self, db: Database, audit: AuditService | None = None) -> None:
        self.db = db
        self.audit = audit or AuditService(db)

    # -- reads --------------------------------------------------------
    def list_suppliers(
        self,
        *,
        search: str = "",
        only_active: bool = True,
        inactive_only: bool = False,
        sort_by: str = "name",
        sort_dir: str = "asc",
        limit: int = 25,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses, params = [], []
        if inactive_only:
            # ONLY deactivated suppliers (the "Show inactive" tick).
            clauses.append("s.is_active = 0")
        elif only_active:
            # Active suppliers, PLUS any deactivated supplier we still owe (or who
            # still owes us) — a non-zero balance. Deactivating a supplier must
            # never drop their debt out of the list or the payables total; they
            # fall off the active view only once the balance is settled to zero.
            # NOTE: this MUST use the "s."-qualified balance SQL (both queries
            # below alias the table as s). The correlated sub-queries inside it
            # reference the supplier's id/opening column, and the child tables
            # (purchases, supplier_payments, ...) each have their OWN `id`, so an
            # unqualified `id` would mis-bind to the child row and compute a wrong
            # balance. Keep it aliased.
            bal = supplier_balance_sql("s.opening_debt_minor", "s.id")
            clauses.append(f"(s.is_active = 1 OR {bal} <> 0)")
        if search:
            like = f"%{search.strip()}%"
            clauses.append("(s.name LIKE ? OR s.phone LIKE ? OR s.address LIKE ?)")
            params += [like, like, like]
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sort_expr = _SORT_COLUMNS.get(sort_by, "name")
        direction = "DESC" if str(sort_dir).lower() == "desc" else "ASC"

        total = self.db.query_one(
            f"SELECT COUNT(*) AS n FROM suppliers s {where}", tuple(params)
        )["n"]
        # balance owed: single source of truth, includes purchase returns
        # (debit notes) so this matches the Payables list and the ledger dialog.
        bal = supplier_balance_sql("s.opening_debt_minor", "s.id") + " AS balance_owed"
        rows = self.db.query(
            f"SELECT s.*, (SELECT COUNT(*) FROM purchases p WHERE p.supplier_id = s.id) "
            f"AS purchase_count, {bal} FROM suppliers s {where} "
            f"ORDER BY {sort_expr} {direction}, s.id LIMIT ? OFFSET ?",
            (*params, int(limit), int(offset)),
        )
        return {"rows": [dict(r) for r in rows], "total": total}

    def get(self, supplier_id: int) -> dict[str, Any]:
        row = self.db.query_one("SELECT * FROM suppliers WHERE id = ?", (supplier_id,))
        if not row:
            raise NotFoundError(f"Supplier {supplier_id} not found")
        return dict(row)

    def list_active_min(self) -> list[dict]:
        """Lightweight list for dropdowns (id + name)."""
        rows = self.db.query(
            "SELECT id, name FROM suppliers WHERE is_active = 1 ORDER BY name COLLATE NOCASE"
        )
        return [dict(r) for r in rows]

    # -- writes -------------------------------------------------------
    def create(self, data: dict[str, Any], *, user_id: int | None = None) -> int:
        clean = self._validate(data, creating=True)
        cols = ", ".join(clean)
        ph = ", ".join("?" for _ in clean)
        cur = self.db.execute(
            f"INSERT INTO suppliers ({cols}) VALUES ({ph})", tuple(clean.values())
        )
        new_id = cur.lastrowid
        self.audit.record(action="CREATE", user_id=user_id, entity_type="supplier",
                          entity_id=new_id, details={"name": clean.get("name")})
        log.info("Created supplier id=%s name=%r", new_id, clean.get("name"))
        return new_id

    def update(self, supplier_id: int, data: dict[str, Any],
               *, user_id: int | None = None) -> None:
        self.get(supplier_id)
        clean = self._validate(data, creating=False)
        if not clean:
            return
        set_clause = ", ".join(f"{k} = ?" for k in clean)
        self.db.execute(
            f"UPDATE suppliers SET {set_clause} WHERE id = ?",
            (*clean.values(), supplier_id),
        )
        self.audit.record(action="UPDATE", user_id=user_id, entity_type="supplier",
                          entity_id=supplier_id, details={"fields": list(clean)})
        log.info("Updated supplier id=%s", supplier_id)

    def set_active(self, supplier_id: int, active: bool,
                   *, user_id: int | None = None) -> None:
        self.db.execute(
            "UPDATE suppliers SET is_active = ? WHERE id = ?",
            (1 if active else 0, supplier_id),
        )
        self.audit.record(action="DELETE" if not active else "UPDATE",
                          user_id=user_id, entity_type="supplier",
                          entity_id=supplier_id, details={"is_active": bool(active)})

    def has_history(self, supplier_id: int) -> bool:
        """True if the supplier has ANY financial history that a permanent delete
        would damage. 'History' = a non-zero opening balance, or any purchase,
        payment (supplier_payments), purchase return / debit note
        (purchase_returns) or balance adjustment (supplier_adjustments).

        This matters because supplier_payments and supplier_adjustments are FK
        ON DELETE CASCADE: deleting such a supplier would silently wipe real
        payment rows and change the shop's cash-in-hand and payables. Purchases
        are ON DELETE SET NULL (kept, unnamed), but a supplier with purchases
        still counts as history. Such a supplier must be deactivated, never
        deleted."""
        row = self.db.query_one(
            "SELECT 1 AS hit FROM suppliers WHERE id = ? AND ("
            "  COALESCE(opening_debt_minor, 0) <> 0"
            "  OR EXISTS (SELECT 1 FROM purchases            WHERE supplier_id = suppliers.id)"
            "  OR EXISTS (SELECT 1 FROM supplier_payments    WHERE supplier_id = suppliers.id)"
            "  OR EXISTS (SELECT 1 FROM purchase_returns     WHERE supplier_id = suppliers.id)"
            "  OR EXISTS (SELECT 1 FROM supplier_adjustments WHERE supplier_id = suppliers.id)"
            ")",
            (supplier_id,))
        return row is not None

    def delete(self, supplier_id: int, *, user_id: int | None = None) -> None:
        """Permanently delete a supplier. ONLY allowed for a supplier with no
        financial history (see has_history): a supplier with purchases, payments,
        returns, adjustments or an opening balance must be deactivated instead,
        so their records and the cash/payables totals are preserved. Past
        purchases keep their rows; supplier link is set to NULL
        (FK ON DELETE SET NULL), so history is retained but unnamed."""
        self.get(supplier_id)
        if self.has_history(supplier_id):
            raise ValidationError(
                "This supplier has transaction history (purchases, payments, "
                "returns or an opening balance) and cannot be deleted, because "
                "deleting them would erase their payments and change your cash "
                "in hand. Deactivate (Remove) them instead — their records are "
                "kept.")
        self.db.execute("DELETE FROM suppliers WHERE id = ?", (supplier_id,))
        self.audit.record(action="DELETE", user_id=user_id, entity_type="supplier",
                          entity_id=supplier_id)
        log.info("Permanently deleted supplier id=%s (no history)", supplier_id)

    # -- helpers ------------------------------------------------------
    def _validate(self, data: dict[str, Any], *, creating: bool) -> dict[str, Any]:
        clean = {k: (v.strip() if isinstance(v, str) else v)
                 for k, v in data.items() if k in _EDITABLE}
        if creating and not (clean.get("name") or "").strip():
            raise ValidationError("Supplier name is required.")
        if "name" in clean and not clean["name"]:
            raise ValidationError("Supplier name cannot be empty.")
        return clean
