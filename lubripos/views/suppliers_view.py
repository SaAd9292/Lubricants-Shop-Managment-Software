"""Suppliers page: searchable, sortable, paginated table with soft delete."""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMessageBox, QPushButton, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..app_context import AppContext
from ..ui.widgets import DataTable
from ..controllers.supplier_controller import SupplierController
from ..controllers.payable_controller import PayableController
from .supplier_edit_dialog import SupplierEditDialog
from .payables_view import LedgerDialog
from .list_common import PagedListMixin, export_report

# (label, sort key)
COLUMNS = [("Name", "name"), ("Phone", "phone"), ("Address", None),
           ("Notes", None), ("Balance", None), ("Status", None)]


class SuppliersView(PagedListMixin, QWidget):
    row_noun = "suppliers"

    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self.controller = SupplierController(ctx)
        self.pay_ctl = PayableController(ctx)
        self._sort_by = "name"
        self._sort_dir = "asc"
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(200)
        self._debounce.timeout.connect(self._reset_and_reload)  # search resets to page 1
        self._build_ui()
        self._reload()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 28, 28, 28)
        root.setSpacing(14)

        header = QHBoxLayout()
        title = QLabel("Suppliers")
        title.setObjectName("PageTitle")
        header.addWidget(title)
        header.addStretch(1)
        pdf_btn = QPushButton("Print / PDF")
        pdf_btn.setObjectName("Secondary")
        pdf_btn.clicked.connect(lambda: self._export("pdf"))
        xls_btn = QPushButton("Export Excel")
        xls_btn.setObjectName("Secondary")
        xls_btn.clicked.connect(lambda: self._export("xlsx"))
        add_btn = QPushButton("+ Add Supplier")
        add_btn.clicked.connect(self._add)
        header.addWidget(pdf_btn)
        header.addWidget(xls_btn)
        header.addWidget(add_btn)
        root.addLayout(header)

        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search by name, phone, or address…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda: self._debounce.start())
        self.f_inactive = QCheckBox("Show inactive")
        self.f_inactive.stateChanged.connect(self._reset_and_reload)
        filters.addWidget(self.search, 1)
        filters.addWidget(self.f_inactive)
        root.addLayout(filters)

        self.table = DataTable(0, len(COLUMNS))
        self.table.placeholder = ('No suppliers yet\n'
                                   'Click "+ Add Supplier" to add one.')
        self.table.setHorizontalHeaderLabels([c[0] for c in COLUMNS])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(40)
        # fixed-height rows + no wrap: last row never stretches, long names clip
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.table.setWordWrap(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.horizontalHeader().sectionClicked.connect(
            lambda col: self._toggle_sort(COLUMNS[col][1]))
        # double-click opens the ledger; the Edit button opens the edit dialog
        self.table.doubleClicked.connect(lambda: self._open_ledger())
        root.addWidget(self.table, 1)

        footer = QHBoxLayout()
        ledger_btn = QPushButton("View ledger")
        ledger_btn.setObjectName("Secondary")
        ledger_btn.setToolTip("See this supplier's full ledger — purchases, "
                              "payments, returns and balance owed")
        ledger_btn.clicked.connect(self._open_ledger)
        footer.addWidget(ledger_btn)
        edit_btn = QPushButton("Edit")
        edit_btn.setObjectName("Secondary")
        edit_btn.clicked.connect(self._edit_selected)
        self.del_btn = QPushButton("Remove")
        self.del_btn.setObjectName("Secondary")
        self.del_btn.clicked.connect(self._delete_selected)
        self.purge_btn = QPushButton("Delete")
        self.purge_btn.setObjectName("Secondary")
        self.purge_btn.clicked.connect(self._delete_permanent)
        footer.addWidget(edit_btn)
        footer.addWidget(self.del_btn)
        footer.addWidget(self.purge_btn)
        footer.addStretch(1)
        self._add_pager(footer)
        root.addLayout(footer)

    # -- data ---------------------------------------------------------
    def _reload(self) -> None:
        result = self.controller.list(
            search=self.search.text(),
            only_active=not self.f_inactive.isChecked(),
            sort_by=self._sort_by,
            sort_dir=self._sort_dir,
            limit=self.page_size,
            offset=self._page * self.page_size,
        )
        self._total = result["total"]
        self._populate(result["rows"])
        self._update_pagination()

    def _populate(self, rows: list[dict]) -> None:
        self.table.setRowCount(len(rows))
        for r, s in enumerate(rows):
            bal = int(s.get("balance_owed") or 0)
            values = [
                s["name"], s.get("phone") or "", s.get("address") or "",
                s.get("notes") or "", self.controller.fmt(bal),
                "Active" if s["is_active"] else "Inactive",
            ]
            for c, val in enumerate(values):
                item = QTableWidgetItem(val)
                if c == 0:
                    item.setData(Qt.UserRole, s["id"])
                    item.setData(Qt.UserRole + 2, s.get("purchase_count", 0))
                if c == 4:                                  # Balance
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    if bal > 0:                             # we owe the supplier
                        item.setForeground(QColor("#dc2626"))
                    elif bal < 0:                           # supplier owes us (advance/credit)
                        item.setForeground(QColor("#16a34a"))
                self.table.setItem(r, c, item)

    def _export(self, fmt: str) -> None:
        """Export the full supplier list (all pages, respecting search + the
        active/inactive filter) with balances, to Excel or a printable PDF."""
        res = self.controller.list(
            search=self.search.text(),
            only_active=not self.f_inactive.isChecked(),
            sort_by=self._sort_by, sort_dir=self._sort_dir,
            limit=100000, offset=0)
        suppliers = res["rows"]
        rows, total = [], 0
        for s in suppliers:
            bal = int(s.get("balance_owed") or 0)
            total += bal
            rows.append({"name": s["name"], "phone": s.get("phone") or "",
                         "address": s.get("address") or "", "balance": bal})
        columns = [
            {"key": "name", "label": "Supplier"},
            {"key": "phone", "label": "Phone"},
            {"key": "address", "label": "Address"},
            {"key": "balance", "label": "Balance", "align": "right", "money": True},
        ]
        scope = "Inactive" if self.f_inactive.isChecked() else "Active"
        report = {"key": "suppliers", "title": "Suppliers & Balances",
                  "subtitle": f"{scope} · {len(suppliers)} supplier(s)",
                  "columns": columns, "rows": rows, "orientation": "portrait",
                  "summary": [
                      {"label": "Suppliers", "value": len(suppliers), "money": False},
                      {"label": "Total balance owed to suppliers", "value": total,
                       "money": True}]}
        company = self.ctx.company.get_company()
        export_report(self, report, company, fmt, "suppliers", "suppliers")

    def _open_ledger(self) -> None:
        sid = self._selected_id()
        if sid is None:
            QMessageBox.information(self, "Select a supplier",
                                   "Please select a supplier first.")
            return
        LedgerDialog(self, self.pay_ctl, sid).exec()

    # -- actions ------------------------------------------------------
    def _add(self) -> None:
        if SupplierEditDialog(self.controller).exec():
            self._reset_and_reload()

    def _edit_selected(self) -> None:
        sid = self._selected_id()
        if sid is None:
            QMessageBox.information(self, "Select a supplier", "Please select a row first.")
            return
        if SupplierEditDialog(self.controller, supplier_id=sid).exec():
            self._reload()

    def _delete_selected(self) -> None:
        sid = self._selected_id()
        if sid is None:
            QMessageBox.information(self, "Select a supplier", "Please select a row first.")
            return
        if self.f_inactive.isChecked():
            ok, msg, _ = self.controller.reactivate(sid)
        else:
            confirm = QMessageBox.question(
                self, "Remove supplier",
                "Remove this supplier? Purchase history is kept.",
            )
            if confirm != QMessageBox.Yes:
                return
            ok, msg, _ = self.controller.delete(sid)
        if ok:
            self._reload()
        else:
            QMessageBox.warning(self, "Action failed", msg)

    def _delete_permanent(self) -> None:
        sid = self._selected_id()
        if sid is None:
            QMessageBox.information(self, "Select a supplier", "Please select a row first.")
            return
        # A supplier with any financial history (purchases, payments, returns,
        # adjustments or an opening balance) can't be permanently deleted — that
        # would wipe their payments and change cash in hand. Don't even offer the
        # delete confirmation; point the user at Remove (deactivate) instead. The
        # service layer enforces the same rule as a backstop.
        if self.controller.has_history(sid):
            QMessageBox.information(
                self, "Can't delete this supplier",
                "This supplier has transaction history (purchases, payments, "
                "returns or an opening balance), so they can't be permanently "
                "deleted — that would erase their payments and change your cash "
                "in hand.\n\nUse \u201cRemove\u201d to deactivate them instead. "
                "Their records are kept, and you can reactivate them later.")
            return
        pc = self.table.item(self.table.currentRow(), 0).data(Qt.UserRole + 2) or 0
        warn = (f"\n\n{pc} purchase(s) reference this supplier. Those records are kept "
                f"but will show no supplier.") if pc else ""
        confirm = QMessageBox.warning(
            self, "Delete permanently",
            f"Permanently delete this supplier?{warn}\n\nThis cannot be undone.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if confirm != QMessageBox.Yes:
            return
        ok, msg, _ = self.controller.hard_delete(sid)
        if ok:
            self._reload()
        else:
            QMessageBox.warning(self, "Could not delete", msg)
