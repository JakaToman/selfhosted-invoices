import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .config import settings
from .partner_names import normalized_partner

DB_PATH = settings.data_dir / "racuni.sqlite3"


@contextmanager
def connection():
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with connection() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS emails (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                gmail_uid INTEGER NOT NULL UNIQUE,
                message_id TEXT,
                sender TEXT NOT NULL DEFAULT '',
                original_sender TEXT,
                recipients TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL DEFAULT '(brez zadeve)',
                received_at TEXT NOT NULL,
                text_body TEXT NOT NULL DEFAULT '',
                html_body TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT 'other'
                    CHECK(category IN ('invoice', 'other')),
                payment_status TEXT NOT NULL DEFAULT 'unpaid'
                    CHECK(payment_status IN ('unpaid', 'paid')),
                paid_at TEXT,
                archived INTEGER NOT NULL DEFAULT 0,
                is_read INTEGER NOT NULL DEFAULT 0,
                read_at TEXT,
                category_manual INTEGER NOT NULL DEFAULT 0,
                invoice_partner TEXT,
                invoice_partner_key TEXT,
                invoice_partner_street TEXT,
                invoice_partner_city TEXT,
                invoice_payer_name TEXT,
                invoice_payer_street TEXT,
                invoice_payer_city TEXT,
                invoice_amount TEXT,
                invoice_due_date TEXT,
                invoice_purpose TEXT,
                invoice_reference TEXT,
                invoice_iban TEXT,
                invoice_purpose_code TEXT,
                invoice_number TEXT,
                invoice_source TEXT,
                upn_qr_payload TEXT,
                qr_viewed_at TEXT,
                qr_downloaded_at TEXT,
                analyzed_at TEXT,
                analysis_error TEXT,
                imported_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS attachments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email_id INTEGER NOT NULL REFERENCES emails(id) ON DELETE CASCADE,
                original_name TEXT NOT NULL,
                stored_name TEXT NOT NULL,
                content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
                size INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_emails_received ON emails(received_at DESC);
            CREATE INDEX IF NOT EXISTS idx_emails_category ON emails(category);
            CREATE TABLE IF NOT EXISTS gmail_seen_uids (
                gmail_uid INTEGER PRIMARY KEY,
                seen_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS app_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                level TEXT NOT NULL,
                source TEXT NOT NULL,
                message TEXT NOT NULL,
                details TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_app_logs_created ON app_logs(id DESC);
            CREATE TABLE IF NOT EXISTS app_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL,
                ended_at TEXT,
                clean_shutdown INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS webhook_placila (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                received_at TEXT NOT NULL,
                raw_text TEXT NOT NULL,
                partner TEXT,
                partner_key TEXT,
                amount_cents INTEGER,
                status TEXT NOT NULL,
                parse_error TEXT,
                matched_email_id INTEGER REFERENCES emails(id) ON DELETE SET NULL,
                match_score REAL,
                matched_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_webhook_placila_received ON webhook_placila(id DESC);
            CREATE INDEX IF NOT EXISTS idx_webhook_placila_match ON webhook_placila(matched_email_id);
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                endpoint TEXT NOT NULL UNIQUE,
                p256dh TEXT NOT NULL,
                auth TEXT NOT NULL,
                user_agent TEXT,
                created_at TEXT NOT NULL,
                last_success_at TEXT,
                last_error TEXT
            );
            """
        )
        existing = {row[1] for row in db.execute("PRAGMA table_info(emails)")}
        columns = {
            "category_manual": "INTEGER NOT NULL DEFAULT 0",
            "original_sender": "TEXT",
            "paid_at": "TEXT",
            "archived": "INTEGER NOT NULL DEFAULT 0",
            "is_read": "INTEGER NOT NULL DEFAULT 0",
            "read_at": "TEXT",
            "invoice_partner": "TEXT", "invoice_partner_street": "TEXT",
            "invoice_partner_key": "TEXT",
            "invoice_partner_city": "TEXT", "invoice_amount": "TEXT",
            "invoice_payer_name": "TEXT", "invoice_payer_street": "TEXT",
            "invoice_payer_city": "TEXT",
            "invoice_due_date": "TEXT", "invoice_purpose": "TEXT",
            "invoice_reference": "TEXT", "invoice_iban": "TEXT",
            "invoice_purpose_code": "TEXT", "invoice_number": "TEXT",
            "invoice_source": "TEXT", "upn_qr_payload": "TEXT",
            "qr_viewed_at": "TEXT", "qr_downloaded_at": "TEXT",
            "analyzed_at": "TEXT", "analysis_error": "TEXT",
        }
        for name, definition in columns.items():
            if name not in existing:
                db.execute(f"ALTER TABLE emails ADD COLUMN {name} {definition}")
        webhook_existing = {row[1] for row in db.execute("PRAGMA table_info(webhook_placila)")}
        if "partner_key" not in webhook_existing:
            db.execute("ALTER TABLE webhook_placila ADD COLUMN partner_key TEXT")
        db.execute("CREATE INDEX IF NOT EXISTS idx_emails_partner_key ON emails(invoice_partner_key)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_webhook_partner_key ON webhook_placila(partner_key)")
        for row in db.execute(
            "SELECT id, invoice_partner FROM emails WHERE invoice_partner IS NOT NULL AND COALESCE(invoice_partner_key, '')=''"
        ):
            db.execute(
                "UPDATE emails SET invoice_partner_key=? WHERE id=?",
                (normalized_partner(row["invoice_partner"]), row["id"]),
            )
        for row in db.execute(
            "SELECT id, partner FROM webhook_placila WHERE partner IS NOT NULL AND COALESCE(partner_key, '')=''"
        ):
            db.execute(
                "UPDATE webhook_placila SET partner_key=? WHERE id=?",
                (normalized_partner(row["partner"]), row["id"]),
            )
        # Ob uvedbi časovnega žiga označi že plačane račune z najboljšim razpoložljivim časom.
        db.execute(
            "UPDATE emails SET paid_at = ? WHERE payment_status = 'paid' AND paid_at IS NULL",
            (now_iso(),),
        )
        stamp = now_iso()
        defaults = {
            "sync_interval_minutes": str(max(1, settings.sync_interval_minutes)),
            "notify_other": "1",
            "notify_invoice": "1",
            "notify_payment_unmatched": "1",
            "notify_payment_matched": "1",
        }
        db.executemany(
            "INSERT OR IGNORE INTO app_settings(key, value, updated_at) VALUES (?, ?, ?)",
            [(key, value, stamp) for key, value in defaults.items()],
        )


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
