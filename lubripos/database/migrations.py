"""Lightweight, idempotent schema migrations for existing databases.

`schema.sql` uses CREATE TABLE IF NOT EXISTS, so it never alters tables that
already exist. Anything that must change on an installed database goes here.
Each migration checks current state before acting, so running on every startup
is safe. app_meta.schema_version records the latest applied version.
"""
from __future__ import annotations

import re

from ..core.logging_config import get_logger
from .connection import Database

log = get_logger(__name__)

CURRENT_VERSION = 38


def run_migrations(db: Database) -> None:
    _migration_2_drop_product_image(db)
    _migration_3_relax_backup_type(db)
    _migration_4_add_product_markup(db)
    _migration_5_payment_accounts(db)
    _migration_6_user_permissions(db)
    _migration_7_partial_returns(db)
    _migration_8_supplier_payables(db)
    _migration_9_customers(db)
    _migration_10_ui_prefs(db)
    _migration_11_product_sort_order(db)
    _migration_12_price_history(db)
    _migration_13_customer_debt(db)
    _migration_14_custpay_account(db)
    _migration_15_opening_debt(db)
    _migration_18_product_packing(db)
    _migration_19_drop_cash_drawer(db)
    _migration_20_customer_address(db)
    _migration_21_supplier_opening(db)
    _migration_22_logo_blob(db)
    _migration_23_theme(db)
    _migration_24_allow_negative_stock(db)
    _migration_25_sale_notes(db)
    _migration_26_discounts(db)
    _migration_27_noreceipt_returns(db)
    _migration_28_cash_opening(db)
    _migration_29_cash_counts(db)
    _migration_30_return_credit_link(db)
    _migration_31_customer_payouts(db)
    _migration_32_customer_opening_date(db)
    _migration_33_purchase_tax(db)
    _migration_34_purchase_returns(db)
    _migration_35_money_transfers(db)
    _migration_36_supplier_adjustments(db)
    _migration_37_opening_stock(db)
    _migration_38_pre_migration_backup_type(db)
    db.execute(
        "INSERT INTO app_meta (key, value) VALUES ('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(CURRENT_VERSION),),
    )


def _column_exists(db: Database, table: str, column: str) -> bool:
    rows = db.query(f"PRAGMA table_info({table})")
    return any(r["name"] == column for r in rows)


def _migration_2_drop_product_image(db: Database) -> None:
    """v2: products.image_path removed (product images feature dropped)."""
    if not _column_exists(db, "products", "image_path"):
        return
    try:
        db.execute("ALTER TABLE products DROP COLUMN image_path")
        log.info("Migration: dropped products.image_path")
    except Exception:
        # DROP COLUMN needs SQLite >= 3.35. If unavailable, leave the column
        # in place (harmless, nullable) rather than fail startup.
        log.warning("Could not drop products.image_path (SQLite too old?); "
                    "leaving it in place - it is unused and harmless.")


