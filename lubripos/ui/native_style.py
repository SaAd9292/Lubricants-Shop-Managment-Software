"""Traditional desktop styling for individual screens/dialogs.

Some data-entry screens (Past-Date Sale, Return without receipt) deliberately
use a flat, compact desktop look instead of the app-wide modern theme. The
stylesheet returned here is scoped to one widget's objectName (every rule is
prefixed with ``#<scope>``) so it outranks the global theme by specificity and
never leaks to other screens.

Dropdown / stepper / date arrows use small generated PNGs: the CSS
border-triangle trick the global theme relies on renders as a stray "dot" on
Windows.
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPainter, QPixmap, QPolygonF

_QSS_TEMPLATE = """
#@@SCOPE@@ { background: #eeeeee; }
#@@SCOPE@@ QLabel { background: transparent; color: #1e1e1e; font-size: 13px; }
#@@SCOPE@@ QLabel#PageTitle { font-size: 16px; font-weight: 600; color: #1e1e1e; }
#@@SCOPE@@ QLabel#Muted { color: #5a5a5a; font-size: 12px; }

#@@SCOPE@@ QLineEdit, #@@SCOPE@@ QComboBox,
#@@SCOPE@@ QSpinBox, #@@SCOPE@@ QDoubleSpinBox, #@@SCOPE@@ QDateEdit {
    background: #ffffff; border: 1px solid #a8a8a8; border-radius: 3px;
    padding: 2px 6px; min-height: 0; color: #1e1e1e; font-size: 13px;
    selection-background-color: #cfe3ff; selection-color: #000000;
}
#@@SCOPE@@ QLineEdit:focus, #@@SCOPE@@ QComboBox:focus,
#@@SCOPE@@ QSpinBox:focus, #@@SCOPE@@ QDoubleSpinBox:focus, #@@SCOPE@@ QDateEdit:focus {
    border: 1px solid #3c7fd0; background: #ffffff;
}
#@@SCOPE@@ QComboBox, #@@SCOPE@@ QDateEdit { padding-right: 22px; }
#@@SCOPE@@ QComboBox::drop-down, #@@SCOPE@@ QDateEdit::drop-down {
    subcontrol-origin: padding; subcontrol-position: top right;
    width: 20px; border: none; border-left: 1px solid #d0d0d0;
}
#@@SCOPE@@ QComboBox::down-arrow, #@@SCOPE@@ QDateEdit::down-arrow {
    image: url("@@DOWN@@"); width: 10px; height: 6px; border: none;
}
/* combobox-popup: 0 makes the dropdown a plain, self-sizing list instead of a
   scrollable viewport. Without it, a stylesheet'd QComboBox mis-sizes the popup
   and shows a scroll arrow even with only 1-2 items (e.g. "Credit to customer
   account" getting clipped under an arrow). */
#@@SCOPE@@ QComboBox { combobox-popup: 0; }
#@@SCOPE@@ QComboBox QAbstractItemView {
    background: #ffffff; color: #1e1e1e; border: 1px solid #a8a8a8;
    selection-background-color: #cfe3ff; selection-color: #000000;
}
#@@SCOPE@@ QComboBox QAbstractItemView::item { min-height: 24px; padding: 2px 8px; }
#@@SCOPE@@ QSpinBox { padding: 0 0 0 6px; }
#@@SCOPE@@ QSpinBox::up-button, #@@SCOPE@@ QSpinBox::down-button {
    subcontrol-origin: padding; width: 18px; border: none;
    border-left: 1px solid #d0d0d0; background: #f4f4f4;
}
#@@SCOPE@@ QSpinBox::up-button { subcontrol-position: top right; border-top-right-radius: 2px; }
#@@SCOPE@@ QSpinBox::down-button { subcontrol-position: bottom right; border-bottom-right-radius: 2px; }
#@@SCOPE@@ QSpinBox::up-button:hover, #@@SCOPE@@ QSpinBox::down-button:hover { background: #e6e6e6; }
#@@SCOPE@@ QSpinBox::up-arrow { image: url("@@UP@@"); width: 8px; height: 5px; border: none; }
#@@SCOPE@@ QSpinBox::down-arrow { image: url("@@DOWN@@"); width: 8px; height: 5px; border: none; }
#@@SCOPE@@ QSpinBox#NoBtn, #@@SCOPE@@ QDoubleSpinBox { padding-right: 6px; }

#@@SCOPE@@ QPushButton {
    background: #e4e4e4; color: #1e1e1e; border: 1px solid #a8a8a8;
    border-radius: 3px; padding: 2px 10px; font-size: 13px; font-weight: 400; min-height: 0;
}
#@@SCOPE@@ QPushButton:hover { background: #ececec; border-color: #8f8f8f; }
#@@SCOPE@@ QPushButton:pressed { background: #d6d6d6; }
#@@SCOPE@@ QPushButton:disabled { background: #ececec; color: #9a9a9a; border-color: #c8c8c8; }
#@@SCOPE@@ QPushButton#Secondary {
    background: #e4e4e4; color: #1e1e1e; border: 1px solid #a8a8a8; font-weight: 400;
}
#@@SCOPE@@ QPushButton#Secondary:hover { background: #ececec; border-color: #8f8f8f; }

#@@SCOPE@@ QTableWidget, #@@SCOPE@@ QTableView {
    background: #ffffff; color: #1e1e1e; gridline-color: #d8d8d8; font-size: 13px;
    border: 1px solid #a8a8a8; alternate-background-color: #ffffff; outline: none;
}
#@@SCOPE@@ QHeaderView::section {
    background: #f2f2f2; color: #1e1e1e; border: none;
    border-right: 1px solid #d8d8d8; border-bottom: 1px solid #c2c2c2;
    padding: 2px 6px; font-weight: 600; font-size: 13px;
}
#@@SCOPE@@ QTableView::item { padding: 1px 6px; border: none; }
#@@SCOPE@@ QTableCornerButton::section {
    background: #f2f2f2; border: none; border-right: 1px solid #d8d8d8;
    border-bottom: 1px solid #c2c2c2;
}
"""

_arrow_cache: dict[str, str] = {}


def _arrow_png(direction: str) -> str:
    """Path to a small dark arrow PNG ("up"/"down"), drawn once per run into
    the temp folder (no packaged assets needed). Drawn at 2x for HiDPI."""
    if direction in _arrow_cache:
        return _arrow_cache[direction]
    folder = Path(tempfile.gettempdir()) / "penguix_ui"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"arrow_{direction}.png"
    pm = QPixmap(20, 12)
    pm.fill(Qt.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor("#4a4a4a"))
    pts = ([(2, 2), (18, 2), (10, 10)] if direction == "down"
           else [(2, 10), (18, 10), (10, 2)])
    painter.drawPolygon(QPolygonF([QPointF(x, y) for x, y in pts]))
    painter.end()
    pm.save(str(path), "PNG")
    _arrow_cache[direction] = path.as_posix()
    return _arrow_cache[direction]


def native_qss(scope: str) -> str:
    """Stylesheet for the widget whose objectName is ``scope`` (and its
    children). Requires a running QApplication (draws the arrow images)."""
    return (_QSS_TEMPLATE.replace("@@SCOPE@@", scope)
            .replace("@@DOWN@@", _arrow_png("down"))
            .replace("@@UP@@", _arrow_png("up")))
