"""Headless structural guard for the Qt views.

PySide6 cannot be imported in CI/sandbox (no libEGL), so a view that *parses*
fine can still be broken at runtime — e.g. a dialog class accidentally inserted
mid-class, which silently re-parents the methods below it onto the wrong class
and crashes the moment the view is constructed. py_compile and pyflakes do NOT
catch that.

This test parses each view with `ast` (no import, no Qt) and asserts that the
expected methods are defined on the expected class. It is deliberately cheap and
import-free so it runs everywhere.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VIEWS = ROOT / "lubripos" / "views"

PASS, FAIL = "\033[92mPASS\033[0m", "\033[91mFAIL\033[0m"
_r: list[bool] = []


def check(c, label):
    _r.append(bool(c))
    print(f"  {PASS if c else FAIL}  {label}")


def class_methods(path: Path, cls: str) -> set[str]:
    """Methods of `cls`, including those from shared base classes in views/."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported = {a.name: VIEWS / f"{n.module}.py" for n in tree.body
                if isinstance(n, ast.ImportFrom) and n.level == 1 and n.module
                for a in n.names}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == cls:
            found = {m.name for m in node.body if isinstance(m, ast.FunctionDef)}
            for base in node.bases:
                if isinstance(base, ast.Name):
                    found |= class_methods(imported.get(base.id, path), base.id)
            return found
    return set()


# (file, class, [methods that MUST exist on that class or a shared base of it])
EXPECTED = [
    ("returns_view.py", "ReturnsView",
     ["_build_ui", "_fetch", "_process", "_row_refund", "_no_receipt_return",
      "_reload_history", "_sync_hist_btns", "_selected_return_id",
      "_edit_selected", "_reverse_selected", "_view_details"]),
    ("returns_view.py", "ReturnEditDialog", ["values"]),
    ("returns_view.py", "ReturnDetailDialog", ["__init__"]),
    ("cash_recovery_view.py", "CashRecoveryView",
     ["_build_ui", "_record", "_open_history", "_sync_customer", "_on_mode_changed"]),
    ("cash_recovery_view.py", "RecoveryHistoryPanel",
     ["_reload", "_edit", "_reverse", "_sync_btn", "_selected", "_print", "refresh"]),
    ("cash_recovery_view.py", "RecoveryEditDialog", ["values", "_on_accept"]),
    ("supplier_payments_dialog.py", "SupplierPaymentsDialog",
     ["_build", "_reload", "_sync_btns", "_selected_id", "_reverse", "_edit",
      "_export"]),
    ("supplier_payments_dialog.py", "SupplierPaymentEditDialog",
     ["values", "_on_accept"]),
    ("pos_view.py", "POSView",
     ["_build_ui", "showEvent", "hideEvent", "eventFilter", "_advance",
      "_handle_scan", "_add_scanned", "_picked_date", "_set_today", "_add_line", "_render_cart", "_on_cell",
      "_save", "_reset", "_refresh_products", "_refresh_customers",
      "_update_totals", "_update_cust_balance", "_on_method_changed"]),
    ("day_close_widget.py", "DayCloseWidget",
     ["render", "_add_section", "_fill_table"]),
    ("expenses_view.py", "ExpensesView",
     ["_build_ui", "_record", "_open_history", "_load_categories",
      "eventFilter"]),
    ("expenses_view.py", "ExpenseHistoryDialog",
     ["_reload", "_populate", "_edit_selected", "_delete_selected", "_sync_btns"]),
    ("payables_view.py", "RecordPaymentDialog",
     ["_on_add_another", "values"]),
    ("payables_view.py", "LedgerDialog", ["_reload", "_on_toggle"]),
    ("backdate_entry_view.py", "BackdateEntryView",
     ["_build_ui", "eventFilter", "_advance", "_add_line", "_render_cart", "_on_cell",
      "_save", "_reset", "_refresh_products", "_refresh_customers",
      "_update_totals", "_update_cust_balance", "_on_method_changed"]),
    ("sales_view.py", "SalesView",
     ["_reload", "_prev", "_next", "_update_pagination", "_selected_id"]),
    ("new_purchase_dialog.py", "NewPurchaseDialog",
     ["_build_ui", "_refresh_products", "_on_pick", "_pieces", "_update_unit_hint",
      "eventFilter", "_add_line", "_render_cart", "_recompute", "_update_credit",
      "_load_for_edit", "_edit_cart_row", "_reset_entry", "_confirm_edit", "_save"]),
    ("purchase_return_dialog.py", "PurchaseReturnDialog",
     ["_build_ui", "_refresh_products", "_on_pick", "_pieces", "_update_unit_hint",
      "eventFilter", "_add_line", "_render_cart", "_process"]),
    ("purchases_view.py", "SupplierReturnsDialog",
     ["_reload", "_on_toggle", "_sync_btns", "_selected_id", "_view", "_edit",
      "_delete"]),
    ("purchases_view.py", "_ReturnEditDialog", ["values"]),
    ("quick_price_dialog.py", "QuickPriceDialog",
     ["_refresh_products", "_resolve", "_take", "eventFilter", "_save"]),
    ("products_view.py", "ProductsView",
     ["_build_ui", "_populate", "_on_double_click", "_edit_selected",
      "_adjust_selected", "_correct_opening_selected", "_delete_selected"]),
    ("opening_stock_dialog.py", "OpeningStockDialog",
     ["_build_ui", "_new_opening", "_update_preview", "_save"]),
]


def main() -> int:
    print("\n[views] methods are defined on the correct class (no split-class bug)")
    for fname, cls, methods in EXPECTED:
        present = class_methods(VIEWS / fname, cls)
        missing = [m for m in methods if m not in present]
        check(not missing, f"{cls} has {len(methods)} expected methods"
              + (f"  — MISSING {missing}" if missing else ""))

    n = sum(_r)
    print(f"\n==== {n}/{len(_r)} checks passed ====")
    return 0 if n == len(_r) else 1


if __name__ == "__main__":
    sys.exit(main())
