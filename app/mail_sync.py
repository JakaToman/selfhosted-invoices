import email
import imaplib
import re
import threading
from datetime import timezone
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parsedate_to_datetime
from pathlib import Path
from uuid import uuid4

from .config import settings
from .db import connection, now_iso
from .sender_parser import extract_original_sender

sync_lock = threading.Lock()


def decoded(value: str | None, fallback: str = "") -> str:
    if not value:
        return fallback
    try:
        return str(make_header(decode_header(value)))
    except (LookupError, UnicodeError):
        return value


def safe_filename(name: str) -> str:
    name = Path(name).name
    name = re.sub(r"[^\w.() -]+", "_", name, flags=re.UNICODE).strip(" .")
    return name[:180] or "priloga"


def bodies_and_attachments(message: Message):
    text_parts, html_parts, attachments = [], [], []
    for part in message.walk():
        if part.is_multipart():
            continue
        disposition = part.get_content_disposition()
        filename = decoded(part.get_filename())
        payload = part.get_payload(decode=True) or b""
        if disposition == "attachment" or filename:
            attachments.append((safe_filename(filename), part.get_content_type(), payload))
            continue
        charset = part.get_content_charset() or "utf-8"
        content = payload.decode(charset, errors="replace")
        if part.get_content_type() == "text/plain":
            text_parts.append(content)
        elif part.get_content_type() == "text/html":
            html_parts.append(content)
    return "\n".join(text_parts), "\n".join(html_parts), attachments


def import_message(uid: int, raw: bytes) -> bool:
    message = email.message_from_bytes(raw)
    text_body, html_body, attachments = bodies_and_attachments(message)
    original_sender = extract_original_sender(text_body, html_body)
    try:
        received = parsedate_to_datetime(message.get("Date"))
        if received.tzinfo is None:
            received = received.replace(tzinfo=timezone.utc)
        received_at = received.astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError):
        received_at = now_iso()

    email_id = None
    with connection() as db:
        if db.execute("SELECT 1 FROM emails WHERE gmail_uid = ?", (uid,)).fetchone():
            db.execute(
                "INSERT OR IGNORE INTO gmail_seen_uids(gmail_uid, seen_at) VALUES (?, ?)",
                (uid, now_iso()),
            )
            return False
        cursor = db.execute(
            """INSERT INTO emails
               (gmail_uid, message_id, sender, original_sender, recipients, subject, received_at,
                text_body, html_body, imported_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (uid, message.get("Message-ID"), decoded(message.get("From")), original_sender,
             decoded(message.get("To")), decoded(message.get("Subject"), "(brez zadeve)"),
             received_at, text_body, html_body, now_iso()),
        )
        email_id = cursor.lastrowid
        db.execute(
            "INSERT OR IGNORE INTO gmail_seen_uids(gmail_uid, seen_at) VALUES (?, ?)",
            (uid, now_iso()),
        )
        attachment_dir = settings.data_dir / "attachments" / str(email_id)
        for original_name, content_type, payload in attachments:
            attachment_dir.mkdir(parents=True, exist_ok=True)
            stored_name = f"{uuid4().hex}_{original_name}"
            (attachment_dir / stored_name).write_bytes(payload)
            db.execute(
                "INSERT INTO attachments(email_id, original_name, stored_name, content_type, size) VALUES (?, ?, ?, ?, ?)",
                (email_id, original_name, stored_name, content_type, len(payload)),
            )
    from .invoice_analyzer import analyze_email
    analyze_email(email_id)
    from .notifications import notify_email
    notify_email(email_id)
    return True


def sync_gmail() -> int:
    if not settings.gmail_address or not settings.gmail_app_password:
        raise RuntimeError("GMAIL_ADDRESS in GMAIL_APP_PASSWORD nista nastavljena.")
    if not sync_lock.acquire(blocking=False):
        return 0
    imported = 0
    try:
        with imaplib.IMAP4_SSL("imap.gmail.com") as mailbox:
            mailbox.login(settings.gmail_address, settings.gmail_app_password)
            status, _ = mailbox.select("INBOX", readonly=True)
            if status != "OK":
                raise RuntimeError("Gmail predala INBOX ni bilo mogoče odpreti.")
            status, data = mailbox.uid("search", None, "ALL")
            if status != "OK":
                raise RuntimeError("Iskanje po Gmail predalu ni uspelo.")
            with connection() as db:
                known = {
                    row[0] for row in db.execute(
                        "SELECT gmail_uid FROM emails UNION SELECT gmail_uid FROM gmail_seen_uids"
                    )
                }
            for uid_bytes in data[0].split():
                uid = int(uid_bytes)
                if uid in known:
                    continue
                status, rows = mailbox.uid("fetch", uid_bytes, "(RFC822)")
                if status == "OK" and rows and isinstance(rows[0], tuple):
                    imported += int(import_message(uid, rows[0][1]))
        return imported
    finally:
        sync_lock.release()
