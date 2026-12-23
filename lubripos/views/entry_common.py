"""Pieces shared by every screen where a product is typed, counted in pieces or
cartons, and added to a cart: the sale screens (sale_entry_base), purchases,
purchase returns and no-receipt returns.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable

from PySide6.QtCore import QStringListModel, Qt
from PySide6.QtWidgets import (
    QCompleter, QLineEdit, QTableWidget, QTableWidgetItem, QWidget,
)

from ..core.i18n import tr

ALL_ROWS = 100_000      # "everything" for the type-ahead lists


def type_ahead(parent: QWidget, field: QLineEdit,
               on_pick: Callable[[str], None] | None = None) -> QCompleter:
    """A 'contains', case-insensitive suggestion list under `field`."""
    c = QCompleter(parent)
    c.setCaseSensitivity(Qt.CaseInsensitive)
    c.setFilterMode(Qt.MatchContains)
    c.setCompletionMode(QCompleter.PopupCompletion)
    c.setMaxVisibleItems(10)
    field.setCompleter(c)
    if on_pick is not None:
        c.activated[str].connect(on_pick)
    return c


def load_type_ahead(completer: QCompleter, rows: Iterable[dict]) -> dict[str, dict]:
    """Fill `completer` with the rows' names and return {lower-case name: row},
    used to turn the typed text back into a record. First of a name wins."""
    index: dict[str, dict] = {}
    names: list[str] = []
    for row in rows:
        key = (row.get("name") or "").lower()
        if key and key not in index:
            index[key] = row
            names.append(row["name"])
    completer.setModel(QStringListModel(names, completer))
    return index


def fill_cart(table: QTableWidget, rows: list[list[str]]) -> None:
    """Draw a read-only cart. Each row is [name, number…, number]; the red ✕ that
    removes the line is added as the last column."""
    table.setRowCount(len(rows))
    for r, cells in enumerate(rows):
        for c, text in enumerate(cells):
            item = QTableWidgetItem(text)
            if c:
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            table.setItem(r, c, item)
        remove = QTableWidgetItem("✕")
        remove.setTextAlignment(Qt.AlignCenter)
        remove.setForeground(Qt.red)
        table.setItem(r, len(cells), remove)


def units_per_carton(product: dict | None) -> int:
    return max(1, int((product or {}).get("units_per_carton") or 1))


class ProductEntryMixin:
    """Product type-ahead + Piece/Carton handling. The screen provides
    self.controller, self.prod, self.qty, self.unit, self.unit_hint and
    self._suggest."""

    def _refresh_products(self) -> None:
        """(Re)build the type-ahead index of product names."""
        self._name_index = load_type_ahead(
            self._suggest, self.controller.search_products("", limit=ALL_ROWS))

    def _current_product(self) -> dict | None:
        return self._name_index.get(self.prod.text().strip().lower())

    def _is_carton(self) -> bool:
        return self.unit.currentData() == "carton"

    def _pieces(self) -> int:
        """Entered quantity in pieces (cartons × units-per-carton)."""
        entered = int(self.qty.value())
        return entered * units_per_carton(self._current_product()) \
            if self._is_carton() else entered

    def _update_unit_hint(self) -> None:
        """Show the selected product's carton size next to the unit selector, so
        the operator knows what a carton means."""
        upc = units_per_carton(self._current_product())
        if upc > 1:
            self.unit_hint.setText(tr("1 carton = ") + f"{upc} " + tr("pcs"))
        elif self._is_carton():
            self.unit_hint.setText(tr("(not sold in cartons)"))
        else:
            self.unit_hint.setText("")
