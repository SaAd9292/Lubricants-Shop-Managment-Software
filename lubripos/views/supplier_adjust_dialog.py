"""Supplier balance adjustment dialog: manually correct what the shop owes a
supplier to the true, agreed figure.

This is a reconciliation tool, NOT a payment or a purchase. It moves only the
payable balance — it never touches cash, stock or profit. Every adjustment
captures a mandatory reason and is written to the audit log by the service, so
each correction stays traceable.

The user enters a positive amount and a direction (increase / decrease what we
owe); the dialog hands the controller a SIGNED decimal (+ raises the balance
owed, − lowers it), matching the balance formula's direction.
"""
from __future__ import annotations

from PySide6.QtCore import QDate
from PySide6.QtWidgets import (
    QAbstractSpinBox, QComboBox, QDateEdit, QDialog, QDoubleSpinBox, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
)

REASONS = [
    "Opening balance correction",
    "Reconcile to supplier statement",
    "Supplier discount (off-system)",
    "Write-off / rounding",
    "Duplicate or wrong entry correction",
    "Other",
]


class SupplierAdjustDialog(QDialog):
    def __init__(self, parent, supplier_name: str, current_balance_minor: int,
                 fmt) -> None:
        super().__init__(parent)
        self._fmt = fmt                       # controller.fmt (minor -> text)
        self._current = int(current_balance_minor)
        self.setWindowTitle(f"Adjust balance — {supplier_name}")
        self.setMinimumWidth(400)
        form = QFormLayout(self)
        form.setSpacing(10)

        cur = QLabel(self._fmt(self._current))
        cur.setStyleSheet("font-weight:600;")
        form.addRow("Current balance owed", cur)

        # Direction: decrease (−) is first/default — most corrections lower an
        # overstated balance; the signed amount is derived from this.
        self.direction = QComboBox()
        self.direction.addItem("Decrease what we owe (−)", -1)
        self.direction.addItem("Increase what we owe (+)", +1)
        form.addRow("Direction", self.direction)

        self.amount = QDoubleSpinBox()
        self.amount.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.amount.setDecimals(2)
        self.amount.setMaximum(1_000_000_000)
        self.amount.setMinimum(0.0)
        self.amount.setSpecialValueText(" ")   # blank at zero
        self.amount.setValue(0.0)
        form.addRow("Amount", self.amount)

        self.preview = QLabel()
        self.preview.setStyleSheet("color:#64748b;")
        form.addRow("", self.preview)

        self.reason = QComboBox()
        self.reason.setEditable(True)
        self.reason.addItems(REASONS)
        self.reason.setCurrentIndex(0)
        form.addRow("Reason *", self.reason)

        self.notes = QLineEdit()
        self.notes.setPlaceholderText("Optional note (reference, who agreed it…)")
        form.addRow("Notes", self.notes)

        self.date = QDateEdit()
        self.date.setCalendarPopup(True)
        self.date.setDisplayFormat("yyyy-MM-dd")
        self.date.setMaximumDate(QDate.currentDate())   # no future-dated corrections
        self.date.setDate(QDate.currentDate())
        form.addRow("Date", self.date)

        self.amount.valueChanged.connect(self._update_preview)
        self.direction.currentIndexChanged.connect(self._update_preview)
        self._update_preview()

        bar = QHBoxLayout()
        bar.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.setObjectName("Secondary")
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        save = QPushButton("Save adjustment")
        save.setObjectName("Success")
        save.setDefault(True)
        save.clicked.connect(self._save)
        bar.addWidget(cancel)
        bar.addWidget(save)
        form.addRow(bar)

    def _signed_minor_preview(self) -> int:
        sign = self.direction.currentData()
        # preview uses the spin box's own 2-dp rounding; the authoritative
        # conversion happens in the controller via to_minor on the signed value.
        return int(round(self.amount.value() * 100)) * sign

    def _update_preview(self) -> None:
        new_bal = self._current + self._signed_minor_preview()
        self.preview.setText(f"New balance owed: {self._fmt(new_bal)}")

    def _save(self) -> None:
        if self.amount.value() <= 0:
            QMessageBox.information(self, "Amount required",
                                    "Enter an adjustment amount greater than zero.")
            return
        if not self.reason.currentText().strip():
            QMessageBox.warning(self, "Reason required",
                                "Please give a reason for the adjustment.")
            return
        self.accept()

    def values(self) -> dict:
        """Signed decimal amount (+ owe more / − owe less), reason, notes, date."""
        sign = self.direction.currentData()
        return {"amount": self.amount.value() * sign,
                "reason": self.reason.currentText().strip(),
                "notes": self.notes.text().strip(),
                "date": self.date.date().toString("yyyy-MM-dd")}
