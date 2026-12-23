"""Back-date Entry: a fast, keyboard-driven form for keying old paper bills.

Built for volume and for the keyboard — the operator never needs the mouse.
Pressing Enter walks the focus down the fields in order:

    Day → Month → Year → Payment → Customer → Product → Qty → Amount

Enter on Amount adds the line to the bill and jumps back to Product for the next
item; Enter on an empty Product box saves the whole bill (Ctrl+Enter also saves,
Esc-style Reset clears it). Every bill is recorded on its real date via
SaleController.record_backdated_sale, which decrements stock without blocking on
shortfalls (a short line goes negative until its purchase is keyed) and reports
any short line. Admin-only; only ever mounted inside the Admin Panel.

The form itself is shared with the POS (sale_entry_base); this screen adds the
date row and saves through the back-dated path.
"""
from __future__ import annotations

from PySide6.QtCore import QDate, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QGridLayout, QHBoxLayout, QLineEdit, QMessageBox, QSpinBox, QWidget,
)

from ..core.i18n import tr
from ..ui.toast import show_toast
from .sale_entry_base import EntryMetrics, SaleEntryBase


class BackdateEntryView(SaleEntryBase):
    METRICS = EntryMetrics(
        content_w=1040, label_w=84, left_w=380, row_h=28, hint_h=16,
        paid_method_w=122, product_min_w=280, qty_w=80, unit_w=96,
        amount_label_w=124, price_w=140, add_w=96,
        cart_h=230, cart_row_h=30, cart_header_h=26, cart_num_w=30,
        cart_cols=(110, 130, 140, 40),
        discount_w=130, reset_w=96, save_size=(170, 38))
    SCOPE = "BdContent"
    KEEP_UNIT = True
    TITLE = "Past-Date Sale"
    HINT = ("Enter moves to the next field. Enter on Amount adds the "
            "item; Enter on an empty Product box (or Ctrl+Enter) saves "
            "the bill. Alt+←/→ changes the day. Select a cart row and "
            "press Delete to remove it.")

    def _build_ui(self) -> None:
        super()._build_ui()
        # one-key day change (no re-typing D/M/Y): Alt+Right = next day, Alt+Left = prev
        QShortcut(QKeySequence("Alt+Right"), self, activated=lambda: self._shift_date(1))
        QShortcut(QKeySequence("Alt+Left"), self, activated=lambda: self._shift_date(-1))

    def _add_header_rows(self, form: QGridLayout, lbl) -> int:
        today = QDate.currentDate()
        # Date: D / M / Y steppers
        self.d_day = QSpinBox(); self.d_day.setRange(1, 31); self.d_day.setValue(today.day())
        self.d_month = QSpinBox(); self.d_month.setRange(1, 12); self.d_month.setValue(today.month())
        self.d_year = QSpinBox(); self.d_year.setRange(2000, today.year()); self.d_year.setValue(today.year())
        date_row = QHBoxLayout()
        date_row.setContentsMargins(0, 0, 0, 0)
        date_row.setSpacing(8)
        for w, ph, wd in ((self.d_day, "D", 76), (self.d_month, "M", 76), (self.d_year, "Y", 96)):
            w.setPrefix(tr(ph) + " ")
            w.setFixedSize(wd, self.METRICS.row_h)
            date_row.addWidget(w)
        date_row.addStretch(1)
        date_wrap = QWidget(); date_wrap.setLayout(date_row)
        form.addWidget(lbl(tr("Date")), 0, 0, Qt.AlignTop)
        form.addWidget(date_wrap, 0, 1, 1, 3, Qt.AlignTop)
        self._header_fields = [self.d_day, self.d_month, self.d_year]
        return 1

    def _first_field(self) -> QWidget:
        return self.d_day

    def _install_key_filters(self) -> None:
        """Route Enter / Delete on the form's own widgets to the base eventFilter.

        Spin boxes deliver the key press to an INTERNAL QLineEdit, and PySide6
        hands event filters a fresh Python wrapper for that child each time, so a
        dict keyed by the widget never matches. Each chain field therefore carries
        its index as a dynamic property (stored on the C++ object), which
        eventFilter reads from the widget or its parent."""
        for w in (*self._chain, self.cart, self.reset_btn, self.save_btn):
            w.installEventFilter(self)
        for w in self._chain:
            inner = w.findChild(QLineEdit)
            if inner is not None and inner is not w:
                inner.installEventFilter(self)

    # -- date ---------------------------------------------------------
    def _bill_date(self) -> str | None:
        """Build 'YYYY-MM-DD' from the D/M/Y steppers, or None if the day is not
        valid for that month/year (e.g. 31 Feb) or the date is in the future."""
        d = QDate(self.d_year.value(), self.d_month.value(), self.d_day.value())
        if not d.isValid() or d > QDate.currentDate():
            return None
        return d.toString("yyyy-MM-dd")

    def _shift_date(self, days: int) -> None:
        """Bump the date by whole days (Alt+Left/Right), so moving to the next
        day is one keystroke instead of re-typing D/M/Y. Clamps to a valid date
        and never goes into the future."""
        d = QDate(self.d_year.value(), self.d_month.value(), self.d_day.value())
        if not d.isValid():
            d = QDate.currentDate()
        d = d.addDays(days)
        today = QDate.currentDate()
        if d > today:
            d = today
        if d.year() < 2000:
            return
        for w in (self.d_day, self.d_month, self.d_year):
            w.blockSignals(True)
        self.d_year.setValue(d.year())
        self.d_month.setValue(d.month())
        self.d_day.setValue(d.day())
        for w in (self.d_day, self.d_month, self.d_year):
            w.blockSignals(False)
        self._say(tr("Date: ") + d.toString("dd MMM yyyy"))

    # -- save ---------------------------------------------------------
    def _save(self) -> None:
        problem = self._bill_problem()
        sale_date = self._bill_date()
        if problem is None and sale_date is None:
            problem = tr("That date is not valid (check the day/month, and it "
                         "cannot be in the future).")
            self.d_day.setFocus()
        if problem:
            self._say(problem, error=True)
            return
        ok, msg, summary = self.controller.record_backdated_sale(
            sale_date=sale_date, **self._bill_fields())
        if not ok:
            QMessageBox.warning(self, tr("Bill not saved"), msg)
            return
        inv = summary.get("invoice_no", "")
        total_txt = self.controller.fmt(summary.get("grand_total_minor", 0))
        short = summary.get("short_lines") or []
        note = ""
        if short:
            note = "  " + tr("Stock went negative for: ") + ", ".join(short) + \
                   " " + tr("(it nets back up when that purchase is entered).")
        self._say(tr("Saved bill ") + f"{inv} · {sale_date} · {total_txt}" + note)
        show_toast(self, tr("Saved") + f"  ·  {inv}  ·  {total_txt}")
        self._after_save()
        self.notes.setFocus()       # next bill starts at Description
