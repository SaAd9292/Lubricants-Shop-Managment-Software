"""Supplier Payables page: how much the shop owes each supplier, with a
"Record payment" action and a per-supplier ledger (one combined statement).

Reads are visible to anyone who can open the screen; recording a payment is
admin-only and enforced by the controller (the button is also hidden for
non-admins).
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QEvent, QTimer, QDate
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QAbstractSpinBox, QCheckBox, QComboBox, QDateEdit,
    QDialog, QDoubleSpinBox, QFormLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from ..app_context import AppContext
from ..core.session import current_session
from ..controllers.payable_controller import PayableController
from ..ui.widgets import DataTable, resize_within_screen
from .list_common import export_report, open_as_pdf
from .supplier_adjust_dialog import SupplierAdjustDialog
from ..core import money

# Supplier payments come out of the single cash till. Bank/EasyPaisa/JazzCash
# removed as options (cash-only shop).
_METHODS = ["Cash"]
# label, key, right-aligned?
COLUMNS = [("Supplier", "name", False), ("Phone", "phone", False),
           ("Purchased", "purchased", True), ("Paid", "paid", True),
           ("Balance owed", "balance", True), ("", None, False)]


def _money_item(text: str) -> QTableWidgetItem:
    it = QTableWidgetItem(text)
    it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
    return it


def _col(key: str, label: str, align: str = "left", money: bool = False) -> dict:
    """A column spec for the shared report exporter."""
    c = {"key": key, "label": label}
    if align == "right":
        c["align"] = "right"
    if money:
        c["money"] = True
    return c


class PayablesView(QWidget):
    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self.controller = PayableController(ctx)
        self._is_admin = bool(current_session.user and current_session.user.role == "admin")
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(200)
        self._debounce.timeout.connect(self._reload)
        self._build_ui()
        self._reload()

    def _open_payments(self) -> None:
        from .supplier_payments_dialog import SupplierPaymentsDialog
        SupplierPaymentsDialog(self.ctx, self).exec()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 28, 28, 28)
        root.setSpacing(14)

        header = QHBoxLayout()
        title = QLabel("Supplier Payables")
        title.setObjectName("PageTitle")
        header.addWidget(title)
        header.addStretch(1)
        self.total_lbl = QLabel("")
        self.total_lbl.setObjectName("PageTitle")
        header.addWidget(self.total_lbl)
        root.addLayout(header)

        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search supplier…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda: self._debounce.start())
        self.f_outstanding = QCheckBox("Only outstanding")
        self.f_outstanding.setChecked(True)
        self.f_outstanding.stateChanged.connect(self._reload)
        filters.addWidget(self.search, 1)
        filters.addWidget(self.f_outstanding)
        payments_btn = QPushButton("Payment history")
        payments_btn.setObjectName("Secondary")
        payments_btn.setToolTip("List and print all payments made to suppliers")
        payments_btn.clicked.connect(self._open_payments)
        filters.addWidget(payments_btn)
        detail_btn = QPushButton("Detailed ledger")
        detail_btn.setObjectName("Secondary")
        detail_btn.setToolTip("Itemised statement for the selected supplier: "
                              "every purchase broken into its products")
        detail_btn.clicked.connect(self._open_purchase_ledger)
        filters.addWidget(detail_btn)
        if self._is_admin:
            adjust_btn = QPushButton("Adjust balance")
            adjust_btn.setObjectName("Secondary")
            adjust_btn.setToolTip("Manually correct what we owe the selected "
                                  "supplier (does not affect cash or stock)")
            adjust_btn.clicked.connect(self._adjust_balance)
            filters.addWidget(adjust_btn)
        refresh = QPushButton("Refresh")
        refresh.setObjectName("Secondary")
        refresh.clicked.connect(self._reload)
        filters.addWidget(refresh)
        root.addLayout(filters)

        self.table = DataTable(0, len(COLUMNS))
        self.table.placeholder = "No supplier balances to show."
        self.table.setHorizontalHeaderLabels([c[0] for c in COLUMNS])
        self.table.verticalHeader().setVisible(False)
        # rows carry a "Record payment" button; give them height so it isn't clipped
        self.table.verticalHeader().setDefaultSectionSize(44)
        # fixed-height rows: never let the last row stretch to fill empty space
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.table.setWordWrap(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        hh.setSectionResizeMode(5, QHeaderView.Fixed)
        self.table.setColumnWidth(5, 172)
        self.table.doubleClicked.connect(lambda: self._open_ledger())
        root.addWidget(self.table, 1)

        hint = QLabel("Double-click a supplier to see its full ledger "
                      "(purchases and payments).")
        hint.setObjectName("Muted")
        root.addWidget(hint)

    # -- data ---------------------------------------------------------
    def _reload(self) -> None:
        res = self.controller.list(
            search=self.search.text(),
            only_outstanding=self.f_outstanding.isChecked())
        self._populate(res["rows"])
        self.total_lbl.setText(f"Total owed:  {self.controller.fmt(res['total_balance'])}")

    def _populate(self, rows: list[dict]) -> None:
        self.table.setRowCount(len(rows))
        for r, s in enumerate(rows):
            name = QTableWidgetItem(s["name"])
            name.setData(Qt.UserRole, s["id"])
            self.table.setItem(r, 0, name)
            self.table.setItem(r, 1, QTableWidgetItem(s.get("phone") or ""))
            self.table.setItem(r, 2, _money_item(self.controller.fmt(s["purchased"])))
            self.table.setItem(r, 3, _money_item(self.controller.fmt(s["paid"])))
            self.table.setItem(r, 4, _money_item(self.controller.fmt(s["balance"])))
            if self._is_admin:
                btn = QPushButton("Record payment")
                btn.setObjectName("Success")
                btn.setFixedHeight(30)
                btn.setCursor(Qt.PointingHandCursor)
                btn.clicked.connect(lambda _=False, sid=s["id"], nm=s["name"],
                                    bal=s["balance"]: self._record_payment(sid, nm, bal))
                # wrap with margins so the button sits INSIDE the cell (never
                # touching/overflowing the table's right edge)
                wrap = QWidget()
                wl = QHBoxLayout(wrap)
                wl.setContentsMargins(4, 3, 8, 3)
                wl.addWidget(btn)
                self.table.setCellWidget(r, 5, wrap)

    def _selected(self) -> tuple[int, str] | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        it = self.table.item(row, 0)
        return (it.data(Qt.UserRole), it.text()) if it else None

    # -- actions ------------------------------------------------------
    def _record_payment(self, supplier_id: int, name: str, balance: int) -> None:
        _, mu = self.controller.currency()
        # One "Save & add another" button records a payment then re-opens with the
        # REFRESHED balance; the user closes with the window's X when done. The
        # chosen date and method CARRY OVER to the next entry (so a run of same-day
        # payments doesn't reset the date back to today each time).
        bal = balance
        last_date = QDate.currentDate()
        last_method = _METHODS[0]
        while True:
            dlg = RecordPaymentDialog(self, name,
                                      init_date=last_date, init_method=last_method,
                                      balance_text=self.controller.fmt(bal))
            if dlg.exec() != QDialog.Accepted:
                return
            data = dlg.values()
            ok, msg, _ = self.controller.record_payment(
                supplier_id, data["amount"], method=data["method"],
                notes=data["notes"], payment_date=data["date"])
            if not ok:
                QMessageBox.warning(self, "Payment failed", msg)
                return
            self._reload()
            # carry the date + method forward, and start the next round from what
            # is still owed after this payment
            last_date = QDate.fromString(data["date"], "yyyy-MM-dd")
            last_method = data["method"]
            bal = bal - money.to_minor(data["amount"], mu)

    def _open_ledger(self) -> None:
        sel = self._selected()
        if not sel:
            return
        LedgerDialog(self, self.controller, sel[0]).exec()

    def _open_purchase_ledger(self) -> None:
        sel = self._selected()
        if not sel:
            QMessageBox.information(self, "No selection", "Select a supplier first.")
            return
        SupplierPurchaseLedgerDialog(self, self.controller, sel[0]).exec()

    def _adjust_balance(self) -> None:
        sel = self._selected()
        if not sel:
            QMessageBox.information(self, "No selection", "Select a supplier first.")
            return
        supplier_id, name = sel
        # current balance owed, from the row that is selected
        bal = self.controller.ledger(supplier_id)["balance"]
        dlg = SupplierAdjustDialog(self, name, bal, self.controller.fmt)
        if dlg.exec() != QDialog.Accepted:
            return
        data = dlg.values()
        ok, msg, _ = self.controller.adjust_balance(
            supplier_id, data["amount"], reason=data["reason"],
            notes=data["notes"], adjust_date=data["date"])
        if not ok:
            QMessageBox.warning(self, "Adjustment failed", msg)
            return
        self._reload()
        QMessageBox.information(
            self, "Balance adjusted",
            f"{name}'s balance was corrected.\nNew balance owed: "
            f"{self.controller.fmt(self.controller.ledger(supplier_id)['balance'])}")


class RecordPaymentDialog(QDialog):
    def __init__(self, parent, supplier_name: str,
                 init_date: QDate | None = None, init_method: str | None = None,
                 balance_text: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Record payment — {supplier_name}")
        self.setMinimumWidth(360)
        form = QFormLayout(self)

        self.amount = QDoubleSpinBox()
        self.amount.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.amount.setDecimals(2)
        self.amount.setMaximum(1_000_000_000)
        # Start EMPTY so the full balance isn't accidentally recorded. A spin box
        # can't be truly blank, so at its minimum (0) it shows nothing via the
        # special value text; the save guard already rejects a zero amount.
        self.amount.setMinimum(0.0)
        self.amount.setSpecialValueText(" ")
        self.amount.setValue(0.0)
        form.addRow("Amount", self.amount)
        if balance_text:
            due = QLabel(f"Balance owed: {balance_text}")
            due.setStyleSheet("color:#555;")
            form.addRow("", due)

        self.method = QComboBox()
        self.method.addItems(_METHODS)
        if init_method:
            i = self.method.findText(init_method)
            if i >= 0:
                self.method.setCurrentIndex(i)
        form.addRow("Method", self.method)

        self.date = QDateEdit()
        self.date.setCalendarPopup(True)
        self.date.setDisplayFormat("yyyy-MM-dd")
        self.date.setMaximumDate(QDate.currentDate())   # no future-dated payments
        self.date.setDate(init_date if init_date else QDate.currentDate())
        form.addRow("Date", self.date)

        self.notes = QLineEdit()
        self.notes.setPlaceholderText("Optional note (cheque no, reference…)")
        form.addRow("Notes", self.notes)

        # A single commit button. Each click records this payment and the caller
        # re-opens the dialog for the next one; the window's X ends the run.
        bar = QHBoxLayout()
        bar.addStretch(1)
        self.again_btn = QPushButton("Save && add another")
        self.again_btn.setObjectName("Success")
        # NOT a default button, so Enter moves between fields instead of saving
        self.again_btn.setAutoDefault(False)
        self.again_btn.setDefault(False)
        self.again_btn.clicked.connect(self._on_add_another)
        bar.addWidget(self.again_btn)
        form.addRow(bar)

        # Enter walks Amount -> Method -> Date -> Notes, and Enter on Notes saves.
        # Each field is tagged with its chain index so the handler resolves it even
        # when the key arrives on a spin box / date edit's inner editor.
        self._enter_chain = [self.amount, self.method, self.date, self.notes]
        for i, w in enumerate(self._enter_chain):
            w.setProperty("_rp_idx", i)
            w.installEventFilter(self)
            inner = w.findChild(QLineEdit)
            if inner is not None and inner is not w:
                inner.installEventFilter(self)

    def eventFilter(self, obj, event):  # noqa: N802 (Qt signature)
        if event.type() == QEvent.KeyPress and event.key() in (
                Qt.Key_Return, Qt.Key_Enter):
            idx = obj.property("_rp_idx") if obj is not None else None
            if idx is None and obj is not None and obj.parent() is not None:
                idx = obj.parent().property("_rp_idx")
            if idx is not None:
                if idx < len(self._enter_chain) - 1:
                    nxt = self._enter_chain[idx + 1]
                    nxt.setFocus()
                    if hasattr(nxt, "selectAll"):
                        nxt.selectAll()
                else:
                    self._on_add_another()      # Enter on Notes = save
                return True
        return super().eventFilter(obj, event)

    def _on_add_another(self) -> None:
        if self.amount.value() <= 0:
            QMessageBox.information(self, "Amount required",
                                    "Enter a payment amount greater than zero.")
            return
        self.accept()

    def values(self) -> dict:
        return {"amount": self.amount.value(),
                "method": self.method.currentText(),
                "date": self.date.date().toString("yyyy-MM-dd"),
                "notes": self.notes.text().strip()}


class LedgerDialog(QDialog):
    # label, entry key, money?
    _LCOLS = [("Date", "date", False), ("Details", "details", False),
              ("Notes", "notes", False), ("Purchased", "purchased", True),
              ("Paid / Returned", "paid", True), ("Balance owed", "balance", True)]

    def __init__(self, parent, controller: PayableController, supplier_id: int) -> None:
        super().__init__(parent)
        self.controller = controller
        self.supplier_id = supplier_id
        # name for the title (all-time, no filter)
        try:
            name = controller.ledger(supplier_id)["supplier"]["name"]
        except Exception:
            name = ""
        self.setWindowTitle(f"Ledger — {name}")
        # a normal OS window: minimise / maximise / resize
        self.setWindowFlags(Qt.Window | Qt.WindowMinimizeButtonHint
                            | Qt.WindowMaximizeButtonHint | Qt.WindowCloseButtonHint)
        self.setSizeGripEnabled(True)
        self.setMinimumSize(720, 480)
        resize_within_screen(self, 1100, 720)
        root = QVBoxLayout(self)

        # --- date filter bar ---
        bar = QHBoxLayout()
        self.all_cb = QCheckBox("All dates")
        self.all_cb.setChecked(True)
        self.all_cb.stateChanged.connect(self._on_toggle)
        bar.addWidget(self.all_cb)
        bar.addWidget(QLabel("From"))
        self.d_from = QDateEdit()
        self.d_from.setCalendarPopup(True)
        self.d_from.setDisplayFormat("dd MMM yyyy")
        self.d_from.setDate(QDate.currentDate().addMonths(-1))
        self.d_from.setEnabled(False)
        self.d_from.dateChanged.connect(lambda _=None: self._reload())
        bar.addWidget(self.d_from)
        bar.addWidget(QLabel("To"))
        self.d_to = QDateEdit()
        self.d_to.setCalendarPopup(True)
        self.d_to.setDisplayFormat("dd MMM yyyy")
        self.d_to.setDate(QDate.currentDate())
        self.d_to.setEnabled(False)
        self.d_to.dateChanged.connect(lambda _=None: self._reload())
        bar.addWidget(self.d_to)
        bar.addStretch(1)
        root.addLayout(bar)

        self.summary = QLabel("")
        self.summary.setObjectName("PageTitle")
        root.addWidget(self.summary)

        # one combined statement, oldest first, with a running balance owed
        self.tbl = DataTable(0, len(self._LCOLS))
        self.tbl.placeholder = "No transactions in this period."
        self.tbl.setHorizontalHeaderLabels([c[0] for c in self._LCOLS])
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.tbl.setToolTip("Double-click a purchase, payment or return to open it")
        self.tbl.doubleClicked.connect(self._open_entry)
        root.addWidget(self.tbl, 1)

        foot = QHBoxLayout()
        self.print_btn = QPushButton("Print / PDF")
        self.print_btn.setObjectName("Secondary")
        self.print_btn.setToolTip("Print this supplier ledger as a PDF")
        self.print_btn.clicked.connect(self._print)
        foot.addWidget(self.print_btn)
        foot.addStretch(1)
        close = QPushButton("Close")
        close.setObjectName("Secondary")
        close.clicked.connect(self.accept)
        foot.addWidget(close)
        root.addLayout(foot)

        self._data: dict | None = None
        self._reload()

    def _report(self) -> dict:
        """Build the printable supplier ledger from the current (filtered) data:
        the same single chronological statement as the screen, plus a summary."""
        d = self._data or {}
        name = (d.get("supplier") or {}).get("name", "")
        df = None if self.all_cb.isChecked() else self.d_from.date().toString("yyyy-MM-dd")
        dt = None if self.all_cb.isChecked() else self.d_to.date().toString("yyyy-MM-dd")
        scope = "all time" if df is None else f"{df} to {dt}"
        rows = [{k: e.get(k) for k in ("date", "details", "notes", "purchased",
                                        "paid", "balance")}
                for e in d.get("entries", [])]
        summary = [
            {"label": "Opening balance", "value": d.get("opening_balance", 0),
             "money": True},
            {"label": "Purchased", "value": d.get("purchased", 0), "money": True},
            {"label": "Paid", "value": d.get("paid", 0), "money": True}]
        if d.get("returned", 0):
            summary.append({"label": "Returned", "value": d["returned"], "money": True})
        if df is not None:
            summary.append({"label": "Closing balance",
                            "value": d.get("closing_balance", 0), "money": True})
        summary.append({"label": "Balance owed (today)" if df is not None
                        else "Balance owed", "value": d.get("balance", 0),
                        "money": True})
        return {
            "key": "supplier_ledger", "title": f"Supplier Ledger — {name}",
            "subtitle": scope, "orientation": "portrait",
            "columns": [_col(k, lbl, "right" if money else "left", money)
                        for lbl, k, money in self._LCOLS],
            "rows": rows, "summary": summary,
        }

    def _print(self) -> None:
        if not self._data:
            return
        open_as_pdf(self, self._report(), self.controller.ctx.company.get_company(), "supplier_ledger")

    # --- row drill-down: open the full purchase / payment / return -------
    def _open_entry(self, index) -> None:
        rows = (self._data or {}).get("entries", [])
        row = index.row()
        if not (0 <= row < len(rows)):
            return
        e = rows[row]
        if e.get("id") is None:
            return                       # opening-balance row
        if e["kind"] == "purchase":
            self._open_purchase(e["id"])
        elif e["kind"] == "payment":
            pay = next((p for p in (self._data or {}).get("payments", [])
                        if p["id"] == e["id"]), None)
            if pay:
                self._open_payment(pay)
        elif e["kind"] == "return":
            self._open_return(e["id"])

    def _open_purchase(self, pid: int) -> None:
        """Open a purchase's full detail (items, totals)."""
        # Lazy imports: purchases_view imports from this module, so importing it
        # at module load would create a circular import.
        from ..controllers.purchase_controller import PurchaseController
        from .purchases_view import PurchaseDetailDialog
        try:
            data = PurchaseController(self.controller.ctx).get(pid)
        except Exception as exc:
            QMessageBox.warning(self, "Could not open", str(exc))
            return
        PurchaseDetailDialog(data, self.controller.fmt, self.controller.ctx).exec()

    def _open_payment(self, p: dict) -> None:
        """Show a payment's detail. A supplier payment is a single
        amount/method/note (no line items), so a summary is the full record."""
        fmt = self.controller.fmt
        QMessageBox.information(
            self, "Payment detail",
            f"Date: {(p.get('date') or '')[:16]}\n"
            f"Amount: {fmt(p.get('amount') or 0)}\n"
            f"Method: {p.get('method') or '—'}\n"
            f"Notes: {p.get('notes') or '—'}")

    def _open_return(self, rid: int) -> None:
        """Open a return's full detail (items returned)."""
        from ..controllers.purchase_controller import PurchaseController
        fmt = self.controller.fmt
        try:
            d = PurchaseController(self.controller.ctx).get_return(rid)
        except Exception as exc:
            QMessageBox.warning(self, "Could not open", str(exc))
            return
        lines = "\n".join(
            f"  • {it['product_name']}   ×{it['qty']}   @ "
            f"{fmt(it['unit_cost_minor'])}   = {fmt(it['line_total_minor'])}"
            for it in d.get("items", [])) or "  (no line items)"
        QMessageBox.information(
            self, f"Return to {d.get('supplier_name')}",
            f"Date: {(d.get('return_date') or '')[:16]}\n"
            f"Supplier: {d.get('supplier_name')}\n"
            f"Note: {d.get('notes') or '—'}\n\nItems:\n{lines}\n\n"
            f"Total: {fmt(d.get('total_minor') or 0)}")

    def _on_toggle(self) -> None:
        on = not self.all_cb.isChecked()
        self.d_from.setEnabled(on)
        self.d_to.setEnabled(on)
        self._reload()

    def _reload(self) -> None:
        if self.all_cb.isChecked():
            df = dt = None
        else:
            df = self.d_from.date().toString("yyyy-MM-dd")
            dt = self.d_to.date().toString("yyyy-MM-dd")
        data = self.controller.ledger(self.supplier_id, date_from=df, date_to=dt)
        self._data = data
        fmt = self.controller.fmt

        scope = "all time" if df is None else f"{df} → {dt}"
        summ = (f"Opening balance: {fmt(data.get('opening_balance', 0))}    "
                f"Purchased: {fmt(data['purchased'])}    Paid: {fmt(data['paid'])}    ")
        if data.get("returned", 0):
            summ += f"Returned: {fmt(data['returned'])}    "
        if df is not None:
            summ += f"Closing balance: {fmt(data.get('closing_balance', 0))}    "
        summ += (f"({scope})\n"
                 f"Current balance owed: {fmt(data['balance'])}")
        self.summary.setText(summ)

        entries = data.get("entries", [])
        self.tbl.setRowCount(len(entries))
        for r, e in enumerate(entries):
            for c, (_, key, is_money) in enumerate(self._LCOLS):
                val = e.get(key)
                if is_money:
                    self.tbl.setItem(r, c, _money_item("" if val is None else fmt(val)))
                else:
                    self.tbl.setItem(r, c, QTableWidgetItem("" if val is None else str(val)))
        self.tbl.resizeColumnsToContents()
        self.tbl.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)


