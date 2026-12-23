"""Cash controller: expected drawer balance + end-of-day physical count.

The count is a verification, open to any signed-in user (it's the cashier's own
drawer). It records what was counted, what the system expected (TODAY'S cash
takings — the single-day drawer figure, not the total business Cash in Hand),
and the difference, and audits it — but never adjusts Cash in Hand, so a real
shortage stays visible for an admin to investigate.
"""
from __future__ import annotations

from ..app_context import AppContext
from ..core.exceptions import ValidationError
from ..core.logging_config import get_logger
from ..core.session import current_session
from ..services.cash_service import CashService
from .base_controller import BaseController

log = get_logger(__name__)


class CashController(BaseController):
    _subject = "Cash"

    def __init__(self, ctx: AppContext) -> None:
        super().__init__(ctx)
        self.cash = CashService(ctx.db)

    # -- reads --------------------------------------------------------
    def expected_cash(self, day: str | None = None) -> int:
        """What the drawer should hold for `day` (default today): that DAY'S cash
        takings (its cash in minus cash out), not the total business Cash in
        Hand — the system figure reports use."""
        return self.cash.todays_takings(day)

    def last_count(self) -> dict | None:
        return self.cash.last_count()

    # -- write --------------------------------------------------------
    def record_count(self, counted_major: float, *, day: str | None = None,
                     notes: str = ""):
        """counted_major is the physically-counted cash in currency units, for
        `day` (default today). Returns (ok, msg, {count_date, counted_minor,
        expected_minor, difference_minor})."""
        def op(user):
            try:
                counted_minor = self.to_minor(counted_major or 0)
            except (ValueError, ArithmeticError):
                raise ValidationError("Enter a valid counted amount.")
            if counted_minor < 0:
                raise ValidationError("Counted cash cannot be negative.")
            data = self.cash.record_count(counted_minor, day=day, notes=notes,
                                          user_id=user.id)
            self.ctx.audit.record(
                action="CASH_COUNT", user_id=user.id, entity_type="cash_count",
                entity_id=data["id"],
                details={"counted": data["counted_minor"],
                         "expected": data["expected_minor"],
                         "difference": data["difference_minor"]})
            log.info("Cash count recorded: counted=%s expected=%s diff=%s",
                     data["counted_minor"], data["expected_minor"],
                     data["difference_minor"])
            return data
        return self._run(current_session.require_authenticated, op, "Cash count")
