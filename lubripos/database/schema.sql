-- =====================================================================
-- LubriPOS — SQLite schema (white-label, single-tenant per installation)
-- =====================================================================
-- DESIGN RULES (enforced throughout):
--   * All money is stored as INTEGER "minor units" (e.g. paisa/cents).
--     Never use REAL/FLOAT for currency. Format to decimal at the UI layer.
--   * Tax rates are stored as INTEGER "basis points" (bps): 17.00% = 1700.
--   * No hard deletes on entities referenced by history (products, users):
--     use is_active = 0 (soft delete). FK integrity is preserved.
--   * Sales/purchase line items SNAPSHOT name/price/cost at transaction time
--     so historical documents never change when a product is later edited.
--   * Timestamps are ISO-8601 TEXT in UTC ('YYYY-MM-DD HH:MM:SS').
--   * Singleton config tables are pinned to id = 1 via CHECK.
-- Pragmas (foreign_keys, journal_mode=WAL) are set per-connection in code.
-- =====================================================================

-- ---------- Schema versioning (for future migrations) ----------------
CREATE TABLE IF NOT EXISTS app_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- ---------- Users / authentication -----------------------------------
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT    NOT NULL UNIQUE COLLATE NOCASE,
    full_name     TEXT,
    password_hash TEXT    NOT NULL,          -- PBKDF2-HMAC-SHA256 (hex)
    password_salt TEXT    NOT NULL,          -- per-user random salt (hex)
    pwd_iterations INTEGER NOT NULL DEFAULT 240000,
    role          TEXT    NOT NULL CHECK (role IN ('admin','cashier')),
    must_change_pw INTEGER NOT NULL DEFAULT 0 CHECK (must_change_pw IN (0,1)),
    is_active     INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    permissions   TEXT,                       -- JSON array of granted keys (non-admins)
    last_login_at TEXT,
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    updated_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);

-- ---------- Company / shop identity (white-label core) ---------------
CREATE TABLE IF NOT EXISTS company_settings (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    shop_name     TEXT    NOT NULL DEFAULT 'My Shop',
    owner_name    TEXT,
    phone         TEXT,
    email         TEXT,
    address       TEXT,
    logo_path     TEXT,                            -- legacy: file path (fallback)
    logo_blob     BLOB,                            -- logo image bytes (carried by backups)
    ntn_number    TEXT,
    gst_number    TEXT,
    currency_code TEXT    NOT NULL DEFAULT 'PKR',   -- ISO 4217-ish code
    currency_symbol TEXT  NOT NULL DEFAULT 'Rs',
    currency_minor_units INTEGER NOT NULL DEFAULT 100, -- 100 = 2 decimals
    invoice_prefix TEXT   NOT NULL DEFAULT 'INV',
    invoice_footer TEXT   NOT NULL DEFAULT 'Thank you for your business!',
    language      TEXT    NOT NULL DEFAULT 'en',      -- UI language: 'en' or 'ur'
    -- unused since the on-screen keypad was removed; kept for existing databases
    touch_mode    INTEGER NOT NULL DEFAULT 0 CHECK (touch_mode IN (0,1)),
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    updated_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);

-- ---------- Tax configuration (single source of truth) ---------------
-- NOTE: the original spec listed tax_percentage on company_settings AND a
-- separate tax_settings table. Storing tax in two places invites drift, so
-- tax lives ONLY here. Rate is basis points (1700 = 17.00%).
CREATE TABLE IF NOT EXISTS tax_settings (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    tax_enabled  INTEGER NOT NULL DEFAULT 1 CHECK (tax_enabled IN (0,1)),
    tax_label    TEXT    NOT NULL DEFAULT 'GST',
    tax_rate_bps INTEGER NOT NULL DEFAULT 0 CHECK (tax_rate_bps >= 0),
    tax_inclusive INTEGER NOT NULL DEFAULT 0 CHECK (tax_inclusive IN (0,1)),
    updated_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);

