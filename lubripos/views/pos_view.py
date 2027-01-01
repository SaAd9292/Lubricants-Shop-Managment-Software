"""Point of Sale screen.

This is the live POS. It is the same form as the Past-Date Sale screen (the shop
owner preferred that form; both are built on sale_entry_base) with two
differences: the Date starts at today and returns to today after every sale (only
an admin can change it), and a USB barcode scanner adds items straight to the cart.

Keyboard-driven, mouse optional. Enter walks the focus down the fields:

    Date (admin) → Payment → Customer → Description → Product → Amount

Quantity and the Piece/Carton choice are NOT in the entry form — an item is added
as a single piece and its count and unit are then set directly in its cart row
(each row has an editable count and its own Piece/Carton selector). Enter on
Amount adds the line and jumps back to Product for the next item; Enter on an
empty Product box (or Ctrl+Enter) completes the sale; Reset clears it. Select a
cart row and press Delete to remove it. A barcode scan (the scanner acts as a
keyboard) adds the scanned product, or bumps its existing row by one in that
row's unit, at any time — including while a row's count box has focus, where the
scan is taken as a barcode, not typed in as the quantity.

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
from functools import partial

from PySide6.QtCore import QDate, QEvent, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractSpinBox, QApplication, QComboBox, QDateEdit, QGridLayout, QLabel,
    QLineEdit, QMessageBox, QSpinBox, QWidget,
)

from ..app_context import AppContext
from ..core import money
from ..core.i18n import tr
from ..core.packs import fmt_packs
from ..core.session import current_session
from ..ui.toast import show_toast
from ..ui.widgets import number_rows
from .entry_common import fill_cart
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
        cart_h=276, cart_row_h=38, cart_header_h=30, cart_num_w=34,
        # Qty(count) · Unit · Amount · Line total · ✕  (count + unit are now
        # per-row, so the POS cart carries one more column than the shared base)
        cart_cols=(110, 150, 160, 180, 50),
        discount_w=170, reset_w=120, save_size=(210, 46))
    SCOPE = "PosContent"
    EXTRA_QSS = _POS_SCALE_QSS
    TITLE = "Sale"
    # The count and Piece/Carton selector live in the cart rows (QTY_COL, UNIT_COL),
    # so the POS cart carries one more column than the shared base.
    CART_COLS = ["Product", "Qty", "Unit", "Amount", "Line total", ""]
    QTY_COL = 1
    UNIT_COL = 2
    HINT = ("Type a product and its price, then Add (or scan a barcode). Set the "
            "quantity and Piece/Carton in the item's row in the list below; "
            "scanning the same item again adds one more in that row's unit. Enter "
            "on an empty Product box (or Ctrl+Enter) completes the sale. Select a "
            "cart row and press Delete to remove it.")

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

        # Quantity and Piece/Carton are set per cart row, not in the entry form:
        # hide those form controls (they stay alive at qty=1/piece so the shared
        # add-line logic keeps working) and drop Qty from the Enter focus chain, so
        # the flow is Product -> Amount -> Add.
        self._qty_label.setVisible(False)
        self.qty.setVisible(False)
        self.unit.setVisible(False)
        self._chain = [w for w in self._chain if w is not self.qty]
        for i, w in enumerate(self._chain):
            w.setProperty("_chain_idx", i)

    def _take_product(self, p: dict) -> None:
        """Product chosen: fill price/hints and go straight to Amount (the entry
        form has no Qty box — count is set in the cart row)."""
        self._apply_unit_price(p)
        self._update_unit_hint()
        self._update_stock_hint()
        self._focus(self.price)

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
        keyboard) and add it to the cart.

        In a free-text field (Product/Amount/Customer/Description/Discount) normal
        typing is left alone — a scan into the Product box is handled by its own
        Enter handler (see _advance). A cart row's COUNT box is special: we let the
        digits through so a count can be typed, but we also buffer them, and if the
        burst resolves to a real barcode on Enter we treat it as a scan and undo
        what it typed — so a scan is never recorded as a quantity."""
        if QApplication.activeModalWidget() is not None:
            return False
        fw = QApplication.focusWidget()
        in_count = self._is_count_editor(fw)
        if not in_count and (fw is self.prod
                             or isinstance(fw, (QAbstractSpinBox, QLineEdit))):
            return False
        key = event.key()
        if key in (Qt.Key_Return, Qt.Key_Enter):
            code = self._scan_buf.strip()
            self._scan_buf = ""
            if not code:
                return False
            if in_count:
                # a barcode burst landed in a count box -> it's a scan, not a count
                if self.controller.find_by_barcode(code) is not None:
                    self._reset_count_editor(fw)
                    self._handle_scan(code)
                    return True
                return False      # a genuinely typed count -> let the box commit it
            self._handle_scan(code)
            return True
        text = event.text()
        if text and text.isprintable() and not text.isspace():
            now = time.monotonic()
            if now - self._scan_last > 0.5:   # long pause => new code
                self._scan_buf = ""
            self._scan_buf += text
            self._scan_last = now
            # In a count box let the digits also reach the spin box (so a count can
            # be typed); elsewhere swallow them so they don't hit buttons/shortcuts.
            return not in_count
        return False

    @staticmethod
    def _count_spinbox(w):
        """The cart-row count spin box owning widget `w` (its inner line edit), or
        None."""
        for _ in range(3):
            if w is None:
                return None
            if w.property("_pos_count"):
                return w
            w = w.parent()
        return None

    def _is_count_editor(self, w) -> bool:
        return self._count_spinbox(w) is not None

    def _reset_count_editor(self, w) -> None:
        """Throw away whatever a scan typed into a count box, restoring the row's
        stored count."""
        sb = self._count_spinbox(w)
        if sb is None:
            return
        row = sb.property("_pos_row")
        if row is not None and 0 <= row < len(self._cart):
            sb.blockSignals(True)
            sb.setValue(self._line_count(self._cart[row]))
            sb.blockSignals(False)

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
        """A barcode scan adds ONE of the product to the cart. If the product is
        already in the cart, that row's count goes up by one IN ITS OWN UNIT (one
        more piece, or one more carton). Otherwise a new piece line is started.
        With more than one line for the same product, the first is bumped."""
        for ln in self._cart:
            if ln["product_id"] == p["id"]:
                self._bump_line(ln, 1)
                self._cart_changed()
                self._say(tr("Scanned: ")
                          + f"{p['name']}  ({fmt_packs(ln['qty'], ln['upc'])})")
                return
        self._append_line(p, 1, int(p.get("sale_price_minor") or 0), 0, "piece")
        self._say(tr("Scanned: ") + p["name"])

    # -- per-row Piece/Carton + cart rendering ------------------------
    @staticmethod
    def _line_count(ln: dict) -> int:
        """Count shown to the cashier for a line: cartons for a carton line,
        pieces for a piece line."""
        if ln["unit"] == "carton" and ln["upc"] > 1:
            return max(1, ln["qty"] // ln["upc"])
        return ln["qty"]

    def _display_unit_price_minor(self, ln: dict) -> int:
        """Price of ONE display unit: per piece, or the exact per-carton price
        recovered from the stored line (qty * piece - discount == count * carton)."""
        if ln["unit"] == "carton" and ln["upc"] > 1:
            return self._line_minor(ln) // self._line_count(ln)
        return ln["up_minor"]

    def _set_line_count(self, ln: dict, count: int) -> None:
        """Set a line's count (display units, never below 1), keeping its per-unit
        price. A carton line's piece price and rounding discount are recomputed so
        the line total stays exact."""
        count = max(1, int(count))
        if ln["unit"] == "carton" and ln["upc"] > 1:
            carton_minor = self._display_unit_price_minor(ln)
            qty, up, disc = money.split_carton_price(carton_minor, ln["upc"], count)
            ln.update(qty=qty, up_minor=up, disc_minor=disc)
        else:
            ln["qty"] = count

    def _bump_line(self, ln: dict, delta: int) -> None:
        self._set_line_count(ln, self._line_count(ln) + delta)

    def _reprice_line(self, ln: dict, unit: str) -> None:
        """Switch a line between piece and carton, keeping the count AND the price.
        The per-piece price is preserved (a piece line's typed/catalogue price
        becomes per-carton = piece x units-per-carton, and back), so switching unit
        never silently loses a price the cashier entered."""
        piece = ln["up_minor"]          # per-piece price, carried across the switch
        count = self._line_count(ln)
        if unit == "carton" and ln["upc"] > 1:
            qty, up, disc = money.split_carton_price(piece * ln["upc"], ln["upc"], count)
            ln.update(qty=qty, up_minor=up, disc_minor=disc, unit="carton")
        else:
            ln.update(qty=count, up_minor=piece, disc_minor=0, unit="piece")

    def _render_cart(self) -> None:
        # Drop the previous render's row widgets first. Qt does not delete cell
        # widgets when the row count shrinks (nor when setCellWidget replaces one),
        # it just re-parents them to the viewport, so without this they pile up at
        # (0,0) and stray widgets show in the first cells. Delete them explicitly.
        for r in range(self.cart.rowCount()):
            for col in (self.QTY_COL, self.UNIT_COL):
                old = self.cart.cellWidget(r, col)
                if old is not None:
                    self.cart.setCellWidget(r, col, None)
                    old.deleteLater()
        fill_cart(self.cart, [
            [ln["name"], "", "",
             self.controller.fmt(self._display_unit_price_minor(ln)),
             self.controller.fmt(self._line_minor(ln))] for ln in self._cart])
        number_rows(self.cart, 1)
        self._install_row_widgets()

    def _install_row_widgets(self) -> None:
        """Put an editable count box and a Piece/Carton selector in each cart row.
        A product with no carton size (units_per_carton < 2) is locked to Piece."""
        for r, ln in enumerate(self._cart):
            count = QSpinBox()
            count.setRange(1, 1_000_000)
            count.setButtonSymbols(QAbstractSpinBox.NoButtons)
            count.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            count.setProperty("_pos_count", True)   # so a scan here isn't a quantity
            count.setProperty("_pos_row", r)
            count.setValue(self._line_count(ln))
            # commit on focus-out / Enter, not on every keystroke, so a scan burst
            # typed into the box never mutates the line before we can veto it
            count.editingFinished.connect(partial(self._count_committed, r))
            le = count.lineEdit()
            if le is not None:
                le.returnPressed.connect(self.prod.setFocus)
            self.cart.setCellWidget(r, self.QTY_COL, count)

            combo = QComboBox()
            combo.addItem(tr("Piece"), "piece")
            combo.addItem(tr("Carton"), "carton")
            combo.setCurrentIndex(1 if ln["unit"] == "carton" else 0)
            if ln["upc"] <= 1:
                item = combo.model().item(1)
                if item is not None:
                    item.setEnabled(False)
            # connect AFTER setCurrentIndex so building the row fires no change
            combo.currentIndexChanged.connect(partial(self._row_unit_changed, r))
            self.cart.setCellWidget(r, self.UNIT_COL, combo)

    def _count_committed(self, row: int) -> None:
        if not 0 <= row < len(self._cart):
            return
        sb = self.cart.cellWidget(row, self.QTY_COL)
        if sb is None:
            return
        new = sb.value()
        if new == self._line_count(self._cart[row]):
            return                       # no change (also the scan-veto path)
        self._set_line_count(self._cart[row], new)
        QTimer.singleShot(0, self._cart_changed)

    def _row_unit_changed(self, row: int, _idx: int) -> None:
        if not 0 <= row < len(self._cart):
            return
        combo = self.cart.cellWidget(row, self.UNIT_COL)
        unit = combo.currentData() if combo is not None else "piece"
        if unit == self._cart[row]["unit"]:
            return
        self._reprice_line(self._cart[row], unit)
        # re-render (which replaces these widgets) only AFTER this signal returns,
        # so the widget we're inside the signal of is never deleted mid-call.
        QTimer.singleShot(0, self._cart_changed)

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
