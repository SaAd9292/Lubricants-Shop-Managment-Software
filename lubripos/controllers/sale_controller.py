"""Sale controller: POS lookups, checkout, history, void.

Checkout is allowed for any authenticated user (admin or cashier). Voiding a
sale is admin-only. Decimal money from the UI is converted to minor units here.
"""
from __future__ import annotations

from datetime import date
from typing import Any

from ..app_context import AppContext
from ..core.dates import entry_timestamp, midday_timestamp
from ..core.exceptions import PermissionDenied, ValidationError
from ..core.logging_config import get_logger
from ..core.session import current_session
from ..services.product_service import ProductService
from ..services.invoice_service import InvoiceService
from ..services.sale_service import SaleService
from ..services.customer_service import CustomerService
from .base_controller import BaseController

log = get_logger(__name__)


class SaleController(BaseController):
    _subject = "Sale"

    def __init__(self, ctx: AppContext) -> None:
        super().__init__(ctx)
        self.sales = SaleService(ctx.db, ctx.audit)
        self.products = ProductService(ctx.db, ctx.audit)
        self.invoices = InvoiceService(ctx)
        self.customers = CustomerService(ctx.db, ctx.audit)

    # -- POS lookups --------------------------------------------------
    def find_by_barcode(self, barcode: str) -> dict | None:
        return self.products.find_by_barcode(barcode.strip())

    def search_products(self, term: str, category_id: int | None = None,
                        limit: int = 50) -> list[dict]:
        return self.products.list_products(
            search=term, category_id=category_id, limit=limit)["rows"]

    def find_by_invoice(self, invoice_no: str) -> dict | None:
        return self.sales.get_by_invoice(invoice_no)

    def search_customers(self, term: str, limit: int = 20) -> list[dict]:
        return self.customers.search_min(term, limit=limit)

    def customer_balance_owed(self, customer_id: int) -> int:
        """Current outstanding balance for a customer, in minor units (positive =
        they owe us, negative = they are in credit)."""
        return self.customers.balance_owed(customer_id)

    # -- checkout -----------------------------------------------------
    def checkout(self, *, lines: list[dict[str, Any]], discount: float = 0,
                 payment_method: str = "cash", payment_account_id: int | None = None,
                 amount_paid: float = 0, customer_id: int | None = None,
                 customer_name: str | None = None,
                 customer_phone: str | None = None, notes: str | None = None,
                 allow_oversell: bool = False, down_payment: float = 0,
                 down_payment_method: str | None = None,
                 down_payment_account_id: int | None = None,
                 sale_date: str | None = None):
        """lines: [{product_id, qty, unit_price (decimal)}]. Live POS sale, stamped
        now on the shop's clock. sale_date ('YYYY-MM-DD') puts it on an earlier day
        instead, which only an admin may do. allow_oversell=True lets stock go negative (item sold from the
        distribution warehouse before its purchase is booked); the POS asks the
        cashier to confirm before setting it. Returns (ok, msg, summary)."""
        try:
            items = self._sale_items(lines)
            discount_minor = self.to_minor(discount or 0)
            amount_paid_minor = self.to_minor(amount_paid or 0)
            down_payment_minor = self.to_minor(down_payment or 0)
        except (ValueError, ArithmeticError, KeyError):
            return False, "Invalid cart data (check quantities, prices, amounts).", None

        def op(user):
            if discount_minor > 0 and not current_session.can("sale.discount"):
                raise PermissionDenied("You do not have permission to give discounts.")
            stamp = self._checkout_stamp(sale_date)
            cust_id, cust_name = self._sale_customer(
                customer_id, customer_name, customer_phone, payment_method, user.id)
            return self.sales.create_sale(
                items=items, cashier_id=user.id, cashier_name=user.full_name or user.username,
                discount_minor=discount_minor, payment_method=payment_method,
                payment_account_id=payment_account_id,
                amount_paid_minor=amount_paid_minor,
                customer_id=cust_id, customer_name=cust_name,
                notes=(notes or "").strip() or None,
                sale_date=stamp, allow_negative_stock=allow_oversell,
                down_payment_minor=down_payment_minor,
                down_payment_method=down_payment_method,
                down_payment_account_id=down_payment_account_id, user_id=user.id,
            )
        return self._run(current_session.require_authenticated, op, "Checkout")

    @staticmethod
    def _checkout_stamp(sale_date: str | None) -> str:
        """The timestamp for a POS sale: the shop's local time for today, or
        mid-day on an earlier date (admin only, the same rule as back-dated bills)."""
        day = (sale_date or "").strip()
        if not day or day == date.today().isoformat():
            return entry_timestamp(None)
        try:
            date.fromisoformat(day)
        except ValueError:
            raise ValidationError("The sale date is not valid.") from None
        if not current_session.is_admin:
            raise PermissionDenied("Only an admin can change the sale date.")
        return midday_timestamp(day, label="sale date")

    def _sale_customer(self, customer_id: int | None, name: str | None,
                       phone: str | None, payment_method: str,
                       user_id: int) -> tuple[int | None, str | None]:
        """(customer id, name) to put on a bill; (None, None) for a walk-in.

        A picked, already-saved customer wins. Matching on the name alone would
        miss anyone saved with a phone number and open a second account for them.
        Only a new name creates a customer."""
        name = (name or "").strip() or None
        if customer_id is None and name:
            customer_id = self.customers.find_or_create(name, phone, user_id=user_id)
        # A credit (udhaar) bill is unpaid and must sit on a customer's tab.
        if payment_method == "Debt" and customer_id is None:
            raise ValidationError("A credit (udhaar) bill needs a customer name.")
        return customer_id, name

    def _sale_items(self, lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Cart lines from a sale screen -> service items in minor units. Used by
        both the live POS and past-date bills, so they price a line the same way."""
        items: list[dict[str, Any]] = []
        for ln in lines:
            item = {"product_id": ln["product_id"], "qty": int(ln["qty"])}
            if ln.get("unit_price") is not None:
                item["unit_price_minor"] = self.to_minor(ln["unit_price"])
            # Per-line discount: an exact minor-unit amount wins (it absorbs the
            # paisa remainder when a carton price doesn't divide evenly per
            # piece); otherwise a decimal discount is converted here.
            if ln.get("discount_minor") is not None:
                item["discount_minor"] = int(ln["discount_minor"])
            elif ln.get("discount") is not None:
                item["discount_minor"] = self.to_minor(ln["discount"])
            items.append(item)
        return items

    # -- back-dated bulk entry (admin only) ---------------------------
    def record_backdated_sale(self, *, lines: list[dict[str, Any]],
                              sale_date: str, discount: float = 0,
                              payment_method: str = "Cash",
                              customer_id: int | None = None,
                              customer_name: str | None = None,
                              customer_phone: str | None = None,
                              notes: str | None = None,
                              down_payment: float = 0,
                              down_payment_method: str | None = None):
        """Record one historical paper bill on its real date. Admin-only.

        lines: [{product_id, qty, unit_price (decimal)}]. sale_date is
        'YYYY-MM-DD' (required). payment_method is one of the usual methods;
        'Debt' (credit / udhaar) is unpaid and needs a customer, everything else
        is recorded paid-in-full. Unlike the live POS this never blocks on short
        stock — stock still decrements (going negative until the matching purchase
        is keyed) and any short line is reported back. Returns (ok, msg, summary)
        where summary['short_lines'] lists any short items.
        """
        def op(user):
            if not sale_date:
                raise ValidationError("A sale date is required for a back-dated bill.")
            try:
                items = self._sale_items(lines)
                discount_minor = self.to_minor(discount or 0)
                down_payment_minor = self.to_minor(down_payment or 0)
            except (ValueError, ArithmeticError, KeyError):
                raise ValidationError("Invalid line data (check quantities and prices).")
            is_credit = payment_method == "Debt"
            cust_id, cust_name = self._sale_customer(
                customer_id, customer_name, customer_phone, payment_method, user.id)
            return self.sales.create_sale(
                items=items, cashier_id=user.id,
                cashier_name=user.full_name or user.username,
                discount_minor=discount_minor, payment_method=payment_method,
                customer_id=cust_id, customer_name=cust_name,
                notes=(notes or "").strip() or None,
                sale_date=midday_timestamp(sale_date, label="sale date"),
                allow_negative_stock=True, mark_paid_in_full=not is_credit,
                down_payment_minor=down_payment_minor,
                down_payment_method=down_payment_method, user_id=user.id,
            )
        return self._run(lambda: current_session.require_role("admin"), op,
                         "Back-dated sale")

    # -- history ------------------------------------------------------
    def list(self, **kwargs) -> dict[str, Any]:
        return self.sales.list_sales(**kwargs)

    def get(self, sale_id: int) -> dict[str, Any]:
        return self.sales.get_sale(sale_id)

    def generate_pdf(self, sale_id: int, dest=None):
        """Render an invoice PDF. Returns (ok, msg, path)."""
        try:
            path = self.invoices.generate(sale_id, dest)
            return True, "ok", path
        except Exception as exc:  # pragma: no cover
            log.exception("PDF generation failed")
            return False, f"Could not create PDF: {exc}", None

    def create_return(self, sale_id, lines, notes="", return_date=None,
                      method=None, credit_customer_id=None):
        """lines: [{sale_item_id, qty}]. method = how the refund is paid
        (Cash / Bank / EasyPaisa / JazzCash). credit_customer_id instead credits
        the refund to that customer's ledger (no cash). Returns (ok, msg, data)."""
        return self._guarded(
            lambda uid: self.sales.create_return(
                sale_id, lines, user_id=uid, notes=notes, return_date=return_date,
                method=method, credit_customer_id=credit_customer_id),
            "sale.void", "Return")

    def create_no_receipt_return(self, *, lines: list[dict[str, Any]],
                                 method: str | None = None, notes: str = "",
                                 return_date: str | None = None,
                                 credit_customer_id: int | None = None):
        """A return with no original sale. lines: [{product_id, qty, refund
        (decimal)}]. The UI also requires the admin password before calling this.
        Returns (ok, msg, {return_id, refund_minor})."""
        def op(uid):
            try:
                items = [{"product_id": ln["product_id"], "qty": int(ln["qty"]),
                          "refund_minor": self.to_minor(ln.get("refund") or 0)}
                         for ln in lines]
            except (ValueError, ArithmeticError, KeyError):
                raise ValidationError(
                    "Invalid return data (check quantities and refund amounts).")
            return self.sales.create_no_receipt_return(
                items, method=method, notes=notes, user_id=uid,
                return_date=return_date, credit_customer_id=credit_customer_id)
        return self._guarded(op, "sale.void", "No-receipt return")

    def void(self, sale_id: int):
        return self._guarded(
            lambda uid: self.sales.void_sale(sale_id, user_id=uid) or sale_id,
            "sale.void", "Void")

    # -- returns history + reversal ----------------------------------
    def returns(self, *, date_from=None, date_to=None, limit=500, offset=0):
        """Return history for the Returns page (reads are open to the screen)."""
        return self.sales.list_returns(date_from=date_from, date_to=date_to,
                                       limit=limit, offset=offset)

    def return_detail(self, return_id: int):
        return self.sales.return_detail(return_id)

    def edit_return(self, return_id: int, *, return_date=None, method=None, notes=None):
        """Edit a return's date/method/note (not its quantities). (ok, msg, data)."""
        return self._guarded(
            lambda uid: self.sales.update_return(
                return_id, return_date=return_date, method=method, notes=notes,
                user_id=uid),
            "sale.void", "Edit return")

    def reverse_return(self, return_id: int):
        """Undo a return (gated by the same privilege that creates one).
        Returns (ok, msg, data)."""
        return self._guarded(
            lambda uid: self.sales.reverse_return(return_id, user_id=uid),
            "sale.void", "Reverse return")