-- ---------- Product taxonomy -----------------------------------------
CREATE TABLE IF NOT EXISTS categories (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT    NOT NULL UNIQUE COLLATE NOCASE,
    is_active  INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);

CREATE TABLE IF NOT EXISTS brands (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT    NOT NULL UNIQUE COLLATE NOCASE,
    is_active  INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);

-- ---------- Products --------------------------------------------------
CREATE TABLE IF NOT EXISTS products (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    barcode             TEXT UNIQUE,           -- manufacturer barcode; NULL allowed
    name                TEXT    NOT NULL,
    brand_id            INTEGER REFERENCES brands(id)     ON DELETE SET NULL,
    category_id         INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    unit_type           TEXT    NOT NULL DEFAULT 'Piece'
                            CHECK (unit_type IN ('Piece','Bottle','Carton','Litre','Kg')),
    purchase_price_minor INTEGER NOT NULL DEFAULT 0 CHECK (purchase_price_minor >= 0),
    sale_price_minor     INTEGER NOT NULL DEFAULT 0 CHECK (sale_price_minor >= 0),
    -- Markup over cost in basis points (2000 = 20%). When > 0, the sale price is
    -- auto-derived as cost*(1+markup) on every purchase. 0 = manual pricing
    -- (sale price is never auto-changed).
    markup_bps          INTEGER NOT NULL DEFAULT 0 CHECK (markup_bps >= 0),
    stock_qty           INTEGER NOT NULL DEFAULT 0,  -- may go negative: shop can sell warehouse stock before its purchase is booked
    -- Opening stock: the baseline on-hand quantity the product started from,
    -- BEFORE any purchase/sale/return/adjustment. It is NOT a live counter —
    -- stock_qty is. Invariant: stock_qty = opening_stock_qty + net recorded
    -- movements. Correcting it (a mistyped opening) shifts stock_qty by the same
    -- difference, so the running count is never clobbered. May go negative
    -- (stock owed to the distribution warehouse). See ProductService.correct_opening_stock.
    opening_stock_qty   INTEGER NOT NULL DEFAULT 0,
    min_stock_level     INTEGER NOT NULL DEFAULT 0 CHECK (min_stock_level >= 0),
    -- Structured packing so the catalog can mirror a manufacturer price list.
    series              TEXT,                    -- product tier/line (Platinum, Gold, ...)
    pack_size           TEXT,                    -- pack sold in (e.g. '1 L', '4 L')
    units_per_carton    INTEGER NOT NULL DEFAULT 1 CHECK (units_per_carton >= 1),
    sort_order    INTEGER NOT NULL DEFAULT 0,   -- manual display order (match a paper price list)
    is_active           INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    created_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    updated_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);
CREATE INDEX IF NOT EXISTS idx_products_barcode  ON products(barcode);
CREATE INDEX IF NOT EXISTS idx_products_name     ON products(name);
CREATE INDEX IF NOT EXISTS idx_products_brand    ON products(brand_id);
CREATE INDEX IF NOT EXISTS idx_products_category ON products(category_id);

-- Every product price change (purchase + sale) is logged here so the shop can
-- reconstruct the price list "as of" any past date. One row = the prices that
-- became effective at changed_at.
CREATE TABLE IF NOT EXISTS product_price_history (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id           INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    purchase_price_minor INTEGER NOT NULL DEFAULT 0,
    sale_price_minor     INTEGER NOT NULL DEFAULT 0,
    changed_by           INTEGER REFERENCES users(id) ON DELETE SET NULL,
    changed_at           TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);
CREATE INDEX IF NOT EXISTS idx_pph_product ON product_price_history(product_id, changed_at);
CREATE INDEX IF NOT EXISTS idx_products_active   ON products(is_active);

-- ---------- Suppliers -------------------------------------------------
CREATE TABLE IF NOT EXISTS suppliers (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT    NOT NULL,
    phone      TEXT,
    address    TEXT,
    notes      TEXT,
    opening_debt_minor INTEGER NOT NULL DEFAULT 0,  -- balance carried in (+ we owe, - advance)
    is_active  INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    updated_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);
