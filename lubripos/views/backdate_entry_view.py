"""Back-date Entry: a fast, keyboard-driven form for keying old paper bills.

Built for volume and for the keyboard — the operator never needs the mouse.
Pressing Enter walks the focus down the fields in order:

    Day → Month → Year → Payment → Customer → Product → Qty → Amount

Enter on Amount adds the line to the bill and jumps back to Product for the next
item; Enter on an empty Product box saves the whole bill (Ctrl+Enter also saves,
Esc-style Reset clears it). Every bill is recorded on its real date via
SaleController.record_backdated_sale, which decrements stock without blocking on
shortfalls (a short line goes negative until its purchase is keyed) and reports
any short line. Admin-only; only ever mounted inside the Admin Panel.
"""
from __future__ import annotations

from PySide6.QtCore import QDate, QEvent, Qt, QStringListModel
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QAbstractSpinBox, QComboBox, QCompleter, QDoubleSpinBox,
    QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox,
    QPushButton, QScrollArea, QSpinBox, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from ..app_context import AppContext
from ..core import money
from ..core.i18n import tr
from ..core.packs import fmt_packs
from ..controllers.sale_controller import SaleController
from ..ui.native_style import native_qss
from ..ui.toast import show_toast
from ..ui.widgets import DataTable, enable_tabular_figures, number_rows

CART_COLS = ["Product", "Qty", "Amount", "Line total", ""]

# Layout metrics for the Past-Date Sale block (centred in the window).
CONTENT_W = 1040      # width of the whole centred block
LABEL_W = 84          # left label columns
LEFT_W = 380          # Payment dropdown
ROW_H = 28            # every input / button on the form
HINT_H = 16           # small muted hint line under a field

# (display label, stored payment_method value)
PAYMENT_METHODS = [
    ("Cash", "Cash"),
    ("Bank / transfer", "Bank"),
    ("EasyPaisa", "EasyPaisa"),
    ("JazzCash", "JazzCash"),
    ("Credit / Udhaar", "Debt"),
]


