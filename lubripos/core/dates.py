"""Date guards, timestamp normalising and range filters shared by the services.

Entry dates (sales, purchases, payments, payouts, returns) must never be in the
future: a future-dated row silently drops out of the dashboard and the dated
reports (which end at today) while still moving stock and balances, so the
numbers stop reconciling. The UI date pickers cap at today; this is the
server-side backstop so a future date can't slip in any other way.
"""
from __future__ import annotations

from datetime import date, datetime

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


def entry_timestamp(value: str | None, *, label: str = "date") -> str:
    """Normalise an operator-entered date to 'YYYY-MM-DD HH:MM:SS' (never in the
    future). A date-only value keeps the current wall-clock time so same-day
    entries stay in the order they were keyed; None/blank means 'now'."""
    now = datetime.now()
    v = (value or "").strip()
    if not v:
        return now.strftime("%Y-%m-%d %H:%M:%S")
    ensure_not_future(v, label=label)
    return f"{v} {now.strftime('%H:%M:%S')}" if len(v) == 10 else v


def midday_timestamp(value: str, *, label: str = "date") -> str:
    """Normalise a corrected / back-dated date to 'YYYY-MM-DD 12:00:00' (never in
    the future). The real time of a paper entry is unknown, so it sits mid-day.
    A value that already carries a time is kept as is."""
    v = value.strip()
    ensure_not_future(v, label=label)
    return f"{v} 12:00:00" if len(v) == 10 else v


def date_range(col: str, date_from: str | None,
               date_to: str | None) -> tuple[list[str], list[str]]:
    """(conditions, params) limiting timestamp column `col` to an inclusive
    [date_from, date_to] day range; either end may be None. Compares the raw
    column (no substr) so an index on it is still used.

    `col` is always a hard-coded column name from the calling service, never user
    input; the dates themselves are bound as parameters."""
    conds: list[str] = []
    params: list[str] = []
    if date_from:
        conds.append(f"{col} >= ?")
        params.append(date_from[:10])
    if date_to:
        conds.append(f"{col} <= ?")
        params.append(date_to[:10] + " 23:59:59")
    return conds, params


def where_sql(conds: list[str]) -> str:
    """'WHERE a AND b' for a list of conditions, or '' when there are none."""
    return ("WHERE " + " AND ".join(conds)) if conds else ""