CREATE INDEX IF NOT EXISTS idx_suppliers_name ON suppliers(name);

-- ---------- Purchases (stock in) -------------------------------------
CREATE TABLE IF NOT EXISTS purchases (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    supplier_id   INTEGER REFERENCES suppliers(id) ON DELETE SET NULL,
    supplier_invoice_no TEXT,                 -- supplier's own reference
    purchase_date TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    discount_minor INTEGER NOT NULL DEFAULT 0 CHECK (discount_minor >= 0),  -- whole-bill discount (Rs off), on top of any per-line discounts
    tax_minor     INTEGER NOT NULL DEFAULT 0 CHECK (tax_minor >= 0),        -- advance/withholding tax (actual Rs, not %), added after discount
    total_minor   INTEGER NOT NULL DEFAULT 0 CHECK (total_minor >= 0),      -- subtotal - discount + tax
    -- how much of `total_minor` was paid at purchase time; the remainder is a
    -- payable owed to the supplier. Later payments live in supplier_payments.
    amount_paid_minor INTEGER NOT NULL DEFAULT 0 CHECK (amount_paid_minor >= 0),
    notes         TEXT,
    created_by    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);
CREATE INDEX IF NOT EXISTS idx_purchases_date     ON purchases(purchase_date);
CREATE INDEX IF NOT EXISTS idx_purchases_supplier ON purchases(supplier_id);

-- Payments made to a supplier AFTER the purchase (settling payables). The
-- supplier balance = SUM(purchases.total - amount_paid) - SUM(these payments).
CREATE TABLE IF NOT EXISTS supplier_payments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    supplier_id  INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
    purchase_id  INTEGER REFERENCES purchases(id) ON DELETE SET NULL,
    amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
    method       TEXT,
    account_id   INTEGER REFERENCES payment_accounts(id) ON DELETE SET NULL,
    account_name TEXT,
    notes        TEXT,
    payment_date TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    created_by   INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);
CREATE INDEX IF NOT EXISTS idx_suppay_supplier ON supplier_payments(supplier_id);
CREATE INDEX IF NOT EXISTS idx_suppay_date     ON supplier_payments(payment_date);

-- ---------- Supplier balance adjustments (manual corrections) ----------------
-- A reconciliation entry that corrects what the ledger says we owe a supplier to
-- the true agreed figure. amount_minor is SIGNED like the balance formula:
-- positive = we owe MORE, negative = we owe LESS. Does NOT touch cash or stock.
CREATE TABLE IF NOT EXISTS supplier_adjustments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    supplier_id   INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
    amount_minor  INTEGER NOT NULL CHECK (amount_minor <> 0),
    reason        TEXT    NOT NULL,
    notes         TEXT,
    adjust_date   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    created_by    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);
CREATE INDEX IF NOT EXISTS idx_supadj_supplier ON supplier_adjustments(supplier_id);
CREATE INDEX IF NOT EXISTS idx_supadj_date     ON supplier_adjustments(adjust_date);

CREATE TABLE IF NOT EXISTS purchase_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    purchase_id     INTEGER NOT NULL REFERENCES purchases(id) ON DELETE CASCADE,
    product_id      INTEGER NOT NULL REFERENCES products(id),
    qty             INTEGER NOT NULL CHECK (qty > 0),
    unit_cost_minor INTEGER NOT NULL CHECK (unit_cost_minor >= 0),
    discount_minor  INTEGER NOT NULL DEFAULT 0 CHECK (discount_minor >= 0),  -- per-line discount (Rs off)
    line_total_minor INTEGER NOT NULL CHECK (line_total_minor >= 0)          -- after the per-line discount
);
CREATE INDEX IF NOT EXISTS idx_pitems_purchase ON purchase_items(purchase_id);
CREATE INDEX IF NOT EXISTS idx_pitems_product  ON purchase_items(product_id);

