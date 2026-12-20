"""Cash Recovery — record money recovered against a customer's outstanding
credit (udhaar) balance.

A deliberately simple, dialog-style page: find the customer, see what they owe,
enter the amount recovered and how it came in (Cash / Bank / EasyPaisa /
JazzCash), and record it. A printable receipt is produced for the customer.

This is the same underlying action as the old in-Customers repayment form
(CustomerController.record_payment -> customer_payments), now a first-class
sidebar screen. Cash-method recoveries flow into the running Cash-in-Hand and
the Day-Close report automatically.
"""
from __future__ import annotations

import os
import tempfile
from datetime import datetime

from PySide6.QtCore import Qt, QDate, QEvent, QStringListModel, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QComboBox, QCompleter, QDateEdit, QDialog,
    QDialogButtonBox, QDoubleSpinBox, QFormLayout, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton, QStackedWidget,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..app_context import AppContext
from ..controllers.customer_controller import CustomerController
from ..controllers.payment_account_controller import PaymentAccountController
from ..controllers.transfer_controller import TransferController
from ..core.session import current_session
from ..reports.report_exporter import to_pdf
from ..ui.toast import show_toast

_METHODS = ["Cash", "Bank", "EasyPaisa", "JazzCash"]


class CashRecoveryView(QWidget):
    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self.controller = CustomerController(ctx)
        self.pay_ctl = PaymentAccountController(ctx)
        self.transfer_ctl = TransferController(ctx)
        self._index: dict[str, dict] = {}     # name.lower -> customer row
        self._customer: dict | None = None
        self._build_ui()
        self._refresh_customers()

    # -- ui -----------------------------------------------------------
    def _build_ui(self) -> None:
        # Two pages in one screen: the recovery form, and the history page
        # (opened from "Recovery history", closed with Back) — no pop-up window.
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.stack = QStackedWidget()
        outer.addWidget(self.stack)
        form_page = QWidget()
        self.stack.addWidget(form_page)
        self.history_page: RecoveryHistoryPanel | None = None

        root = QVBoxLayout(form_page)
        root.setContentsMargins(28, 28, 28, 28)

        title_row = QHBoxLayout()
        title = QLabel("Cash Recovery")
        title.setObjectName("PageTitle")
        title_row.addWidget(title)
        title_row.addStretch(1)
        self.transfer_btn = QPushButton("Move money")
        self.transfer_btn.setObjectName("Secondary")
        self.transfer_btn.setToolTip(
            "Move the shop's own money between cash and a bank/wallet account "
            "(e.g. sweep today's JazzCash into cash)")
        self.transfer_btn.clicked.connect(self._open_transfers)
        title_row.addWidget(self.transfer_btn)
        self.history_btn = QPushButton("Recovery history")
        self.history_btn.setObjectName("Secondary")
        self.history_btn.setToolTip("List all recoveries, filter by date, and reverse one")
        self.history_btn.clicked.connect(self._open_history)
        title_row.addWidget(self.history_btn)
        root.addLayout(title_row)

        # centre a dialog-style card
        center = QHBoxLayout()
        center.addStretch(1)
        card = QFrame()
        card.setObjectName("Card")
        card.setFixedWidth(540)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(24, 20, 24, 20)
        cl.setSpacing(12)

        self.sub = QLabel("Record money recovered against a customer's outstanding "
                          "balance (udhaar).")
        self.sub.setObjectName("Muted")
        self.sub.setWordWrap(True)
        cl.addWidget(self.sub)

        # Direction toggle: money IN (recover) vs money OUT (pay the customer back
        # when the shop owes them — their account is in credit).
        mode_row = QHBoxLayout()
        self._mode = "recover"
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        self.recover_btn = QPushButton("Recover (money in)")
        self.recover_btn.setObjectName("Chip"); self.recover_btn.setCheckable(True)
        self.recover_btn.setChecked(True)
        self.payout_btn = QPushButton("Pay out (money out)")
        self.payout_btn.setObjectName("Chip"); self.payout_btn.setCheckable(True)
        self._mode_group.addButton(self.recover_btn)
        self._mode_group.addButton(self.payout_btn)
        self._mode_group.buttonClicked.connect(self._on_mode_changed)
        mode_row.addWidget(self.recover_btn)
        mode_row.addWidget(self.payout_btn)
        mode_row.addStretch(1)
        cl.addLayout(mode_row)

        form = QFormLayout()
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(10)

        # customer type-ahead
        self.cust = QLineEdit()
        self.cust.setPlaceholderText("Type the customer's name…")
        self._suggest = QCompleter(self)
        self._suggest.setCaseSensitivity(Qt.CaseInsensitive)
        self._suggest.setFilterMode(Qt.MatchContains)
        self._suggest.setCompletionMode(QCompleter.PopupCompletion)
        self._suggest.setMaxVisibleItems(10)
        self.cust.setCompleter(self._suggest)
        self._suggest.activated[str].connect(self._on_pick)
        self.cust.editingFinished.connect(self._sync_customer)
        form.addRow("Customer", self.cust)
        cl.addLayout(form)

        # balance owed (updates when a customer is chosen)
        self.balance_lbl = QLabel("Select a customer to see their balance.")
        self.balance_lbl.setStyleSheet("font-size:15px; font-weight:700;")
        cl.addWidget(self.balance_lbl)

        form2 = QFormLayout()
        form2.setHorizontalSpacing(14)
        form2.setVerticalSpacing(10)
        self._acct_label = QLabel("Account")
        self.account = QComboBox()
        form2.addRow(self._acct_label, self.account)

        sym, _ = self.controller.currency()
        self.amount = QDoubleSpinBox()
        self.amount.setMaximum(99_999_999)
        self.amount.setDecimals(2)
        self.amount.setButtonSymbols(QDoubleSpinBox.NoButtons)
        self.amount.setPrefix(f"{sym} ")
        self._amount_label = QLabel("Amount recovered")
        form2.addRow(self._amount_label, self.amount)

        self.date = QDateEdit()
        self.date.setCalendarPopup(True)
        self.date.setDisplayFormat("dd MMM yyyy")
        self.date.setMaximumDate(QDate.currentDate())
        self.date.setDate(QDate.currentDate())
        self.date.setToolTip("Date to record this recovery on (back-date if needed)")
        form2.addRow("Date", self.date)

        self.note = QLineEdit()
        self.note.setPlaceholderText("Optional note")
        form2.addRow("Note", self.note)
        cl.addLayout(form2)

        bar = QHBoxLayout()
        bar.addStretch(1)
        self.record_btn = QPushButton("Record recovery")
        self.record_btn.setObjectName("Success")
        self.record_btn.setMinimumHeight(38)
        self.record_btn.setAutoDefault(False)
        self.record_btn.setDefault(False)       # Enter must not record on its own
        self.record_btn.clicked.connect(self._record)
        bar.addWidget(self.record_btn)
        cl.addLayout(bar)

        center.addWidget(card)
        center.addStretch(1)
        root.addLayout(center)
        root.addStretch(1)

        # Enter walks Customer -> Amount -> Date -> Note, and Enter on Note records.
        # Tagged on the C++ object so it resolves through spin/date inner editors.
        self._enter_chain = [self.cust, self.amount, self.date, self.note]
        for i, w in enumerate(self._enter_chain):
            w.setProperty("_cr_idx", i)
            w.installEventFilter(self)
            inner = w.findChild(QLineEdit)
            if inner is not None and inner is not w:
                inner.installEventFilter(self)

        self._reload_accounts()

    def eventFilter(self, obj, event):  # noqa: N802 (Qt signature)
        if event.type() == QEvent.KeyPress and event.key() in (
                Qt.Key_Return, Qt.Key_Enter):
            idx = obj.property("_cr_idx") if obj is not None else None
            if idx is None and obj is not None and obj.parent() is not None:
                idx = obj.parent().property("_cr_idx")
            if idx is not None:
                if idx == 0:                     # Customer: resolve then advance
                    self._sync_customer()
                if idx < len(self._enter_chain) - 1:
                    nxt = self._enter_chain[idx + 1]
                    nxt.setFocus()
                    if hasattr(nxt, "selectAll"):
                        nxt.selectAll()
                else:
                    self._record()               # Enter on Note = record
                return True
        return super().eventFilter(obj, event)

    # -- nav hook -----------------------------------------------------
    def _reload(self) -> None:
        """Refresh the customer list + the selected customer's balance whenever
        the screen is shown (a new debt sale may have changed it)."""
        self._refresh_customers()
        self._sync_customer()

    # -- customers ----------------------------------------------------
    def _refresh_customers(self) -> None:
        try:
            rows = self.controller.list(search="", limit=100000)["rows"]
        except Exception:
            rows = []
        self._index = {}
        names: list[str] = []
        for c in rows:
            key = (c.get("name") or "").lower()
            if key and key not in self._index:
                self._index[key] = c
                names.append(c["name"])
        self._suggest.setModel(QStringListModel(names, self._suggest))

    def _on_pick(self, text: str) -> None:
        self._sync_customer(text)

    def _sync_customer(self, text: str | None = None) -> None:
        name = (text if text is not None else self.cust.text()).strip().lower()
        c = self._index.get(name)
        self._customer = c
        if not c:
            self.balance_lbl.setText("Select a customer to see their balance.")
            self.balance_lbl.setStyleSheet("font-size:15px; font-weight:700;")
            return
        # pull the freshest balance (the index snapshot can be stale)
        try:
            bal = self.controller.balance_owed(c["id"])
        except Exception:
            bal = int(c.get("balance_owed") or 0)
        c["balance_owed"] = bal
        fmt = self.controller.fmt
        if bal > 0:
            self.balance_lbl.setText(f"Balance owed:  {fmt(bal)}")
            color = "#dc2626"
        elif bal < 0:
            self.balance_lbl.setText(f"In credit (advance):  {fmt(-bal)}")
            color = "#16a34a"
        else:
            self.balance_lbl.setText("Balance owed:  " + fmt(0))
            color = "#16a34a"
        self.balance_lbl.setStyleSheet(
            f"font-size:15px; font-weight:700; color:{color};")

    # -- payment accounts --------------------------------------------
    def _selected_method(self) -> str:
        # Cash Recovery is always recorded as Cash (method buttons removed).
        return "Cash"

    def _reload_accounts(self) -> None:
        m = self._selected_method()
        self.account.clear()
        if m == "Cash":
            self._acct_label.setVisible(False)
            self.account.setVisible(False)
            self.account.addItem("", (None, None))
            return
        self._acct_label.setVisible(True)
        self.account.setVisible(True)
        accts = self.pay_ctl.list(method=m, active_only=True)
        if not accts:
            self.account.addItem("(no accounts — add in Settings)", (None, None))
            self.account.setEnabled(False)
            return
        self.account.setEnabled(True)
        for a in accts:
            label = a["name"] + (f" — {a['account_no']}" if a.get("account_no") else "")
            self.account.addItem(label, (a["id"], a["name"]))

    def _on_mode_changed(self, _btn=None) -> None:
        self._mode = "payout" if self.payout_btn.isChecked() else "recover"
        if self._mode == "payout":
            self.sub.setText("Pay a customer back when the shop owes them "
                             "(their account is in credit / advance).")
            self.record_btn.setText("Pay out")
            self.amount_label_set("Amount to pay")
        else:
            self.sub.setText("Record money recovered against a customer's "
                             "outstanding balance (udhaar).")
            self.record_btn.setText("Record recovery")
            self.amount_label_set("Amount recovered")

    def amount_label_set(self, text: str) -> None:
        if getattr(self, "_amount_label", None) is not None:
            self._amount_label.setText(text)

    # -- record -------------------------------------------------------
    def _record(self) -> None:
        if not current_session.can("recovery"):
            QMessageBox.warning(self, "Not allowed",
                                "You do not have the Cash Recovery privilege.")
            return
        if not self._customer:
            QMessageBox.information(self, "Pick a customer",
                                    "Choose a customer from the list first.")
            self.cust.setFocus()
            return
        amt = self.amount.value()
        if amt <= 0:
            QMessageBox.information(self, "Enter amount",
                                    "Enter an amount greater than zero.")
            return
        method = self._selected_method()
        acct_id, acct_name = self.account.currentData() or (None, None)
        if method != "Cash" and acct_id is None:
            QMessageBox.information(
                self, "Choose an account",
                f"Select which {method} account "
                + ("received the money" if self._mode == "recover" else "paid the money")
                + " (or add one in Settings → Payment Accounts).")
            return

        if self._mode == "payout":
            ok, msg, _pid = self.controller.record_payout(
                self._customer["id"], amt, method=method, account_id=acct_id,
                account_name=acct_name, notes=self.note.text(),
                payout_date=self.date.date().toString("yyyy-MM-dd"))
            if not ok:
                QMessageBox.warning(self, "Could not record payout", msg)
                return
            show_toast(self, "Payout recorded")
            self.amount.setValue(0)
            self.note.clear()
            self.cust.clear()                 # reset for the next entry
            self._refresh_customers()
            self._sync_customer()             # clears balance line (no customer)
            self.cust.setFocus()
            return

        ok, msg, pay_id = self.controller.record_payment(
            self._customer["id"], amt, method=method, account_id=acct_id,
            account_name=acct_name, notes=self.note.text(),
            payment_date=self.date.date().toString("yyyy-MM-dd"))
        if not ok:
            QMessageBox.warning(self, "Could not record recovery", msg)
            return
        show_toast(self, "Recovery recorded")
        self.amount.setValue(0)
        self.note.clear()
        self.cust.clear()                 # reset for the next entry
        self._refresh_customers()
        self._sync_customer()             # clears balance line (no customer)
        self.cust.setFocus()
        # printable receipt for the customer
        rok, rmsg, path = self.controller.payment_receipt(pay_id)
        if rok:
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        else:
            QMessageBox.information(
                self, "Recovery saved",
                "Recovery recorded, but the receipt could not be created:\n" + rmsg)

    # -- history ------------------------------------------------------
    def _open_history(self) -> None:
        """Show recovery history as a page in this screen (Back returns)."""
        if self.history_page is None:
            self.history_page = RecoveryHistoryPanel(self.controller, self.pay_ctl)
            self.history_page.back_requested.connect(self._close_history)
            self.stack.addWidget(self.history_page)
        else:
            self.history_page.refresh()
        self.stack.setCurrentWidget(self.history_page)

    def _close_history(self) -> None:
        self.stack.setCurrentIndex(0)
        # a reversal/edit changes balances — refresh the current customer view
        self._refresh_customers()
        self._sync_customer()

    # -- money transfers ---------------------------------------------
    def _open_transfers(self) -> None:
        dlg = TransferDialog(self.transfer_ctl, self)
        dlg.exec()