def _migration_3_relax_backup_type(db: Database) -> None:
    """v3: allow backup_type 'pre_restore' (added for safety backups).

    The original CHECK only permitted 'auto'/'manual'. Rebuild the (small,
    non-referenced) backups table with the expanded constraint. Idempotent:
    skips if the new value is already allowed.
    """
    row = db.query_one(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='backups'")
    if not row or "pre_restore" in (row["sql"] or ""):
        return
    conn = db.connect()
    conn.executescript(
        """
        CREATE TABLE backups_new (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            file_path       TEXT    NOT NULL,
            file_size_bytes INTEGER,
            backup_type     TEXT    NOT NULL DEFAULT 'manual'
                                CHECK (backup_type IN ('auto','manual','pre_restore')),
            created_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
        );
        INSERT INTO backups_new (id, file_path, file_size_bytes, backup_type, created_by, created_at)
            SELECT id, file_path, file_size_bytes, backup_type, created_by, created_at FROM backups;
        DROP TABLE backups;
        ALTER TABLE backups_new RENAME TO backups;
        """
    )
    log.info("Migration: relaxed backups.backup_type to allow 'pre_restore'")


def _migration_4_add_product_markup(db: Database) -> None:
    """v4: products.markup_bps (markup-over-cost pricing).

    Adds the column, then BACK-FILLS each existing product's implied markup from
    its current sale/cost so prices don't change on the first purchase after the
    upgrade. Products with no cost, or priced at/below cost, keep markup 0 (which
    means 'manual price -- never auto-derived').
    """
    if _column_exists(db, "products", "markup_bps"):
        return
    db.execute(
        "ALTER TABLE products ADD COLUMN markup_bps INTEGER NOT NULL DEFAULT 0")
    db.execute(
        "UPDATE products SET markup_bps = CAST(ROUND("
        "  (sale_price_minor - purchase_price_minor) * 10000.0 / purchase_price_minor"
        ") AS INTEGER) "
        "WHERE purchase_price_minor > 0 AND sale_price_minor > purchase_price_minor")
    log.info("Migration: added products.markup_bps and back-filled implied markup")



def _migration_5_payment_accounts(db: Database) -> None:
    """v5: named payment accounts (multiple Bank/EasyPaisa/JazzCash) + link the
    sale to the account that received the money (name snapshot survives delete)."""
    db.connect().executescript(
        """
        CREATE TABLE IF NOT EXISTS payment_accounts (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            method       TEXT    NOT NULL CHECK (method IN ('Bank','EasyPaisa','JazzCash')),
            name         TEXT    NOT NULL,
            account_no   TEXT,
            is_active    INTEGER NOT NULL DEFAULT 1,
            created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
        );
        CREATE INDEX IF NOT EXISTS idx_payacct_method ON payment_accounts(method);
        """
    )
    if not _column_exists(db, "sales", "payment_account_id"):
        db.execute("ALTER TABLE sales ADD COLUMN payment_account_id INTEGER "
                   "REFERENCES payment_accounts(id) ON DELETE SET NULL")
    if not _column_exists(db, "sales", "payment_account_name"):
        db.execute("ALTER TABLE sales ADD COLUMN payment_account_name TEXT")
    log.info("Migration: added payment_accounts table + sales account link")



def _migration_6_user_permissions(db: Database) -> None:
    """v6: per-user privileges (users.permissions = JSON grant list). Existing
    non-admin accounts are backfilled with the legacy cashier screens so they
    keep working; admins ignore the column entirely."""
    from ..core import permissions as perms
    if not _column_exists(db, "users", "permissions"):
        db.execute("ALTER TABLE users ADD COLUMN permissions TEXT")
    db.execute(
        "UPDATE users SET permissions = ? "
        "WHERE role != 'admin' AND (permissions IS NULL OR permissions = '')",
        (perms.serialize(perms.DEFAULT_CASHIER),))
    log.info("Migration: added users.permissions + backfilled non-admin defaults")



def _migration_7_partial_returns(db: Database) -> None:
    """v7: partial / line-level returns. Adds sale_items.returned_qty plus the
    sale_returns + sale_return_items ledger tables."""
    if not _column_exists(db, "sale_items", "returned_qty"):
        db.execute("ALTER TABLE sale_items ADD COLUMN returned_qty INTEGER NOT NULL DEFAULT 0")
    db.connect().executescript(
        """
        CREATE TABLE IF NOT EXISTS sale_returns (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            sale_id      INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
            return_date  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
            refund_minor INTEGER NOT NULL DEFAULT 0 CHECK (refund_minor >= 0),
            notes        TEXT,
            created_by   INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
        );
        CREATE INDEX IF NOT EXISTS idx_returns_sale ON sale_returns(sale_id);
        CREATE INDEX IF NOT EXISTS idx_returns_date ON sale_returns(return_date);
        CREATE TABLE IF NOT EXISTS sale_return_items (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            return_id        INTEGER NOT NULL REFERENCES sale_returns(id) ON DELETE CASCADE,
            sale_item_id     INTEGER REFERENCES sale_items(id),
            product_id       INTEGER REFERENCES products(id),
            product_name     TEXT    NOT NULL,
            qty              INTEGER NOT NULL CHECK (qty > 0),
            unit_price_minor INTEGER NOT NULL,
            unit_cost_minor  INTEGER NOT NULL DEFAULT 0,
            line_total_minor INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ritems_return ON sale_return_items(return_id);
        """
    )
    log.info("Migration: added partial-return ledger (sale_returns + items)")


def _migration_8_supplier_payables(db: Database) -> None:
    """v8: supplier payables. Adds purchases.amount_paid_minor (BACK-FILLED to
    the full total, so existing purchases are treated as already paid and no
    phantom debt appears on upgrade) plus the supplier_payments ledger."""
    if not _column_exists(db, "purchases", "amount_paid_minor"):
        db.execute("ALTER TABLE purchases ADD COLUMN amount_paid_minor "
                   "INTEGER NOT NULL DEFAULT 0")
        # legacy purchases: assume settled so upgrading never invents payables
        db.execute("UPDATE purchases SET amount_paid_minor = total_minor")
    db.connect().executescript(
        """
        CREATE TABLE IF NOT EXISTS supplier_payments (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            supplier_id  INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
            purchase_id  INTEGER REFERENCES purchases(id) ON DELETE SET NULL,
            amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
            method       TEXT,
            notes        TEXT,
            payment_date TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
            created_by   INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
        );
        CREATE INDEX IF NOT EXISTS idx_suppay_supplier ON supplier_payments(supplier_id);
        CREATE INDEX IF NOT EXISTS idx_suppay_date     ON supplier_payments(payment_date);
        """
    )
    log.info("Migration: added supplier payables (amount_paid + supplier_payments)")


def _migration_9_customers(db: Database) -> None:
    """v9: optional customer directory + purchase history. Adds the customers
    table and links sales to a customer (nullable; walk-in sales stay NULL)."""
    db.connect().executescript(
        """
        CREATE TABLE IF NOT EXISTS customers (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT    NOT NULL,
            phone      TEXT    NOT NULL DEFAULT '',
            notes      TEXT,
            is_active  INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
            created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
            updated_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_customers_name_phone
            ON customers(name COLLATE NOCASE, phone);
        CREATE INDEX IF NOT EXISTS idx_customers_phone ON customers(phone);
        """
    )
    if not _column_exists(db, "sales", "customer_id"):
        db.execute("ALTER TABLE sales ADD COLUMN customer_id INTEGER "
                   "REFERENCES customers(id) ON DELETE SET NULL")
    if not _column_exists(db, "sales", "customer_name"):
        db.execute("ALTER TABLE sales ADD COLUMN customer_name TEXT")
    log.info("Migration: added customers table + sales.customer link")


def _migration_10_ui_prefs(db: Database) -> None:
    """v10: UI preferences on company_settings — language (en/ur) and touch_mode
    (on-screen numeric keypad, since removed; column unused). Both default to the current behaviour."""
    if not _column_exists(db, "company_settings", "language"):
        db.execute("ALTER TABLE company_settings ADD COLUMN language TEXT "
                   "NOT NULL DEFAULT 'en'")
    if not _column_exists(db, "company_settings", "touch_mode"):
        db.execute("ALTER TABLE company_settings ADD COLUMN touch_mode INTEGER "
                   "NOT NULL DEFAULT 0")
    log.info("Migration: added company_settings.language + touch_mode")


def _migration_11_product_sort_order(db: Database) -> None:
    """v11: products.sort_order — a manual display order so the owner can arrange
    the product list to match a supplier's paper price sheet. Back-fill each
    existing product's order to its id, preserving the current (creation) order."""
    if not _column_exists(db, "products", "sort_order"):
        db.execute("ALTER TABLE products ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0")
        db.execute("UPDATE products SET sort_order = id")
    log.info("Migration: added products.sort_order + back-filled to id")


def _migration_12_price_history(db: Database) -> None:
    """v12: product_price_history — log every price change so a price list can be
    reconstructed 'as of' a past date. Back-fill one baseline row per existing
    product using its CURRENT prices, effective from its created_at (we have no
    older data, so as-of dates before the first real change show today's price)."""
    db.connect().executescript(
        """
        CREATE TABLE IF NOT EXISTS product_price_history (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id           INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
            purchase_price_minor INTEGER NOT NULL DEFAULT 0,
            sale_price_minor     INTEGER NOT NULL DEFAULT 0,
            changed_by           INTEGER REFERENCES users(id) ON DELETE SET NULL,
            changed_at           TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
        );
        CREATE INDEX IF NOT EXISTS idx_pph_product ON product_price_history(product_id, changed_at);
        """
    )
    db.execute(
        "INSERT INTO product_price_history "
        "(product_id, purchase_price_minor, sale_price_minor, changed_at) "
        "SELECT id, purchase_price_minor, sale_price_minor, created_at FROM products p "
        "WHERE NOT EXISTS (SELECT 1 FROM product_price_history h WHERE h.product_id = p.id)")
    log.info("Migration: added product_price_history + baseline back-fill")


def _migration_13_customer_debt(db: Database) -> None:
    """v13: customer credit ('udhaar'). A Debt-method sale is unpaid and sits on
    the customer's tab; repayments live in customer_payments."""
    db.connect().executescript(
        """
        CREATE TABLE IF NOT EXISTS customer_payments (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id  INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
            sale_id      INTEGER REFERENCES sales(id) ON DELETE SET NULL,
            amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
            method       TEXT,
            notes        TEXT,
            payment_date TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
            created_by   INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
        );
        CREATE INDEX IF NOT EXISTS idx_custpay_customer ON customer_payments(customer_id);
        CREATE INDEX IF NOT EXISTS idx_custpay_date     ON customer_payments(payment_date);
        """
    )
    log.info("Migration: added customer_payments (customer credit / debt)")


def _migration_14_custpay_account(db: Database) -> None:
    """v14: record WHICH account a debt repayment landed in (e.g. a specific
    EasyPaisa / bank account), mirroring how sales store the account."""
    if not _column_exists(db, "customer_payments", "account_id"):
        db.execute("ALTER TABLE customer_payments ADD COLUMN account_id INTEGER "
                   "REFERENCES payment_accounts(id) ON DELETE SET NULL")
    if not _column_exists(db, "customer_payments", "account_name"):
        db.execute("ALTER TABLE customer_payments ADD COLUMN account_name TEXT")
    log.info("Migration: added customer_payments.account_id + account_name")


def _migration_15_opening_debt(db: Database) -> None:
    """v15: opening balance a customer already owed on paper before going digital.
    Added to their balance_owed alongside on-system Debt sales."""
    if not _column_exists(db, "customers", "opening_debt_minor"):
        db.execute("ALTER TABLE customers ADD COLUMN opening_debt_minor "
                   "INTEGER NOT NULL DEFAULT 0")
    log.info("Migration: added customers.opening_debt_minor")


def _migration_18_product_packing(db: Database) -> None:
    """v18: structured packing so the catalog mirrors a manufacturer price list.

      * series           - product tier/line (e.g. Platinum, Gold, Fighter).
      * pack_size         - the pack the product is sold in (e.g. '1 L', '4 L').
      * units_per_carton  - how many packs make a full carton (>= 1); lets the
                            shop sell a whole carton in one action at POS.

    All nullable / defaulted so existing products are unaffected."""
    if not _column_exists(db, "products", "series"):
        db.execute("ALTER TABLE products ADD COLUMN series TEXT")
    if not _column_exists(db, "products", "pack_size"):
        db.execute("ALTER TABLE products ADD COLUMN pack_size TEXT")
    if not _column_exists(db, "products", "units_per_carton"):
        db.execute("ALTER TABLE products ADD COLUMN units_per_carton "
                   "INTEGER NOT NULL DEFAULT 1")
    log.info("Migration: products.series + pack_size + units_per_carton")


def _migration_19_drop_cash_drawer(db: Database) -> None:
    """v19: remove the cash-drawer feature. Drop its tables and the expense
    payment_method column (all expenses now come out of cash). Safe to re-run:
    DROP ... IF EXISTS is a no-op once gone."""
    db.connect().executescript(
        """
        DROP TABLE IF EXISTS cash_movements;
        DROP TABLE IF EXISTS cash_sessions;
        """
    )
    if _column_exists(db, "expenses", "payment_method"):
        try:
            db.execute("ALTER TABLE expenses DROP COLUMN payment_method")
        except Exception:
            # DROP COLUMN needs SQLite >= 3.35. If unavailable, leave it — it is
            # unused (all expenses are cash) and harmless.
            log.warning("Could not drop expenses.payment_method (SQLite too old?); "
                        "leaving it in place - it is unused and harmless.")
    log.info("Migration: dropped cash_sessions/cash_movements + expenses.payment_method")


def _migration_20_customer_address(db: Database) -> None:
    """v20: optional address on customers (name stays the only required field;
    phone and address are optional)."""
    if not _column_exists(db, "customers", "address"):
        db.execute("ALTER TABLE customers ADD COLUMN address TEXT")
    log.info("Migration: added customers.address")


def _migration_21_supplier_opening(db: Database) -> None:
    """v21: suppliers.opening_debt_minor — carry a supplier balance in from paper
    records. Positive = the shop owes the supplier; negative = advance/credit.
    Folds into the payables balance."""
    if not _column_exists(db, "suppliers", "opening_debt_minor"):
        db.execute("ALTER TABLE suppliers ADD COLUMN opening_debt_minor "
                   "INTEGER NOT NULL DEFAULT 0")
    log.info("Migration: added suppliers.opening_debt_minor")


def _migration_22_logo_blob(db: Database) -> None:
    """v22: store the shop logo IN the database (bytes) so it's carried by
    backups and survives a move to a new PC — previously only a file path was
    kept, which broke on restore/relocation. logo_path stays as a fallback."""
    if not _column_exists(db, "company_settings", "logo_blob"):
        db.execute("ALTER TABLE company_settings ADD COLUMN logo_blob BLOB")
    log.info("Migration: added company_settings.logo_blob")


def _migration_25_sale_notes(db: Database) -> None:
    """v25: an optional free-text note/description on each sale."""
    if not _column_exists(db, "sales", "notes"):
        db.execute("ALTER TABLE sales ADD COLUMN notes TEXT")
    log.info("Migration: added sales.notes")


def _migration_28_cash_opening(db: Database) -> None:
    """v28: a persistent, carry-over cash-in-hand balance. The drawer no longer
    resets to zero each day — it starts from an opening float the admin sets once
    and then moves with every cash event (cash sales/repayments in; cash refunds,
    expenses, and supplier/purchase payments out).

    cash_opening_minor  = the physical cash in the drawer on the day the shop
                          starts tracking (baked-in history up to that point).
    cash_opening_date   = the 'as of' date (YYYY-MM-DD); only cash movements on
                          or after this date are added to the float, so history
                          before it isn't double-counted.
    """
    if not _column_exists(db, "company_settings", "cash_opening_minor"):
        db.execute("ALTER TABLE company_settings ADD COLUMN "
                   "cash_opening_minor INTEGER NOT NULL DEFAULT 0")
    if not _column_exists(db, "company_settings", "cash_opening_date"):
        db.execute("ALTER TABLE company_settings ADD COLUMN cash_opening_date TEXT")
    log.info("Migration: added company_settings.cash_opening_minor + date")


def _migration_29_cash_counts(db: Database) -> None:
    """v29: end-of-day drawer counts. Each row is one physical cash count: what
    the cashier counted, what the system expected (TODAY'S cash takings — the
    single-day drawer figure, not the total business Cash in Hand), and the
    difference (counted - expected; positive = over, negative = short). Purely a
    record/verification — it does NOT adjust Cash in Hand, so a real shortage
    stays visible until an admin reconciles it."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS cash_counts ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " count_date       TEXT,"                 # the day this count reconciles
        " counted_minor    INTEGER NOT NULL,"
        " expected_minor   INTEGER NOT NULL,"
        " difference_minor INTEGER NOT NULL,"     # counted - expected
        " notes            TEXT,"
        " created_by       INTEGER REFERENCES users(id) ON DELETE SET NULL,"
        " counted_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))"
        ")")
    # a DB that created cash_counts before count_date existed gets it added
    if not _column_exists(db, "cash_counts", "count_date"):
        db.execute("ALTER TABLE cash_counts ADD COLUMN count_date TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS idx_cashcounts_date "
               "ON cash_counts(count_date)")
    log.info("Migration: added cash_counts table")


def _migration_36_supplier_adjustments(db: Database) -> None:
    """v36: manual balance adjustments for a supplier account. A reconciliation
    tool for correcting what the ledger says we owe to the true, agreed figure
    (e.g. a historical carry-in error, an off-system discount or a write-off),
    WITHOUT touching cash, stock or profit.

    amount_minor is SIGNED, matching the balance formula's direction:
      * positive  -> we owe MORE  (same sign as an unpaid purchase)
      * negative  -> we owe LESS  (same sign as a payment / debit note)
    A reason is mandatory and every row is audited, so each correction is
    traceable. Purely additive (new table + indexes)."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS supplier_adjustments ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " supplier_id  INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,"
        " amount_minor INTEGER NOT NULL CHECK (amount_minor <> 0),"
        " reason       TEXT NOT NULL,"
        " notes        TEXT,"
        " adjust_date  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),"
        " created_by   INTEGER REFERENCES users(id) ON DELETE SET NULL,"
        " created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))"
        ")")
    db.execute("CREATE INDEX IF NOT EXISTS idx_supadj_supplier "
               "ON supplier_adjustments(supplier_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_supadj_date "
               "ON supplier_adjustments(adjust_date)")
    log.info("Migration: added supplier_adjustments table (manual balance corrections)")