-- ---------- Purchase returns (goods sent back to a supplier / debit note) ----
-- Reduces stock and LOWERS the supplier payable. NOT a cash movement (money does
-- not leave or enter the till), so it never touches the cash drawer.
CREATE TABLE IF NOT EXISTS purchase_returns (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    supplier_id   INTEGER REFERENCES suppliers(id) ON DELETE SET NULL,
    purchase_id   INTEGER REFERENCES purchases(id) ON DELETE SET NULL,  -- optional source bill
    return_date   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    total_minor   INTEGER NOT NULL DEFAULT 0 CHECK (total_minor >= 0),
    notes         TEXT,
    created_by    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);
CREATE TABLE IF NOT EXISTS purchase_return_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    return_id       INTEGER NOT NULL REFERENCES purchase_returns(id) ON DELETE CASCADE,
    product_id      INTEGER REFERENCES products(id) ON DELETE SET NULL,
    product_name    TEXT,
    qty             INTEGER NOT NULL CHECK (qty > 0),
    unit_cost_minor INTEGER NOT NULL CHECK (unit_cost_minor >= 0),
    line_total_minor INTEGER NOT NULL CHECK (line_total_minor >= 0)
);
CREATE INDEX IF NOT EXISTS idx_purret_supplier     ON purchase_returns(supplier_id);
CREATE INDEX IF NOT EXISTS idx_purret_date         ON purchase_returns(return_date);
CREATE INDEX IF NOT EXISTS idx_purretitems_return  ON purchase_return_items(return_id);

-- ---------- Payment accounts (named Bank / EasyPaisa / JazzCash) -----
CREATE TABLE IF NOT EXISTS payment_accounts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    method       TEXT    NOT NULL CHECK (method IN ('Bank','EasyPaisa','JazzCash')),
    name         TEXT    NOT NULL,
    account_no   TEXT,
    is_active    INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);
CREATE INDEX IF NOT EXISTS idx_payacct_method ON payment_accounts(method);

-- ---------- Money transfers (cash <-> bank/wallet account) -----------
-- Internal moves of the shop's own money between the cash till and a named
-- account (e.g. sweeping JazzCash into cash). NULL from/to = the cash till.
CREATE TABLE IF NOT EXISTS money_transfers (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    from_account_id INTEGER REFERENCES payment_accounts(id) ON DELETE SET NULL,
    to_account_id   INTEGER REFERENCES payment_accounts(id) ON DELETE SET NULL,
    amount_minor    INTEGER NOT NULL CHECK (amount_minor > 0),
    transfer_date   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    notes           TEXT,
    created_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    CHECK (from_account_id IS NOT to_account_id)   -- the two sides must differ
);
CREATE INDEX IF NOT EXISTS idx_transfer_date ON money_transfers(transfer_date);

-- ---------- Sales (stock out / invoices) -----------------------------
-- Optional customer directory: attach a customer to a sale so their purchase
-- history (which products/oil they bought) can be looked up on a return visit.
CREATE TABLE IF NOT EXISTS customers (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT    NOT NULL,
    phone      TEXT    NOT NULL DEFAULT '',          -- normalised digits (optional)
    address    TEXT,                                 -- optional
    notes      TEXT,
    opening_debt_minor INTEGER NOT NULL DEFAULT 0,   -- balance carried over from paper books
    opening_debt_date  TEXT,                          -- 'as of' date for that opening balance
    is_active  INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    updated_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);
-- a returning customer is matched on (name, phone); enforce that pairing is unique
CREATE UNIQUE INDEX IF NOT EXISTS idx_customers_name_phone
    ON customers(name COLLATE NOCASE, phone);
CREATE INDEX IF NOT EXISTS idx_customers_phone ON customers(phone);

-- Customer credit / "udhaar": a sale with payment_method='Debt' is unpaid and
-- goes on the customer's tab; repayments are recorded here. A customer's balance
-- owed = SUM(their Debt sales) - SUM(these payments).
CREATE TABLE IF NOT EXISTS customer_payments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id  INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    sale_id      INTEGER REFERENCES sales(id) ON DELETE SET NULL,
    amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
    method       TEXT,
    notes        TEXT,
    payment_date TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    created_by   INTEGER REFERENCES users(id) ON DELETE SET NULL,
    return_id    INTEGER REFERENCES sale_returns(id) ON DELETE SET NULL,
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);