class RecoveryHistoryPanel(QWidget):
    """Recovery & payout history as a full page of the Cash Recovery screen:
    recoveries AND payouts (money in / money out) with a From/To filter, an
    edit (recoveries only), a per-selection Reverse for either, and Print."""

    _COLS = ["Date", "Type", "Customer", "Amount", "Method", "Account", "Note"]

    back_requested = Signal()

    def __init__(self, controller: CustomerController, pay_ctl=None,
                 parent=None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.pay_ctl = pay_ctl
        self._rows: list[dict] = []
        self._totals = (0, 0)
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 28, 28, 28)

        title_row = QHBoxLayout()
        self.back_btn = QPushButton("← Back")
        self.back_btn.setObjectName("Secondary")
        self.back_btn.setToolTip("Back to Cash Recovery (Esc)")
        self.back_btn.setShortcut(Qt.Key_Escape)
        self.back_btn.clicked.connect(self.back_requested.emit)
        title_row.addWidget(self.back_btn)
        title = QLabel("Recovery & payout history")
        title.setObjectName("PageTitle")
        title_row.addWidget(title)
        title_row.addStretch(1)
        self.print_btn = QPushButton("Print")
        self.print_btn.setObjectName("Secondary")
        self.print_btn.setToolTip("Print / save this list (the dates shown) as a PDF")
        self.print_btn.clicked.connect(self._print)
        title_row.addWidget(self.print_btn)
        root.addLayout(title_row)

        bar = QHBoxLayout()
        bar.addWidget(QLabel("From"))
        self.d_from = QDateEdit()
        self.d_from.setCalendarPopup(True)
        self.d_from.setDisplayFormat("dd MMM yyyy")
        try:
            lo = self.controller.recoveries_min_date()
        except Exception:
            lo = None
        self.d_from.setDate(QDate.fromString(lo, "yyyy-MM-dd")
                            if lo else QDate.currentDate().addMonths(-1))
        self.d_from.dateChanged.connect(lambda _=None: self._reload())
        bar.addWidget(self.d_from)
        bar.addWidget(QLabel("To"))
        self.d_to = QDateEdit()
        self.d_to.setCalendarPopup(True)
        self.d_to.setDisplayFormat("dd MMM yyyy")
        self.d_to.setDate(QDate.currentDate())
        self.d_to.dateChanged.connect(lambda _=None: self._reload())
        bar.addWidget(self.d_to)
        bar.addSpacing(16)
        bar.addWidget(QLabel("Customer"))
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search customer name\u2026")
        self.search.setClearButtonEnabled(True)
        self.search.setMaximumWidth(240)
        # filter in-memory (no DB re-query) and recompute totals on each keystroke
        self.search.textChanged.connect(lambda _=None: self._render())
        bar.addWidget(self.search)
        bar.addStretch(1)
        self.total_lbl = QLabel("")
        self.total_lbl.setStyleSheet("font-weight:700;")
        bar.addWidget(self.total_lbl)
        root.addLayout(bar)

        self.table = QTableWidget(0, len(self._COLS))
        self.table.setHorizontalHeaderLabels(self._COLS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        hdr = self.table.horizontalHeader()
        for c in range(len(self._COLS) - 1):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(len(self._COLS) - 1, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self._sync_btn)
        root.addWidget(self.table, 1)

        btns = QHBoxLayout()
        self.edit_btn = QPushButton("Edit selected recovery")
        self.edit_btn.setObjectName("Secondary")
        self.edit_btn.setToolTip("Correct this recovery — customer, amount, "
                                 "method, date or note")
        self.edit_btn.clicked.connect(self._edit)
        self.edit_btn.setEnabled(False)
        btns.addWidget(self.edit_btn)
        self.reverse_btn = QPushButton("Reverse selected")
        self.reverse_btn.setObjectName("Secondary")
        self.reverse_btn.setToolTip("Undo the selected recovery or payout: the "
                                    "customer's balance and cash both self-correct")
        self.reverse_btn.clicked.connect(self._reverse)
        self.reverse_btn.setEnabled(False)
        btns.addWidget(self.reverse_btn)
        btns.addStretch(1)
        root.addLayout(btns)

        self._reload()

    def refresh(self) -> None:
        """Re-open: bring To up to today (it may have been left open overnight)
        and reload, so new recoveries show."""
        today = QDate.currentDate()
        if self.d_to.date() < today:
            self.d_to.setDate(today)        # triggers _reload
        else:
            self._reload()

    def _report(self) -> dict:
        """The printable list: exactly the rows on screen (current From/To),
        with money in and money out in separate columns, plus totals."""
        d_from = self.d_from.date().toString("dd MMM yyyy")
        d_to = self.d_to.date().toString("dd MMM yyyy")
        term = self.search.text().strip() if hasattr(self, "search") else ""
        rows = []
        for r in self._rows:
            out = r["_kind"] == "payout"
            rows.append({
                "date": r.get("date") or "",
                "type": "Payout" if out else "Recovery",
                "customer": r.get("customer") or "",
                "in": None if out else (r.get("amount") or 0),
                "out": (r.get("amount") or 0) if out else None,
                "method": r.get("method") or "",
                "account": r.get("account") or "",
                "notes": r.get("notes") or "",
            })
        rec_total, po_total = self._totals
        money = lambda k, lbl: {"key": k, "label": lbl, "align": "right", "money": True}
        return {
            "key": "recovery_history", "title": "Recovery & Payout History",
            "subtitle": (f"{d_from} to {d_to}"
                         + (f"  \u00b7  Customer: {term}" if term else "")),
            "orientation": "portrait",
            "columns": [{"key": "date", "label": "Date"},
                        {"key": "type", "label": "Type"},
                        {"key": "customer", "label": "Customer"},
                        money("in", "In"), money("out", "Out"),
                        {"key": "method", "label": "Method"},
                        {"key": "account", "label": "Account"},
                        {"key": "notes", "label": "Note"}],
            "rows": rows,
            "summary": [{"label": "Recovered (in)", "value": rec_total, "money": True},
                        {"label": "Paid out", "value": po_total, "money": True},
                        {"label": "Net", "value": rec_total - po_total, "money": True}],
        }

    def _print(self) -> None:
        try:
            company = self.controller.ctx.company.get_company()
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = to_pdf(self._report(), company, os.path.join(
                tempfile.gettempdir(), f"recovery_history_{stamp}.pdf"))
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        except Exception as exc:
            QMessageBox.warning(self, "Print failed", str(exc))

    def _sync_btn(self) -> None:
        sel = self._selected()
        self.reverse_btn.setEnabled(
            bool(current_session.can("record.delete") and sel))
        # only recoveries have an edit flow; payouts are reverse + re-add
        self.edit_btn.setEnabled(bool(
            current_session.can("record.edit") and sel and sel[1] == "recovery"))

    def _selected(self):
        """Return (id, kind) for the selected row, or None. kind is
        'recovery' or 'payout'."""
        row = self.table.currentRow()
        if row < 0:
            return None
        it = self.table.item(row, 0)
        data = it.data(Qt.UserRole) if it else None
        return data  # (id, kind) tuple

    def _edit(self) -> None:
        if not current_session.can("record.edit"):
            QMessageBox.warning(self, "Not allowed",
                                "You do not have the Edit records privilege.")
            return
        sel = self._selected()
        if sel is None or sel[1] != "recovery":
            return
        pid = sel[0]
        try:
            detail = self.controller.get_recovery(pid)
        except Exception as exc:
            QMessageBox.warning(self, "Could not open", str(exc))
            return
        dlg = RecoveryEditDialog(self.controller, self.pay_ctl, detail, self)
        if dlg.exec() != QDialog.Accepted:
            return
        v = dlg.values()
        ok, msg, _ = self.controller.edit_recovery(
            pid, customer_id=v["customer_id"], amount_major=v["amount"],
            method=v["method"], account_id=v["account_id"],
            account_name=v["account_name"], payment_date=v["date"], notes=v["notes"])
        if ok:
            self._reload()
        else:
            QMessageBox.warning(self, "Could not save", msg)

    def _reload(self) -> None:
        """Fetch recoveries + payouts for the date range, then render (applying
        the current customer-name filter)."""
        d_from = self.d_from.date().toString("yyyy-MM-dd")
        d_to = self.d_to.date().toString("yyyy-MM-dd")
        try:
            rec_rows = self.controller.recoveries(date_from=d_from, date_to=d_to)["rows"]
        except Exception:
            rec_rows = []
        try:
            po_rows = self.controller.payouts(date_from=d_from, date_to=d_to)["rows"]
        except Exception:
            po_rows = []
        # merge both, newest first (date is "YYYY-MM-DD HH:MM", sorts lexically)
        merged = ([dict(r, _kind="recovery") for r in rec_rows]
                  + [dict(r, _kind="payout") for r in po_rows])
        merged.sort(key=lambda r: r.get("date", ""), reverse=True)
        self._all_rows = merged
        self._render()

    def _render(self) -> None:
        """Apply the customer-name filter, then populate the table and totals.
        Totals are summed from the VISIBLE rows so In/Out/Net match the filter,
        and Print (via _report, which reads self._rows) uses the same set."""
        term = (self.search.text() if hasattr(self, "search") else "").strip().lower()
        if term:
            visible = [r for r in self._all_rows
                       if term in (r.get("customer") or "").lower()]
        else:
            visible = list(self._all_rows)
        self._rows = visible
        rec_total = sum(int(r.get("amount") or 0)
                        for r in visible if r["_kind"] == "recovery")
        po_total = sum(int(r.get("amount") or 0)
                       for r in visible if r["_kind"] == "payout")
        self._totals = (rec_total, po_total)

        self.table.setRowCount(0)
        self.table.setRowCount(len(visible))
        for r, row in enumerate(visible):
            kind = row["_kind"]
            is_payout = kind == "payout"
            amt = self.controller.fmt(row["amount"])
            if is_payout:
                amt = "\u2212 " + amt   # money out
            cells = [row["date"], "Payout" if is_payout else "Recovery",
                     row["customer"], amt, row["method"],
                     row["account"], row["notes"]]
            for c, val in enumerate(cells):
                it = QTableWidgetItem(str(val))
                if c == 0:
                    it.setData(Qt.UserRole, (row["id"], kind))
                if c == 3:
                    it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    if is_payout:
                        it.setForeground(Qt.red)
                self.table.setItem(r, c, it)
        self.total_lbl.setText(
            f"In: {self.controller.fmt(rec_total)}   \u00b7   "
            f"Out: {self.controller.fmt(po_total)}   \u00b7   "
            f"Net: {self.controller.fmt(rec_total - po_total)}")
        self.reverse_btn.setEnabled(False)
        self.edit_btn.setEnabled(False)

    def _reverse(self) -> None:
        if not current_session.can("record.delete"):
            QMessageBox.warning(self, "Not allowed",
                                "You do not have the Delete/reverse privilege.")
            return
        sel = self._selected()
        if sel is None:
            return
        pid, kind = sel
        row = self.table.currentRow()
        who = self.table.item(row, 2).text()
        amt = self.table.item(row, 3).text()
        if kind == "payout":
            prompt = (f"Reverse this payout of {amt} to {who}?\n\n"
                      "The customer's balance comes back down and the cash is "
                      "returned to the till. This cannot itself be undone.")
        else:
            prompt = (f"Reverse this recovery of {amt} from {who}?\n\n"
                      "The customer's balance will go back up and the cash be "
                      "removed. This cannot itself be undone.")
        confirm = QMessageBox.warning(
            self, f"Reverse {kind}", prompt,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if confirm != QMessageBox.Yes:
            return
        if kind == "payout":
            ok, msg, _ = self.controller.reverse_payout(pid)
        else:
            ok, msg, _ = self.controller.reverse_recovery(pid)
        if ok:
            QMessageBox.information(self, "Reversed", f"The {kind} was reversed.")
            self._reload()
        else:
            QMessageBox.warning(self, "Could not reverse", msg)


class RecoveryEditDialog(QDialog):
    """Correct a recovery: reassign the customer, fix the amount, method/account,
    date or note. Balances recompute automatically on save."""

    def __init__(self, controller: CustomerController, pay_ctl, detail: dict,
                 parent=None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.pay_ctl = pay_ctl
        self.setWindowTitle("Edit recovery")
        self.setMinimumWidth(420)
        form = QFormLayout(self)

        # customer (editable combo of every customer, preselected)
        self.cust = QComboBox()
        self.cust.setEditable(True)
        self.cust.setInsertPolicy(QComboBox.NoInsert)
        self.cust.completer().setCompletionMode(QCompleter.PopupCompletion)
        self.cust.completer().setCaseSensitivity(Qt.CaseInsensitive)
        try:
            rows = controller.list(search="", limit=100000)["rows"]
        except Exception:
            rows = []
        want = detail.get("customer_id")
        sel = 0
        for i, c in enumerate(rows):
            self.cust.addItem(c["name"], c["id"])
            if c["id"] == want:
                sel = i
        self.cust.setCurrentIndex(sel)
        form.addRow("Customer", self.cust)

        sym, self._mu = controller.currency()
        self.amount = QDoubleSpinBox()
        self.amount.setMaximum(99_999_999)
        self.amount.setDecimals(2)
        self.amount.setButtonSymbols(QDoubleSpinBox.NoButtons)
        self.amount.setPrefix(f"{sym} ")
        self.amount.setValue((detail.get("amount_minor") or 0) / (self._mu or 100))
        form.addRow("Amount", self.amount)

        self.method = QComboBox()
        self.method.addItems(_METHODS)
        mi = self.method.findText(detail.get("method") or "Cash")
        self.method.setCurrentIndex(mi if mi >= 0 else 0)
        self.method.currentTextChanged.connect(self._reload_accounts)
        form.addRow("Method", self.method)

        self.account = QComboBox()
        form.addRow("Account", self.account)
        self._preset_account = (detail.get("account_id"), detail.get("account_name"))
        self._reload_accounts()

        self.date = QDateEdit()
        self.date.setCalendarPopup(True)
        self.date.setDisplayFormat("dd MMM yyyy")
        self.date.setMaximumDate(QDate.currentDate())
        full = (detail.get("payment_date") or "")[:10]
        qd = QDate.fromString(full, "yyyy-MM-dd")
        self.date.setDate(qd if qd.isValid() else QDate.currentDate())
        form.addRow("Date", self.date)

        self.note = QLineEdit(detail.get("notes") or "")
        form.addRow("Note", self.note)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _reload_accounts(self) -> None:
        m = self.method.currentText()
        self.account.clear()
        if m == "Cash" or self.pay_ctl is None:
            self.account.addItem("—", (None, None))
            self.account.setEnabled(False)
            return
        self.account.setEnabled(True)
        accts = self.pay_ctl.list(method=m, active_only=True)
        if not accts:
            self.account.addItem("(no accounts — add in Settings)", (None, None))
            return
        want_id = self._preset_account[0]
        sel = 0
        for i, a in enumerate(accts):
            label = a["name"] + (f" — {a['account_no']}" if a.get("account_no") else "")
            self.account.addItem(label, (a["id"], a["name"]))
            if a["id"] == want_id:
                sel = i
        self.account.setCurrentIndex(sel)

    def _on_accept(self) -> None:
        if self.cust.currentData() is None:
            QMessageBox.information(self, "Pick a customer",
                                    "Choose a customer from the list.")
            return
        if self.amount.value() <= 0:
            QMessageBox.information(self, "Enter amount",
                                    "Amount must be greater than zero.")
            return
        self.accept()

    def values(self) -> dict:
        method = self.method.currentText()
        if method == "Cash":
            acct_id, acct_name = None, ""
        else:
            acct_id, acct_name = self.account.currentData() or (None, None)
            acct_name = acct_name or ""
        return {"customer_id": self.cust.currentData(),
                "amount": self.amount.value(), "method": method,
                "account_id": acct_id, "account_name": acct_name,
                "date": self.date.date().toString("yyyy-MM-dd"),
                "notes": self.note.text().strip()}


class TransferDialog(QDialog):
    """Move the shop's own money between the cash till and a bank/wallet account.

    This is an INTERNAL move — total money on hand doesn't change, only where it
    sits. The classic case: the day's JazzCash/EasyPaisa collections get swept
    into cash in the evening, and sometimes that gets forgotten, so recording it
    here keeps both the cash-in-hand and each account balance honest.

    'Cash' is offered in the From/To pickers as the None option, because the till
    is not a row in payment_accounts — the service stores NULL for the cash side.
    Both pickers list the same places; we just block choosing the same one twice.
    """

    _COLS = ["Date", "From", "To", "Amount", "Note"]

    def __init__(self, controller: TransferController, parent=None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("Move money")
        self.resize(760, 560)
        root = QVBoxLayout(self)
        root.setSpacing(12)

        intro = QLabel("Move your own money between cash and a bank/wallet "
                       "account. This doesn't change how much money you have — "
                       "only where it is.")
        intro.setObjectName("Muted")
        intro.setWordWrap(True)
        root.addWidget(intro)

        # live balances strip (derived, refreshes after every write/reverse)
        self.balances_lbl = QLabel("")
        self.balances_lbl.setWordWrap(True)
        self.balances_lbl.setStyleSheet("font-weight:700;")
        root.addWidget(self.balances_lbl)

        # the entry form
        form = QFormLayout()
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(10)
        self.from_combo = QComboBox()
        self.to_combo = QComboBox()
        form.addRow("From", self.from_combo)
        form.addRow("To", self.to_combo)

        sym, _ = self.controller.currency()
        self.amount = QDoubleSpinBox()
        self.amount.setMaximum(99_999_999)
        self.amount.setDecimals(2)
        self.amount.setButtonSymbols(QDoubleSpinBox.NoButtons)
        self.amount.setPrefix(f"{sym} ")
        form.addRow("Amount", self.amount)

        self.date = QDateEdit()
        self.date.setCalendarPopup(True)
        self.date.setDisplayFormat("dd MMM yyyy")
        self.date.setMaximumDate(QDate.currentDate())
        self.date.setDate(QDate.currentDate())
        form.addRow("Date", self.date)

        self.note = QLineEdit()
        self.note.setPlaceholderText("Optional note (e.g. 'evening JazzCash sweep')")
        form.addRow("Note", self.note)
        root.addLayout(form)

        bar = QHBoxLayout()
        bar.addStretch(1)
        self.record_btn = QPushButton("Move money")
        self.record_btn.setObjectName("Success")
        self.record_btn.setMinimumHeight(36)
        self.record_btn.clicked.connect(self._record)
        bar.addWidget(self.record_btn)
        root.addLayout(bar)

        # history + reverse
        hist_lbl = QLabel("Recent transfers")
        hist_lbl.setStyleSheet("font-weight:700;")
        root.addWidget(hist_lbl)
        self.table = QTableWidget(0, len(self._COLS))
        self.table.setHorizontalHeaderLabels(self._COLS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self._sync_btn)
        root.addWidget(self.table, 1)

        btns = QHBoxLayout()
        self.reverse_btn = QPushButton("Reverse selected")
        self.reverse_btn.setObjectName("Secondary")
        self.reverse_btn.setToolTip("Undo the selected transfer — both balances "
                                    "self-correct")
        self.reverse_btn.clicked.connect(self._reverse)
        self.reverse_btn.setEnabled(False)
        btns.addWidget(self.reverse_btn)
        btns.addStretch(1)
        close = QDialogButtonBox(QDialogButtonBox.Close)
        close.rejected.connect(self.reject)
        close.button(QDialogButtonBox.Close).clicked.connect(self.accept)
        btns.addWidget(close)
        root.addLayout(btns)

        self._reload_places()
        self._reload_balances()
        self._reload_history()

    # -- population ---------------------------------------------------
    def _reload_places(self) -> None:
        """Fill both pickers with Cash (None) + every active account. Keep the
        current selections if still valid so a refresh doesn't jump them."""
        accts = self.controller.active_accounts()
        items = [("Cash", None)] + [
            (f"{a['method']} — {a['name']}", a["id"]) for a in accts]
        for combo, default in ((self.from_combo, None), (self.to_combo, None)):
            prev = combo.currentData() if combo.count() else default
            combo.blockSignals(True)
            combo.clear()
            for label, data in items:
                combo.addItem(label, data)
            idx = next((i for i, (_, d) in enumerate(items) if d == prev), 0)
            combo.setCurrentIndex(idx)
            combo.blockSignals(False)
        # sensible default: To = first non-cash account (so it isn't Cash→Cash)
        if self.to_combo.currentData() is None and self.to_combo.count() > 1:
            self.to_combo.setCurrentIndex(1)

    def _reload_balances(self) -> None:
        try:
            bals = self.controller.account_balances()
        except Exception:
            bals = []
        if not bals:
            self.balances_lbl.setText("No bank/wallet accounts yet "
                                      "(add them in Settings → Payment Accounts).")
            return
        parts = [f"{b['method']} — {b['name']}: {self.controller.fmt(b['balance'])}"
                 for b in bals]
        self.balances_lbl.setText("Account balances:   " + "      ".join(parts))

    def _reload_history(self) -> None:
        try:
            data = self.controller.history()
            rows = data["rows"]
        except Exception:
            rows = []
        self.table.setRowCount(0)
        self.table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            cells = [row["date"], row["from_name"], row["to_name"],
                     self.controller.fmt(row["amount"]), row["notes"]]
            for c, val in enumerate(cells):
                it = QTableWidgetItem(str(val))
                if c == 0:
                    it.setData(Qt.UserRole, row["id"])
                if c == 3:
                    it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.table.setItem(r, c, it)
        self.reverse_btn.setEnabled(False)

    # -- actions ------------------------------------------------------
    def _sync_btn(self) -> None:
        self.reverse_btn.setEnabled(
            current_session.can("record.delete") and self.table.currentRow() >= 0)

    def _selected_id(self):
        row = self.table.currentRow()
        if row < 0:
            return None
        it = self.table.item(row, 0)
        return it.data(Qt.UserRole) if it else None

    def _record(self) -> None:
        if not current_session.can("money.transfer"):
            QMessageBox.warning(self, "Not allowed",
                                "You do not have the Move money privilege.")
            return
        frm = self.from_combo.currentData()
        to = self.to_combo.currentData()
        if frm == to:
            QMessageBox.information(self, "Pick two places",
                                    "Choose two different places to move between.")
            return
        if self.amount.value() <= 0:
            QMessageBox.information(self, "Enter amount",
                                    "Enter an amount greater than zero.")
            return
        ok, msg, _tid = self.controller.create(
            from_account_id=frm, to_account_id=to, amount=self.amount.value(),
            transfer_date=self.date.date().toString("yyyy-MM-dd"),
            notes=self.note.text().strip())
        if not ok:
            QMessageBox.warning(self, "Could not move money", msg)
            return
        show_toast(self, "Money moved")
        self.amount.setValue(0)
        self.note.clear()
        self._reload_balances()
        self._reload_history()

    def _reverse(self) -> None:
        if not current_session.can("record.delete"):
            QMessageBox.warning(self, "Not allowed",
                                "You do not have the Delete/reverse privilege.")
            return
        tid = self._selected_id()
        if tid is None:
            return
        row = self.table.currentRow()
        frm = self.table.item(row, 1).text()
        to = self.table.item(row, 2).text()
        amt = self.table.item(row, 3).text()
        confirm = QMessageBox.warning(
            self, "Reverse transfer",
            f"Reverse the move of {amt} from {frm} to {to}?\n\n"
            "Both balances will self-correct. This cannot itself be undone.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if confirm != QMessageBox.Yes:
            return
        ok, msg, _ = self.controller.reverse(tid)
        if ok:
            self._reload_balances()
            self._reload_history()
        else:
            QMessageBox.warning(self, "Could not reverse", msg)
