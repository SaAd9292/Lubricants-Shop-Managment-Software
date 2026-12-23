"""Point of Sale screen.

This is the live POS. It is the same form as the Past-Date Sale screen (the shop
owner preferred that form; both are built on sale_entry_base) with two
differences: the Date starts at today and returns to today after every sale (only
an admin can change it), and a USB barcode scanner adds items straight to the cart.

Keyboard-driven, mouse optional. Enter walks the focus down the fields:

    Date (admin) → Payment → Customer → Description → Product → Qty → Amount

Enter on Amount adds the line and jumps back to Product for the next item; Enter
on an empty Product box (or Ctrl+Enter) completes the sale; Reset clears it.
Select a cart row and press Delete to remove it. A barcode scan (the scanner
acts as a keyboard) adds a single piece of the scanned product to the cart at
any time, without disturbing the keyboard flow.

Completing the sale goes through SaleController.checkout, which
decrements stock, allocates an invoice number atomically and prints a receipt.
The shop is cash-only: payment is Cash or Credit/Udhaar. A credit bill needs a
customer and may take a part-payment now. Overselling (a line beyond shop stock)
is confirmed before stock is allowed to go negative.

Styling: the flat native desktop look is scoped to this view's content widget
(#PosContent) via native_qss, exactly as the Past-Date Sale screen does with
#BdContent, so it overrides the global theme here and nowhere else.

Accessible to both admin and cashier.
"""
from __future__ import annotations

import time

from PySide6.QtCore import QDate, QEvent, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractSpinBox, QApplication, QDateEdit, QGridLayout, QLabel, QLineEdit,
    QMessageBox, QWidget,
)

from ..app_context import AppContext
from ..core.i18n import tr
from ..core.session import current_session
from ..ui.toast import show_toast
from .sale_entry_base import EntryMetrics, SaleEntryBase
from .sale_receipt_dialog import SaleReceiptDialog

# Appended after native_qss("PosContent") to enlarge fonts for THIS view only
# (native_qss is shared with #BdContent / #NrDialog, so we don't touch it). Same
# specificity as native_qss's rules, declared later, so these win.
_POS_SCALE_QSS = """
#PosContent QLabel { font-size: 15px; }
#PosContent QLabel#PageTitle { font-size: 20px; }
#PosContent QLabel#Muted { font-size: 13px; }
#PosContent QLineEdit, #PosContent QSpinBox, #PosContent QDoubleSpinBox,
#PosContent QDateEdit {
    font-size: 15px; padding: 3px 8px;
}
#PosContent QComboBox { font-size: 15px; }
#PosContent QPushButton { font-size: 15px; padding: 3px 12px; }
#PosContent QTableWidget, #PosContent QTableView { font-size: 15px; }
#PosContent QHeaderView::section { font-size: 14px; padding: 3px 8px; }
"""


