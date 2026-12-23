"""Expense controller: admin-guarded writes, decimal->minor conversion."""
from __future__ import annotations

from typing import Any

from ..app_context import AppContext
from ..services.expense_service import ExpenseService
from .base_controller import BaseController


class ExpenseController(BaseController):
    _subject = "Expense"

    def __init__(self, ctx: AppContext) -> None:
        super().__init__(ctx)
        self.expenses = ExpenseService(ctx.db, ctx.audit)

    # reads
    def list(self, **kwargs) -> dict[str, Any]:
        return self.expenses.list_expenses(**kwargs)

    def get(self, expense_id: int) -> dict[str, Any]:
        return self.expenses.get(expense_id)

    def categories(self) -> list[dict]:
        return self.expenses.list_categories()

    def add_category(self, name: str):
        return self._guarded(lambda uid: self.expenses.add_category(name, user_id=uid))

    # writes
    def save(self, form: dict[str, Any], expense_id: int | None = None):
        data = dict(form)
        try:
            if "amount" in data:
                data["amount_minor"] = self.to_minor(data.pop("amount"))
        except (ValueError, ArithmeticError):
            return False, "Amount must be a valid number.", None

        def op(uid):
            if expense_id is None:
                return self.expenses.create(data, user_id=uid)
            self.expenses.update(expense_id, data, user_id=uid)
            return expense_id
        return self._guarded(op, None if expense_id is None else "record.edit")

    def delete(self, expense_id: int):
        return self._guarded(
            lambda uid: self.expenses.delete(expense_id, user_id=uid) or expense_id,
            "record.delete")