-- Money paid BACK to a customer when the shop owes them (their ledger is in
-- credit/advance). Increases their balance toward zero; cash payouts leave the
-- till. Kept separate from customer_payments (which is money IN).
CREATE TABLE IF NOT EXISTS customer_payouts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id  INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
    method       TEXT,
    account_id   INTEGER REFERENCES payment_accounts(id) ON DELETE SET NULL,
    account_name TEXT,
    notes        TEXT,
    payout_date  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    created_by   INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);
CREATE INDEX IF NOT EXISTS idx_custpayout_cust ON customer_payouts(customer_id);
CREATE INDEX IF NOT EXISTS idx_custpayout_date ON customer_payouts(payout_date);
CREATE INDEX IF NOT EXISTS idx_custpay_customer ON customer_payments(customer_id);
CREATE INDEX IF NOT EXISTS idx_custpay_date     ON customer_payments(payment_date);

CREATE TABLE IF NOT EXISTS sales (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_no       TEXT    NOT NULL UNIQUE,
    sale_date        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    cashier_id       INTEGER REFERENCES users(id) ON DELETE SET NULL,
    cashier_name     TEXT,                       -- snapshot
    subtotal_minor   INTEGER NOT NULL DEFAULT 0 CHECK (subtotal_minor >= 0),
    discount_minor   INTEGER NOT NULL DEFAULT 0 CHECK (discount_minor >= 0),
    tax_label        TEXT    NOT NULL DEFAULT 'GST',   -- snapshot
    tax_rate_bps     INTEGER NOT NULL DEFAULT 0,       -- snapshot
    tax_minor        INTEGER NOT NULL DEFAULT 0 CHECK (tax_minor >= 0),
    grand_total_minor INTEGER NOT NULL DEFAULT 0 CHECK (grand_total_minor >= 0),
    payment_method   TEXT    NOT NULL DEFAULT 'cash',
    payment_account_id   INTEGER REFERENCES payment_accounts(id) ON DELETE SET NULL,
    payment_account_name TEXT,                       -- snapshot (survives account delete)
    amount_paid_minor INTEGER NOT NULL DEFAULT 0,
    customer_id      INTEGER REFERENCES customers(id) ON DELETE SET NULL,
    customer_name    TEXT,                           -- snapshot (survives customer delete)
    notes            TEXT,                           -- optional free-text note / description
    status           TEXT    NOT NULL DEFAULT 'completed'
                         CHECK (status IN ('completed','void')),
    created_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);
CREATE INDEX IF NOT EXISTS idx_sales_date    ON sales(sale_date);
CREATE INDEX IF NOT EXISTS idx_sales_cashier ON sales(cashier_id);
CREATE INDEX IF NOT EXISTS idx_sales_status  ON sales(status);

CREATE TABLE IF NOT EXISTS sale_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_id          INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
    product_id       INTEGER REFERENCES products(id),  -- nullable: product may be retired
    product_name     TEXT    NOT NULL,                 -- snapshot
    barcode          TEXT,                             -- snapshot
    qty              INTEGER NOT NULL CHECK (qty > 0),
    unit_price_minor INTEGER NOT NULL CHECK (unit_price_minor >= 0),
    unit_cost_minor  INTEGER NOT NULL DEFAULT 0,       -- snapshot cost for profit calc
    discount_minor   INTEGER NOT NULL DEFAULT 0 CHECK (discount_minor >= 0),  -- per-line discount (Rs off)
    returned_qty     INTEGER NOT NULL DEFAULT 0 CHECK (returned_qty >= 0),  -- partial returns
    line_total_minor INTEGER NOT NULL CHECK (line_total_minor >= 0)         -- after the per-line discount
);
CREATE INDEX IF NOT EXISTS idx_sitems_sale    ON sale_items(sale_id);
CREATE INDEX IF NOT EXISTS idx_sitems_product ON sale_items(product_id);

