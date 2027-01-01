"""Carton / loose-piece helpers.

Stock is stored as a single piece (bottle) count. Shops think in cartons + loose
pieces, where a carton holds `units_per_carton` pieces (from the product). These
helpers convert between the two views so the UI and reports can show, e.g.,
"3 ctn + 9 pc" while the database keeps 45.
"""
from __future__ import annotations


def split_packs(qty, units_per_carton) -> tuple[int, int]:
    """Return (cartons, loose_pieces) for a piece count. units_per_carton < 2
    means the product isn't sold in cartons -> (0, qty).

    A negative count (oversold / stock owed to the warehouse) is split the same
    way as a positive one, with the sign carried onto BOTH parts, e.g. -15 @
    12/ctn -> (-1, -3). We split abs(qty) and re-apply the sign rather than use
    divmod directly, because Python's floor-division would report -15 as
    (-2, +9) — mathematically valid but nonsense to a shopkeeper. Carrying the
    sign on both parts keeps cartons*upc + loose == qty, so column totals add
    up."""
    upc = max(1, int(units_per_carton or 1))
    q = int(qty or 0)
    if upc <= 1:
        return 0, q
    sign = -1 if q < 0 else 1
    cartons, loose = divmod(abs(q), upc)
    return sign * cartons, sign * loose


def name_with_pack(name, pack_size) -> str:
    """Ensure a product name ends with its pack size, e.g.
    ('S-oil 0W-20', '4 L') -> 'S-oil 0W-20 4L'. Spaces in the pack are removed
    ('3.8 L' -> '3.8L'). Idempotent: if the name already ends with the pack
    (ignoring spaces/case) it is returned unchanged, so re-saving never doubles
    it up."""
    name = (name or "").strip()
    suffix = "".join(str(pack_size or "").split())  # '4 L' -> '4L'
    if not suffix:
        return name
    if name.replace(" ", "").lower().endswith(suffix.lower()):
        return name
    return f"{name} {suffix}".strip()


def fmt_packs(qty, units_per_carton) -> str:
    """Human display of a piece count as cartons + loose pieces.
    upc<2 -> just the number (e.g. drums, loose items).

    Negative (oversold) stock is shown the same way as positive, with a single
    leading minus that covers the whole amount. When both parts are present the
    amount is wrapped in parentheses -> "-(1 ctn + 3 pc)" so the sign can't be
    misread as applying only to the cartons."""
    upc = max(1, int(units_per_carton or 1))
    q = int(qty or 0)
    if upc <= 1:
        return str(q)
    sign = "-" if q < 0 else ""
    cartons, loose = divmod(abs(q), upc)
    if cartons and loose:
        body = f"{cartons} ctn + {loose} pc"
        return f"-({body})" if sign else body
    if cartons:
        return f"{sign}{cartons} ctn"
    return f"{sign}{loose} pc"
