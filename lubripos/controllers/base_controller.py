"""What every controller needs: shop currency, money conversion, and one guarded
way to run a write.

Controllers never raise to the UI. A write returns (ok, message, data): expected
refusals (LubriPosError: validation, permission, stock) carry their own message,
anything else is logged with a traceback and reported as unexpected.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..app_context import AppContext
from ..core import money
from ..core.exceptions import LubriPosError
from ..core.logging_config import get_logger
from ..core.session import current_session


class BaseController:
    _subject = "Operation"                  # names the area in the error log
    _error_prefix = "Unexpected error"

    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx

    # -- currency -----------------------------------------------------
    def currency(self) -> tuple[str, int]:
        """(symbol, minor units per major unit), read live from the settings."""
        c = self.ctx.company.get_company()
        return c.get("currency_symbol", "Rs"), c.get("currency_minor_units", 100)

    def fmt(self, minor: int | None) -> str:
        sym, mu = self.currency()
        return money.format_money(int(minor or 0), sym, mu)

    def to_minor(self, amount) -> int:
        """A decimal amount typed in the UI -> integer minor units. Raises
        ValueError / ArithmeticError when it isn't a number."""
        return money.to_minor(amount, self.currency()[1])

    # -- guarded writes -----------------------------------------------
    def _guarded(self, op: Callable[[int], Any], perm: str | None = None,
                 what: str | None = None) -> tuple[bool, str, Any]:
        """Run op(user_id) under a privilege. perm=None means admin only;
        otherwise the user needs that grant (admins always pass)."""
        if perm:
            return self._run(lambda: current_session.require_permission(perm),
                             lambda user: op(user.id), what)
        return self._run(lambda: current_session.require_role("admin"),
                         lambda user: op(user.id), what)

    def _run(self, authorise: Callable[[], Any], op: Callable[[Any], Any],
             what: str | None = None) -> tuple[bool, str, Any]:
        """Authorise, run op(user), and map the outcome to (ok, message, data)."""
        try:
            return True, "ok", op(authorise())
        except LubriPosError as exc:
            return False, str(exc), None
        except Exception as exc:  # pragma: no cover - unexpected
            get_logger(type(self).__module__).exception(
                "%s failed", what or f"{self._subject} operation")
            return False, f"{self._error_prefix}: {exc}", None
