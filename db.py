"""SQLite storage for transactions and category rules."""

import hashlib
import os
import sqlite3

DB_PATH = os.environ.get("DB_PATH", "expenses.db")

BUILTIN_CATEGORIES = {
    "swiggy": "Food & Dining", "zomato": "Food & Dining",
    "uber": "Transport", "ola": "Transport", "rapido": "Transport",
    "amazon": "Shopping", "flipkart": "Shopping", "myntra": "Shopping",
    "bigbasket": "Groceries", "blinkit": "Groceries", "zepto": "Groceries",
    "jiomart": "Groceries", "dmart": "Groceries",
    "netflix": "Entertainment", "hotstar": "Entertainment", "spotify": "Entertainment",
    "airtel": "Utilities", "jio": "Utilities", "vi ": "Utilities",
    "electricity": "Utilities", "water bill": "Utilities", "gas bill": "Utilities",
    "petrol": "Fuel", "fuel": "Fuel", "indian oil": "Fuel", "hp ": "Fuel", "bpcl": "Fuel",
    "pharmacy": "Health", "apollo": "Health", "medplus": "Health",
    "irctc": "Travel", "makemytrip": "Travel", "goibibo": "Travel",
}


def init_db(db_path=DB_PATH):
    conn = sqlite3.connect(db_path)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS transactions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL,
            amount      REAL NOT NULL,
            txn_type    TEXT NOT NULL,       -- DEBIT / CREDIT
            mode        TEXT,               -- Credit Card / Debit Card / UPI / UPI Mandate / NEFT / IMPS / Auto Debit
            merchant    TEXT,
            category    TEXT DEFAULT 'Uncategorized',
            card_last4  TEXT,
            ref_no      TEXT,
            txn_date    TEXT NOT NULL,       -- ISO date
            fingerprint TEXT,               -- dedup hash
            created_at  TEXT DEFAULT (datetime('now'))
        )
    """)
    # Databases created by older versions lack these columns
    columns = [row[1] for row in c.execute("PRAGMA table_info(transactions)")]
    for column in ("mode", "fingerprint"):
        if column not in columns:
            c.execute(f"ALTER TABLE transactions ADD COLUMN {column} TEXT")
    c.execute("CREATE INDEX IF NOT EXISTS idx_fingerprint ON transactions(fingerprint)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS category_rules (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL,
            keyword     TEXT NOT NULL,
            category    TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()


def txn_fingerprint(body: str) -> str:
    """Hash of the raw email body, so the same email always gives the same value."""
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def fingerprint_exists(cursor, fingerprint) -> bool:
    cursor.execute("SELECT 1 FROM transactions WHERE fingerprint = ? LIMIT 1", (fingerprint,))
    return cursor.fetchone() is not None


def ref_no_exists(cursor, ref_no) -> bool:
    cursor.execute("SELECT 1 FROM transactions WHERE ref_no = ? LIMIT 1", (ref_no,))
    return cursor.fetchone() is not None


def same_txn_exists(cursor, user_id, txn) -> bool:
    """True if a transaction with the same amount, type, merchant and date is stored."""
    cursor.execute(
        "SELECT 1 FROM transactions "
        "WHERE user_id = ? AND amount = ? AND txn_type = ? AND merchant = ? AND txn_date = ? LIMIT 1",
        (user_id, txn["amount"], txn["txn_type"], txn["merchant"], txn["txn_date"])
    )
    return cursor.fetchone() is not None


def insert_transaction(cursor, user_id, txn, fingerprint) -> str:
    """Categorize and insert a parsed transaction. Returns its category."""
    category = auto_categorize(cursor, user_id, txn["merchant"])
    cursor.execute("""
        INSERT INTO transactions
            (user_id, amount, txn_type, mode, merchant, category,
             card_last4, ref_no, txn_date, fingerprint)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        user_id, txn["amount"], txn["txn_type"], txn["mode"], txn["merchant"], category,
        txn["card_last4"], txn["ref_no"], txn["txn_date"], fingerprint,
    ))
    return category


def auto_categorize(cursor, user_id, merchant):
    if not merchant:
        return "Uncategorized"
    merchant_lower = merchant.lower()

    # User rules first (higher priority)
    cursor.execute(
        "SELECT keyword, category FROM category_rules WHERE user_id = ? ORDER BY id",
        (user_id,)
    )
    for keyword, category in cursor.fetchall():
        if keyword.lower() in merchant_lower:
            return category

    for keyword, category in BUILTIN_CATEGORIES.items():
        if keyword in merchant_lower:
            return category

    return "Uncategorized"
