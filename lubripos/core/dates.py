"""Small date guards shared by the services.

Entry dates (sales, purchases, payments, payouts, returns) must never be in the
future: a future-dated row silently drops out of the dashboard and the dated
reports (which end at today) while still moving stock and balances, so the
numbers stop reconciling. The UI date pickers cap at today; this is the
server-side backstop so a future date can't slip in any other way.
"""
from __future__ import annotations

from datetime import date

from .exceptions import ValidationError


def ensure_not_future(value: str | None, *, label: str = "date") -> None:
    """Raise ValidationError if `value`'s date part is after today. Accepts
    'YYYY-MM-DD' or a full 'YYYY-MM-DD HH:MM:SS' timestamp; None/blank/unparseable
    values are left to the caller's own defaulting."""
    if not value:
        return
    try:
        d = date.fromisoformat(value.strip()[:10])
    except ValueError:
        return
    if d > date.today():
        raise ValidationError(f"The {label} cannot be in the future.")
