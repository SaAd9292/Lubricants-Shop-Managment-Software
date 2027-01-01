"""Product controller: bridges the products view and the service layer.

Responsibilities:
  * Convert decimal price input <-> integer minor units using shop currency.
  * Convert markup percent <-> basis points.
  * Enforce admin-only writes (defense-in-depth; the nav already hides the
    page from cashiers).
"""
from __future__ import annotations

from typing import Any

from ..app_context import AppContext
from ..services.product_service import ProductService
from ..services.taxonomy_service import TaxonomyService
from .base_controller import BaseController


class ProductController(BaseController):
    _subject = "Product"

    def __init__(self, ctx: AppContext) -> None:
        super().__init__(ctx)
        self.products = ProductService(ctx.db, ctx.audit)
        self.taxonomy = TaxonomyService(ctx.db, ctx.audit)

    # -- reads --------------------------------------------------------
    def list(self, **kwargs) -> dict[str, Any]:
        return self.products.list_products(**kwargs)

    def get(self, product_id: int) -> dict[str, Any]:
        return self.products.get(product_id)

    def categories(self) -> list[dict]:
        return self.taxonomy.list_categories()

    def brands(self) -> list[dict]:
        return self.taxonomy.list_brands()

    def find_by_barcode(self, barcode: str) -> dict | None:
        """Used by the product form to warn about a duplicate barcode live."""
        bc = (barcode or "").strip()
        if not bc:
            return None
        return self.products.find_by_barcode(bc, only_active=False)

    def find_similar(self, name: str, exclude_id: int | None = None) -> list[dict]:
        """Used by the product form to warn (live) that a similar-named product
        may already exist — the main guard against duplicates when there is no
        barcode to match on."""
        return self.products.find_similar(name or "", exclude_id=exclude_id)


    # -- writes -------------------------------------------------------
    def add_category(self, name: str) -> tuple[bool, str, int | None]:
        return self._guarded(lambda uid: self.taxonomy.add_category(name, user_id=uid))

    def add_brand(self, name: str) -> tuple[bool, str, int | None]:
        return self._guarded(lambda uid: self.taxonomy.add_brand(name, user_id=uid))

    def save(self, form: dict[str, Any], product_id: int | None = None) -> tuple[bool, str, int | None]:
        """form prices are decimals (str/float); convert to minor units here."""
        data = dict(form)
        try:
            if "purchase_price" in data:
                data["purchase_price_minor"] = self.to_minor(data.pop("purchase_price"))
            if "sale_price" in data:
                data["sale_price_minor"] = self.to_minor(data.pop("sale_price"))
            # Markup comes from the form as a percent (e.g. 18.5) -> basis points
            # (1850). bps keeps it an exact integer, consistent with tax storage.
            if "markup" in data:
                data["markup_bps"] = int(round(float(data.pop("markup")) * 100))
        except (ValueError, ArithmeticError):
            return False, "Prices/markup must be valid numbers.", None

        def op(uid):
            if product_id is None:
                return self.products.create(data, user_id=uid)
            self.products.update(product_id, data, user_id=uid)
            return product_id

        return self._guarded(op, None if product_id is None else "record.edit")

    def restore(self, product_id: int, fields: dict[str, Any]) -> tuple[bool, str, int | None]:
        """Write already-normalised fields (minor units / bps) straight back —
        used by the Products 'Undo' to revert an edit or price change."""
        return self._guarded(
            lambda uid: self.products.update(product_id, fields, user_id=uid) or product_id,
            "record.edit")

    def adjust_stock(self, product_id: int, new_qty: int,
                     reason: str) -> tuple[bool, str, int | None]:
        return self._guarded(
            lambda uid: self.products.adjust_stock(product_id, new_qty, reason, user_id=uid),
            "record.edit")

    def correct_opening(self, product_id: int, new_opening: int,
                        reason: str) -> tuple[bool, str, dict | None]:
        """Correct a product's opening stock; the running count shifts by the
        same difference only. Admin-gated like any other stock write."""
        return self._guarded(
            lambda uid: self.products.correct_opening_stock(
                product_id, new_opening, reason, user_id=uid),
            "record.edit")

    def delete(self, product_id: int) -> tuple[bool, str, int | None]:
        return self._guarded(
            lambda uid: self.products.set_active(product_id, False, user_id=uid) or product_id,
            "record.delete")

    def reactivate(self, product_id: int) -> tuple[bool, str, int | None]:
        return self._guarded(
            lambda uid: self.products.set_active(product_id, True, user_id=uid) or product_id,
            "record.edit")

    def hard_delete(self, product_id: int) -> tuple[bool, str, int | None]:
        """Permanently delete a deactivated product with no history."""
        return self._guarded(
            lambda uid: self.products.hard_delete(product_id, user_id=uid) or product_id,
            "record.delete")
