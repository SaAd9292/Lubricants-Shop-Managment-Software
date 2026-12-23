"""Shared behaviour for list screens: paging, row selection, date filter, and
sending a report to Excel or to the printer (PDF)."""
from __future__ import annotations

import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton,
    QTableWidget,
)

from ..reports.report_exporter import to_pdf, to_xlsx

_log = logging.getLogger("lubripos.ui")


def selected_row_id(table: QTableWidget) -> int | None:
    """The record id stored on the first cell of the selected row."""
    row = table.currentRow()
    item = table.item(row, 0) if row >= 0 else None
    return item.data(Qt.UserRole) if item else None


def select_record(combo: QComboBox, record_id: int | None, name: str) -> None:
    """Preselect a record in an edit form. A deactivated customer/supplier is not
    in the list, so it is added; otherwise saving would silently move the record
    to whoever is first."""
    if record_id is None:
        return
    i = combo.findData(record_id)
    if i < 0:
        combo.addItem(f"{name or 'Unknown'} (inactive)", record_id)
        i = combo.count() - 1
    combo.setCurrentIndex(i)


def open_as_pdf(parent, report: dict, company: dict, stem: str,
                error_title: str = "Print failed") -> None:
    """Write the report to a temporary PDF and open it for printing."""
    try:
        path = to_pdf(report, company, os.path.join(
            tempfile.gettempdir(), f"{stem}_{datetime.now():%Y%m%d_%H%M%S}.pdf"))
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))
    except Exception as exc:
        _log.exception("print of report %s failed", report.get("key"))
        QMessageBox.warning(parent, error_title, str(exc))


def export_report(parent, report: dict, company: dict, fmt: str, stem: str,
                  what: str) -> None:
    """fmt 'xlsx': ask where to save, then open it. fmt 'pdf': open for printing."""
    if fmt != "xlsx":
        open_as_pdf(parent, report, company, stem, "Export failed")
        return
    try:
        suggested = str(Path.home() / f"{stem}_{datetime.now():%Y%m%d_%H%M%S}.xlsx")
        chosen, _ = QFileDialog.getSaveFileName(
            parent, f"Save {what} as", suggested, "Excel files (*.xlsx)")
        if not chosen:
            return
        path = to_xlsx(report, company, chosen)
        QMessageBox.information(parent, "Exported", f"Saved to:\n{path}")
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))
    except Exception as exc:
        _log.exception("Excel export of report %s failed", report.get("key"))
        QMessageBox.warning(parent, "Export failed", str(exc))


class PagedListMixin:
    """Prev/Next paging over `self.table`. The screen provides `_reload()`, which
    reads one page and sets `self._total`."""

    page_size = 25
    row_noun = "items"
    _page = 0
    _total = 0

    def _add_pager(self, footer: QHBoxLayout) -> None:
        self.prev_btn = QPushButton("‹ Prev")
        self.prev_btn.setObjectName("Secondary")
        self.prev_btn.clicked.connect(self._prev)
        self.page_label = QLabel("")
        self.page_label.setObjectName("Muted")
        self.next_btn = QPushButton("Next ›")
        self.next_btn.setObjectName("Secondary")
        self.next_btn.clicked.connect(self._next)
        footer.addWidget(self.prev_btn)
        footer.addWidget(self.page_label)
        footer.addWidget(self.next_btn)

    def _update_pagination(self) -> None:
        pages = max(1, (self._total + self.page_size - 1) // self.page_size)
        self.page_label.setText(
            f"Page {self._page + 1} of {pages}   ({self._total} {self.row_noun})")
        self.prev_btn.setEnabled(self._page > 0)
        self.next_btn.setEnabled(self._page + 1 < pages)

    def _prev(self) -> None:
        if self._page > 0:
            self._page -= 1
            self._reload()

    def _next(self) -> None:
        if (self._page + 1) * self.page_size < self._total:
            self._page += 1
            self._reload()

    def _reset_and_reload(self) -> None:
        self._page = 0
        self._reload()

    def _on_date_toggle(self) -> None:
        on = self.f_bydate.isChecked()
        self.f_from.setEnabled(on)
        self.f_to.setEnabled(on)
        self._reset_and_reload()

    def _selected_id(self) -> int | None:
        return selected_row_id(self.table)

    def _toggle_sort(self, key: str | None) -> None:
        """Clicking a heading sorts by it; clicking it again flips the order."""
        if not key:
            return
        flip = self._sort_by == key and self._sort_dir == "asc"
        self._sort_by, self._sort_dir = key, "desc" if flip else "asc"
        self._reset_and_reload()
