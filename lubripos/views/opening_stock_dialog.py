"""Opening-stock correction dialog: fix a product's OPENING stock baseline.

Opening stock is what the product started from before any purchase/sale. It is
NOT the live count — stock_qty is. Correcting it here shifts the current count by
the SAME difference and nothing else, so recorded purchases/sales stay intact.
The dialog shows a live "current stock: X -> Y" preview so the owner sees exactly
how the running count will move BEFORE saving (answering "make sure it doesn't
mess the count"). A reason is required and every correction is audited via the
controller/service under the OPENING_CORRECTION action.
"""
from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QMessageBox,
    QPushButton, QVBoxLayout,
)

from ..controllers.product_controller import ProductController
from ..core.packs import fmt_packs
from ..ui.widgets import CartonQtyEntry

REASONS = ["Opening stock mis-entry (wrong sign / number)",
           "Opening balance (owed to warehouse)",
           "Stock-take baseline correction", "Other"]


class OpeningStockDialog(QDialog):
    def __init__(self, controller: ProductController, product_id: int) -> None:
        super().__init__()
        self.controller = controller
        self.product_id = product_id
        self.product = controller.get(product_id)
        self.upc = max(1, int(self.product.get("units_per_carton") or 1))
        self.old_opening = int(self.product.get("opening_stock_qty") or 0)
        self.cur_stock = int(self.product["stock_qty"])
        self.setWindowTitle("Correct Opening Stock")
        self.setMinimumWidth(500)
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 22, 22, 22)
        form = QFormLayout()
        form.setSpacing(10)

        name = QLabel(self.product["name"])
        name.setStyleSheet("font-weight: 600;")
        form.addRow("Product", name)
        form.addRow("Current opening", QLabel(fmt_packs(self.old_opening, self.upc)))
        form.addRow("Current stock (now)", QLabel(fmt_packs(self.cur_stock, self.upc)))

        self.qty = CartonQtyEntry(self.upc)
        self.qty.set_total(abs(self.old_opening))      # entry holds the magnitude
        label = f"New opening ({self.upc}/ctn) *" if self.upc > 1 else "New opening qty *"
        form.addRow(label, self.qty)

        # negative opening: stock already sold from the distribution warehouse
        # before its purchase was booked (the mirror of the +1/-1 mistake).
        self.neg = QCheckBox("Negative — opening owed to the warehouse")
        self.neg.setChecked(self.old_opening < 0)
        form.addRow("", self.neg)

        # Live preview of how the running count moves — the safety check.
        self.preview = QLabel()
        self.preview.setWordWrap(True)
        self.preview.setStyleSheet("color:#0f766e; font-weight:600;")
        form.addRow("", self.preview)
        self.qty.valueChanged.connect(self._update_preview)
        self.neg.toggled.connect(self._update_preview)
        self._update_preview()

        self.reason = QComboBox()
        self.reason.setEditable(True)
        self.reason.addItems(REASONS)
        self.reason.setCurrentIndex(0)
        form.addRow("Reason *", self.reason)
        root.addLayout(form)

        actions = QHBoxLayout()
        actions.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.setObjectName("Secondary")
        cancel.clicked.connect(self.reject)
        save = QPushButton("Save correction")
        save.setDefault(True)
        save.clicked.connect(self._save)
        actions.addWidget(cancel)
        actions.addWidget(save)
        root.addLayout(actions)

    def _new_opening(self) -> int:
        mag = self.qty.total_pieces()
        return -mag if self.neg.isChecked() else mag

    def _update_preview(self) -> None:
        new_opening = self._new_opening()
        delta = new_opening - self.old_opening
        new_stock = self.cur_stock + delta
        if delta == 0:
            self.preview.setText("Current stock unchanged "
                                 f"({fmt_packs(self.cur_stock, self.upc)})")
        else:
            self.preview.setText(
                f"Current stock: {fmt_packs(self.cur_stock, self.upc)}  →  "
                f"{fmt_packs(new_stock, self.upc)}   (purchases & sales untouched)")

    def _save(self) -> None:
        reason = self.reason.currentText().strip()
        if not reason:
            QMessageBox.warning(self, "Reason required",
                                "Please give a reason for the correction.")
            return
        ok, msg, _ = self.controller.correct_opening(
            self.product_id, self._new_opening(), reason)
        if ok:
            self.accept()
        else:
            QMessageBox.warning(self, "Could not correct opening stock", msg)
