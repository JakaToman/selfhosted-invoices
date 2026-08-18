import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app import db as database
from app.db import init_db
from app.main import app


class SpaApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_db_path = database.DB_PATH
        database.DB_PATH = Path(self.temp_dir.name) / "test.sqlite3"
        init_db()
        with database.connection() as connection:
            connection.execute(
                """
                INSERT INTO emails
                    (gmail_uid, sender, subject, received_at, imported_at, category, payment_status)
                VALUES (?, ?, ?, ?, ?, 'other', 'unpaid')
                """,
                (1, "partner@example.test", "Testno sporočilo", "2026-07-21T10:00:00+00:00", "2026-07-21T10:00:00+00:00"),
            )
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        database.DB_PATH = self.original_db_path
        self.temp_dir.cleanup()

    def test_read_and_status_updates_return_current_spa_state(self):
        initial = self.client.get("/api/emails", params={"view": "other"}).json()
        self.assertEqual(initial["counts"]["unread_other"], 1)

        detail = self.client.get("/api/emails/1").json()
        self.assertTrue(detail["is_read"])
        self.assertEqual(detail["counts"], {"unread_other": 0, "unpaid": 0})

        updated = self.client.post(
            "/emails/1/update",
            data={"category": "invoice", "payment_status": "unpaid"},
            headers={"X-Requested-With": "fetch"},
        ).json()
        self.assertEqual(updated["item"]["category"], "invoice")
        self.assertEqual(updated["counts"], {"unread_other": 0, "unpaid": 1})

    def test_html_routes_return_the_same_spa_shell(self):
        root = self.client.get("/")
        detail = self.client.get("/emails/1")
        self.assertIn('/static/spa.js', root.text)
        self.assertIn('/static/spa.js', detail.text)

    def test_logs_are_returned_in_pages_of_fifty(self):
        with database.connection() as connection:
            connection.executemany(
                "INSERT INTO app_logs(created_at, level, source, message) VALUES (?, 'INFO', 'test', ?)",
                [(f"2026-07-21T10:{index:02d}:00+00:00", f"Zapis {index}") for index in range(55)],
            )
        first = self.client.get("/api/logs").json()
        self.assertEqual(len(first["items"]), 50)
        self.assertTrue(first["has_more"])
        second = self.client.get("/api/logs", params={"before_id": first["next_before_id"]}).json()
        self.assertEqual(len(second["items"]), 5)
        self.assertFalse(second["has_more"])

    def test_settings_and_push_subscription_are_persisted(self):
        initial = self.client.get("/api/settings").json()
        self.assertEqual(initial["sync_interval_minutes"], 15)
        self.assertTrue(initial["notify_invoice"])
        self.assertTrue(initial["vapid_public_key"])

        updated = self.client.post("/api/settings", json={
            "sync_interval_minutes": 7,
            "notify_other": False,
            "notify_invoice": True,
            "notify_payment_unmatched": False,
            "notify_payment_matched": True,
        })
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["sync_interval_minutes"], 7)
        self.assertFalse(updated.json()["notify_other"])

        subscription = {
            "endpoint": "https://push.example.test/subscription/1",
            "keys": {"p256dh": "test-p256dh", "auth": "test-auth"},
        }
        subscribed = self.client.post("/api/push/subscribe", json=subscription).json()
        self.assertEqual(subscribed["push_subscription_count"], 1)
        removed = self.client.request(
            "DELETE", "/api/push/subscribe", json={"endpoint": subscription["endpoint"]}
        ).json()
        self.assertEqual(removed["push_subscription_count"], 0)


if __name__ == "__main__":
    unittest.main()
