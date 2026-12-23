"""Drives the real Purchases screen and purchase dialogs, offscreen, by clicking
their buttons: catches wiring mistakes the service tests can't see.

Needs a PySide6 that can load. Where it can't (the CI runner has no libEGL) the
suite says it was SKIPPED and exits cleanly.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton
except ImportError as exc:
    print(f"SKIPPED: PySide6 can't load here ({exc})")
    sys.exit(0)

from lubripos.app_context import AppContext
from lubripos.config import Config
from lubripos.core.session import CurrentUser, current_session
from lubripos.views import purchases_view
from lubripos.views.new_purchase_dialog import NewPurchaseDialog
from lubripos.views.purchases_view import PurchasesView

PASS, FAIL = "\033[92mPASS\033[0m", "\033[91mFAIL\033[0m"
_r: list[bool] = []
_boxes: list[str] = []          # text of every message box shown
_answer = {"yes": True}


def check(c, label):
    _r.append(bool(c))
    print(f"  {PASS if c else FAIL}  {label}")


def _box(_parent, _title, text, *_a, **_k):
    _boxes.append(text)
    return QMessageBox.Yes if _answer["yes"] else QMessageBox.No


def click(widget, text):
    next(b for b in widget.findChildren(QPushButton) if b.text() == text).click()


def with_dialog(open_it, drive):
    """Run open_it() (which blocks in a modal dialog) and drive that dialog.
    A dialog still open afterwards is closed, so a failure can't hang the run."""
    errors = []

    def go():
        dlg = QApplication.activeModalWidget()
        try:
            drive(dlg)
        except Exception as exc:
            errors.append(exc)
        finally:
            if dlg is not None and dlg.isVisible():
                dlg.reject()
    QTimer.singleShot(0, go)
    open_it()
    if errors:
        raise errors[0]


def double_click_row(dlg, row):
    rect = dlg.table.visualItemRect(dlg.table.item(row, 0))
    QTest.mouseClick(dlg.table.viewport(), Qt.LeftButton, pos=rect.center())
    QTest.mouseDClick(dlg.table.viewport(), Qt.LeftButton, pos=rect.center())


def type_product(dlg, name):
    dlg.prod.setText(name)
    QTest.keyClick(dlg.prod, Qt.Key_Return)


def main() -> int:
    app = QApplication.instance() or QApplication([])   # noqa: F841 (keep alive)
    for kind in ("question", "information", "warning"):
        setattr(QMessageBox, kind, staticmethod(_box))
    purchases_view.require_admin_password = lambda *_a: True

    ctx = AppContext(Config(data_root=Path(tempfile.mkdtemp())))
    current_session.login(CurrentUser(id=1, username="a", full_name="A", role="admin"))
    view = PurchasesView(ctx)
    c = view.controller
    supplier = c.suppliers.create({"name": "ZIC M"})
    zic = c.products.create({"name": "ZIC X7", "purchase_price_minor": 950000,
                             "sale_price_minor": 1100000})
    shell = c.products.create({"name": "SHELL HX7", "purchase_price_minor": 980000,
                               "sale_price_minor": 1200000})
    c.products.adjust_stock(zic, -4, "sold before its bill")

    def stock(p):
        return c.products.get(p)["stock_qty"]

    def newest():
        return c.get(c.list()["rows"][0]["id"])

    print("\n[screen] New Purchase")

    def enter(dlg):
        dlg.supplier.setCurrentIndex(dlg.supplier.findData(supplier))
        type_product(dlg, "SHELL HX7")
        dlg.qty.setValue(4)
        dlg.cost.setValue(9547.25)
        click(dlg, "Add item")
        dlg.notes.setText("first note")
        click(dlg, "Save purchase")
    with_dialog(lambda: click(view, "+ New Purchase"), enter)
    bill = newest()
    check(bill["total_minor"] == 3818900 and stock(shell) == 4, "saves the bill and adds stock")
    check(c.products.get(shell)["purchase_price_minor"] == 954725,
          "sets the product's purchase price")

    print("\n[screen] Edit purchase: swap the product")

    def swap(dlg):
        assert isinstance(dlg, NewPurchaseDialog)
        double_click_row(dlg, 0)
        check(dlg.prod.text() == "SHELL HX7" and dlg.qty.value() == 4,
              "double-click loads the line")
        click(dlg, "Save changes")
        check("Update item first" in _boxes[-1], "saving half-way through a line is stopped")
        type_product(dlg, "ZIC X7")
        check(abs(dlg.cost.value() - 9547.25) < 0.001, "changing product keeps the bill's cost")
        click(dlg, "Update item")
        dlg.notes.clear()
        click(dlg, "Save changes")

    view.table.selectRow(0)
    _answer["yes"] = False
    with_dialog(lambda: click(view, "Edit purchase"), swap)
    check(stock(shell) == 4 and stock(zic) == -4 and c.get(bill["id"]) == bill,
          "answering No changes nothing")
    _answer["yes"] = True
    view.table.selectRow(0)
    with_dialog(lambda: click(view, "Edit purchase"), swap)
    after = c.get(bill["id"])
    check("SHELL HX7: 4 to 0" in _boxes[-2] and "ZIC X7: -4 to 0" in _boxes[-2]
          and "Bill total" not in _boxes[-2] and "BELOW ZERO" not in _boxes[-2],
          "the confirmation lists just the two stock changes")
    check(after["items"][0]["product_id"] == zic and stock(zic) == 0 and stock(shell) == 0,
          "saves the swap and both stocks")
    check(after["total_minor"] == bill["total_minor"]
          and after["purchase_date"] == bill["purchase_date"] and after["notes"] is None,
          "total and date stay, a cleared note is cleared")
    check(c.products.get(zic)["purchase_price_minor"] == 950000,
          "the product's purchase price is not changed")

    print("\n[screen] Edit purchase: take off pieces already sold")
    c.products.adjust_stock(zic, 1, "3 sold")

    def cut(dlg):
        double_click_row(dlg, 0)
        dlg.qty.setValue(1)
        dlg.cost.setValue(9000)
        click(dlg, "Update item")
        click(dlg, "Save changes")
    view.table.selectRow(0)
    with_dialog(lambda: click(view, "Edit purchase"), cut)
    check("BELOW ZERO: ZIC X7" in _boxes[-2] and "Bill total" in _boxes[-2],
          "warns about stock and the new total")
    check(stock(zic) == -2 and c.get(bill["id"])["total_minor"] == 900000,
          "then saves: stock -2, total follows the new rate")

    print("\n[screen] Delete purchase")
    view.table.selectRow(0)
    _answer["yes"] = False
    click(view, "Delete purchase")
    check("ZIC X7: -2 to -3" in _boxes[-1], "warns which product goes below zero")
    check(c.list()["total"] == 1 and stock(zic) == -2, "answering No changes nothing")
    _answer["yes"] = True
    click(view, "Delete purchase")
    check(c.list()["total"] == 0 and view.table.rowCount() == 0 and stock(zic) == -3,
          "answering Yes deletes it, with stock already sold")

    print(f"\n==== {sum(_r)}/{len(_r)} checks passed ====")
    ctx.shutdown()
    return 0 if all(_r) else 1


if __name__ == "__main__":
    sys.exit(main())