def _migration_37_opening_stock(db: Database) -> None:
    """v37: products.opening_stock_qty — the baseline on-hand quantity a product
    started from, BEFORE any recorded movement.

    stock_qty stays the single live running counter (purchases add, sales
    subtract). opening_stock_qty is a separate stored baseline so the Products
    screen can SHOW an opening figure and let the owner correct a mistyped one
    WITHOUT recomputing stock from scratch.

    Invariant kept everywhere:
        stock_qty == opening_stock_qty + net recorded movements

    Backfill (existing DBs) reconstructs each product's opening the SAME way the
    Product History / Stock reports already do — current stock minus every
    recorded movement since the beginning (purchases, purchase returns, completed
    sales, sale returns, and manual audit-logged stock changes). So the new
    Opening column agrees with those reports from day one. Correcting opening
    later is logged under a dedicated OPENING_CORRECTION audit action that those
    reports deliberately ignore (they derive opening back from current stock), so
    the correction flows through consistently with no double counting.

    Purely additive: a new column + a one-time backfill; nothing is destroyed.
    """
    if _column_exists(db, "products", "opening_stock_qty"):
        return
    db.execute("ALTER TABLE products ADD COLUMN opening_stock_qty "
               "INTEGER NOT NULL DEFAULT 0")

    # Net movement per product from transaction tables (exact, complete).
    tx_net = {
        r["id"]: int(r["net"])
        for r in db.query(
            """SELECT p.id AS id,
                 COALESCE((SELECT SUM(qty) FROM purchase_items
                             WHERE product_id = p.id), 0)
               - COALESCE((SELECT SUM(qty) FROM purchase_return_items
                             WHERE product_id = p.id), 0)
               - COALESCE((SELECT SUM(si.qty) FROM sale_items si
                             JOIN sales s ON s.id = si.sale_id
                            WHERE si.product_id = p.id
                              AND s.status = 'completed'), 0)
               + COALESCE((SELECT SUM(qty) FROM sale_return_items
                             WHERE product_id = p.id), 0) AS net
               FROM products p""")
    }
    # Manual stock changes live only in the audit log (stock-take ADJUST_STOCK
    # rows, and product-form UPDATE rows that carry stock_from/stock_to — older
    # edits predate that and simply read as no delta, same as the reports).
    import json as _json
    audit_net: dict[int, int] = {}
    for r in db.query(
            "SELECT entity_id AS pid, action, details FROM audit_logs "
            "WHERE entity_type = 'product' AND action IN ('ADJUST_STOCK','UPDATE')"):
        try:
            d = _json.loads(r["details"] or "{}")
        except (TypeError, ValueError):
            continue
        if r["action"] == "ADJUST_STOCK":
            delta = int(d.get("delta") or 0)
        elif "stock_from" in d and "stock_to" in d:
            delta = int(d["stock_to"]) - int(d["stock_from"])
        else:
            delta = 0
        if delta and r["pid"] is not None:
            audit_net[r["pid"]] = audit_net.get(r["pid"], 0) + delta

    with db.transaction() as conn:
        for row in conn.execute("SELECT id, stock_qty FROM products").fetchall():
            pid = row["id"]
            net = tx_net.get(pid, 0) + audit_net.get(pid, 0)
            opening = int(row["stock_qty"]) - net
            conn.execute("UPDATE products SET opening_stock_qty = ? WHERE id = ?",
                         (opening, pid))
    log.info("Migration: added products.opening_stock_qty and backfilled openings")


