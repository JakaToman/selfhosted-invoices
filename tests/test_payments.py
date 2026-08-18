import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app import db as database
from app.config import settings
from app.db import init_db
from app.main import app
from app.payments import (
    parse_n26_payment, partner_match_score, payment_history_for_partner, store_webhook_payment,
)
from app.partner_names import normalized_partner


class PaymentWebhookTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_db_path = database.DB_PATH
        database.DB_PATH = Path(self.temp_dir.name) / "test.sqlite3"
        init_db()
        with database.connection() as connection:
            connection.execute(
                """
                INSERT INTO emails
                    (gmail_uid, sender, subject, received_at, imported_at, category,
                     payment_status, invoice_partner, invoice_amount, invoice_due_date)
                VALUES (?, ?, ?, ?, ?, 'invoice', 'unpaid', ?, ?, ?)
                """,
                (
                    100, "racuni@example.test", "GEN-I račun",
                    "2026-07-10T10:00:00+00:00", "2026-07-10T10:00:00+00:00",
                    "GEN-I, d.o.o.", "69.17", "2026-07-20",
                ),
            )
            connection.execute("UPDATE emails SET invoice_partner_key='GENI' WHERE gmail_uid=100")
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        database.DB_PATH = self.original_db_path
        self.temp_dir.cleanup()

    def test_parser_accepts_n26_examples_and_decimal_variants(self):
        first = parse_n26_payment("ENERGETIKA LJUBLJANA, D.O.O. has received your bank transfer of €17.76")
        second = parse_n26_payment("GEN-I, d.o.o. has received your bank transfer of €69,17")
        self.assertEqual((first.partner, first.amount_cents), ("ENERGETIKA LJUBLJANA, D.O.O.", 1776))
        self.assertEqual((second.partner, second.amount_cents), ("GEN-I, d.o.o.", 6917))

    def test_partner_matching_tolerates_legal_name_additions(self):
        self.assertEqual(normalized_partner("GEN-I, d.o.o."), "GENI")
        self.assertGreaterEqual(
            partner_match_score("ENERGETIKA LJUBLJANA, D.O.O.", "JAVNO PODJETJE ENERGETIKA LJUBLJANA d.o.o."),
            0.72,
        )

    def test_payment_marks_matching_invoice_paid_and_duplicate_is_idempotent(self):
        text = "GEN-I, d.o.o. has received your bank transfer of €69.17"
        result = store_webhook_payment(text)
        duplicate = store_webhook_payment(text)

        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["matched_email_id"], 1)
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["id"], result["id"])
        with database.connection() as connection:
            email = connection.execute("SELECT payment_status, paid_at FROM emails WHERE id=1").fetchone()
            payment_count = connection.execute("SELECT COUNT(*) FROM webhook_placila").fetchone()[0]
        self.assertEqual(email["payment_status"], "paid")
        self.assertIsNotNone(email["paid_at"])
        self.assertEqual(payment_count, 1)
        with database.connection() as connection:
            history = payment_history_for_partner(connection, "GEN I d.o.o.")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["source"], "invoice")
        self.assertEqual(history[0]["due_date"], "2026-07-20")

    def test_unmatched_and_invalid_notifications_are_still_stored(self):
        unmatched = store_webhook_payment(
            "ENERGETIKA LJUBLJANA, D.O.O. has received your bank transfer of €17.76"
        )
        invalid = store_webhook_payment("Neko drugo obvestilo")
        self.assertEqual(unmatched["status"], "unmatched")
        self.assertIsNone(unmatched["matched_email_id"])
        self.assertEqual(invalid["status"], "invalid")
        with database.connection() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM webhook_placila").fetchone()[0], 2)

    def test_webhook_requires_token_and_stats_include_match(self):
        self.assertEqual(self.client.post("/api/webhooks/placilo", content="test").status_code, 401)
        response = self.client.post(
            "/api/webhooks/placilo",
            content="GEN-I, d.o.o. has received your bank transfer of €69.17".encode("utf-8"),
            headers={"Content-Type": "text/plain; charset=utf-8", "X-API-Token": settings.api_token},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "matched")

        stats = self.client.get("/api/stats").json()
        self.assertEqual(stats["summary"]["paid_count"], 1)
        self.assertEqual(stats["summary"]["paid_total"], "69.17")
        self.assertEqual(stats["payments"][0]["matched_email_id"], 1)
        self.assertEqual(stats["by_partner_month"][0]["partner"], "GEN-I, d.o.o.")

        partners = self.client.get("/api/partners").json()
        self.assertEqual(partners["invoice_partners"][0]["partner_key"], "GENI")
        self.assertEqual(partners["webhook_partners"][0]["partner_key"], "GENI")

    def test_unpaid_list_and_modal_history_use_latest_partner_payment(self):
        with database.connection() as connection:
            connection.execute(
                """INSERT INTO emails
                   (gmail_uid, sender, subject, received_at, imported_at, category, payment_status,
                    paid_at, invoice_partner, invoice_partner_key, invoice_amount,
                    invoice_due_date, invoice_purpose)
                   VALUES (101, 'racuni@example.test', 'Starejši račun', ?, ?, 'invoice', 'paid', ?,
                           'GEN I d.o.o.', 'GENI', '51.20', '2026-06-20', 'Elektrika junij')""",
                (
                    "2026-06-10T10:00:00+00:00", "2026-06-10T10:00:00+00:00",
                    "2026-06-18T11:30:00+00:00",
                ),
            )

        unpaid = self.client.get("/api/emails", params={"view": "unpaid"}).json()
        latest = unpaid["items"][0]["latest_partner_payment"]
        self.assertEqual(latest["amount"], "51.20")
        self.assertEqual(latest["source"], "invoice")

        history = self.client.get("/api/emails/1/partner-payments").json()
        self.assertEqual(history["partner"], "GEN-I, d.o.o.")
        self.assertEqual(len(history["items"]), 1)
        self.assertEqual(history["items"][0]["purpose"], "Elektrika junij")

        detail = self.client.get("/api/emails/1").json()
        self.assertEqual(detail["invoice_partner_key"], "GENI")
        self.assertEqual(detail["partner_payments"][0]["amount"], "51.20")


if __name__ == "__main__":
    unittest.main()