class BackdateEntryView(QWidget):
    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self.controller = SaleController(ctx)
        self._cart: list[dict] = []          # {product_id, name, qty, up_minor}
        self._name_index: dict[str, dict] = {}
        self._cust_index: dict[str, dict] = {}    # name.lower -> {id, name, phone}
        self._build_ui()
        self._refresh_products()
        self._refresh_customers()

    # -- ui -----------------------------------------------------------
    def _build_ui(self) -> None:
        # This screen is deliberately NOT the modern card/dashboard look used
        # elsewhere: it reproduces a traditional native Windows accounting form
        # (flat grey workspace, compact square inputs, grey buttons, a plain
        # fixed-height grid). We do that by scoping a stylesheet to THIS view's
        # content container only (prefixed with #BdContent so it outranks the
        # global theme) — it overrides the app theme here and nowhere else.
        page = QVBoxLayout(self)
        page.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)

        content = QWidget()
        content.setObjectName("BdContent")
        content.setAttribute(Qt.WA_StyledBackground, True)
        content.setStyleSheet(native_qss("BdContent"))
        scroll.setWidget(content)
        page.addWidget(scroll)

        # The whole screen is ONE fixed-width block, centred in the window
        # (horizontally, and a little above centre vertically) so it stays
        # balanced at any window size without stretching the controls.
        outer = QVBoxLayout(content)
        outer.setContentsMargins(24, 28, 24, 24)
        outer.setSpacing(0)
        hrow = QHBoxLayout()
        hrow.setContentsMargins(0, 0, 0, 0)
        col = QWidget()
        col.setFixedWidth(CONTENT_W)
        hrow.addStretch(1)
        hrow.addWidget(col)
        hrow.addStretch(1)
        outer.addStretch(1)
        outer.addLayout(hrow)
        outer.addStretch(2)

        root = QVBoxLayout(col)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        title = QLabel(tr("Past-Date Sale"))
        title.setObjectName("PageTitle")
        root.addWidget(title)
        hint = QLabel(tr("Enter moves to the next field. Enter on Amount adds the "
                         "item; Enter on an empty Product box (or Ctrl+Enter) saves "
                         "the bill. Alt+←/→ changes the day. Select a cart row and "
                         "press Delete to remove it."))
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        root.addWidget(hint)

        today = QDate.currentDate()
        # Grid (label | field | label | field):
        #   Date
        #   Payment     | Customer   (+ balance line under Customer)
        #   Paid now    (credit only)
        #   Description
        #   Product · Qty [unit] · Amount · Add item   (+ stock / carton hints)
        # Every label and field is TOP-aligned in its cell with the label the
        # same height as a field, so fields line up even where a cell carries a
        # small hint line underneath.
        form = QGridLayout()
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(10)
        form.setColumnMinimumWidth(0, LABEL_W)
        form.setColumnMinimumWidth(2, LABEL_W)
        form.setColumnStretch(3, 1)
        top = Qt.AlignTop

        def lbl(text: str) -> QLabel:
            w = QLabel(text)
            w.setFixedHeight(ROW_H)
            w.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            return w

        def sub_hint() -> QLabel:
            w = QLabel("")
            w.setObjectName("Muted")
            w.setFixedHeight(HINT_H)      # reserved so the layout never jumps
            return w

        # Date: D / M / Y steppers
        self.d_day = QSpinBox(); self.d_day.setRange(1, 31); self.d_day.setValue(today.day())
        self.d_month = QSpinBox(); self.d_month.setRange(1, 12); self.d_month.setValue(today.month())
        self.d_year = QSpinBox(); self.d_year.setRange(2000, today.year()); self.d_year.setValue(today.year())
        date_row = QHBoxLayout()
        date_row.setContentsMargins(0, 0, 0, 0)
        date_row.setSpacing(8)
        for w, ph, wd in ((self.d_day, "D", 76), (self.d_month, "M", 76), (self.d_year, "Y", 96)):
            w.setPrefix(tr(ph) + " ")
            w.setFixedSize(wd, ROW_H)
            date_row.addWidget(w)
        date_row.addStretch(1)
        date_wrap = QWidget(); date_wrap.setLayout(date_row)
        form.addWidget(lbl(tr("Date")), 0, 0, top)
        form.addWidget(date_wrap, 0, 1, 1, 3, top)

        # Payment method
        self.method = QComboBox()
        for label, value in PAYMENT_METHODS:
            self.method.addItem(tr(label), value)
        self.method.currentIndexChanged.connect(self._on_method_changed)
        self.method.setFixedSize(LEFT_W, ROW_H)
        form.addWidget(lbl(tr("Payment")), 1, 0, top)
        form.addWidget(self.method, 1, 1, top)

        # Customer (type-ahead over saved customers; required only for credit)
        self.cust_name = QLineEdit()
        self.cust_name.setFixedHeight(ROW_H)
        self.cust_name.setPlaceholderText(tr("Walk-in — type to find a saved customer"))
        self._cust_suggest = QCompleter(self)
        self._cust_suggest.setCaseSensitivity(Qt.CaseInsensitive)
        self._cust_suggest.setFilterMode(Qt.MatchContains)
        self._cust_suggest.setCompletionMode(QCompleter.PopupCompletion)
        self._cust_suggest.setMaxVisibleItems(10)
        self.cust_name.setCompleter(self._cust_suggest)
        self._cust_suggest.activated[str].connect(self._on_cust_pick)
        # what the picked customer currently owes, on a line right under the box
        self.cust_balance = sub_hint()
        cust_wrap = QWidget()
        _cw = QVBoxLayout(cust_wrap)
        _cw.setContentsMargins(0, 0, 0, 0)
        _cw.setSpacing(2)
        _cw.addWidget(self.cust_name)
        _cw.addWidget(self.cust_balance)
        # update the outstanding-balance line whenever the typed name changes
        # (covers typing an exact name as well as clearing the field)
        self.cust_name.textChanged.connect(self._update_cust_balance)
        form.addWidget(lbl(tr("Customer")), 1, 2, top)
        form.addWidget(cust_wrap, 1, 3, top)

        # Partial payment: for a credit (udhaar) bill, how much the customer paid
        # at the counter now. The rest goes on their tab. Only shown for credit.
        _sym, _ = self.controller.currency()
        self.paid_now = QDoubleSpinBox()
        self.paid_now.setMaximum(1_000_000_000)
        self.paid_now.setDecimals(2)
        self.paid_now.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.paid_now.setPrefix(f"{_sym} ")
        self.paid_now.setFixedSize(LEFT_W - 130, ROW_H)
        self.paid_method = QComboBox()
        for _m in ("Cash", "Bank", "EasyPaisa", "JazzCash"):
            self.paid_method.addItem(_m, _m)
        self.paid_method.setFixedSize(122, ROW_H)
        _paid_wrap = QWidget()
        _pr = QHBoxLayout(_paid_wrap)
        _pr.setContentsMargins(0, 0, 0, 0)
        _pr.setSpacing(8)
        _pr.addWidget(self.paid_now)
        _pr.addWidget(self.paid_method)
        _pr.addStretch(1)
        self._paid_label = lbl(tr("Paid now"))
        self._paid_wrap = _paid_wrap
        self._form = form
        form.addWidget(self._paid_label, 2, 0, top)
        form.addWidget(_paid_wrap, 2, 1, 1, 3, top)

        # Description / paper bill number (optional; searchable in Sales History)
        self.notes = QLineEdit()
        self.notes.setPlaceholderText(tr("Paper/bill number or note (optional)"))
        self.notes.setFixedHeight(ROW_H)
        form.addWidget(lbl(tr("Description")), 3, 0, top)
        form.addWidget(self.notes, 3, 1, 1, 3, top)

        # Item line: Product · Qty [Piece/Carton] · Amount · Add item, all on ONE
        # row. Carton multiplies by the product's units-per-carton; price stays
        # per piece; stock is always pieces.
        self.prod = QLineEdit()
        self.prod.setFixedHeight(ROW_H)
        self.prod.setMinimumWidth(280)
        self.prod.setPlaceholderText(tr("Type product name…"))
        self._suggest = QCompleter(self)
        self._suggest.setCaseSensitivity(Qt.CaseInsensitive)
        self._suggest.setFilterMode(Qt.MatchContains)
        self._suggest.setCompletionMode(QCompleter.PopupCompletion)
        self._suggest.setMaxVisibleItems(10)
        self.prod.setCompleter(self._suggest)
        self._suggest.activated[str].connect(self._on_pick)

        self.qty = QSpinBox()
        self.qty.setRange(1, 1_000_000)
        self.qty.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.qty.setFixedSize(80, ROW_H)
        self.qty.setObjectName("NoBtn")
        self.unit = QComboBox()
        self.unit.addItem(tr("Piece"), "piece")
        self.unit.addItem(tr("Carton"), "carton")
        self.unit.setFixedSize(96, ROW_H)
        self.unit.currentIndexChanged.connect(self._on_unit_changed)

        sym, _ = self.controller.currency()
        self.price = QDoubleSpinBox()
        self.price.setRange(0, 100_000_000)
        self.price.setDecimals(2)
        self.price.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.price.setPrefix(f"{sym} ")
        self.price.setFixedSize(140, ROW_H)
        add_btn = QPushButton(tr("Add item"))
        add_btn.clicked.connect(self._add_line)
        add_btn.setFixedSize(96, ROW_H)
        self._amount_label = QLabel(tr("Amount (each)"))
        self._amount_label.setFixedSize(124, ROW_H)
        self._amount_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        item_row = QHBoxLayout()
        item_row.setContentsMargins(0, 0, 0, 0)
        item_row.setSpacing(8)
        item_row.addWidget(self.prod, 1)
        item_row.addSpacing(8)
        _qty_lbl = QLabel(tr("Qty"))
        _qty_lbl.setFixedHeight(ROW_H)
        item_row.addWidget(_qty_lbl)
        item_row.addWidget(self.qty)
        item_row.addWidget(self.unit)
        item_row.addWidget(self._amount_label)
        item_row.addWidget(self.price)
        item_row.addWidget(add_btn)

        # hints under the item line: on-hand stock (under Product) and the
        # carton size (under the Piece/Carton selector)
        self.stock_hint = sub_hint()
        self.unit_hint = sub_hint()
        hints_row = QHBoxLayout()
        hints_row.setContentsMargins(0, 0, 0, 0)
        hints_row.setSpacing(8)
        hints_row.addWidget(self.stock_hint, 1)
        hints_row.addWidget(self.unit_hint)
        hints_row.addSpacing(124 + 140 + 96 + 3 * 8)   # keep it under Qty/unit

        item_wrap = QWidget()
        _iw = QVBoxLayout(item_wrap)
        _iw.setContentsMargins(0, 0, 0, 0)
        _iw.setSpacing(2)
        _iw.addLayout(item_row)
        _iw.addLayout(hints_row)
        form.addWidget(lbl(tr("Product")), 4, 0, top)
        form.addWidget(item_wrap, 4, 1, 1, 3, top)
        root.addLayout(form)

        # Traditional fixed-height product grid. No modern empty-state: the grid
        # keeps the same height whether or not it has rows (placeholder off).
        self.cart = DataTable(0, len(CART_COLS))
        self.cart.placeholder = ""               # no empty-state illustration
        self.cart.setHorizontalHeaderLabels([tr(c) for c in CART_COLS])
        self.cart.setAlternatingRowColors(False)
        self.cart.setShowGrid(True)
        vh = self.cart.verticalHeader()
        vh.setVisible(True)                       # row numbers (1, 2, …)
        vh.setDefaultSectionSize(30)              # 30px rows
        vh.setSectionResizeMode(QHeaderView.Fixed)
        vh.setFixedWidth(30)
        hh = self.cart.horizontalHeader()
        hh.setFixedHeight(26)                     # header
        hh.setSectionResizeMode(0, QHeaderView.Stretch)   # Product takes the width
        self.cart.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.cart.setSelectionMode(QAbstractItemView.SingleSelection)
        self.cart.setEditTriggers(QAbstractItemView.NoEditTriggers)
        for _c, _w in ((1, 110), (2, 130), (3, 140), (4, 40)):
            self.cart.setColumnWidth(_c, _w)
        self.cart.setFixedSize(CONTENT_W, 230)    # fixed visual size
        self.cart.cellClicked.connect(self._on_cell)
        self.cart.installEventFilter(self)        # Delete key removes a line
        enable_tabular_figures(self.cart)
        root.addWidget(self.cart)

        # One compact footer: status · Total · Discount (last field, by the
        # total) · Reset · Save.
        self.flash = QLabel("")
        self.flash.setWordWrap(True)
        root.addWidget(self.flash)

        # Footer sits directly under the table and shares the SAME 828px
        # left-aligned column (it does not span the whole window or drop to the
        # bottom at larger sizes). A fixed-width wrapper keeps it in line with the
        # form and grid above.
        footer = QWidget()
        footer.setFixedWidth(CONTENT_W)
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
        self.discount.setFixedSize(130, ROW_H)
        self.discount.valueChanged.connect(self._update_totals)
        actions.addWidget(self.discount)
        actions.addSpacing(22)
        self.reset_btn = QPushButton(tr("Reset"))
        self.reset_btn.setObjectName("Secondary")
        self.reset_btn.setFixedSize(96, ROW_H)
        self.reset_btn.clicked.connect(self._reset)
        actions.addWidget(self.reset_btn)
        actions.addSpacing(10)
        self.save_btn = QPushButton(tr("Save bill (Ctrl+Enter)"))
        self.save_btn.setFixedSize(170, 38)
        self.save_btn.clicked.connect(self._save)
        actions.addWidget(self.save_btn)
        root.addWidget(footer)

        # Push everything up so the compact block stays top-left-anchored and
        # doesn't spread vertically when the window is maximised.
        root.addStretch(1)

        QShortcut(QKeySequence("Ctrl+Return"), self, activated=self._save)
        QShortcut(QKeySequence("Ctrl+Enter"), self, activated=self._save)
        # one-key day change (no re-typing D/M/Y) — Alt+Right = next day, Alt+Left = prev
        QShortcut(QKeySequence("Alt+Right"), self, activated=lambda: self._shift_date(1))
        QShortcut(QKeySequence("Alt+Left"), self, activated=lambda: self._shift_date(-1))
        # F3 — quick price update without leaving this screen
        QShortcut(QKeySequence("F3"), self, activated=self._open_quick_price)

        # Enter-to-advance focus chain (no mouse required). Description sits
        # between Customer and Product so Enter no longer skips it.
        self._chain = [self.d_day, self.d_month, self.d_year, self.method,
                       self.cust_name, self.notes, self.prod, self.qty, self.price]
        for w in self._chain:
            self._install_enter(w)

        # A clean keyboard path OUT of the item row into the footer, and Enter on
        # a focused button/field fires it (this isn't a QDialog, so Qt won't do
        # it for us). Tab: price -> cart -> discount -> Reset -> Save.
        add_btn.setFocusPolicy(Qt.NoFocus)          # Enter-on-Amount already adds
        self.setTabOrder(self.price, self.cart)
        self.setTabOrder(self.cart, self.discount)
        self.setTabOrder(self.discount, self.reset_btn)
        self.setTabOrder(self.reset_btn, self.save_btn)
        self.reset_btn.installEventFilter(self)     # Enter clicks the button
        self.save_btn.installEventFilter(self)
        # Enter in the Discount box moves on to Save (its inner editor eats Enter)
        dle = self.discount.lineEdit()
        if dle is not None:
            dle.returnPressed.connect(self.save_btn.setFocus)

        self._on_method_changed()
        self._update_totals()
        self.d_day.setFocus()

    def _open_quick_price(self) -> None:
        from .quick_price_dialog import QuickPriceDialog
        QuickPriceDialog(self.ctx, self).exec()
        self._refresh_products()      # pick up any price just changed

    # -- keyboard focus chain ----------------------------------------
    def _install_enter(self, field: QWidget) -> None:
        """Route Enter on `field` (and its inner line edit, for spin boxes) to
        _advance, so a single handler drives the whole chain.

        Spin boxes deliver the key press to an INTERNAL QLineEdit, and PySide6
        hands event filters a fresh Python wrapper for that child each time — so
        a dict keyed by the widget never matches. Instead we tag each field with
        a dynamic property (stored on the C++ object, readable from any wrapper)
        and resolve the owning field from obj — or its parent — in eventFilter."""
        idx = self._chain.index(field)
        field.setProperty("_chain_idx", idx)
        field.installEventFilter(self)
        inner = field.findChild(QLineEdit)
        if inner is not None and inner is not field:
            inner.installEventFilter(self)

    def eventFilter(self, obj, event):  # noqa: N802 (Qt signature)
        if event.type() == QEvent.KeyPress:
            key = event.key()
            # Delete / Backspace on a selected cart row removes that line (no mouse)
            if obj is self.cart and key in (Qt.Key_Delete, Qt.Key_Backspace):
                row = self.cart.currentRow()
                if 0 <= row < len(self._cart):
                    self._cart.pop(row)
                    self._render_cart()
                    self._update_totals()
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
            self._apply_unit_price(p)
            self._update_unit_hint()
            self._update_stock_hint()
            self.qty.setFocus()
            self.qty.selectAll()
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

    def showEvent(self, e) -> None:  # noqa: N802
        # QFormLayout.setRowVisible is a no-op before the widget is first shown,
        # so re-apply the Paid-now visibility now that it is.
        super().showEvent(e)
        self._on_method_changed()

    # -- header helpers ----------------------------------------------
    def _on_method_changed(self) -> None:
        credit = self.method.currentData() == "Debt"
        self.cust_name.setPlaceholderText(
            tr("Customer name (required)") if credit else tr("Walk-in"))
        # 'Paid now' (partial payment) only makes sense for a credit (udhaar)
        # bill. In the grid layout its row collapses when both cells are hidden.
        self._paid_label.setVisible(credit)
        self._paid_wrap.setVisible(credit)
        if not credit:
            self.paid_now.setValue(0)

    def _bill_date(self) -> str | None:
        """Build 'YYYY-MM-DD' from the D/M/Y steppers, or None if the day is not
        valid for that month/year (e.g. 31 Feb) or the date is in the future."""
        d = QDate(self.d_year.value(), self.d_month.value(), self.d_day.value())
        if not d.isValid() or d > QDate.currentDate():
            return None
        return d.toString("yyyy-MM-dd")

    def _shift_date(self, days: int) -> None:
        """Bump the date by whole days (Alt+Left/Right), so moving to the next
        day is one keystroke instead of re-typing D/M/Y. Clamps to a valid date
        and never goes into the future."""
        d = QDate(self.d_year.value(), self.d_month.value(), self.d_day.value())
        if not d.isValid():
            d = QDate.currentDate()
        d = d.addDays(days)
        today = QDate.currentDate()
        if d > today:
            d = today
        if d.year() < 2000:
            return
        for w in (self.d_day, self.d_month, self.d_year):
            w.blockSignals(True)
        self.d_year.setValue(d.year())
        self.d_month.setValue(d.month())
        self.d_day.setValue(d.day())
        for w in (self.d_day, self.d_month, self.d_year):
            w.blockSignals(False)
        self._say(tr("Date: ") + d.toString("dd MMM yyyy"))

    # -- product lookup ----------------------------------------------
    def _refresh_products(self) -> None:
        """(Re)build the type-ahead index of product names."""
        try:
            rows = self.controller.search_products("", None, 100000)
        except TypeError:
            rows = self.controller.search_products("")
        self._name_index = {}
        names: list[str] = []
        for p in rows:
            key = (p["name"] or "").lower()
            if key and key not in self._name_index:
                self._name_index[key] = p
                names.append(p["name"])
        self._suggest.setModel(QStringListModel(names, self._suggest))

    def _refresh_customers(self) -> None:
        """(Re)build the type-ahead index of saved customer names."""
        try:
            rows = self.controller.search_customers("", 100000)
        except TypeError:
            rows = self.controller.search_customers("")
        self._cust_index = {}
        names: list[str] = []
        for c in rows:
            key = (c["name"] or "").lower()
            if key and key not in self._cust_index:
                self._cust_index[key] = c
                names.append(c["name"])
        self._cust_suggest.setModel(QStringListModel(names, self._cust_suggest))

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
        """Show the matched customer's current outstanding balance under the
        Customer field. Cleared for a walk-in / unmatched name. Positive means
        the customer owes us; negative means they are in credit."""
        cid = self._resolve_customer_id()
        if cid is None:
            self.cust_balance.setText("")
            self.cust_balance.setStyleSheet("")
            return
        try:
            bal = self.controller.customer_balance_owed(cid)
        except Exception:  # pragma: no cover - never block the form on this
            self.cust_balance.setText("")
            self.cust_balance.setStyleSheet("")
            return
        if bal > 0:
            self.cust_balance.setText(tr("Owes: {amt}").format(
                amt=self.controller.fmt(bal)))
            # an outstanding (owed) balance is shown in red to draw attention
            self.cust_balance.setStyleSheet("color:#dc2626; font-weight:700;")
        elif bal < 0:
            self.cust_balance.setText(tr("In credit: {amt}").format(
                amt=self.controller.fmt(-bal)))
            self.cust_balance.setStyleSheet("")
        else:
            self.cust_balance.setText(tr("Settled — owes nothing"))
            self.cust_balance.setStyleSheet("")

    def _reload(self) -> None:
        """Nav hook: keep product + customer lists fresh without wiping a bill."""
        self._refresh_products()
        self._refresh_customers()

    def _current_product(self) -> dict | None:
        return self._name_index.get(self.prod.text().strip().lower())

    def _on_pick(self, text: str) -> None:
        p = self._name_index.get((text or "").strip().lower())
        if p:
            self._apply_unit_price(p)      # price per piece OR per carton
            self._update_unit_hint()
            self._update_stock_hint()
            self.qty.setFocus()
            self.qty.selectAll()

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
        carton = self.unit.currentData() == "carton"
        self._amount_label.setText(
            tr("Amount (per carton)") if carton else tr("Amount (each)"))
        if not p:
            return
        upc = max(1, int(p.get("units_per_carton") or 1))
        piece = (p.get("sale_price_minor") or 0) / self._mu()
        self.price.setValue(piece * upc if carton else piece)

    def _update_unit_hint(self) -> None:
        """Show the carton size (pieces per carton) of the selected product next
        to the unit selector, so the operator knows what a carton means."""
        p = self._current_product()
        upc = int((p or {}).get("units_per_carton") or 1)
        if upc > 1:
            self.unit_hint.setText(tr("1 carton = ") + f"{upc} " + tr("pcs"))
        elif self.unit.currentData() == "carton":
            self.unit_hint.setText(tr("(not sold in cartons)"))
        else:
            self.unit_hint.setText("")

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
        mu = self._mu()
        upc = max(1, int(p.get("units_per_carton") or 1))
        entered = int(self.qty.value())
        carton = self.unit.currentData() == "carton"
        pieces = entered * upc if carton else entered
        # Carton: qty is cartons -> pieces, and the Amount field holds the price
        # PER CARTON. Stock + line totals stay piece-based, so we store a per-piece
        # price — but a carton price rarely divides evenly (e.g. 39,500 / 24). To
        # keep the LINE TOTAL exactly what was typed per carton, round the per-piece
        # price UP and record the few-paisa remainder as a per-line discount, so
        #   pieces*up_minor - disc == cartons*carton_price   exactly.
        if carton:
            carton_minor = money.to_minor(self.price.value(), mu)
            up_minor = -(-carton_minor // upc)          # ceil division
            disc_minor = pieces * up_minor - entered * carton_minor
        else:
            up_minor = money.to_minor(self.price.value(), mu)
            disc_minor = 0
        self._cart.append({
            "product_id": p["id"], "name": p["name"],
            "qty": pieces, "up_minor": up_minor, "upc": upc,
            "disc_minor": disc_minor,
        })
        self._render_cart()
        self._update_totals()
        # reset the item fields, cursor back on Product for the next item
        self.prod.clear()
        self.stock_hint.setText("")
        self.qty.setValue(1)
        self.price.setValue(0)
        self.prod.setFocus()

    def _render_cart(self) -> None:
        self.cart.setRowCount(len(self._cart))
        number_rows(self.cart, 1)
        for r, ln in enumerate(self._cart):
            line_minor = ln["qty"] * ln["up_minor"] - ln.get("disc_minor", 0)
            cells = [
                ln["name"], fmt_packs(ln["qty"], ln.get("upc", 1)),
                self.controller.fmt(ln["up_minor"]),
                self.controller.fmt(line_minor), "✕",
            ]
            for c, val in enumerate(cells):
                item = QTableWidgetItem(val)
                if c in (1, 2, 3):
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if c == 4:
                    item.setTextAlignment(Qt.AlignCenter)
                    item.setForeground(Qt.red)
                self.cart.setItem(r, c, item)

    def _on_cell(self, row: int, col: int) -> None:
        if col == len(CART_COLS) - 1 and 0 <= row < len(self._cart):
            self._cart.pop(row)
            self._render_cart()
            self._update_totals()

    def _subtotal_minor(self) -> int:
        return sum(ln["qty"] * ln["up_minor"] - ln.get("disc_minor", 0)
                   for ln in self._cart)

    def _update_totals(self) -> None:
        sub = self._subtotal_minor()
        disc = money.to_minor(self.discount.value(), self._mu())
        total = max(0, sub - disc)
        self.lbl_total.setText(tr("Total:") + "  " + self.controller.fmt(total))

    # -- save / reset -------------------------------------------------
    def _reset(self) -> None:
        """Clear the whole bill and start fresh (keeps the date + payment so the
        next bill is fast); cursor back to the Day field."""
        self._cart = []
        self.discount.setValue(0)
        self.paid_now.setValue(0)
        self.cust_name.clear()
        self.notes.clear()
        self.prod.clear()
        self.qty.setValue(1)
        self.price.setValue(0)
        self._render_cart()
        self._update_totals()
        self.flash.setText("")
        self.d_day.setFocus()

    def _save(self) -> None:
        if not self._cart:
            self._say(tr("Add at least one product line."), error=True)
            return
        disc = self.discount.value()
        if money.to_minor(disc, self._mu()) > self._subtotal_minor():
            self._say(tr("Discount cannot exceed the subtotal."), error=True)
            return
        sale_date = self._bill_date()
        if sale_date is None:
            self._say(tr("That date is not valid (check the day/month, and it "
                         "cannot be in the future)."), error=True)
            self.d_day.setFocus()
            return
        method = self.method.currentData()
        customer = self.cust_name.text().strip() or None
        if method == "Debt" and not customer:
            self._say(tr("A credit (udhaar) bill needs a customer name."),
                      error=True)
            self.cust_name.setFocus()
            return
        customer_id = self._resolve_customer_id()
        lines = [{"product_id": ln["product_id"], "qty": ln["qty"],
                  "unit_price": ln["up_minor"] / self._mu(),
                  "discount_minor": ln.get("disc_minor", 0)} for ln in self._cart]
        paid_now = self.paid_now.value() if method == "Debt" else 0
        ok, msg, summary = self.controller.record_backdated_sale(
            lines=lines, sale_date=sale_date, discount=disc,
            payment_method=method, customer_id=customer_id,
            customer_name=customer, notes=self.notes.text() or None,
            down_payment=paid_now,
            down_payment_method=self.paid_method.currentData())
        if not ok:
            QMessageBox.warning(self, tr("Bill not saved"), msg)
            return
        inv = summary.get("invoice_no", "")
        total_txt = self.controller.fmt(summary.get("grand_total_minor", 0))
        short = summary.get("short_lines") or []
        note = ""
        if short:
            note = "  " + tr("Stock went negative for: ") + ", ".join(short) + \
                   " " + tr("(it nets back up when that purchase is entered).")
        self._say(tr("Saved bill ") + f"{inv} · {sale_date} · {total_txt}" + note)
        show_toast(self, tr("Saved") + f"  ·  {inv}  ·  {total_txt}")
        self._refresh_customers()   # a newly-created credit customer is now pickable
        # keep the date + payment for the next bill; clear the rest, back to Product
        self._cart = []
        self.discount.setValue(0)
        self.paid_now.setValue(0)
        self.cust_name.clear()
        self.notes.clear()
        self._render_cart()
        self._update_totals()
        self.prod.clear()
        self.qty.setValue(1)
        self.price.setValue(0)
        self.notes.setFocus()       # next bill starts at Description

    def _say(self, text: str, *, error: bool = False) -> None:
        self.flash.setText(text)
        self.flash.setStyleSheet(
            "color:#b91c1c; font-weight:600;" if error else
            "color:#15803d; font-weight:600;")
