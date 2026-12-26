"""Supplier controller: admin-guarded writes, maps errors for the UI."""
from __future__ import annotations

from typing import Any

from ..app_context import AppContext
from ..services.supplier_service import SupplierService
from .base_controller import BaseController


class SupplierController(BaseController):
    _subject = "Supplier"

    def __init__(self, ctx: AppContext) -> None:
        super().__init__(ctx)
        self.suppliers = SupplierService(ctx.db, ctx.audit)

    # reads
    def list(self, **kwargs) -> dict[str, Any]:
        return self.suppliers.list_suppliers(**kwargs)

    def get(self, supplier_id: int) -> dict[str, Any]:
        return self.suppliers.get(supplier_id)

    def has_history(self, supplier_id: int) -> bool:
        """True if the supplier has financial history (purchases, payments,
        returns, adjustments or an opening balance). Such a supplier can only be
        deactivated, never permanently deleted — the screen uses this to offer
        the right action. The service-layer delete() enforces the same rule."""
        return self.suppliers.has_history(supplier_id)

    # writes
    def save(self, form: dict[str, Any], supplier_id: int | None = None):
        # opening balance is entered in rupees -> convert to integer minor units
        if "opening_debt" in form:
            form = dict(form)
            form["opening_debt_minor"] = self.to_minor(form.pop("opening_debt") or 0)

        def op(uid):
            if supplier_id is None:
                return self.suppliers.create(form, user_id=uid)
            self.suppliers.update(supplier_id, form, user_id=uid)
            return supplier_id
        return self._guarded(op, None if supplier_id is None else "record.edit")

    def delete(self, supplier_id: int):
        return self._guarded(
            lambda uid: self.suppliers.set_active(supplier_id, False, user_id=uid) or supplier_id,
            "record.delete")

    def reactivate(self, supplier_id: int):
        return self._guarded(
            lambda uid: self.suppliers.set_active(supplier_id, True, user_id=uid) or supplier_id,
            "record.edit")

    def hard_delete(self, supplier_id: int):
        return self._guarded(
            lambda uid: self.suppliers.delete(supplier_id, user_id=uid) or supplier_id,
            "record.delete")
