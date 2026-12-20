"""Reports page: choose a report, set date range/filters, preview, export."""
from __future__ import annotations

from PySide6.QtCore import QDate, Qt, QUrl
from PySide6.QtGui import QDesktopServices
import re
from datetime import datetime
from pathlib import Path

from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QCompleter, QDateEdit, QFileDialog, QHBoxLayout,
    QHeaderView, QLabel, QMessageBox, QPushButton, QTableWidgetItem, QVBoxLayout,
    QWidget,
)

from ..app_context import AppContext
from ..ui.widgets import DataTable
from ..controllers.report_controller import ReportController
from ..services.column_presets import ColumnPresetStore
from .column_select_dialog import ColumnSelectDialog
from .day_close_widget import DayCloseWidget
from .report_sections_widget import SectionsWidget

# (label, key, mode)  mode: day | month | range | none
REPORTS = [
    ("Daily Sales", "daily_sales", "day"),
    ("Monthly Sales", "monthly_sales", "month"),
    ("Profit", "profit", "range"),
    ("Stock", "stock", "range"),
    ("Low Stock", "low_stock", "none"),
    ("Purchases", "purchases", "range"),
    ("Expenses", "expenses", "range"),
    ("Cash in Hand Ledger", "cash_ledger", "range"),
    ("Daily Cash Book (in/out per day)", "daily_cash_ledger", "range"),
    ("GST / Tax", "tax", "range"),
    ("Product Price List", "product_list", "day"),
    ("Product History", "product_history", "range"),
]