-- ---------- Returns / refunds ledger (partial or full) ---------------
-- Each return records which invoice, which items and quantities came back,
-- and the refunded amount. Stock is restored and sale_items.returned_qty is
-- bumped so a line can never be over-returned. Sales stay 'completed'; reports
-- net returns out via this ledger (Net = gross sales - refunds).
CREATE TABLE IF NOT EXISTS sale_returns (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_id      INTEGER REFERENCES sales(id) ON DELETE CASCADE,  -- NULL = return with no receipt (unlinked)
    return_date  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    refund_minor INTEGER NOT NULL DEFAULT 0 CHECK (refund_minor >= 0),
    method       TEXT,                       -- how the refund was paid out (Cash/Bank/...); NULL treated as Cash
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
    product_name     TEXT    NOT NULL,                 -- snapshot
    qty              INTEGER NOT NULL CHECK (qty > 0),
    unit_price_minor INTEGER NOT NULL,
    unit_cost_minor  INTEGER NOT NULL DEFAULT 0,       -- snapshot for profit netting
    line_total_minor INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ritems_return ON sale_return_items(return_id);

-- ---------- Expenses --------------------------------------------------
CREATE TABLE IF NOT EXISTS expense_categories (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    name      TEXT    NOT NULL UNIQUE COLLATE NOCASE,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1))
);

CREATE TABLE IF NOT EXISTS expenses (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    expense_date TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    category     TEXT    NOT NULL,                 -- free text, defaults from lookup
    amount_minor INTEGER NOT NULL CHECK (amount_minor >= 0),
    description  TEXT,
    created_by   INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);
CREATE INDEX IF NOT EXISTS idx_expenses_date     ON expenses(expense_date);
CREATE INDEX IF NOT EXISTS idx_expenses_category ON expenses(category);

-- ---------- Backups registry -----------------------------------------
CREATE TABLE IF NOT EXISTS backups (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path       TEXT    NOT NULL,
    file_size_bytes INTEGER,
    backup_type     TEXT    NOT NULL DEFAULT 'manual'
                        CHECK (backup_type IN ('auto','manual','pre_restore','pre_migration')),
    created_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);

-- ---------- Audit log (append-only) ----------------------------------
CREATE TABLE IF NOT EXISTS audit_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    username    TEXT,                              -- snapshot
    action      TEXT    NOT NULL,                  -- LOGIN, CREATE, UPDATE, DELETE, SALE, ...
    entity_type TEXT,                              -- product, sale, purchase, user, ...
    entity_id   INTEGER,
    details     TEXT,                              -- JSON: before/after or context
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_audit_entity  ON audit_logs(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_audit_user    ON audit_logs(user_id);

-- ---------- updated_at maintenance triggers --------------------------
CREATE TRIGGER IF NOT EXISTS trg_users_updated
    AFTER UPDATE ON users FOR EACH ROW
BEGIN
    UPDATE users SET updated_at = strftime('%Y-%m-%d %H:%M:%S','now') WHERE id = OLD.id;
END;

CREATE TRIGGER IF NOT EXISTS trg_products_updated
    AFTER UPDATE ON products FOR EACH ROW
BEGIN
    UPDATE products SET updated_at = strftime('%Y-%m-%d %H:%M:%S','now') WHERE id = OLD.id;
END;

CREATE TRIGGER IF NOT EXISTS trg_suppliers_updated
    AFTER UPDATE ON suppliers FOR EACH ROW
BEGIN
    UPDATE suppliers SET updated_at = strftime('%Y-%m-%d %H:%M:%S','now') WHERE id = OLD.id;
END;

CREATE TRIGGER IF NOT EXISTS trg_company_updated
    AFTER UPDATE ON company_settings FOR EACH ROW
BEGIN
    UPDATE company_settings SET updated_at = strftime('%Y-%m-%d %H:%M:%S','now') WHERE id = OLD.id;
END;