def _migration_38_pre_migration_backup_type(db: Database) -> None:
    """v38: allow backup_type 'pre_migration' (one-time safety snapshot taken
    before schema migrations run on an upgrade; see
    BackupService.maybe_backup_before_migration).

    Same rebuild pattern as migration 3. Idempotent: skips if the value is
    already allowed. On the VERY FIRST upgrade into this version the snapshot
    itself is taken before this migration runs, so that first row is kept on
    disk only; from the next upgrade on it records in the registry too.
    """
    row = db.query_one(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='backups'")
    if not row or "pre_migration" in (row["sql"] or ""):
        return
    conn = db.connect()
    conn.executescript(
        """
        CREATE TABLE backups_new (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            file_path       TEXT    NOT NULL,
            file_size_bytes INTEGER,
            backup_type     TEXT    NOT NULL DEFAULT 'manual'
                                CHECK (backup_type IN ('auto','manual','pre_restore','pre_migration')),
            created_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
        );
        INSERT INTO backups_new (id, file_path, file_size_bytes, backup_type, created_by, created_at)
            SELECT id, file_path, file_size_bytes, backup_type, created_by, created_at FROM backups;
        DROP TABLE backups;
        ALTER TABLE backups_new RENAME TO backups;
        """
    )
    log.info("Migration: relaxed backups.backup_type to allow 'pre_migration'")


def _migration_35_money_transfers(db: Database) -> None:
    """v35: moving money between the cash till and a bank/wallet account (e.g.
    sweeping a JazzCash balance into cash in the evening). A transfer is internal
    — it changes WHERE money sits, not the total. NULL from/to = the cash till
    (which is not a row in payment_accounts). Purely additive."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS money_transfers ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " from_account_id INTEGER REFERENCES payment_accounts(id) ON DELETE SET NULL,"
        " to_account_id   INTEGER REFERENCES payment_accounts(id) ON DELETE SET NULL,"
        " amount_minor    INTEGER NOT NULL CHECK (amount_minor > 0),"
        " transfer_date   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),"
        " notes           TEXT,"
        " created_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,"
        " created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),"
        # the two sides must differ: cash<->account, or account A<->account B.
        # (NULL IS NOT NULL would evaluate NULL, so compare with IS to catch
        #  cash<->cash too.)
        " CHECK (from_account_id IS NOT to_account_id)"
        ")")
    db.execute("CREATE INDEX IF NOT EXISTS idx_transfer_date "
               "ON money_transfers(transfer_date)")
    log.info("Migration: added money_transfers (cash <-> account moves)")


def _migration_34_purchase_returns(db: Database) -> None:
    """v34: returning goods to a supplier (a purchase return / debit note). It
    reduces stock and LOWERS what the shop owes that supplier — it is NOT a cash
    movement (money does not leave or enter the till), so it stays out of the cash
    drawer. Purely additive: two new tables, nothing existing is altered."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS purchase_returns ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " supplier_id INTEGER REFERENCES suppliers(id) ON DELETE SET NULL,"
        " purchase_id INTEGER REFERENCES purchases(id) ON DELETE SET NULL,"
        " return_date TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),"
        " total_minor INTEGER NOT NULL DEFAULT 0 CHECK (total_minor >= 0),"
        " notes TEXT,"
        " created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,"
        " created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))"
        ")")
    db.execute(
        "CREATE TABLE IF NOT EXISTS purchase_return_items ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " return_id INTEGER NOT NULL REFERENCES purchase_returns(id) ON DELETE CASCADE,"
        " product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,"
        " product_name TEXT,"
        " qty INTEGER NOT NULL CHECK (qty > 0),"
        " unit_cost_minor INTEGER NOT NULL CHECK (unit_cost_minor >= 0),"
        " line_total_minor INTEGER NOT NULL CHECK (line_total_minor >= 0)"
        ")")
    db.execute("CREATE INDEX IF NOT EXISTS idx_purret_supplier "
               "ON purchase_returns(supplier_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_purret_date "
               "ON purchase_returns(return_date)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_purretitems_return "
               "ON purchase_return_items(return_id)")
    log.info("Migration: added purchase_returns + purchase_return_items (debit notes)")


