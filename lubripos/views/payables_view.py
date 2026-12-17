"""Supplier Payables page: how much the shop owes each supplier, with a
"Record payment" action and a per-supplier ledger (purchases + payments).

Reads are visible to anyone who can open the screen; recording a payment is
admin-only and enforced by the controller (the button is also hidden for
non-admins).
"""
from __future__ import annotations

import os
import tempfile
from datetime import datetime

from PySide6.QtCore import Qt, QEvent, QTimer, QDate, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QAbstractSpinBox, QCheckBox, QComboBox, QDateEdit,
    QDialog, QDoubleSpinBox, QFormLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from ..app_context import AppContext
from ..reports.report_exporter import to_pdf
from ..core.session import current_session
from ..controllers.payable_controller import PayableController
from ..ui.widgets import DataTable

_METHODS = ["Cash", "Bank", "EasyPaisa", "JazzCash"]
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
            dlg = RecordPaymentDialog(self, name, bal / mu,
                                      init_date=last_date, init_method=last_method)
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
            bal = bal - int(round(data["amount"] * mu))

    def _open_ledger(self) -> None:
        sel = self._selected()
        if not sel:
            return
        LedgerDialog(self, self.controller, sel[0]).exec()


class RecordPaymentDialog(QDialog):
    def __init__(self, parent, supplier_name: str, balance_dec: float,
                 init_date: QDate | None = None, init_method: str | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Record payment — {supplier_name}")
        self.setMinimumWidth(360)
        form = QFormLayout(self)

        self.amount = QDoubleSpinBox()
        self.amount.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.amount.setDecimals(2)
        self.amount.setMaximum(1_000_000_000)
        self.amount.setValue(max(0.0, round(balance_dec, 2)))
        form.addRow("Amount", self.amount)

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
        self.resize(720, 560)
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

        root.addWidget(QLabel("Purchases"))
        self.ptbl = DataTable(0, 5)
        self.ptbl.placeholder = "No purchases in this period."
        self.ptbl.setHorizontalHeaderLabels(
            ["Date", "Invoice", "Total", "Paid at purchase", "On credit"])
        self.ptbl.verticalHeader().setVisible(False)
        self.ptbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.ptbl.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.ptbl.doubleClicked.connect(self._open_purchase)
        root.addWidget(self.ptbl, 1)

        root.addWidget(QLabel("Payments"))
        self.mtbl = DataTable(0, 4)
        self.mtbl.placeholder = "No payments in this period."
        self.mtbl.setHorizontalHeaderLabels(["Date", "Amount", "Method", "Notes"])
        self.mtbl.verticalHeader().setVisible(False)
        self.mtbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.mtbl.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.mtbl.doubleClicked.connect(self._open_payment)
        root.addWidget(self.mtbl, 1)

        self.rlbl = QLabel("Returns to supplier (debit notes)")
        root.addWidget(self.rlbl)
        self.rtbl = DataTable(0, 3)
        self.rtbl.placeholder = "No returns in this period."
        self.rtbl.setHorizontalHeaderLabels(["Date", "Amount", "Note"])
        self.rtbl.verticalHeader().setVisible(False)
        self.rtbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.rtbl.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.rtbl.doubleClicked.connect(self._open_return)
        root.addWidget(self.rtbl, 1)

        foot = QHBoxLayout()
        self.print_btn = QPushButton("Print / PDF")
        self.print_btn.setObjectName("Secondary")
        self.print_btn.setToolTip("Print this supplier ledger (purchases, payments "
                                  "and returns) as a PDF")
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
        """Build the printable supplier-ledger report from the current (filtered)
        data: a purchases section, a payments section and a returns section, plus
        a summary — the shape the shared PDF exporter already renders."""
        d = self._data or {}
        name = (d.get("supplier") or {}).get("name", "")
        df = None if self.all_cb.isChecked() else self.d_from.date().toString("yyyy-MM-dd")
        dt = None if self.all_cb.isChecked() else self.d_to.date().toString("yyyy-MM-dd")
        scope = "all time" if df is None else f"{df} to {dt}"
        purch = [{"date": p["date"], "invoice": p["invoice"], "total": p["total"],
                  "paid_at": p["paid_at"], "credit": p["credit"]}
                 for p in d.get("purchases", [])]
        pays = [{"date": p["date"], "amount": p["amount"], "method": p["method"],
                 "notes": p.get("notes") or ""} for p in d.get("payments", [])]
        rets = [{"date": r["date"], "amount": r["amount"],
                 "notes": r.get("notes") or ""} for r in d.get("returns", [])]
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
            "subtitle": scope, "orientation": "portrait", "layout": "sections",
            "sections": [
                {"name": "Purchases",
                 "columns": [_col("date", "Date"), _col("invoice", "Invoice"),
                             _col("total", "Total", "right", True),
                             _col("paid_at", "Paid at purchase", "right", True),
                             _col("credit", "On credit", "right", True)],
                 "rows": purch, "total_label": "Total purchased",
                 "total": d.get("purchased", 0)},
                {"name": "Payments",
                 "columns": [_col("date", "Date"), _col("amount", "Amount", "right", True),
                             _col("method", "Method"), _col("notes", "Notes")],
                 "rows": pays, "total_label": "Total paid", "total": d.get("paid", 0)},
                {"name": "Returns to supplier (debit notes)",
                 "columns": [_col("date", "Date"), _col("amount", "Amount", "right", True),
                             _col("notes", "Note")],
                 "rows": rets, "total_label": "Total returned",
                 "total": d.get("returned", 0)},
            ],
            "summary": summary,
        }

    def _print(self) -> None:
        if not self._data:
            return
        try:
            company = self.controller.ctx.company.get_company()
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = to_pdf(self._report(), company, os.path.join(
                tempfile.gettempdir(), f"supplier_ledger_{stamp}.pdf"))
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        except Exception as exc:
            QMessageBox.warning(self, "Print failed", str(exc))

    # --- row drill-down: open the full purchase / payment / return -------
    def _open_purchase(self, index) -> None:
        """Double-click a purchase row → open its full detail (items, totals)."""
        rows = (self._data or {}).get("purchases", [])
        row = index.row()
        if not (0 <= row < len(rows)):
            return
        pid = rows[row].get("id")
        if pid is None:
            return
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

    def _open_payment(self, index) -> None:
        """Double-click a payment row → show its detail. A supplier payment is a
        single amount/method/note (no line items), so a summary is the full
        record."""
        rows = (self._data or {}).get("payments", [])
        row = index.row()
        if not (0 <= row < len(rows)):
            return
        p = rows[row]
        fmt = self.controller.fmt
        QMessageBox.information(
            self, "Payment detail",
            f"Date: {(p.get('date') or '')[:16]}\n"
            f"Amount: {fmt(p.get('amount') or 0)}\n"
            f"Method: {p.get('method') or '—'}\n"
            f"Notes: {p.get('notes') or '—'}")

    def _open_return(self, index) -> None:
        """Double-click a return row → open its full detail (items returned)."""
        rows = (self._data or {}).get("returns", [])
        row = index.row()
        if not (0 <= row < len(rows)):
            return
        rid = rows[row].get("id")
        if rid is None:
            return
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

        purchases = data["purchases"]
        self.ptbl.setRowCount(len(purchases))
        for r, p in enumerate(purchases):
            self.ptbl.setItem(r, 0, QTableWidgetItem(p["date"]))
            self.ptbl.setItem(r, 1, QTableWidgetItem(p["invoice"]))
            self.ptbl.setItem(r, 2, _money_item(fmt(p["total"])))
            self.ptbl.setItem(r, 3, _money_item(fmt(p["paid_at"])))
            self.ptbl.setItem(r, 4, _money_item(fmt(p["credit"])))

        payments = data["payments"]
        self.mtbl.setRowCount(len(payments))
        for r, p in enumerate(payments):
            self.mtbl.setItem(r, 0, QTableWidgetItem(p["date"]))
            self.mtbl.setItem(r, 1, _money_item(fmt(p["amount"])))
            self.mtbl.setItem(r, 2, QTableWidgetItem(p["method"]))
            self.mtbl.setItem(r, 3, QTableWidgetItem(p["notes"]))

        returns = data.get("returns", [])
        self.rtbl.setRowCount(len(returns))
        for r, rr in enumerate(returns):
            self.rtbl.setItem(r, 0, QTableWidgetItem(rr["date"]))
            self.rtbl.setItem(r, 1, _money_item(fmt(rr["amount"])))
            self.rtbl.setItem(r, 2, QTableWidgetItem(rr.get("notes", "")))
