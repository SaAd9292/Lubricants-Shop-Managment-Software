"""The bill-entry form behind BOTH sale screens: the live POS and the Past-Date
Sale. They are meant to look and work the same, so the form, the cart, the carton
and price maths, and the keyboard flow live here once. A subclass supplies only
what differs: its sizes, its extra header rows, scanning, and how a bill is saved.

Keyboard flow: Enter walks down the fields; Enter on Amount adds the line and goes
back to Product; Enter on an empty Product box (or Ctrl+Enter) saves the bill;
Delete removes the selected cart row.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QAbstractSpinBox, QComboBox, QDoubleSpinBox, QGridLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPushButton, QScrollArea, QSpinBox,
    QVBoxLayout, QWidget,
)

from ..app_context import AppContext
from ..controllers.sale_controller import SaleController
from ..core import money
from ..core.i18n import tr
from ..core.logging_config import get_logger
from ..core.packs import fmt_packs
from ..ui.native_style import native_qss
from ..ui.widgets import DataTable, enable_tabular_figures, number_rows
from .entry_common import (
    ALL_ROWS, ProductEntryMixin, fill_cart, load_type_ahead, type_ahead,
    units_per_carton,
)

log = get_logger(__name__)

# Default cart columns. A subclass may override CART_COLS (see POSView, which adds
# a per-row Piece/Carton selector column); everything downstream reads
# self.CART_COLS so the extra column flows through without further changes.
_DEFAULT_CART_COLS = ["Product", "Qty", "Amount", "Line total", ""]

# (display label, stored payment_method value) — cash-only shop.
PAYMENT_METHODS = [
    ("Cash", "Cash"),
    ("Credit / Udhaar", "Debt"),
]


@dataclass(frozen=True)
class EntryMetrics:
    """Every size on the form, in pixels."""
    content_w: int          # the whole centred block
    label_w: int            # left label columns
    left_w: int             # Payment dropdown
    row_h: int              # every input / button
    hint_h: int             # small muted hint line under a field
    paid_method_w: int
    product_min_w: int
    qty_w: int
    unit_w: int
    amount_label_w: int
    price_w: int
    add_w: int
    cart_h: int
    cart_row_h: int
    cart_header_h: int
    cart_num_w: int                         # row-number column
    cart_cols: tuple[int, ...]              # widths of every column after Product
    discount_w: int
    reset_w: int
    save_size: tuple[int, int]


class SaleEntryBase(ProductEntryMixin, QWidget):
    # -- what a subclass sets -----------------------------------------
    METRICS: EntryMetrics
    SCOPE: str                  # object name that scopes the native stylesheet
    TITLE: str
    HINT: str
    EXTRA_QSS = ""
    KEEP_UNIT = False           # keep Piece/Carton as chosen after adding a line
    CART_COLS = _DEFAULT_CART_COLS   # subclasses may add columns (e.g. a unit col)

    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self.controller = SaleController(ctx)
        # cart line: {product_id, name, qty(pieces), up_minor(per piece), upc,
        #             disc_minor(carton rounding), unit, stock}
        self._cart: list[dict] = []
        self._name_index: dict[str, dict] = {}
        self._cust_index: dict[str, dict] = {}     # name.lower -> {id, name, phone}
        self._header_fields: list[QWidget] = []    # focus-chain fields before Payment
        self._build_ui()
        self._refresh_products()
        self._refresh_customers()

    def _add_header_rows(self, form: QGridLayout,
                         lbl: Callable[[str], QLabel]) -> int:
        """Add rows above Payment (and fill _header_fields). Returns the number of
        grid rows used."""
        return 0

    def _first_field(self) -> QWidget:
        """Where the cursor starts, and returns to on Reset."""
        return self.prod

    def _install_key_filters(self) -> None:
        """Make the form's key presses reach eventFilter."""

    def _save(self) -> None:
        raise NotImplementedError

    def showEvent(self, e) -> None:  # noqa: N802
        # Row visibility set before the first show doesn't stick, so re-apply the
        # Paid-now visibility now.
        super().showEvent(e)
        self._on_method_changed()

    # -- ui -----------------------------------------------------------
    def _build_ui(self) -> None:
        # A traditional native Windows accounting form (flat grey workspace, square
        # inputs, a plain fixed-height grid), NOT the modern card look used
        # elsewhere. The stylesheet is scoped to this view's content widget
        # (#SCOPE), so it overrides the app theme here and nowhere else.
        m = self.METRICS
        page = QVBoxLayout(self)
        page.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)

        content = QWidget()
        content.setObjectName(self.SCOPE)
        content.setAttribute(Qt.WA_StyledBackground, True)
        content.setStyleSheet(native_qss(self.SCOPE) + self.EXTRA_QSS)
        scroll.setWidget(content)
        page.addWidget(scroll)

        # ONE fixed-width block, centred in the window (a little above centre
        # vertically) so it stays balanced without stretching the controls.
        outer = QVBoxLayout(content)
        outer.setContentsMargins(24, 28, 24, 24)
        outer.setSpacing(0)
        hrow = QHBoxLayout()
        hrow.setContentsMargins(0, 0, 0, 0)
        col = QWidget()
        col.setFixedWidth(m.content_w)
        hrow.addStretch(1)
        hrow.addWidget(col)
        hrow.addStretch(1)
        outer.addStretch(1)
        outer.addLayout(hrow)
        outer.addStretch(2)

        root = QVBoxLayout(col)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        title = QLabel(tr(self.TITLE))
        title.setObjectName("PageTitle")
        root.addWidget(title)
        hint = QLabel(tr(self.HINT))
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        root.addWidget(hint)

        # Grid (label | field | label | field):
        #   [screen's own header rows, e.g. Date]
        #   Payment     | Customer   (+ balance line under Customer)
        #   Paid now    (credit only)
        #   Description
        #   Product · Qty [unit] · Amount · Add item   (+ stock / carton hints)
        # Everything is TOP-aligned with labels the height of a field, so fields
        # line up even where a cell carries a small hint line underneath.
        form = QGridLayout()
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(10)
        form.setColumnMinimumWidth(0, m.label_w)
        form.setColumnMinimumWidth(2, m.label_w)
        form.setColumnStretch(3, 1)
        top = Qt.AlignTop

        def lbl(text: str) -> QLabel:
            w = QLabel(text)
            w.setFixedHeight(m.row_h)
            w.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            return w

        def sub_hint() -> QLabel:
            w = QLabel("")
            w.setObjectName("Muted")
            w.setFixedHeight(m.hint_h)      # reserved so the layout never jumps
            return w

        row = self._add_header_rows(form, lbl)

        # Payment method (Cash / Credit-Udhaar)
        self.method = QComboBox()
        for label, value in PAYMENT_METHODS:
            self.method.addItem(tr(label), value)
        self.method.currentIndexChanged.connect(self._on_method_changed)
        self.method.setFixedSize(m.left_w, m.row_h)
        form.addWidget(lbl(tr("Payment")), row, 0, top)
        form.addWidget(self.method, row, 1, top)

        # Customer (type-ahead over saved customers; required only for credit)
        self.cust_name = QLineEdit()
        self.cust_name.setFixedHeight(m.row_h)
        self.cust_name.setPlaceholderText(tr("Walk-in — type to find a saved customer"))
        self._cust_suggest = type_ahead(self, self.cust_name, self._on_cust_pick)
        self.cust_balance = sub_hint()
        cust_wrap = QWidget()
        _cw = QVBoxLayout(cust_wrap)
        _cw.setContentsMargins(0, 0, 0, 0)
        _cw.setSpacing(2)
        _cw.addWidget(self.cust_name)
        _cw.addWidget(self.cust_balance)
        self.cust_name.textChanged.connect(self._update_cust_balance)
        form.addWidget(lbl(tr("Customer")), row, 2, top)
        form.addWidget(cust_wrap, row, 3, top)

        # Partial payment: for a credit (udhaar) bill, how much is paid at the
        # counter now. The rest goes on the customer's tab. Only shown for credit.
        sym, _ = self.controller.currency()
        self.paid_now = QDoubleSpinBox()
        self.paid_now.setMaximum(1_000_000_000)
        self.paid_now.setDecimals(2)
        self.paid_now.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.paid_now.setPrefix(f"{sym} ")
        self.paid_now.setFixedSize(m.left_w - 130, m.row_h)
        self.paid_method = QComboBox()
        self.paid_method.addItem("Cash", "Cash")     # cash-only shop
        self.paid_method.setFixedSize(m.paid_method_w, m.row_h)
        _paid_wrap = QWidget()
        _pr = QHBoxLayout(_paid_wrap)
        _pr.setContentsMargins(0, 0, 0, 0)
        _pr.setSpacing(8)
        _pr.addWidget(self.paid_now)
        _pr.addWidget(self.paid_method)
        _pr.addStretch(1)
        self._paid_label = lbl(tr("Paid now"))
        self._paid_wrap = _paid_wrap
        form.addWidget(self._paid_label, row + 1, 0, top)
        form.addWidget(_paid_wrap, row + 1, 1, 1, 3, top)

        # Description / note (optional; searchable in Sales History)
        self.notes = QLineEdit()
        self.notes.setPlaceholderText(tr("Paper/bill number or note (optional)"))
        self.notes.setFixedHeight(m.row_h)
        form.addWidget(lbl(tr("Description")), row + 2, 0, top)
        form.addWidget(self.notes, row + 2, 1, 1, 3, top)

        # Item line: Product · Qty · Piece/Carton · Amount · Add item, all on ONE
        # row. Carton multiplies by the product's units-per-carton; price stays
        # per piece; stock is always pieces. The POS Product box also
        # catches scans.
        self.prod = QLineEdit()
        self.prod.setFixedHeight(m.row_h)
        self.prod.setMinimumWidth(m.product_min_w)
        self.prod.setPlaceholderText(tr("Type product name…"))
        self._suggest = type_ahead(self, self.prod, self._on_pick)

        self.qty = QSpinBox()
        self.qty.setRange(1, 1_000_000)
        self.qty.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.qty.setFixedSize(m.qty_w, m.row_h)
        self.qty.setObjectName("NoBtn")
        self.unit = QComboBox()
        self.unit.addItem(tr("Piece"), "piece")
        self.unit.addItem(tr("Carton"), "carton")
        self.unit.setFixedSize(m.unit_w, m.row_h)
        self.unit.currentIndexChanged.connect(self._on_unit_changed)

        self.price = QDoubleSpinBox()
        self.price.setRange(0, 100_000_000)
        self.price.setDecimals(2)
        self.price.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.price.setPrefix(f"{sym} ")
        self.price.setFixedSize(m.price_w, m.row_h)
        add_btn = QPushButton(tr("Add item"))
        add_btn.clicked.connect(self._add_line)
        add_btn.setFixedSize(m.add_w, m.row_h)
        self._amount_label = QLabel(tr("Amount (each)"))
        self._amount_label.setFixedSize(m.amount_label_w, m.row_h)
        self._amount_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        item_row = QHBoxLayout()
        item_row.setContentsMargins(0, 0, 0, 0)
        item_row.setSpacing(8)
        item_row.addWidget(self.prod, 1)
        item_row.addSpacing(8)
        _qty_lbl = QLabel(tr("Qty"))
        _qty_lbl.setFixedHeight(m.row_h)
        self._qty_label = _qty_lbl      # kept so a subclass can hide the entry Qty
        item_row.addWidget(_qty_lbl)
        item_row.addWidget(self.qty)
        item_row.addWidget(self.unit)
        item_row.addWidget(self._amount_label)
        item_row.addWidget(self.price)
        item_row.addWidget(add_btn)

        self.stock_hint = sub_hint()
        self.unit_hint = sub_hint()
        hints_row = QHBoxLayout()
        hints_row.setContentsMargins(0, 0, 0, 0)
        hints_row.setSpacing(8)
        hints_row.addWidget(self.stock_hint, 1)
        hints_row.addWidget(self.unit_hint)
        # keep the carton hint under Qty/unit
        hints_row.addSpacing(m.amount_label_w + m.price_w + m.add_w + 3 * 8)

        item_wrap = QWidget()
        _iw = QVBoxLayout(item_wrap)
        _iw.setContentsMargins(0, 0, 0, 0)
        _iw.setSpacing(2)
        _iw.addLayout(item_row)
        _iw.addLayout(hints_row)
        form.addWidget(lbl(tr("Product")), row + 3, 0, top)
        form.addWidget(item_wrap, row + 3, 1, 1, 3, top)
        root.addLayout(form)

        # inline status line (scan/add feedback, non-blocking)
        self.flash = QLabel("")
        self.flash.setWordWrap(True)

        # Traditional fixed-height product grid (read-only; row numbers; red ✕).
        self.cart = DataTable(0, len(self.CART_COLS))
        self.cart.placeholder = ""               # no empty-state illustration
        self.cart.setHorizontalHeaderLabels([tr(c) for c in self.CART_COLS])
        self.cart.setAlternatingRowColors(False)
        self.cart.setShowGrid(True)
        vh = self.cart.verticalHeader()
        vh.setVisible(True)                       # row numbers (1, 2, …)
        vh.setDefaultSectionSize(m.cart_row_h)
        vh.setSectionResizeMode(QHeaderView.Fixed)
        vh.setFixedWidth(m.cart_num_w)
        hh = self.cart.horizontalHeader()
        hh.setFixedHeight(m.cart_header_h)
        hh.setSectionResizeMode(0, QHeaderView.Stretch)   # Product takes the width
        self.cart.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.cart.setSelectionMode(QAbstractItemView.SingleSelection)
        self.cart.setEditTriggers(QAbstractItemView.NoEditTriggers)
        for _c, _w in enumerate(m.cart_cols, start=1):
            self.cart.setColumnWidth(_c, _w)
        self.cart.setFixedSize(m.content_w, m.cart_h)
        self.cart.cellClicked.connect(self._on_cell)
        enable_tabular_figures(self.cart)
        root.addWidget(self.cart)

        root.addWidget(self.flash)

        # Footer: status · Total · Discount · Reset · Save bill (Ctrl+Enter).
        footer = QWidget()
        footer.setFixedWidth(m.content_w)
        actions = QHBoxLayout(footer)
        actions.setContentsMargins(0, 10, 0, 0)
        actions.addStretch(1)
        self.lbl_total = QLabel("")
        self.lbl_total.setObjectName("PageTitle")
        enable_tabular_figures(self.lbl_total)
        actions.addWidget(self.lbl_total)
        actions.addSpacing(22)
        actions.addWidget(QLabel(tr("Discount:")))
        self.discount = QDoubleSpinBox()
        self.discount.setRange(0, 100_000_000)
        self.discount.setDecimals(2)
        self.discount.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.discount.setPrefix(f"{sym} ")
        self.discount.setFixedSize(m.discount_w, m.row_h)
        self.discount.valueChanged.connect(self._update_totals)
        actions.addWidget(self.discount)
        actions.addSpacing(22)
        self.reset_btn = QPushButton(tr("Reset"))
        self.reset_btn.setObjectName("Secondary")
        self.reset_btn.setFixedSize(m.reset_w, m.row_h)
        self.reset_btn.clicked.connect(self._reset)
        actions.addWidget(self.reset_btn)
        actions.addSpacing(10)
        self.save_btn = QPushButton(tr("Save bill (Ctrl+Enter)"))
        self.save_btn.setFixedSize(*m.save_size)
        self.save_btn.clicked.connect(self._save)
        actions.addWidget(self.save_btn)
        root.addWidget(footer)

        root.addStretch(1)

        QShortcut(QKeySequence("Ctrl+Return"), self, activated=self._save)
        QShortcut(QKeySequence("Ctrl+Enter"), self, activated=self._save)
        # F3 — quick price update without leaving this screen
        QShortcut(QKeySequence("F3"), self, activated=self._open_quick_price)

        # Enter-to-advance focus chain (no mouse). Description sits between
        # Customer and Product so Enter doesn't skip it.
        self._chain = [*self._header_fields, self.method, self.cust_name, self.notes,
                       self.prod, self.qty, self.price]
        for i, w in enumerate(self._chain):
            w.setProperty("_chain_idx", i)

        # A clean keyboard path OUT of the item row into the footer. Enter on a
        # focused button fires it (this isn't a QDialog); see eventFilter.
        add_btn.setFocusPolicy(Qt.NoFocus)          # Enter-on-Amount already adds
        self.setTabOrder(self.price, self.cart)
        self.setTabOrder(self.cart, self.discount)
        self.setTabOrder(self.discount, self.reset_btn)
        self.setTabOrder(self.reset_btn, self.save_btn)
        dle = self.discount.lineEdit()
        if dle is not None:
            dle.returnPressed.connect(self.save_btn.setFocus)

        self._install_key_filters()
        self._on_method_changed()
        self._update_totals()
        self._first_field().setFocus()

    def _open_quick_price(self) -> None:
        from .quick_price_dialog import QuickPriceDialog
        QuickPriceDialog(self.ctx, self).exec()
        self._refresh_products()      # pick up any price just changed

    # -- keyboard flow ------------------------------------------------
    def eventFilter(self, obj, event):  # noqa: N802 (Qt signature)
        if event.type() == QEvent.KeyPress:
            key = event.key()
            # Delete / Backspace on a selected cart row removes that line (no mouse)
            if obj is self.cart and key in (Qt.Key_Delete, Qt.Key_Backspace):
                row = self.cart.currentRow()
                if 0 <= row < len(self._cart):
                    self._remove_line(row)
                    if self._cart:
                        self.cart.selectRow(min(row, len(self._cart) - 1))
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter):
                # Enter on a focused button clicks it (this isn't a QDialog).
                if obj in (self.reset_btn, self.save_btn):
                    obj.click()
                    return True
                # resolve the owning chain field from the widget's dynamic tag,
                # falling back to its parent (for a spin box's inner editor)
                idx = obj.property("_chain_idx") if obj is not None else None
                if idx is None and obj is not None and obj.parent() is not None:
                    idx = obj.parent().property("_chain_idx")
                if idx is not None:
                    self._advance(self._chain[idx])
                    return True
        return super().eventFilter(obj, event)

    def _advance(self, field: QWidget) -> None:
        if field is self.price:
            self._add_line()
            return
        if field is self.prod:
            if not self.prod.text().strip():
                self._save()               # empty product = done adding -> save
                return
            p = self._current_product()
            if p is None:
                self._say(tr("Pick a product from the list first."), error=True)
                return
            self._take_product(p)
            return
        i = self._chain.index(field)
        if i + 1 < len(self._chain):
            self._focus(self._chain[i + 1])

    @staticmethod
    def _focus(widget: QWidget) -> None:
        widget.setFocus()
        le_getter = getattr(widget, "lineEdit", None)
        le = le_getter() if callable(le_getter) else None
        if le is not None:
            le.selectAll()
        elif hasattr(widget, "selectAll"):
            widget.selectAll()

    # -- header helpers -----------------------------------------------
    def _on_method_changed(self) -> None:
        credit = self.method.currentData() == "Debt"
        self.cust_name.setPlaceholderText(
            tr("Customer name (required)") if credit else tr("Walk-in"))
        self._paid_label.setVisible(credit)
        self._paid_wrap.setVisible(credit)
        if not credit:
            self.paid_now.setValue(0)

    def _refresh_customers(self) -> None:
        """(Re)build the type-ahead index of saved customer names."""
        self._cust_index = load_type_ahead(
            self._cust_suggest, self.controller.search_customers("", ALL_ROWS))

    def _on_cust_pick(self, text: str) -> None:
        """A saved customer was chosen from the type-ahead -> take it and move on
        to Description (not Product, so the paper/bill number isn't skipped)."""
        c = self._cust_index.get((text or "").strip().lower())
        if c:
            self.cust_name.setText(c["name"])
            self._focus(self.notes)

    def _resolve_customer_id(self) -> int | None:
        """Match the typed name to a saved customer (exact, case-insensitive)."""
        c = self._cust_index.get(self.cust_name.text().strip().lower())
        return c["id"] if c else None

    def _update_cust_balance(self) -> None:
        """Show the matched customer's current balance under the Customer field.
        Cleared for a walk-in / unmatched name. Positive means the customer owes
        us (red); negative means they are in credit."""
        text, style = "", ""
        cid = self._resolve_customer_id()
        if cid is not None:
            try:
                bal = self.controller.customer_balance_owed(cid)
            except Exception:  # pragma: no cover - never block the form on this
                log.exception("Could not read the balance of customer id=%s", cid)
            else:
                if bal > 0:
                    text = tr("Owes: {amt}").format(amt=self.controller.fmt(bal))
                    style = "color:#dc2626; font-weight:700;"
                elif bal < 0:
                    text = tr("In credit: {amt}").format(amt=self.controller.fmt(-bal))
                else:
                    text = tr("Settled — owes nothing")
        self.cust_balance.setText(text)
        self.cust_balance.setStyleSheet(style)

    def _reload(self) -> None:
        """Nav hook: keep product + customer lists fresh without wiping a bill."""
        self._refresh_products()
        self._refresh_customers()

    # -- product entry ------------------------------------------------
    def _on_pick(self, text: str) -> None:
        p = self._name_index.get((text or "").strip().lower())
        if p:
            self._take_product(p)

    def _take_product(self, p: dict) -> None:
        """A product is chosen: fill in its price and hints, go to Qty."""
        self._apply_unit_price(p)          # price per piece OR per carton
        self._update_unit_hint()
        self._update_stock_hint()
        self._focus(self.qty)

    def _on_unit_changed(self) -> None:
        """Keep the Amount field in step with the Piece/Carton choice: switching
        to Carton shows the price PER CARTON, switching back shows per piece."""
        self._update_unit_hint()
        self._apply_unit_price()

    def _apply_unit_price(self, p: dict | None = None) -> None:
        """Set the Amount field to the selected product's price for the CURRENT
        unit: per piece, or per carton (piece price × units-per-carton). Also
        relabels the field so it's clear what the number means."""
        p = p or self._current_product()
        carton = self._is_carton()
        self._amount_label.setText(
            tr("Amount (per carton)") if carton else tr("Amount (each)"))
        if not p:
            return
        piece = (p.get("sale_price_minor") or 0) / self._mu()
        self.price.setValue(piece * units_per_carton(p) if carton else piece)

    def _update_stock_hint(self) -> None:
        """Show how many pieces of the chosen product are on hand (red if none/
        negative, amber at/below the minimum level, muted otherwise)."""
        p = self._current_product()
        if not p:
            self.stock_hint.setText("")
            return
        qty = int(p.get("stock_qty") or 0)
        minlvl = int(p.get("min_stock_level") or 0)
        if qty <= 0:
            color = "#dc2626"
        elif minlvl > 0 and qty <= minlvl:
            color = "#b45309"
        else:
            color = "#16a34a"
        self.stock_hint.setText(tr("In stock:") + f" {qty} " + tr("pcs"))
        self.stock_hint.setStyleSheet(f"color:{color}; font-weight:700;")

    def _mu(self) -> int:
        _, mu = self.controller.currency()
        return mu or 100

    # -- cart ---------------------------------------------------------
    def _add_line(self) -> None:
        p = self._current_product()
        if p is None:
            self._say(tr("Pick a product from the list first."), error=True)
            self.prod.setFocus()
            return
        carton = self._is_carton()
        typed_minor = money.to_minor(self.price.value(), self._mu())
        if carton:
            # Amount holds the price PER CARTON; the line total stays exactly that
            pieces, up_minor, disc_minor = money.split_carton_price(
                typed_minor, units_per_carton(p), int(self.qty.value()))
        else:
            pieces, up_minor, disc_minor = self._pieces(), typed_minor, 0
        self._append_line(p, pieces, up_minor, disc_minor,
                          "carton" if carton else "piece")
        self._clear_item_row()
        self.prod.setFocus()

    def _append_line(self, p: dict, pieces: int, up_minor: int, disc_minor: int,
                     unit: str) -> None:
        self._cart.append({
            "product_id": p["id"], "name": p["name"], "qty": pieces,
            "up_minor": up_minor, "upc": units_per_carton(p),
            "disc_minor": disc_minor, "unit": unit,
            "stock": int(p.get("stock_qty") or 0),
        })
        self._cart_changed()

    def _cart_changed(self) -> None:
        self._render_cart()
        self._update_totals()

    def _remove_line(self, row: int) -> None:
        if 0 <= row < len(self._cart):
            self._cart.pop(row)
            self._cart_changed()

    def _on_cell(self, row: int, col: int) -> None:
        if col == len(self.CART_COLS) - 1:
            self._remove_line(row)

    @staticmethod
    def _line_minor(ln: dict) -> int:
        return ln["qty"] * ln["up_minor"] - ln["disc_minor"]

    def _render_cart(self) -> None:
        fill_cart(self.cart, [
            [ln["name"], fmt_packs(ln["qty"], ln["upc"]),
             self.controller.fmt(ln["up_minor"]),
             self.controller.fmt(self._line_minor(ln))] for ln in self._cart])
        number_rows(self.cart, 1)

    def _subtotal_minor(self) -> int:
        return sum(self._line_minor(ln) for ln in self._cart)

    def _update_totals(self) -> None:
        sub = self._subtotal_minor()
        disc = money.to_minor(self.discount.value(), self._mu())
        total = max(0, sub - disc)
        self.lbl_total.setText(tr("Total:") + "  " + self.controller.fmt(total))

    # -- save / reset -------------------------------------------------
    def _bill_problem(self) -> str | None:
        """Why the bill can't be saved yet (cursor put on the field), or None."""
        if not self._cart:
            return tr("Add at least one product line.")
        if money.to_minor(self.discount.value(), self._mu()) > self._subtotal_minor():
            return tr("Discount cannot exceed the subtotal.")
        if self.method.currentData() == "Debt" and not self.cust_name.text().strip():
            self.cust_name.setFocus()
            return tr("A credit (udhaar) bill needs a customer name.")
        return None

    def _bill_fields(self) -> dict:
        """The arguments both kinds of sale take."""
        method = self.method.currentData()
        return {
            "lines": [{"product_id": ln["product_id"], "qty": ln["qty"],
                       "unit_price": ln["up_minor"] / self._mu(),
                       "discount_minor": ln["disc_minor"]} for ln in self._cart],
            "discount": self.discount.value(),
            "payment_method": method,
            "customer_id": self._resolve_customer_id(),
            "customer_name": self.cust_name.text().strip() or None,
            "notes": self.notes.text() or None,
            "down_payment": self.paid_now.value() if method == "Debt" else 0,
            "down_payment_method": self.paid_method.currentData(),
        }

    def _after_save(self) -> None:
        """Ready for the next bill, with the new stock levels and any customer
        just created. Keeps the payment method (and date)."""
        self._refresh_products()
        self._refresh_customers()
        self._clear_bill()

    def _clear_item_row(self) -> None:
        self.prod.clear()
        self.qty.setValue(1)
        if not self.KEEP_UNIT:
            self.unit.setCurrentIndex(0)
        self.price.setValue(0)
        self.stock_hint.setText("")
        self.unit_hint.setText("")

    def _clear_bill(self) -> None:
        self._cart = []
        self.discount.setValue(0)
        self.paid_now.setValue(0)
        self.cust_name.clear()
        self.notes.clear()
        self._clear_item_row()
        self._cart_changed()

    def _reset(self) -> None:
        """Clear the whole bill and start fresh (keeps the payment method so the
        next bill is fast)."""
        self._clear_bill()
        self.flash.setText("")
        self._first_field().setFocus()

    def _say(self, text: str, *, error: bool = False) -> None:
        self.flash.setText(text)
        self.flash.setStyleSheet(
            "color:#b91c1c; font-weight:600;" if error else
            "color:#15803d; font-weight:600;")