class POSView(SaleEntryBase):
    # Scaled up from the Past-Date Sale screen so the fields don't look cramped on
    # larger monitors.
    METRICS = EntryMetrics(
        content_w=1300, label_w=96, left_w=460, row_h=34, hint_h=18,
        paid_method_w=140, product_min_w=340, qty_w=96, unit_w=120,
        amount_label_w=160, price_w=180, add_w=120,
        cart_h=276, cart_row_h=36, cart_header_h=30, cart_num_w=34,
        cart_cols=(150, 170, 190, 50),
        discount_w=170, reset_w=120, save_size=(210, 46))
    SCOPE = "PosContent"
    EXTRA_QSS = _POS_SCALE_QSS
    TITLE = "Sale"
    HINT = ("Scan a barcode to add it to the cart. Enter moves to the "
            "next field; Enter on Amount adds the item; Enter on an "
            "empty Product box (or Ctrl+Enter) completes the sale. "
            "Select a cart row and press Delete to remove it.")

    def __init__(self, ctx: AppContext) -> None:
        self._filter_on = False
        self._scan_buf = ""
        self._scan_last = 0.0
        super().__init__(ctx)

    def _build_ui(self) -> None:
        super()._build_ui()
        QShortcut(QKeySequence("F2"), self, activated=self._save)
        if not current_session.can("sale.edit_price"):
            self.price.setReadOnly(True)
        if not current_session.can("sale.discount"):
            self.discount.setEnabled(False)
            self.discount.setToolTip("You do not have the discount privilege")

    # -- sale date ----------------------------------------------------
    def _add_header_rows(self, form: QGridLayout, lbl) -> int:
        self._date_picked = False      # True once the user chose another day
        today = QDate.currentDate()
        self.sale_date = QDateEdit(today)
        self.sale_date.setDisplayFormat("dd MMM yyyy")
        self.sale_date.setCalendarPopup(True)
        self.sale_date.setMaximumDate(today)
        self.sale_date.setFixedSize(self.METRICS.paid_method_w + 40, self.METRICS.row_h)
        self.date_hint = QLabel("")
        self.date_hint.setFixedHeight(self.METRICS.row_h)
        self.date_hint.setStyleSheet("color:#b45309; font-weight:700;")
        form.addWidget(lbl(tr("Date")), 0, 0, Qt.AlignTop)
        form.addWidget(self.sale_date, 0, 1, Qt.AlignTop)
        form.addWidget(self.date_hint, 0, 2, 1, 2, Qt.AlignTop)
        if current_session.is_admin:
            self._header_fields = [self.sale_date]
        else:
            self.sale_date.setEnabled(False)
            self.sale_date.setToolTip("Only an admin can change the sale date")
        self.sale_date.dateChanged.connect(self._on_date_changed)
        # the app may stay open past midnight: keep an untouched date on today
        self._day_timer = QTimer(self)
        self._day_timer.setInterval(30_000)
        self._day_timer.timeout.connect(self._follow_today)
        self._day_timer.start()
        return 1

    def _on_date_changed(self, day: QDate) -> None:
        self._date_picked = day != QDate.currentDate()
        self.date_hint.setText(
            tr("Past date: this sale will not be on today's record")
            if self._date_picked else "")

    def _follow_today(self) -> None:
        if not self._date_picked:
            self._set_today()

    def _set_today(self) -> None:
        today = QDate.currentDate()
        self.sale_date.setMaximumDate(today)
        self.sale_date.setDate(today)

    def _picked_date(self) -> str | None:
        """The earlier day chosen for this sale, or None for today."""
        return self.sale_date.date().toString("yyyy-MM-dd") if self._date_picked else None

    def _clear_bill(self) -> None:
        super()._clear_bill()
        self._set_today()          # never carry an old date into the next sale

    # -- barcode capture ----------------------------------------------
    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        self._follow_today()
        self._reload()                # pick up newly added products and customers
        # The filter sits on the whole app so a scan is caught wherever the focus
        # is; it also feeds the base form's Enter / Delete handling.
        app = QApplication.instance()
        if app is not None and not self._filter_on:
            app.installEventFilter(self)
            self._filter_on = True

    def hideEvent(self, e) -> None:  # noqa: N802
        app = QApplication.instance()
        if app is not None and self._filter_on:
            app.removeEventFilter(self)
            self._filter_on = False
        super().hideEvent(e)

    def _maybe_capture_scan(self, event) -> bool:
        """Capture a barcode scan typed anywhere on the page (the scanner is a
        keyboard) and add it to the cart. Only fires when focus is NOT in a text
        field, so normal typing in Product/Qty/Amount/Customer is left alone — a
        scan while the Product box has focus is handled by its own Enter handler
        instead (see _advance)."""
        if QApplication.activeModalWidget() is not None:
            return False
        fw = QApplication.focusWidget()
        if fw is self.prod or isinstance(fw, (QAbstractSpinBox, QLineEdit)):
            return False
        key = event.key()
        if key in (Qt.Key_Return, Qt.Key_Enter):
            code = self._scan_buf.strip()
            self._scan_buf = ""
            if code:
                self._handle_scan(code)
                return True
            return False
        text = event.text()
        if text and text.isprintable() and not text.isspace():
            now = time.monotonic()
            if now - self._scan_last > 0.5:   # long pause => new code
                self._scan_buf = ""
            self._scan_buf += text
            self._scan_last = now
            return True   # swallow scan chars so they don't hit buttons/shortcuts
        return False

    def _handle_scan(self, code: str) -> None:
        """Resolve a scanned code to a product and add one piece to the cart. If
        it isn't a barcode, drop the text into the Product box for manual entry."""
        product = self.controller.find_by_barcode(code)
        if product is not None:
            self._add_scanned(product)
            return
        # not a barcode — maybe a typed product name; stage it for manual add
        self.prod.setText(code)
        p = self._current_product()
        if p is not None:
            self._take_product(p)
        else:
            self._say(tr("No product found for '{code}'.").format(code=code), error=True)

    def eventFilter(self, obj, event):  # noqa: N802 (Qt signature)
        # barcode scan capture first, only when not typing in a field
        if event.type() == QEvent.KeyPress and self._maybe_capture_scan(event):
            return True
        return super().eventFilter(obj, event)

    def _advance(self, field: QWidget) -> None:
        if field is self.prod and self.prod.text().strip():
            # a barcode scanned into the Product box -> add straight to the cart
            product = self.controller.find_by_barcode(self.prod.text())
            if product is not None:
                self._add_scanned(product)
                return
        super()._advance(field)

    def _add_scanned(self, p: dict) -> None:
        """A barcode scan adds ONE piece of the product to the cart. If a plain
        piece line for the product already exists, its quantity is bumped."""
        for ln in self._cart:
            if ln["product_id"] == p["id"] and ln["unit"] == "piece":
                ln["qty"] += 1
                self._cart_changed()
                self._say(tr("Scanned: ") + f"{p['name']}  (qty {ln['qty']})")
                return
        self._append_line(p, 1, int(p.get("sale_price_minor") or 0), 0, "piece")
        self._say(tr("Scanned: ") + p["name"])

    # -- save ---------------------------------------------------------
    def _oversold(self) -> list[tuple[str, int, int]]:
        """(name, in stock, selling) for each product sold beyond the shop's
        stock, on its TOTAL across the cart (cartons + loose pieces). Stock is
        re-read now: it may have moved since the line was added."""
        self._refresh_products()
        live = {p["id"]: int(p["stock_qty"] or 0) for p in self._name_index.values()}
        totals: dict[int, list] = {}
        for ln in self._cart:
            pid = ln["product_id"]
            t = totals.setdefault(pid, [ln["name"], live.get(pid, ln["stock"]), 0])
            t[2] += ln["qty"]
        return [(nm, st, q) for nm, st, q in totals.values() if q > st]

    def _save(self) -> None:
        problem = self._bill_problem()
        if problem:
            self._say(problem, error=True)
            return

        # Overselling: anything beyond the shop's stock is sold from the
        # distribution warehouse. Confirm before letting stock go negative.
        oversell = self._oversold()
        if oversell:
            detail = "\n".join(
                f"  •  {nm}:  have {st}, selling {q}  →  {st - q}"
                for nm, st, q in oversell)
            ans = QMessageBox.question(
                self, "Sell from warehouse?",
                "These items exceed the shop's stock and will go negative "
                "(sold from the distribution warehouse):\n\n" + detail +
                "\n\nEnter distribution's bill as a purchase later to bring stock "
                "back up. Continue with the sale?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ans != QMessageBox.Yes:
                return

        day = self._picked_date()
        on_day = f" · {self.sale_date.text()}" if day else ""
        ok, msg, summary = self.controller.checkout(
            sale_date=day, allow_oversell=bool(oversell), **self._bill_fields())
        if not ok:
            QMessageBox.warning(self, tr("Sale not completed"), msg)
            return
        inv = summary.get("invoice_no", "")
        total_txt = self.controller.fmt(summary.get("grand_total_minor", 0))
        SaleReceiptDialog(self.ctx, summary["id"]).exec()
        self._say(tr("Sale ") + f"{inv}{on_day} · {total_txt}")
        show_toast(self, tr("Saved") + f"  ·  {inv}  ·  {total_txt}")
        self._after_save()
        self.prod.setFocus()
