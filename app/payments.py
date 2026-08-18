from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from difflib import SequenceMatcher
import re

from .db import connection, now_iso
from .partner_names import normalized_partner, partner_words


PAYMENT_PATTERN = re.compile(
    r"^\s*(?P<partner>.+?)\s+has\s+received\s+your\s+bank\s+transfer\s+of\s+€\s*(?P<amount>[0-9][0-9.,\s]*)\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedPayment:
    partner: str
    amount_cents: int


def parse_amount_cents(value: str) -> int:
    compact = value.replace(" ", "")
    if "," in compact and "." in compact:
        if compact.rfind(",") > compact.rfind("."):
            compact = compact.replace(".", "").replace(",", ".")
        else:
            compact = compact.replace(",", "")
    elif "," in compact:
        compact = compact.replace(",", ".")
    try:
        amount = Decimal(compact).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError("Zneska plačila ni mogoče razbrati.") from exc
    if amount <= 0:
        raise ValueError("Znesek plačila mora biti pozitiven.")
    return int(amount * 100)


def parse_n26_payment(text: str) -> ParsedPayment:
    cleaned = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    match = PAYMENT_PATTERN.match(cleaned)
    if not match:
        raise ValueError("Besedilo ni prepoznano kot N26 potrdilo bančnega nakazila.")
    return ParsedPayment(
        partner=match.group("partner").strip(),
        amount_cents=parse_amount_cents(match.group("amount")),
    )


def partner_match_score(first: str, second: str) -> float:
    left = normalized_partner(first)
    right = normalized_partner(second)
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    left_tokens, right_tokens = set(partner_words(first)), set(partner_words(second))
    shorter = min(len(left), len(right))
    if shorter >= 4 and (left in right or right in left):
        token_score = 0.94
    elif left_tokens and (left_tokens <= right_tokens or right_tokens <= left_tokens):
        token_score = 0.94
    else:
        token_score = len(left_tokens & right_tokens) / len(left_tokens | right_tokens)
    sequence_score = SequenceMatcher(None, left, right).ratio()
    return max(token_score, sequence_score)


def find_matching_invoice(db, payment: ParsedPayment):
    candidates = db.execute(
        """SELECT * FROM emails
           WHERE category='invoice' AND payment_status='unpaid' AND archived=0
             AND ROUND(CAST(invoice_amount AS REAL) * 100) = ?
           ORDER BY COALESCE(invoice_due_date, '9999-12-31'), received_at, id""",
        (payment.amount_cents,),
    ).fetchall()
    scored = [(partner_match_score(payment.partner, row["invoice_partner"] or ""), row) for row in candidates]
    scored = [item for item in scored if item[0] >= 0.72]
    if not scored:
        return None, None
    scored.sort(key=lambda item: item[0], reverse=True)
    best_score = scored[0][0]
    # Pri več enako dobrih mesečnih računih izberi najstarejši rok plačila,
    # vendar ne ugibaj med različnimi partnerji s skoraj enakim rezultatom.
    best = [item for item in scored if abs(item[0] - best_score) < 0.001]
    normalized_names = {normalized_partner(item[1]["invoice_partner"] or "") for item in best}
    if len(normalized_names) > 1:
        return None, None
    return best[0][1], best_score


def store_webhook_payment(raw_text: str) -> dict:
    raw_text = raw_text.strip()
    if not raw_text:
        raise ValueError("Telo webhook zahteve je prazno.")
    timestamp = now_iso()
    duplicate_after = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    with connection() as db:
        duplicate = db.execute(
            "SELECT * FROM webhook_placila WHERE raw_text=? AND received_at>=? ORDER BY id DESC LIMIT 1",
            (raw_text, duplicate_after),
        ).fetchone()
        if duplicate:
            return payment_result(duplicate, duplicate=True)

        try:
            parsed = parse_n26_payment(raw_text)
        except ValueError as exc:
            cursor = db.execute(
                """INSERT INTO webhook_placila
                   (received_at, raw_text, status, parse_error) VALUES (?, ?, 'invalid', ?)""",
                (timestamp, raw_text, str(exc)),
            )
            row = db.execute("SELECT * FROM webhook_placila WHERE id=?", (cursor.lastrowid,)).fetchone()
            return payment_result(row)

        invoice, score = find_matching_invoice(db, parsed)
        status = "matched" if invoice else "unmatched"
        cursor = db.execute(
            """INSERT INTO webhook_placila
               (received_at, raw_text, partner, partner_key, amount_cents, status,
                matched_email_id, match_score, matched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                timestamp, raw_text, parsed.partner, normalized_partner(parsed.partner),
                parsed.amount_cents, status,
                invoice["id"] if invoice else None, score,
                timestamp if invoice else None,
            ),
        )
        if invoice:
            db.execute(
                """UPDATE emails SET payment_status='paid', paid_at=?, archived=0
                   WHERE id=?""",
                (timestamp, invoice["id"]),
            )
        row = db.execute("SELECT * FROM webhook_placila WHERE id=?", (cursor.lastrowid,)).fetchone()
        return payment_result(row)


def payment_result(row, duplicate: bool = False) -> dict:
    return {
        "id": row["id"], "received_at": row["received_at"],
        "raw_text": row["raw_text"], "partner": row["partner"],
        "partner_key": row["partner_key"],
        "amount_cents": row["amount_cents"], "status": row["status"],
        "parse_error": row["parse_error"], "matched_email_id": row["matched_email_id"],
        "match_score": row["match_score"], "matched_at": row["matched_at"],
        "duplicate": duplicate,
    }


def payment_history_for_partner(db, partner: str, limit: int = 3) -> list[dict]:
    """Združi plačane račune in nepovezane webhooke brez dvojnega štetja."""
    invoice_rows = db.execute(
        """SELECT e.id AS email_id, e.invoice_partner AS partner, e.invoice_amount AS amount,
                  COALESCE(MAX(p.received_at), e.paid_at) AS transaction_at,
                  e.invoice_due_date AS due_date, e.invoice_purpose AS purpose
           FROM emails e
           LEFT JOIN webhook_placila p
             ON p.matched_email_id=e.id AND p.status='matched'
           WHERE e.category='invoice' AND (
                 (e.payment_status='paid' AND e.archived=0 AND e.paid_at IS NOT NULL)
                 OR p.id IS NOT NULL)
           GROUP BY e.id"""
    ).fetchall()
    webhook_rows = db.execute(
        """SELECT id, partner, amount_cents, received_at
           FROM webhook_placila
           WHERE matched_email_id IS NULL AND status='unmatched'
             AND partner IS NOT NULL AND amount_cents IS NOT NULL"""
    ).fetchall()

    history = []
    for row in invoice_rows:
        if row["transaction_at"] and partner_match_score(partner, row["partner"] or "") >= 0.72:
            history.append({
                "source": "invoice", "email_id": row["email_id"], "partner": row["partner"],
                "amount": row["amount"], "transaction_at": row["transaction_at"],
                "due_date": row["due_date"], "purpose": row["purpose"],
            })
    for row in webhook_rows:
        if partner_match_score(partner, row["partner"] or "") >= 0.72:
            history.append({
                "source": "webhook", "email_id": None, "partner": row["partner"],
                "amount": f"{row['amount_cents'] / 100:.2f}", "transaction_at": row["received_at"],
                "due_date": None, "purpose": None,
            })
    history.sort(key=lambda item: item["transaction_at"], reverse=True)
    return history[:limit]