class SupplierPurchaseLedgerDialog(QDialog):
    """Read-only ITEMISED purchase statement for one supplier: every purchase
    bill broken into its product lines (qty, unit cost, per-line discount, line
    total) with each bill's own discount, tax and total, plus what was paid at
    purchase and what was left on credit.

    The buying-side twin of CustomerSalesLedgerDialog. This is a purchase/stock
    statement, NOT the payables money ledger (LedgerDialog): later payments and
    debit-note returns are not listed here, so nothing is double-counted."""

    COLS = ["Date", "Bill / Product", "Qty", "Unit cost", "Discount", "Line total"]

    def __init__(self, parent, controller: PayableController, supplier_id: int) -> None:
        super().__init__(parent)
        self.controller = controller
        self.supplier_id = supplier_id
        try:
            name = controller.purchase_ledger(supplier_id)["supplier"]["name"]
        except Exception:
            name = ""
        self.setWindowTitle(f"Purchase ledger — {name}")
        self.setWindowFlags(Qt.Window | Qt.WindowMinimizeButtonHint
                            | Qt.WindowMaximizeButtonHint | Qt.WindowCloseButtonHint)
        self.setSizeGripEnabled(True)
        self.setMinimumSize(760, 500)
        resize_within_screen(self, 1150, 740)
        self._build()
        self._refresh()

    def _build(self) -> None:
        root = QVBoxLayout(self)
        self.head = QLabel("")
        self.head.setObjectName("PageTitle")
        root.addWidget(self.head)
        sub = QLabel("Every purchase, itemised. Totals are what was bought, not "
                     "the balance owed — see the plain Ledger for the payable.")
        sub.setObjectName("Muted")
        sub.setWordWrap(True)
        root.addWidget(sub)

        bar = QHBoxLayout()
        self.all_cb = QCheckBox("All dates")
        self.all_cb.setChecked(True)
        self.all_cb.stateChanged.connect(self._on_toggle)
        bar.addWidget(self.all_cb)
        bar.addWidget(QLabel("From"))
        self.d_from = QDateEdit()
        self.d_from.setCalendarPopup(True)
        self.d_from.setDisplayFormat("dd MMM yyyy")
        self.d_from.setDate(QDate.currentDate().addMonths(-1))
        self.d_from.setEnabled(False)
        self.d_from.dateChanged.connect(lambda _=None: self._refresh())
        bar.addWidget(self.d_from)
        bar.addWidget(QLabel("To"))
        self.d_to = QDateEdit()
        self.d_to.setCalendarPopup(True)
        self.d_to.setDisplayFormat("dd MMM yyyy")
        self.d_to.setDate(QDate.currentDate())
        self.d_to.setEnabled(False)
        self.d_to.dateChanged.connect(lambda _=None: self._refresh())
        bar.addWidget(self.d_to)
        bar.addStretch(1)
        root.addLayout(bar)

        self.tbl = DataTable(0, len(self.COLS))
        self.tbl.placeholder = "No purchases in this period."
        self.tbl.setHorizontalHeaderLabels(self.COLS)
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        root.addWidget(self.tbl, 1)

        self.totals_lbl = QLabel("")
        self.totals_lbl.setStyleSheet("font-weight:700;")
        root.addWidget(self.totals_lbl)

        foot = QHBoxLayout()
        print_btn = QPushButton("Print / PDF")
        print_btn.setObjectName("Secondary")
        print_btn.clicked.connect(lambda: self._export("pdf"))
        excel_btn = QPushButton("Export Excel")
        excel_btn.setObjectName("Secondary")
        excel_btn.clicked.connect(lambda: self._export("xlsx"))
        foot.addWidget(print_btn)
        foot.addWidget(excel_btn)
        foot.addStretch(1)
        close = QPushButton("Close")
        close.setObjectName("Secondary")
        close.clicked.connect(self.accept)
        foot.addWidget(close)
        root.addLayout(foot)

    def _range(self) -> tuple[str | None, str | None]:
        if self.all_cb.isChecked():
            return None, None
        return (self.d_from.date().toString("yyyy-MM-dd"),
                self.d_to.date().toString("yyyy-MM-dd"))

    def _on_toggle(self) -> None:
        on = not self.all_cb.isChecked()
        self.d_from.setEnabled(on)
        self.d_to.setEnabled(on)
        self._refresh()

    def _load(self) -> dict:
        df, dt = self._range()
        return self.controller.purchase_ledger(self.supplier_id, date_from=df, date_to=dt)

    @staticmethod
    def _bill_caption(p: dict) -> str:
        inv = p["invoice"] or f"#{p['id']}"
        cap = f"Bill {inv}"
        if p.get("credit"):
            cap += "  ·  on credit"
        elif p.get("paid_at"):
            cap += "  ·  paid"
        if p.get("notes"):
            cap += f"  —  {p['notes']}"
        return cap

    def _refresh(self) -> None:
        data = self._load()
        sup = data["supplier"]
        fmt = self.controller.fmt
        self.head.setText(sup["name"]
                          + (f"   ·   {sup['phone']}" if sup.get("phone") else ""))

        grey = QColor("#f2f2f2")
        head_bg = QColor("#e6e6e6")
        self.tbl.setRowCount(0)
        r = 0

        def _add_row():
            nonlocal r
            self.tbl.insertRow(r)
            r += 1
            return r - 1

        for p in data["purchases"]:
            row = _add_row()
            dcell = QTableWidgetItem(p["date"])
            cap = QTableWidgetItem(self._bill_caption(p))
            f = cap.font(); f.setBold(True); cap.setFont(f); dcell.setFont(f)
            self.tbl.setItem(row, 0, dcell)
            self.tbl.setItem(row, 1, cap)
            for col in (2, 3, 4, 5):
                it = QTableWidgetItem("")
                self.tbl.setItem(row, col, it)
            for col in range(len(self.COLS)):
                self.tbl.item(row, col).setBackground(head_bg)

            for it in p["items"]:
                row = _add_row()
                self.tbl.setItem(row, 0, QTableWidgetItem(""))
                self.tbl.setItem(row, 1, QTableWidgetItem("   " + it["product"]))
                self.tbl.setItem(row, 2, _money_item(str(it["qty"])))
                self.tbl.setItem(row, 3, _money_item(fmt(it["unit_cost"])))
                self.tbl.setItem(row, 4, _money_item(
                    fmt(it["line_discount"]) if it["line_discount"] else ""))
                self.tbl.setItem(row, 5, _money_item(fmt(it["line_total"])))

            row = _add_row()
            label = "Bill total"
            bits = []
            if p.get("bill_discount"):
                bits.append(f"less {fmt(p['bill_discount'])} bill discount")
            if p.get("tax"):
                bits.append(f"plus {fmt(p['tax'])} tax")
            if bits:
                label += "  (" + ", ".join(bits) + ")"
            lab = QTableWidgetItem(label)
            tot = _money_item(fmt(p["total"]))
            f = lab.font(); f.setBold(True); lab.setFont(f); tot.setFont(f)
            self.tbl.setItem(row, 1, lab)
            self.tbl.setItem(row, 5, tot)
            for col in (0, 2, 3, 4):
                self.tbl.setItem(row, col, QTableWidgetItem(""))
            for col in range(len(self.COLS)):
                self.tbl.item(row, col).setBackground(grey)

        # hide the Discount column (index 4) when no line in view has a discount
        has_disc = any(it["line_discount"] for p in data["purchases"] for it in p["items"])
        self.tbl.setColumnHidden(4, not has_disc)
        # size money columns to their widest cell (bold totals clip otherwise),
        # then let the Bill / Product column take the slack.
        self.tbl.resizeColumnsToContents()
        self.tbl.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)

        df, _dt = self._range()
        period = "all dates" if not df else f"{df} to {_dt}"
        self.totals_lbl.setText(
            f"{data['purchase_count']} bills   ·   {data['total_qty']} items   ·   "
            f"Total purchases ({period}):  {fmt(data['total_amount'])}")

    # -- print / export ----------------------------------------------
    def _report(self) -> dict:
        data = self._load()
        sup = data["supplier"]
        df, dt_to = self._range()
        fmt = self.controller.fmt
        # Show the Discount column only when some line has a discount; where shown,
        # a zero line prints blank (not "Rs 0.00"), so it is pre-formatted text.
        has_disc = any(it["line_discount"] for p in data["purchases"] for it in p["items"])
        columns = [
            _col("product", "Product"),
            _col("qty", "Qty", "right"),
            _col("unit_cost", "Unit cost", "right", True),
        ]
        if has_disc:
            columns.append(_col("discount", "Discount", "right"))
        columns.append(_col("line_total", "Line total", "right", True))
        sections = []
        for p in data["purchases"]:
            rows = [{"product": it["product"], "qty": it["qty"],
                     "unit_cost": it["unit_cost"],
                     "discount": fmt(it["line_discount"]) if it["line_discount"] else "",
                     "line_total": it["line_total"]} for it in p["items"]]
            tlabel = "Bill total"
            bits = []
            if p.get("bill_discount"):
                bits.append(f"less {self.controller.fmt(p['bill_discount'])} bill disc")
            if p.get("tax"):
                bits.append(f"plus {self.controller.fmt(p['tax'])} tax")
            if bits:
                tlabel += " (" + ", ".join(bits) + ")"
            sections.append({
                "name": f"{p['date']}  ·  {self._bill_caption(p)}",
                "columns": columns, "rows": rows,
                "total_label": tlabel, "total": p["total"]})
        sub = sup["name"] + (f"  ·  {sup['phone']}" if sup.get("phone") else "")
        if df:
            sub += f"  ·  {df} to {dt_to}"
        summary = [
            {"label": "Bills", "value": data["purchase_count"]},
            {"label": "Items", "value": data["total_qty"]},
            {"label": "Total purchases", "value": data["total_amount"], "money": True},
        ]
        return {
            "key": "supplier_purchase_ledger", "title": "Supplier Purchase Ledger",
            "subtitle": sub, "layout": "sections", "orientation": "portrait",
            "sections": sections, "summary": summary,
        }

    def _export(self, fmt: str) -> None:
        company = self.controller.ctx.company.get_company()
        report = self._report()
        sup = report["subtitle"].split("  ·  ")[0].replace(" ", "_")
        export_report(self, report, company, fmt, f"purchase_ledger_{sup}",
                      "Purchase ledger export failed")
