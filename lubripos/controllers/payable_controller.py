"""Payable controller: supplier balances + recording payments.

Reads are open to anyone who can see the Payables screen. Recording a payment
moves money and is admin-only.
"""
from __future__ import annotations

from typing import Any

from ..app_context import AppContext
from ..services.payable_service import PayableService
from .base_controller import BaseController


class PayableController(BaseController):
    _subject = "Payable"

    def __init__(self, ctx: AppContext) -> None:
        super().__init__(ctx)
        self.payables = PayableService(ctx.db, ctx.audit)

    # -- reads --------------------------------------------------------
    def list(self, **kwargs) -> dict[str, Any]:
        return self.payables.list_payables(**kwargs)

    def ledger(self, supplier_id: int, *, date_from: str | None = None,
               date_to: str | None = None) -> dict[str, Any]:
        return self.payables.supplier_ledger(
            supplier_id, date_from=date_from, date_to=date_to)

    def purchase_ledger(self, supplier_id: int, *, date_from: str | None = None,
                        date_to: str | None = None) -> dict[str, Any]:
        """Itemised purchase statement (every bill broken into its product lines)."""
        return self.payables.purchase_detail_ledger(
            supplier_id, date_from=date_from, date_to=date_to)

    def payments(self, *, date_from: str | None = None,
                 date_to: str | None = None) -> dict[str, Any]:
        return self.payables.list_payments(date_from=date_from, date_to=date_to)

    def payments_min_date(self) -> str | None:
        return self.payables.payments_min_date()

    def get_supplier_payment(self, payment_id: int):
        """One payment's editable detail (for the edit dialog)."""
        return self.payables.get_payment(payment_id)

    # -- writes -------------------------------------------------------
    def reverse_payment(self, payment_id: int):
        """Undo a supplier payment. Returns (ok, msg, data)."""
        return self._guarded(
            lambda uid: self.payables.reverse_payment(payment_id, user_id=uid),
            "record.delete", "Reverse supplier payment")

    def edit_payment(self, payment_id: int, *, supplier_id=None, amount=None,
                     method=None, notes=None, payment_date=None):
        """Correct a supplier payment. amount is a decimal. Returns (ok, msg, data)."""
        try:
            amt = None if amount is None else self.to_minor(amount)
        except (ValueError, ArithmeticError):
            return False, "Invalid payment amount.", None
        return self._guarded(
            lambda uid: self.payables.update_payment(
                payment_id, supplier_id=supplier_id, amount_minor=amt, method=method,
                notes=notes, payment_date=payment_date, user_id=uid),
            "record.edit", "Edit supplier payment")

    def record_payment(self, supplier_id: int, amount: float, *,
                       method: str | None = None, notes: str | None = None,
                       payment_date: str | None = None):
        """amount is a decimal in the shop currency. Admin only.
        Returns (ok, msg, payment_id)."""
        try:
            amount_minor = self.to_minor(amount or 0)
        except (ValueError, ArithmeticError):
            return False, "Invalid payment amount.", None
        return self._guarded(
            lambda uid: self.payables.record_payment(
                supplier_id, amount_minor, method=method, notes=notes,
                payment_date=payment_date, user_id=uid),
            what="Record payment")

    def adjust_balance(self, supplier_id: int, amount: float, *,
                       reason: str, notes: str | None = None,
                       adjust_date: str | None = None):
        """Manually correct what we owe a supplier. `amount` is a SIGNED decimal:
        positive raises the balance owed, negative lowers it. Admin only.
        Returns (ok, msg, adjustment_id)."""
        try:
            amount_minor = self.to_minor(amount or 0)
        except (ValueError, ArithmeticError):
            return False, "Invalid adjustment amount.", None
        return self._guarded(
            lambda uid: self.payables.record_adjustment(
                supplier_id, amount_minor, reason=reason, notes=notes,
                adjust_date=adjust_date, user_id=uid),
            what="Adjust supplier balance")