def _migration_33_purchase_tax(db: Database) -> None:
    """v33: advance tax (withholding tax) charged on a supplier purchase, stored
    as an ACTUAL amount (not a percentage). It is ADDED to the bill after the
    discount: total = subtotal - bill_discount + advance_tax. Like the whole-bill
    discount it is a general bill-level charge, so it does NOT change any
    product's unit cost. Nullable-equivalent (defaults to 0); purely additive."""
    if not _column_exists(db, "purchases", "tax_minor"):
        db.execute("ALTER TABLE purchases ADD COLUMN tax_minor "
                   "INTEGER NOT NULL DEFAULT 0 CHECK (tax_minor >= 0)")
    log.info("Migration: added purchases.tax_minor (advance tax amount)")


def _migration_32_customer_opening_date(db: Database) -> None:
    """v32: an 'as-of' date for a customer's opening balance (the paper balance
    carried in). Purely a dating field for the ledger — the amount itself is
    unchanged. Nullable; the ledger falls back to the customer's created date."""
    if not _column_exists(db, "customers", "opening_debt_date"):
        db.execute("ALTER TABLE customers ADD COLUMN opening_debt_date TEXT")
    log.info("Migration: added customers.opening_debt_date")


def _migration_31_customer_payouts(db: Database) -> None:
    """v31: paying a customer back when the shop owes them (their ledger is in
    credit/advance). A payout INCREASES their balance toward zero (settles our
    debt to them) and, when paid in cash, leaves the till. Separate table so the
    existing customer_payments (money IN) stays simple. Purely additive."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS customer_payouts ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " customer_id  INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,"
        " amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),"
        " method       TEXT,"
        " account_id   INTEGER REFERENCES payment_accounts(id) ON DELETE SET NULL,"
        " account_name TEXT,"
        " notes        TEXT,"
        " payout_date  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),"
        " created_by   INTEGER REFERENCES users(id) ON DELETE SET NULL,"
        " created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))"
        ")")
    db.execute("CREATE INDEX IF NOT EXISTS idx_custpayout_cust "
               "ON customer_payouts(customer_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_custpayout_date "
               "ON customer_payouts(payout_date)")
    log.info("Migration: added customer_payouts table (pay a customer back)")


def _migration_30_return_credit_link(db: Database) -> None:
    """v30: link a refund that was credited to a customer's ledger back to its
    return. A 'return credit' is stored as a positive customer_payment (method
    'Return credit'); return_id ties it to the sale_return so that reversing the
    return cleanly removes the credit too. Purely additive (nullable column)."""
    if not _column_exists(db, "customer_payments", "return_id"):
        db.execute("ALTER TABLE customer_payments ADD COLUMN return_id INTEGER")
    db.execute("CREATE INDEX IF NOT EXISTS idx_custpay_return "
               "ON customer_payments(return_id)")
    log.info("Migration: added customer_payments.return_id (return-credit link)")


def _migration_27_noreceipt_returns(db: Database) -> None:
    """v27: support returns with NO receipt — sale_returns.sale_id becomes
    nullable (an unlinked return) and a `method` column records how the refund
    was paid out. Adding the column is a simple ALTER; making sale_id nullable
    needs a table rebuild (SQLite can't drop NOT NULL in place), done from the
    table's own CREATE statement so every other constraint/FK is preserved."""
    if not _column_exists(db, "sale_returns", "method"):
        db.execute("ALTER TABLE sale_returns ADD COLUMN method TEXT")

    info = db.query("PRAGMA table_info(sale_returns)")
    sale_id_notnull = any(r["name"] == "sale_id" and r["notnull"] for r in info)
    if not sale_id_notnull:
        log.info("Migration: sale_returns.sale_id already nullable")
        return

    row = db.query_one(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='sale_returns'")
    if row is None:
        return
    # drop NOT NULL from the sale_id column only, and rename for the rebuild
    new_sql = re.sub(r"(sale_id\s+INTEGER)\s+NOT\s+NULL", r"\1", row["sql"],
                     count=1, flags=re.IGNORECASE)
    new_sql = re.sub(r'(CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)"?sale_returns"?',
                     r"\1sale_returns_new", new_sql, count=1, flags=re.IGNORECASE)
    index_sqls = [r["sql"] for r in db.query(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='sale_returns' "
        "AND sql IS NOT NULL")]
    cols = ", ".join(r["name"] for r in db.query("PRAGMA table_info(sale_returns)"))
    db.execute("PRAGMA foreign_keys=OFF")
    try:
        with db.transaction() as conn:
            conn.execute(new_sql)
            conn.execute(f"INSERT INTO sale_returns_new ({cols}) "
                         f"SELECT {cols} FROM sale_returns")
            conn.execute("DROP TABLE sale_returns")
            conn.execute("ALTER TABLE sale_returns_new RENAME TO sale_returns")
            for isql in index_sqls:
                conn.execute(isql)
    finally:
        db.execute("PRAGMA foreign_keys=ON")
    log.info("Migration: sale_returns.sale_id made nullable (+ method)")


def _migration_26_discounts(db: Database) -> None:
    """v26: per-line discounts on sale/purchase items + a whole-bill discount on
    purchases (sales already had a bill-level discount)."""
    if not _column_exists(db, "sale_items", "discount_minor"):
        db.execute("ALTER TABLE sale_items ADD COLUMN discount_minor "
                   "INTEGER NOT NULL DEFAULT 0")
    if not _column_exists(db, "purchase_items", "discount_minor"):
        db.execute("ALTER TABLE purchase_items ADD COLUMN discount_minor "
                   "INTEGER NOT NULL DEFAULT 0")
    if not _column_exists(db, "purchases", "discount_minor"):
        db.execute("ALTER TABLE purchases ADD COLUMN discount_minor "
                   "INTEGER NOT NULL DEFAULT 0")
    log.info("Migration: added per-line + purchase bill discounts")


def _migration_24_allow_negative_stock(db: Database) -> None:
    """v24: drop the CHECK(stock_qty >= 0) on products so stock can go negative.

    The shop legitimately sells items pulled from the distribution warehouse
    before that stock's purchase is booked; the count must be able to sit at -1
    so it nets correctly when distribution's bill is later entered as a purchase.

    SQLite can't drop a column CHECK in place, so we rebuild the table from its
    own CREATE statement (with just that CHECK removed), which preserves every
    other column, default, constraint and FK exactly. Foreign keys are disabled
    only for the swap; product ids are kept, so all references stay valid.
    """
    row = db.query_one(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='products'")
    if row is None or "stock_qty" not in row["sql"]:
        return
    sql = row["sql"]
    if "stock_qty >= 0" not in sql:
        return  # already relaxed (fresh DB from updated schema, or re-run)

    # remove ONLY the stock_qty check; rename the table in the CREATE header
    new_sql = re.sub(r"CHECK\s*\(\s*stock_qty\s*>=\s*0\s*\)", "", sql)
    new_sql = re.sub(r'(CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)"?products"?',
                     r"\1products_new", new_sql, count=1, flags=re.IGNORECASE)

    index_sqls = [r["sql"] for r in db.query(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='products' "
        "AND sql IS NOT NULL")]

    db.execute("PRAGMA foreign_keys=OFF")
    try:
        with db.transaction() as conn:
            conn.execute(new_sql)
            conn.execute("INSERT INTO products_new SELECT * FROM products")
            conn.execute("DROP TABLE products")
            conn.execute("ALTER TABLE products_new RENAME TO products")
            for isql in index_sqls:
                conn.execute(isql)
    finally:
        db.execute("PRAGMA foreign_keys=ON")
    log.info("Migration: relaxed products.stock_qty (negative stock allowed)")


def _migration_23_theme(db: Database) -> None:
    """v23: UI theme preference (light/dark) on company_settings, so the shop's
    chosen look persists across restarts and new PCs. Defaults to 'light'."""
    if not _column_exists(db, "company_settings", "theme"):
        db.execute("ALTER TABLE company_settings ADD COLUMN theme TEXT "
                   "NOT NULL DEFAULT 'light'")
    log.info("Migration: added company_settings.theme")
