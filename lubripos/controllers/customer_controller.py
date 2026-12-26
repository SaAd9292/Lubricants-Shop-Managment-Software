"""Customer controller: directory + purchase history.

Viewing and managing customers requires the grantable "customers" screen
privilege (admins always have it). Permanent delete is admin-only.
"""
from __future__ import annotations

from typing import Any

from ..app_context import AppContext
from ..core.logging_config import get_logger
from ..services.customer_service import CustomerService
from .base_controller import BaseController

log = get_logger(__name__)


class CustomerController(BaseController):
    _subject = "Customer"

    def __init__(self, ctx: AppContext) -> None:
        super().__init__(ctx)
        self.customers = CustomerService(ctx.db, ctx.audit)

    # -- reads --------------------------------------------------------
    def list(self, **kwargs) -> dict[str, Any]:
        return self.customers.list_customers(**kwargs)

    def list_totals(self, **kwargs) -> dict[str, Any]:
        return self.customers.list_totals(**kwargs)

    def get(self, customer_id: int) -> dict[str, Any]:
        return self.customers.get(customer_id)

    def history(self, customer_id: int) -> dict[str, Any]:
        return self.customers.history(customer_id)

    def balance_owed(self, customer_id: int) -> int:
        return self.customers.balance_owed(customer_id)

    def has_history(self, customer_id: int) -> bool:
        """True if the customer has financial history (sales, payments, payouts
        or an opening balance). Such a customer can only be deactivated, never
        permanently deleted; the service-layer delete() enforces the same rule."""
        return self.customers.has_history(customer_id)

    def ledger(self, customer_id: int, *, date_from: str | None = None,
               date_to: str | None = None) -> dict[str, Any]:
        return self.customers.debt_ledger(
            customer_id, date_from=date_from, date_to=date_to)

    def sales_ledger(self, customer_id: int, *, date_from: str | None = None,
                     date_to: str | None = None) -> dict[str, Any]:
        """Itemised sales statement (every bill broken into its product lines)."""
        return self.customers.sales_detail_ledger(
            customer_id, date_from=date_from, date_to=date_to)

    def record_payment(self, customer_id: int, amount_major: float, *,
                       method: str | None = None, account_id: int | None = None,
                       account_name: str | None = None, notes: str | None = None,
                       payment_date: str | None = None):
        """amount_major is in currency units (e.g. rupees); converted to minor.
        payment_date optionally back-dates the recovery.
        Returns (ok, msg, payment_id) so the caller can print a receipt."""
        def op(uid):
            return self.customers.record_payment(
                customer_id, self.to_minor(amount_major or 0),
                method=method, account_id=account_id, account_name=account_name,
                notes=notes, user_id=uid, payment_date=payment_date)
        return self._guarded(op, "recovery")

    def record_payout(self, customer_id: int, amount_major: float, *,
                      method: str | None = None, account_id: int | None = None,
                      account_name: str | None = None, notes: str | None = None,
                      payout_date: str | None = None):
        """Pay a customer back (we owe them). amount_major in currency units.
        Returns (ok, msg, payout_id)."""
        def op(uid):
            return self.customers.record_payout(
                customer_id, self.to_minor(amount_major or 0),
                method=method, account_id=account_id, account_name=account_name,
                notes=notes, user_id=uid, payout_date=payout_date)
        return self._guarded(op, "recovery")

    # -- recovery history + reversal ---------------------------------
    def recoveries(self, *, date_from=None, date_to=None, limit=500, offset=0):
        """Recovery history for the Cash Recovery screen."""
        return self.customers.list_recoveries(date_from=date_from, date_to=date_to,
                                              limit=limit, offset=offset)

    def recoveries_min_date(self):
        return self.customers.recoveries_min_date()

    def payouts(self, *, date_from=None, date_to=None, limit=500, offset=0):
        """Payout history (money paid back to customers) for the Cash Recovery screen."""
        return self.customers.list_payouts(date_from=date_from, date_to=date_to,
                                           limit=limit, offset=offset)

    def reverse_payout(self, payout_id: int):
        """Undo a payout (gated by the Customers privilege). (ok, msg, data)."""
        return self._guarded(
            lambda uid: self.customers.reverse_payout(payout_id, user_id=uid),
            "record.delete")

    def get_recovery(self, payment_id: int):
        """Full detail of one recovery (for prefilling the edit dialog)."""
        return self.customers.get_payment(payment_id)

    def edit_recovery(self, payment_id: int, *, customer_id=None, amount_major=None,
                      method=None, account_id=None, account_name=None,
                      payment_date=None, notes=None):
        """Correct a recovery in place (customer/amount/method/account/date/note).
        amount_major is in currency units. Fields left None are unchanged.
        (ok, msg, data)."""
        def op(uid):
            amt = None if amount_major is None else self.to_minor(amount_major)
            return self.customers.update_payment(
                payment_id, customer_id=customer_id, amount_minor=amt, method=method,
                account_id=account_id, account_name=account_name,
                payment_date=payment_date, notes=notes, user_id=uid)
        return self._guarded(op, "record.edit")

    def reverse_recovery(self, payment_id: int):
        """Undo a recovery (gated by the Customers privilege). (ok, msg, data)."""
        return self._guarded(
            lambda uid: self.customers.reverse_payment(payment_id, user_id=uid),
            "record.delete")

    def payment_receipt(self, payment_id: int, dest: str | None = None):
        """Build a printable PDF receipt for a repayment. If dest is None a temp
        file is used (the caller opens it for print/hand-off)."""
        import os
        import tempfile
        from ..reports.payment_receipt_pdf import generate_payment_receipt_pdf
        try:
            pay = self.customers.get_payment(payment_id)
            company = self.ctx.company.get_company()
            if dest is None:
                dest = os.path.join(tempfile.gettempdir(),
                                    f"payment_PMT-{payment_id:05d}.pdf")
            path = generate_payment_receipt_pdf(payment=pay, company=company,
                                                output_path=dest)
            return True, "ok", path
        except Exception as exc:  # pragma: no cover
            log.exception("Payment receipt failed")
            return False, str(exc), None

    # -- writes -------------------------------------------------------
    def save(self, form: dict[str, Any], customer_id: int | None = None):
        # convert the opening-balance field (entered in rupees) to minor units
        if "opening_debt" in form:
            form = dict(form)
            form["opening_debt_minor"] = self.to_minor(form.pop("opening_debt") or 0)
        def op(uid):
            if customer_id is None:
                return self.customers.create(form, user_id=uid)
            self.customers.update(customer_id, form, user_id=uid)
            return customer_id
        # creating a customer uses the Customers grant; editing one needs Edit records
        return self._guarded(op, "customers" if customer_id is None else "record.edit")

    def remove(self, customer_id: int):
        return self._guarded(
            lambda uid: self.customers.set_active(customer_id, False, user_id=uid)
            or customer_id, "record.delete")

    def reactivate(self, customer_id: int):
        return self._guarded(
            lambda uid: self.customers.set_active(customer_id, True, user_id=uid)
            or customer_id, "record.edit")

    def hard_delete(self, customer_id: int):
        return self._guarded(
            lambda uid: self.customers.delete(customer_id, user_id=uid) or customer_id,
            "record.delete")