class ReportsView(QWidget):
    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self.controller = ReportController(ctx)
        self._report: dict | None = None
        self._col_store = ColumnPresetStore(ctx.config.data_root)
        self._build_ui()
        self._on_type_changed()

    def _pick_columns(self, report: dict) -> dict | None:
        """Ask which columns to include (with presets). Multi-section reports
        (day-close / monthly sections) are exported whole. Returns a report copy
        with only the chosen columns, or None if the user cancelled."""
        if report.get("layout") in ("day_close", "sections"):
            return report
        cols = report.get("columns") or []
        if not cols:
            return report
        result = ColumnSelectDialog.pick(
            self, cols, report.get("key", "report"), self._col_store)
        if result is None:
            return None
        chosen, orientation = result
        return {**report, "columns": [c for c in cols if c["key"] in chosen],
                "orientation": orientation}

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 28, 28, 28)
        root.setSpacing(14)

        title = QLabel("Reports")
        title.setObjectName("PageTitle")
        root.addWidget(title)

        controls = QHBoxLayout()
        self.type = QComboBox()
        for label, key, mode in REPORTS:
            self.type.addItem(label, (key, mode))
        self.type.currentIndexChanged.connect(self._on_type_changed)
        controls.addWidget(QLabel("Report:"))
        controls.addWidget(self.type)

        self.lbl_from = QLabel("From:")
        self.date_from = QDateEdit()
        self.date_from.setCalendarPopup(True)
        self.date_from.setDisplayFormat("yyyy-MM-dd")
        self.date_from.setDate(QDate.currentDate().addDays(-30))
        self.lbl_to = QLabel("To:")
        self.date_to = QDateEdit()
        self.date_to.setCalendarPopup(True)
        self.date_to.setDisplayFormat("yyyy-MM-dd")
        self.date_to.setDate(QDate.currentDate())
        controls.addWidget(self.lbl_from)
        controls.addWidget(self.date_from)
        controls.addWidget(self.lbl_to)
        controls.addWidget(self.date_to)

        # Stock-report-only filters
        self.lbl_brand = QLabel("Brand:")
        self.f_brand = QComboBox()
        self.f_brand.addItem("All brands", None)
        for b in self.controller.brands():
            self.f_brand.addItem(b["name"], b["id"])
        self.lbl_product = QLabel("Product:")
        self.f_product = QComboBox()
        self.f_product.addItem("All products", None)
        for p in self.controller.all_products():
            self.f_product.addItem(p["name"], p["id"])
        # type-to-search over the product list (instead of scrolling all of them);
        # "All products" stays the default. Editable + no-insert so a typed value
        # only ever resolves to a real product, never adds a new entry.
        self.f_product.setEditable(True)
        self.f_product.setInsertPolicy(QComboBox.NoInsert)
        self.f_product.setMinimumWidth(240)
        self.f_product.lineEdit().setPlaceholderText("All products — type to search…")
        comp = self.f_product.completer()
        comp.setCompletionMode(QCompleter.PopupCompletion)
        comp.setFilterMode(Qt.MatchContains)
        comp.setCaseSensitivity(Qt.CaseInsensitive)
        controls.addWidget(self.lbl_brand)
        controls.addWidget(self.f_brand)
        controls.addWidget(self.lbl_product)
        controls.addWidget(self.f_product)

        gen = QPushButton("Generate")
        gen.clicked.connect(self._generate)
        controls.addWidget(gen)
        controls.addStretch(1)
        root.addLayout(controls)

        self.hint = QLabel("")
        self.hint.setObjectName("Muted")
        root.addWidget(self.hint)

        self.table = DataTable(0, 0)
        self.table.placeholder = "Choose a report and date range, then click Generate."
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        # Purchases report: double-click a line to open that whole purchase.
        self.table.cellDoubleClicked.connect(self._open_row)
        root.addWidget(self.table, 1)

        # Daily Sales uses a multi-panel "day close" grid instead of the flat
        # table; only one of the two is visible at a time (see _render).
        self.dayclose = DayCloseWidget()
        self.dayclose.setVisible(False)
        root.addWidget(self.dayclose, 1)

        # Multi-section reports (e.g. Monthly Sales: by day + by product)
        self.sections = SectionsWidget()
        self.sections.setVisible(False)
        root.addWidget(self.sections, 1)

        self.summary = QLabel("")
        self.summary.setWordWrap(True)
        self.summary.setStyleSheet("font-weight:600;")
        root.addWidget(self.summary)

        actions = QHBoxLayout()
        actions.addStretch(1)
        self.pdf_btn = QPushButton("Export PDF")
        self.pdf_btn.clicked.connect(lambda: self._export("pdf"))
        self.xlsx_btn = QPushButton("Export Excel")
        self.xlsx_btn.setObjectName("Secondary")
        self.xlsx_btn.clicked.connect(lambda: self._export("xlsx"))
        self.print_btn = QPushButton("Print")
        self.print_btn.setObjectName("Secondary")
        self.print_btn.clicked.connect(self._print)
        for b in (self.pdf_btn, self.xlsx_btn, self.print_btn):
            b.setEnabled(False)
            actions.addWidget(b)
        root.addLayout(actions)

    def _mode(self) -> str:
        return self.type.currentData()[1]

    def _on_type_changed(self) -> None:
        mode = self._mode()
        key = self.type.currentData()[0]
        # Sensible default date per mode. Day/Month reports are about a single
        # point in time, so default to TODAY (the old code defaulted the shared
        # 'from' field to 30 days ago, which made Daily Sales look empty because
        # it queried a month back). Range reports keep a trailing-30-day window.
        if mode in ("day", "month"):
            self.date_from.setDate(QDate.currentDate())
        elif mode == "range":
            self.date_from.setDate(QDate.currentDate().addDays(-30))
            self.date_to.setDate(QDate.currentDate())
        show_to = mode == "range"
        show_from = mode in ("range", "day", "month")
        self.lbl_from.setVisible(show_from)
        self.date_from.setVisible(show_from)
        self.lbl_to.setVisible(show_to)
        self.date_to.setVisible(show_to)
        show_brand = key in ("stock", "product_list", "purchases")
        show_product = key in ("stock", "product_history")
        self.lbl_brand.setVisible(show_brand)
        self.f_brand.setVisible(show_brand)
        self.lbl_product.setVisible(show_product)
        self.f_product.setVisible(show_product)
        hints = {
            "day": "Uses the 'From' date as the report day.",
            "month": "Uses the month/year of the 'From' date.",
            "range": "Uses the From-To date range (inclusive).",
            "none": "This report is a current snapshot; dates are ignored.",
        }
        self.lbl_from.setText("Month:" if mode == "month" else "Date:" if mode == "day" else "From:")
        if key == "product_list":
            self.lbl_from.setText("Price as of:")
        if key == "stock":
            self.hint.setText("Opening = stock at the start of From, Closing = stock at "
                              "the end of To. Brand/product filters are optional.")
        elif key == "product_history":
            self.hint.setText("Pick a product and a date range to see its "
                              "stock ledger (purchases, sales, returns, adjustments). "
                              "Double-click a row to open the transaction behind it.")
        elif key == "product_list":
            self.hint.setText("Pick a brand to print just that brand's list, or All brands.")
        elif key == "purchases":
            self.hint.setText("Uses the From-To date range (inclusive). Brand is optional. "
                              "Double-click a line to open that purchase.")
        else:
            self.hint.setText(hints.get(mode, ""))

    def _selected_product_id(self):
        """Resolve the (searchable) product filter to an id, or None for all.
        Empty text or 'All products' means all; otherwise match the typed name."""
        text = self.f_product.currentText().strip()
        if not text or text.lower() == "all products":
            return None
        idx = self.f_product.findText(text, Qt.MatchFixedString)  # exact, case-insensitive
        if idx >= 0:
            return self.f_product.itemData(idx)
        return self.f_product.currentData()

    # -- generate -----------------------------------------------------
    def _generate(self) -> None:
        key = self.type.currentData()[0]
        d_from = self.date_from.date().toString("yyyy-MM-dd")
        d_to = self.date_to.date().toString("yyyy-MM-dd")
        if self._mode() == "range" and d_to < d_from:
            QMessageBox.warning(self, "Invalid range", "'To' date is before 'From' date.")
            return
        brand_id = (self.f_brand.currentData()
                    if key in ("stock", "product_list", "purchases") else None)
        product_id = (self._selected_product_id()
                      if key in ("stock", "product_history") else None)
        if key == "product_history" and product_id is None:
            QMessageBox.information(self, "Pick a product",
                                    "Choose a product for the Product History report.")
            return
        try:
            self._report = self.controller.build(key, d_from, d_to,
                                                 brand_id=brand_id, product_id=product_id)
        except Exception as exc:
            QMessageBox.warning(self, "Could not build report", str(exc))
            return
        self._render(self._report)
        for b in (self.pdf_btn, self.xlsx_btn, self.print_btn):
            b.setEnabled(True)

    def _open_row(self, row: int, _col: int) -> None:
        """Drill into the transaction behind a double-clicked row. Purchases
        report opens the purchase; Product History opens the sale invoice,
        purchase, or return behind each line (adjustments have nothing to open)."""
        if not self._report:
            return
        key = self._report.get("key")
        first = self.table.item(row, 0)
        ref = first.data(Qt.UserRole) if first is not None else None
        if ref is None:
            return
        if key == "purchases":
            self._open_purchase(int(ref))
        elif key == "product_history" and isinstance(ref, (tuple, list)):
            self._open_source(ref[0], ref[1])

    def _open_purchase(self, pid: int) -> None:
        from ..controllers.purchase_controller import PurchaseController
        from .purchases_view import PurchaseDetailDialog
        try:
            data = PurchaseController(self.ctx).get(pid)
        except Exception as exc:
            QMessageBox.warning(self, "Could not open purchase", str(exc))
            return
        if not data:
            QMessageBox.information(self, "Purchase not found",
                                    "That purchase no longer exists.")
            return
        PurchaseDetailDialog(data, self.controller.fmt, self.ctx).exec()

    def _open_source(self, src_type, src_id) -> None:
        """Open the record behind a Product History row by its source type."""
        if not src_type or src_id is None:
            return   # e.g. a manual adjustment: nothing to open
        fmt = self.controller.fmt
        dash = "\u2014"
        try:
            if src_type == "purchase":
                self._open_purchase(int(src_id))
            elif src_type == "sale":
                from .sale_receipt_dialog import SaleReceiptDialog
                SaleReceiptDialog(self.ctx, int(src_id)).exec()
            elif src_type == "sale_return":
                from ..controllers.sale_controller import SaleController
                from .returns_view import ReturnDetailDialog
                detail = SaleController(self.ctx).return_detail(int(src_id))
                ReturnDetailDialog(detail, fmt, self).exec()
            elif src_type == "purchase_return":
                from ..controllers.purchase_controller import PurchaseController
                d = PurchaseController(self.ctx).get_return(int(src_id))
                lines = "\n".join(
                    f"  \u2022 {it['product_name']}   \u00d7{it['qty']}   @ "
                    f"{fmt(it['unit_cost_minor'])}   = {fmt(it['line_total_minor'])}"
                    for it in d.get("items", []))
                QMessageBox.information(
                    self, f"Return to {d.get('supplier_name') or dash}",
                    f"Date: {(d.get('return_date') or '')[:16]}\n"
                    f"Supplier: {d.get('supplier_name') or dash}\n"
                    f"Note: {d.get('notes') or dash}\n\nItems:\n{lines}\n\n"
                    f"Total: {fmt(d.get('total_minor') or 0)}")
        except Exception as exc:
            QMessageBox.warning(self, "Could not open", str(exc))

    def _show_only(self, widget) -> None:
        """Show one render surface (table / dayclose / sections) and hide the
        rest, including the flat-table summary label."""
        for w in (self.table, self.summary, self.dayclose, self.sections):
            w.setVisible(w is widget)

    def _render(self, report: dict) -> None:
        # Route by layout: day-close grid, stacked sections, or flat table.
        layout = report.get("layout")
        if layout == "day_close":
            self._show_only(self.dayclose)
            self.dayclose.render(report, self.controller.fmt)
            return
        if layout == "sections":
            self._show_only(self.sections)
            self.sections.render(report, self.controller.fmt)
            return
        self.table.setVisible(True)
        self.summary.setVisible(True)
        self.dayclose.setVisible(False)
        self.sections.setVisible(False)
        cols = report["columns"]
        rows = report["rows"]
        # empty-state text shown by DataTable when a report returns no rows
        self.table.placeholder = "" if rows else "No data for the selected range."
        self.table.clear()
        self.table.setColumnCount(len(cols))
        self.table.setHorizontalHeaderLabels([c["label"] for c in cols])
        self.table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, col in enumerate(cols):
                val = row.get(col["key"])
                if val is None:
                    text = ""
                else:
                    text = self.controller.fmt(val) if col.get("money") else str(val)
                item = QTableWidgetItem(text)
                if c == 0 and row.get("purchase_id") is not None:
                    item.setData(Qt.UserRole, row["purchase_id"])
                elif c == 0 and row.get("src_type"):
                    item.setData(Qt.UserRole, (row["src_type"], row["src_id"]))
                if col.get("align") == "right":
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.table.setItem(r, c, item)
        if cols:
            hdr = self.table.horizontalHeader()
            hdr.setSectionResizeMode(QHeaderView.ResizeToContents)
            hdr.setStretchLastSection(True)

        parts = []
        for s in report.get("summary", []):
            v = self.controller.fmt(s["value"]) if s.get("money") else str(s["value"])
            parts.append(f"{s['label']}: {v}")
        self.summary.setText(report["title"] + " - " + report.get("subtitle", "")
                             + "\n" + "    ".join(parts))

    # -- export -------------------------------------------------------
    def _export(self, fmt: str) -> None:
        if not self._report:
            return
        report = self._pick_columns(self._report)
        if report is None:
            return   # cancelled the column picker
        ext = "pdf" if fmt == "pdf" else "xlsx"
        flt = "PDF files (*.pdf)" if fmt == "pdf" else "Excel files (*.xlsx)"
        # Filename mirrors the report heading (e.g. "ZIC Stock Report" ->
        # "ZIC_Stock_Report_20260826_....pdf"), so the saved file self-describes.
        slug = re.sub(r"[^A-Za-z0-9]+", "_",
                      report.get("title") or report["key"]).strip("_") or report["key"]
        suggested = str(Path.home() /
                        f"{slug}_{datetime.now():%Y%m%d_%H%M%S}.{ext}")
        chosen, _ = QFileDialog.getSaveFileName(self, "Save report as", suggested, flt)
        if not chosen:
            return   # user cancelled
        ok, msg, path = self.controller.export(report, fmt, dest=chosen)
        if ok:
            QMessageBox.information(self, "Exported", f"Saved to:\n{path}")
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        else:
            QMessageBox.warning(self, "Export failed", msg)

    def _print(self) -> None:
        if not self._report:
            return
        report = self._pick_columns(self._report)
        if report is None:
            return   # cancelled the column picker
        ok, msg, path = self.controller.export(report, "pdf")
        if ok:
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        else:
            QMessageBox.warning(self, "Could not print", msg)
