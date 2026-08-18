import base64
import json
import logging
import threading

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pywebpush import WebPushException, webpush

from .config import settings
from .db import connection, now_iso
from .preferences import read_preferences


logger = logging.getLogger("moji_racuni")
VAPID_PRIVATE_KEY_PATH = settings.data_dir / "vapid_private.pem"
_key_lock = threading.Lock()
EVENT_PREFERENCES = {
    "other": "notify_other",
    "invoice": "notify_invoice",
    "payment_unmatched": "notify_payment_unmatched",
    "payment_matched": "notify_payment_matched",
}


def ensure_vapid_key() -> ec.EllipticCurvePrivateKey:
    with _key_lock:
        if VAPID_PRIVATE_KEY_PATH.exists():
            return serialization.load_pem_private_key(VAPID_PRIVATE_KEY_PATH.read_bytes(), password=None)
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        private_key = ec.generate_private_key(ec.SECP256R1())
        VAPID_PRIVATE_KEY_PATH.write_bytes(private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        ))
        return private_key


def vapid_public_key() -> str:
    public_numbers = ensure_vapid_key().public_key().public_numbers()
    raw = b"\x04" + public_numbers.x.to_bytes(32, "big") + public_numbers.y.to_bytes(32, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def save_push_subscription(subscription: dict, user_agent: str = "") -> None:
    endpoint = str(subscription.get("endpoint", "")).strip()
    keys = subscription.get("keys") if isinstance(subscription.get("keys"), dict) else {}
    p256dh, auth = str(keys.get("p256dh", "")).strip(), str(keys.get("auth", "")).strip()
    if not endpoint.startswith("https://") or not p256dh or not auth:
        raise ValueError("Neveljavna Push naročnina.")
    with connection() as db:
        db.execute(
            """INSERT INTO push_subscriptions(endpoint, p256dh, auth, user_agent, created_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(endpoint) DO UPDATE SET p256dh=excluded.p256dh, auth=excluded.auth,
                 user_agent=excluded.user_agent, last_error=NULL""",
            (endpoint, p256dh, auth, user_agent[:500], now_iso()),
        )


def delete_push_subscription(endpoint: str) -> None:
    with connection() as db:
        db.execute("DELETE FROM push_subscriptions WHERE endpoint=?", (endpoint,))


def send_push_payload(payload: dict, only_endpoint: str | None = None) -> int:
    ensure_vapid_key()
    where, params = ("WHERE endpoint=?", (only_endpoint,)) if only_endpoint else ("", ())
    with connection() as db:
        subscriptions = db.execute(f"SELECT * FROM push_subscriptions {where}", params).fetchall()
    sent = 0
    for row in subscriptions:
        subscription = {
            "endpoint": row["endpoint"],
            "keys": {"p256dh": row["p256dh"], "auth": row["auth"]},
        }
        try:
            webpush(
                subscription_info=subscription,
                data=json.dumps(payload, ensure_ascii=False),
                vapid_private_key=str(VAPID_PRIVATE_KEY_PATH),
                vapid_claims={"sub": "mailto:admin@moji-eracuni.local"},
                ttl=86400,
                timeout=12,
            )
            with connection() as db:
                db.execute(
                    "UPDATE push_subscriptions SET last_success_at=?, last_error=NULL WHERE id=?",
                    (now_iso(), row["id"]),
                )
            sent += 1
        except WebPushException as exc:
            status = getattr(exc.response, "status_code", None)
            if status in {404, 410}:
                delete_push_subscription(row["endpoint"])
            else:
                with connection() as db:
                    db.execute(
                        "UPDATE push_subscriptions SET last_error=? WHERE id=?",
                        (str(exc)[:1000], row["id"]),
                    )
                logger.warning("Pošiljanje PWA obvestila ni uspelo: %s", exc, extra={"app_source": "push"})
        except Exception as exc:
            logger.exception("Pošiljanje PWA obvestila ni uspelo.", extra={"app_source": "push"})
            with connection() as db:
                db.execute(
                    "UPDATE push_subscriptions SET last_error=? WHERE id=?",
                    (str(exc)[:1000], row["id"]),
                )
    return sent


def send_event_notification(event_type: str, title: str, body: str, url: str, tag: str) -> int:
    preference = EVENT_PREFERENCES.get(event_type)
    if not preference or not read_preferences().get(preference, False):
        return 0
    return send_push_payload({"title": title, "body": body, "url": url, "tag": tag})


def notify_email(email_id: int) -> int:
    with connection() as db:
        row = db.execute("SELECT * FROM emails WHERE id=?", (email_id,)).fetchone()
    if not row:
        return 0
    if row["category"] == "invoice":
        partner = row["invoice_partner"] or "Neznan partner"
        amount = f"{float(row['invoice_amount'] or 0):.2f} €"
        due = f" · rok {row['invoice_due_date']}" if row["invoice_due_date"] else ""
        return send_event_notification(
            "invoice", f"Nov račun · {partner}", f"{amount}{due}",
            f"/emails/{email_id}", f"email-{email_id}",
        )
    return send_event_notification(
        "other", "Nova pošta", row["subject"], f"/emails/{email_id}", f"email-{email_id}",
    )


def notify_payment(result: dict) -> int:
    if result.get("duplicate") or result.get("status") not in {"matched", "unmatched"}:
        return 0
    amount = f"{(result.get('amount_cents') or 0) / 100:.2f} €"
    partner = result.get("partner") or "Neznan partner"
    if result["status"] == "matched":
        email_id = result.get("matched_email_id")
        return send_event_notification(
            "payment_matched", "Plačilo povezano", f"{partner} · {amount}",
            f"/emails/{email_id}" if email_id else "/?view=stats", f"payment-{result['id']}",
        )
    return send_event_notification(
        "payment_unmatched", "Novo nepovezano plačilo", f"{partner} · {amount}",
        "/?view=stats", f"payment-{result['id']}",
    )
