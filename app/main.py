import asyncio
from io import BytesIO
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import re
import secrets
import unicodedata
from zoneinfo import ZoneInfo

import segno
import pypdfium2 as pdfium
from PIL import Image, ImageDraw, ImageFont
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .config import settings
from .db import connection, init_db, now_iso
from .mail_sync import sync_gmail
from .invoice_analyzer import analyze_all, build_upn_qr_payload
from .sender_parser import backfill_original_senders
from .db_logging import begin_run, configure_db_logging, finish_run
from .pdf_runtime import PDFIUM_LOCK, close_pdfium_object
from .payments import payment_history_for_partner, store_webhook_payment
from .preferences import read_preferences, save_preferences
from .notifications import (
    delete_push_subscription, ensure_vapid_key, notify_payment, save_push_subscription,
    send_push_payload, vapid_public_key,
)

BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"
templates = Jinja2Templates(directory=BASE_DIR / "templates")
ASSET_VERSION = str(max(int(path.stat().st_mtime) for path in STATIC_DIR.rglob("*") if path.is_file()))
templates.env.globals["asset_version"] = ASSET_VERSION
last_sync = {"ok": None, "message": "Sinhronizacija se še ni izvedla."}
logger = configure_db_logging()
sync_settings_changed = asyncio.Event()


async def run_sync():
    try:
        count = await asyncio.to_thread(sync_gmail)
        last_sync.update(ok=True, message=f"Sinhronizirano; {count} novih sporočil.")
        logger.info(
            "Gmail sinhronizacija končana; %s novih sporočil.", count,
            extra={"app_source": "gmail"},
        )
    except Exception as exc:
        last_sync.update(ok=False, message=str(exc))
        logger.exception("Gmail sinhronizacija ni uspela.", extra={"app_source": "gmail"})


async def sync_worker():
    while True:
        await run_sync()
        interval = read_preferences()["sync_interval_minutes"]
        try:
            await asyncio.wait_for(sync_settings_changed.wait(), timeout=max(1, interval) * 60)
        except asyncio.TimeoutError:
            pass
        finally:
            sync_settings_changed.clear()


async def background_worker():
    try:
        await asyncio.to_thread(analyze_all)
        await asyncio.to_thread(backfill_original_senders)
    except Exception:
        logger.exception("Začetna obdelava sporočil ni uspela.", extra={"app_source": "worker"})
    await sync_worker()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    ensure_vapid_key()
    run_id, unfinished_runs = begin_run()
    if unfinished_runs:
        logger.error(
            "Zaznan je bil nečist zaključek prejšnjega procesa (%s nedokončanih zagonov).",
            unfinished_runs, extra={"app_source": "system"},
        )
    logger.info("Aplikacija je zagnana.", extra={"app_source": "system"})
    task = asyncio.create_task(background_worker())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        logger.info("Aplikacija je ustavljena.", extra={"app_source": "system"})
        finish_run(run_id)


app = FastAPI(title="Moji eRačuni", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.middleware("http")
async def prevent_stale_ui(request: Request, call_next):
    try:
        response = await call_next(request)
    except Exception:
        logger.exception(
            "%s %s se je končal z neobravnavano napako.",
            request.method, request.url.path, extra={"app_source": "http"},
        )
        raise
    if response.status_code >= 500:
        logger.error(
            "%s %s je vrnil HTTP %s.", request.method, request.url.path, response.status_code,
            extra={"app_source": "http"},
        )
    if request.url.path.startswith("/static/") or response.headers.get("content-type", "").startswith("text/html"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


def local_datetime(value: str | None) -> str:
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value).astimezone(ZoneInfo("Europe/Ljubljana")).strftime("%d. %m. %Y ob %H:%M")
    except ValueError:
        return value


templates.env.filters["local_datetime"] = local_datetime


def get_email(email_id: int):
    with connection() as db:
        row = db.execute("SELECT * FROM emails WHERE id = ?", (email_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Sporočilo ne obstaja.")
    return row


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(request, "spa.html", {})


@app.get("/emails/{email_id}", response_class=HTMLResponse)
def detail_shell(request: Request, email_id: int):
    get_email(email_id)
    return templates.TemplateResponse(request, "spa.html", {})


@app.get("/manifest.webmanifest", include_in_schema=False)
def web_manifest():
    return FileResponse(
        STATIC_DIR / "manifest.webmanifest",
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/service-worker.js", include_in_schema=False)
def service_worker():
    source = (STATIC_DIR / "service-worker.js").read_text(encoding="utf-8")
    return Response(
        source.replace("__ASSET_VERSION__", ASSET_VERSION),
        media_type="application/javascript",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Service-Worker-Allowed": "/",
        },
    )


@app.get("/offline.html", response_class=HTMLResponse, include_in_schema=False)
def offline_page():
    return HTMLResponse((STATIC_DIR / "offline.html").read_text(encoding="utf-8"))


def view_query(view: str) -> tuple[str, str]:
    if view == "invoices":
        return view, "WHERE category = 'invoice'"
    if view == "unpaid":
        return view, "WHERE category = 'invoice' AND payment_status = 'unpaid' AND archived = 0"
    return "other", "WHERE category = 'other'"


def list_item(row) -> dict:
    return {
        "id": row["id"], "subject": row["subject"], "sender": row["sender"],
        "received_at": row["received_at"], "category": row["category"],
        "payment_status": row["payment_status"], "paid_at": row["paid_at"],
        "paid_at_display": local_datetime(row["paid_at"]), "archived": bool(row["archived"]),
        "is_read": bool(row["is_read"]), "invoice_partner": row["invoice_partner"],
        "invoice_partner_key": row["invoice_partner_key"],
        "invoice_amount": row["invoice_amount"], "invoice_due_date": row["invoice_due_date"],
        "invoice_purpose": row["invoice_purpose"], "invoice_reference": row["invoice_reference"],
        "qr_viewed_at": row["qr_viewed_at"], "qr_downloaded_at": row["qr_downloaded_at"],
    }


def history_item(item: dict) -> dict:
    return {
        **item,
        "transaction_at_display": local_datetime(item["transaction_at"]),
        "amount": f"{Decimal(item['amount'] or '0'):.2f}",
    }


def current_counts(db) -> dict:
    return {
        "unread_other": db.execute(
            "SELECT count(*) FROM emails WHERE category='other' AND is_read=0"
        ).fetchone()[0],
        "unpaid": db.execute(
            "SELECT count(*) FROM emails WHERE category='invoice' AND payment_status='unpaid' AND archived=0"
        ).fetchone()[0],
    }


@app.get("/api/emails")
def api_emails(view: str = "other"):
    view, where = view_query(view)
    with connection() as db:
        emails = db.execute(f"SELECT * FROM emails {where} ORDER BY received_at DESC").fetchall()
        counts = current_counts(db)
        items = [list_item(row) for row in emails]
        if view == "unpaid":
            for item in items:
                history = payment_history_for_partner(db, item["invoice_partner"] or "", limit=1)
                item["latest_partner_payment"] = history_item(history[0]) if history else None
    return {"view": view, "items": items,
            "counts": counts, "sync": last_sync}


@app.get("/api/emails/{email_id}/partner-payments")
def api_partner_payments(email_id: int):
    row = get_email(email_id)
    partner = row["invoice_partner"] or ""
    with connection() as db:
        items = payment_history_for_partner(db, partner, limit=3) if partner else []
    return {"partner": partner, "items": [history_item(item) for item in items]}


@app.get("/api/partners")
def api_partners():
    with connection() as db:
        invoice_rows = db.execute(
            """SELECT invoice_partner_key AS partner_key, MAX(invoice_partner) AS partner, COUNT(*) AS count
               FROM emails WHERE category='invoice' AND COALESCE(invoice_partner_key, '')<>''
               GROUP BY invoice_partner_key ORDER BY partner COLLATE NOCASE"""
        ).fetchall()
        webhook_rows = db.execute(
            """SELECT partner_key, MAX(partner) AS partner, COUNT(*) AS count
               FROM webhook_placila WHERE COALESCE(partner_key, '')<>''
               GROUP BY partner_key ORDER BY partner COLLATE NOCASE"""
        ).fetchall()
    serialize = lambda rows: [dict(row) for row in rows]
    return {"invoice_partners": serialize(invoice_rows), "webhook_partners": serialize(webhook_rows)}


@app.get("/api/emails/{email_id}")
def api_email_detail(email_id: int):
    with connection() as db:
        db.execute("UPDATE emails SET is_read=1, read_at=COALESCE(read_at, ?) WHERE id=?", (now_iso(), email_id))
        attachments = db.execute("SELECT * FROM attachments WHERE email_id = ?", (email_id,)).fetchall()
    row = get_email(email_id)
    result = list_item(row)
    result.update({
        "original_sender": row["original_sender"], "text_body": row["text_body"],
        "has_html_body": bool(row["html_body"]), "invoice_partner_street": row["invoice_partner_street"],
        "invoice_partner_city": row["invoice_partner_city"], "invoice_iban": row["invoice_iban"],
        "invoice_source": row["invoice_source"],
        "attachments": [{
            "id": item["id"], "original_name": item["original_name"],
            "size": item["size"], "content_type": item["content_type"],
            "viewable": Path(item["original_name"]).suffix.lower() in {".pdf", ".jpeg", ".jpg", ".png", ".gif"},
        } for item in attachments],
    })
    with connection() as db:
        partner_history = payment_history_for_partner(db, row["invoice_partner"] or "", limit=3)
        counts = current_counts(db)
    result["partner_payments"] = [history_item(item) for item in partner_history]
    result["counts"] = counts
    return result


@app.get("/api/logs")
def api_logs(before_id: int | None = None):
    where = "WHERE id < ?" if before_id else ""
    params = (before_id,) if before_id else ()
    with connection() as db:
        rows = db.execute(
            f"SELECT * FROM app_logs {where} ORDER BY id DESC LIMIT 51", params
        ).fetchall()
    has_more = len(rows) > 50
    rows = rows[:50]
    return {
        "items": [{
            "id": row["id"], "created_at": row["created_at"],
            "created_at_display": local_datetime(row["created_at"]),
            "level": row["level"], "source": row["source"],
            "message": row["message"], "details": row["details"],
        } for row in rows],
        "has_more": has_more,
        "next_before_id": rows[-1]["id"] if has_more and rows else None,
    }


@app.get("/api/settings")
def api_settings():
    return {**read_preferences(), "vapid_public_key": vapid_public_key()}


@app.post("/api/settings")
async def api_save_settings(request: Request):
    try:
        payload = await request.json()
        result = save_preferences(payload if isinstance(payload, dict) else {})
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    sync_settings_changed.set()
    logger.info(
        "Nastavitve so shranjene; Gmail interval je %s minut.",
        result["sync_interval_minutes"], extra={"app_source": "settings"},
    )
    return {**result, "vapid_public_key": vapid_public_key()}


@app.post("/api/push/subscribe")
async def api_push_subscribe(request: Request):
    try:
        payload = await request.json()
        save_push_subscription(payload if isinstance(payload, dict) else {}, request.headers.get("user-agent", ""))
    except (ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    logger.info("Nova naprava je naročena na PWA obvestila.", extra={"app_source": "push"})
    return {"ok": True, "push_subscription_count": read_preferences()["push_subscription_count"]}


@app.delete("/api/push/subscribe")
async def api_push_unsubscribe(request: Request):
    try:
        payload = await request.json()
        endpoint = str(payload.get("endpoint", "")) if isinstance(payload, dict) else ""
    except json.JSONDecodeError as exc:
        raise HTTPException(400, "Neveljavno telo zahteve.") from exc
    if endpoint:
        delete_push_subscription(endpoint)
    logger.info("Naprava je odjavljena od PWA obvestil.", extra={"app_source": "push"})
    return {"ok": True, "push_subscription_count": read_preferences()["push_subscription_count"]}


@app.post("/api/push/test")
async def api_push_test(request: Request):
    try:
        payload = await request.json()
        endpoint = str(payload.get("endpoint", "")) if isinstance(payload, dict) else ""
    except json.JSONDecodeError as exc:
        raise HTTPException(400, "Neveljavno telo zahteve.") from exc
    sent = await asyncio.to_thread(send_push_payload, {
        "title": "Moji eRačuni", "body": "PWA obvestila delujejo.",
        "url": "/?view=other", "tag": "push-test",
    }, endpoint or None)
    return {"ok": sent > 0, "sent": sent}


def require_api_token(request: Request) -> None:
    authorization = request.headers.get("Authorization", "")
    bearer = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
    provided = request.headers.get("X-API-Token", "") or bearer
    configured = settings.api_token
    if not configured or configured == "change-me":
        raise HTTPException(503, "API_TOKEN ni nastavljen.")
    if not provided or not secrets.compare_digest(provided, configured):
        logger.warning("Zavrnjen webhook z neveljavnim API tokenom.", extra={"app_source": "webhook"})
        raise HTTPException(401, "Neveljaven API token.")


@app.post("/api/webhooks/placilo")
async def webhook_placilo(request: Request):
    require_api_token(request)
    body = await request.body()
    content_type = request.headers.get("content-type", "").lower()
    try:
        if "application/json" in content_type:
            payload = json.loads(body.decode("utf-8"))
            raw_text = str(payload.get("text", "")) if isinstance(payload, dict) else ""
        else:
            raw_text = body.decode("utf-8")
        result = store_webhook_payment(raw_text)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        logger.warning("Webhook plačila je bil zavrnjen: %s", exc, extra={"app_source": "webhook"})
        raise HTTPException(400, str(exc)) from exc

    if result["status"] == "matched":
        logger.info(
            "Plačilo %s %.2f € je povezano z računom %s%s.",
            result["partner"], result["amount_cents"] / 100, result["matched_email_id"],
            " (podvojen webhook)" if result["duplicate"] else "",
            extra={"app_source": "webhook"},
        )
    elif result["status"] == "invalid":
        logger.warning(
            "Webhook je shranjen, vendar besedila ni bilo mogoče razbrati: %s",
            result["parse_error"], extra={"app_source": "webhook"},
        )
    else:
        logger.info(
            "Plačilo %s %.2f € je shranjeno brez ujemajočega računa%s.",
            result["partner"], result["amount_cents"] / 100,
            " (podvojen webhook)" if result["duplicate"] else "",
            extra={"app_source": "webhook"},
        )
    await asyncio.to_thread(notify_payment, result)
    return {"ok": result["status"] != "invalid", **result}


@app.get("/api/stats")
def api_stats():
    with connection() as db:
        paid_rows = db.execute(
            """SELECT * FROM emails
               WHERE category='invoice' AND payment_status='paid' AND archived=0 AND paid_at IS NOT NULL
               ORDER BY paid_at DESC"""
        ).fetchall()
        payment_rows = db.execute(
            """SELECT p.*, e.subject AS matched_subject, e.invoice_partner AS matched_partner,
                      e.invoice_amount AS matched_amount
               FROM webhook_placila p LEFT JOIN emails e ON e.id=p.matched_email_id
               ORDER BY p.received_at DESC, p.id DESC"""
        ).fetchall()
        counts = current_counts(db)

    by_month: dict[str, dict] = {}
    by_partner_month: dict[tuple[str, str], dict] = {}
    total = Decimal("0")
    for row in paid_rows:
        try:
            month = datetime.fromisoformat(row["paid_at"]).astimezone(ZoneInfo("Europe/Ljubljana")).strftime("%Y-%m")
            amount = Decimal(row["invoice_amount"] or "0")
        except (ValueError, TypeError):
            continue
        total += amount
        month_item = by_month.setdefault(month, {"month": month, "count": 0, "amount": Decimal("0")})
        month_item["count"] += 1
        month_item["amount"] += amount
        partner = row["invoice_partner"] or "Neznan partner"
        partner_item = by_partner_month.setdefault(
            (partner, month), {"partner": partner, "month": month, "count": 0, "amount": Decimal("0")}
        )
        partner_item["count"] += 1
        partner_item["amount"] += amount

    def serializable(items):
        return [{**item, "amount": f"{item['amount']:.2f}"} for item in items]

    payments = [{
        "id": row["id"], "received_at": row["received_at"],
        "received_at_display": local_datetime(row["received_at"]),
        "partner": row["partner"],
        "amount": f"{row['amount_cents'] / 100:.2f}" if row["amount_cents"] is not None else None,
        "status": row["status"], "parse_error": row["parse_error"],
        "raw_text": row["raw_text"], "matched_email_id": row["matched_email_id"],
        "matched_subject": row["matched_subject"], "matched_partner": row["matched_partner"],
    } for row in payment_rows]
    return {
        "summary": {
            "paid_count": len(paid_rows), "paid_total": f"{total:.2f}",
            "payment_count": len(payments),
            "unmatched_count": sum(item["status"] == "unmatched" for item in payments),
        },
        "by_month": serializable(sorted(by_month.values(), key=lambda item: item["month"], reverse=True)),
        "by_partner_month": serializable(sorted(
            by_partner_month.values(), key=lambda item: (item["month"], item["partner"].lower()), reverse=True
        )),
        "recent_paid": [list_item(row) for row in paid_rows[:20]],
        "payments": payments,
        "counts": counts,
        "sync": last_sync,
    }


@app.post("/api/emails/{email_id}/read")
def api_set_read(email_id: int, is_read: bool = Form(...)):
    get_email(email_id)
    with connection() as db:
        db.execute("UPDATE emails SET is_read=?, read_at=? WHERE id=?",
                   (int(is_read), now_iso() if is_read else None, email_id))
        counts = current_counts(db)
    return {"ok": True, "is_read": is_read, "counts": counts}


@app.get("/emails/{email_id}/html", response_class=HTMLResponse)
def email_html(email_id: int):
    body = get_email(email_id)["html_body"] or "<p>HTML vsebine ni.</p>"
    responsive = """
    <style>
      html,body{margin:0!important;padding:0!important;max-width:100%!important;overflow-x:hidden!important}
      *,*::before,*::after{box-sizing:border-box;overflow-wrap:anywhere}
      img,video,svg,table{max-width:100%!important;height:auto!important}
      pre{white-space:pre-wrap!important;word-break:break-word!important}
    </style><base target="_blank">
    """
    return HTMLResponse(f"<!doctype html><html><head><meta charset='utf-8'>{responsive}</head><body>{body}</body></html>")


@app.post("/emails/{email_id}/update")
def update_email(request: Request, email_id: int, category: str = Form(...), payment_status: str = Form(...)):
    if category not in {"invoice", "other"} or payment_status not in {"paid", "unpaid", "archived"}:
        raise HTTPException(400, "Neveljavna vrednost.")
    current = get_email(email_id)
    paid_at = current["paid_at"]
    archived = payment_status == "archived"
    stored_payment_status = current["payment_status"] if archived else payment_status
    if payment_status == "paid" and (current["payment_status"] != "paid" or current["archived"]):
        paid_at = now_iso()
    elif payment_status == "unpaid":
        paid_at = None
    with connection() as db:
        db.execute("UPDATE emails SET category=?, payment_status=?, paid_at=?, archived=?, category_manual=1 WHERE id=?",
                   (category, stored_payment_status, paid_at, int(archived), email_id))
        updated = db.execute("SELECT * FROM emails WHERE id = ?", (email_id,)).fetchone()
        counts = current_counts(db)
    if request.headers.get("X-Requested-With") == "fetch":
        return {"ok": True, "item": list_item(updated), "counts": counts}
    return RedirectResponse(f"/emails/{email_id}", status_code=303)


@app.post("/emails/{email_id}/read-toggle")
def toggle_read(email_id: int):
    row = get_email(email_id)
    is_read = not bool(row["is_read"])
    with connection() as db:
        db.execute("UPDATE emails SET is_read=?, read_at=? WHERE id=?",
                   (int(is_read), now_iso() if is_read else None, email_id))
    return {"ok": True, "is_read": is_read}


def qr_png(row) -> bytes:
    payload = row["upn_qr_payload"] or build_upn_qr_payload(row)
    qr = segno.make_qr(payload, error="m", version=15, mode="byte",
                       encoding="iso-8859-2", eci=True, boost_error=False)
    output = BytesIO()
    qr.save(output, kind="png", scale=7, border=4)
    return output.getvalue()


def require_invoice(email_id: int):
    row = get_email(email_id)
    if row["category"] != "invoice":
        raise HTTPException(404, "Sporočilo ni račun.")
    return row


@app.get("/emails/{email_id}/qr.png")
def invoice_qr(email_id: int):
    row = require_invoice(email_id)
    try:
        png = qr_png(row)
    except (ValueError, UnicodeEncodeError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return Response(png, media_type="image/png",
                    headers={"Cache-Control": "private, max-age=300"})


def safe_qr_filename(row) -> str:
    partner = unicodedata.normalize("NFKD", row["invoice_partner"] or "racun")
    partner = "".join(ch for ch in partner if ch.isascii() and ch.isalnum())[:5] or "racun"
    amount = re.sub(r"[^0-9.,]", "", row["invoice_amount"] or "0")
    today = datetime.now(ZoneInfo("Europe/Ljubljana")).strftime("%Y-%m-%d")
    return f"{today}_{partner}_{amount}.png"


@app.get("/emails/{email_id}/qr-download.png")
def invoice_qr_download(email_id: int):
    row = require_invoice(email_id)
    try:
        qr_image = Image.open(BytesIO(qr_png(row))).convert("RGB")
        header_height = 100
        quiet_margin = max(16, round(qr_image.width * 0.10))
        canvas = Image.new(
            "RGB",
            (qr_image.width + quiet_margin * 2, qr_image.height + header_height + quiet_margin),
            "white",
        )
        canvas.paste(qr_image, (quiet_margin, header_height))
        draw = ImageDraw.Draw(canvas)
        try:
            title_font = ImageFont.truetype("arial.ttf", 30)
            amount_font = ImageFont.truetype("arialbd.ttf", 34)
        except OSError:
            title_font = amount_font = ImageFont.load_default()
        partner = row["invoice_partner"] or "Račun"
        amount = f"{float(row['invoice_amount']):.2f} €"
        draw.text((canvas.width / 2, 12), partner, fill="#17324d", font=title_font, anchor="ma")
        draw.text((canvas.width / 2, 53), amount, fill="#0b5c97", font=amount_font, anchor="ma")
        output = BytesIO()
        canvas.save(output, format="PNG", optimize=True)
    except (ValueError, UnicodeEncodeError, OSError) as exc:
        raise HTTPException(422, str(exc)) from exc
    filename = safe_qr_filename(row)
    return Response(output.getvalue(), media_type="image/png", headers={
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "private, no-store",
    })


@app.post("/emails/{email_id}/qr-action/{action}")
def record_qr_action(email_id: int, action: str):
    require_invoice(email_id)
    column = {"view": "qr_viewed_at", "download": "qr_downloaded_at"}.get(action)
    if not column:
        raise HTTPException(400, "Neveljavna QR akcija.")
    timestamp = now_iso()
    with connection() as db:
        db.execute(f"UPDATE emails SET {column}=? WHERE id=?", (timestamp, email_id))
    return {"ok": True, "at": timestamp}


@app.get("/attachments/{attachment_id}")
def attachment(attachment_id: int, mode: str = "view"):
    row, path = get_attachment_file(attachment_id)
    if mode not in {"view", "download"}:
        raise HTTPException(400, "Neveljaven način odpiranja.")
    extension = Path(row["original_name"]).suffix.lower()
    viewable = extension in {".pdf", ".jpeg", ".jpg", ".png", ".gif"}
    if mode == "view" and not viewable:
        raise HTTPException(415, "Datoteko tega tipa lahko samo prenesete.")
    return FileResponse(
        path, media_type=row["content_type"], filename=row["original_name"],
        content_disposition_type="inline" if mode == "view" else "attachment",
    )


def get_attachment_file(attachment_id: int):
    with connection() as db:
        row = db.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Priloga ne obstaja.")
    path = settings.data_dir / "attachments" / str(row["email_id"]) / row["stored_name"]
    if not path.is_file():
        raise HTTPException(404, "Datoteka priloge manjka.")
    return row, path


@app.get("/attachments/{attachment_id}/preview", response_class=HTMLResponse)
def attachment_preview(attachment_id: int):
    row, path = get_attachment_file(attachment_id)
    extension = Path(row["original_name"]).suffix.lower()
    if extension == ".pdf":
        try:
            with PDFIUM_LOCK:
                document = pdfium.PdfDocument(path)
                try:
                    page_count = len(document)
                finally:
                    close_pdfium_object(document)
        except Exception as exc:
            logger.exception(
                "Predogleda PDF priloge %s ni bilo mogoče pripraviti.", attachment_id,
                extra={"app_source": "pdf"},
            )
            raise HTTPException(422, "PDF priloge ni bilo mogoče prikazati.") from exc
        logger.info(
            "Odprt PDF predogled priloge %s (%s strani).", attachment_id, page_count,
            extra={"app_source": "pdf"},
        )
        pages = "".join(
            f'<img src="/attachments/{attachment_id}/pages/{page}.jpg" '
            f'alt="Stran {page + 1} od {page_count}" loading="{"eager" if page == 0 else "lazy"}">'
            for page in range(page_count)
        )
    elif extension in {".jpeg", ".jpg", ".png", ".gif"}:
        pages = f'<img src="/attachments/{attachment_id}?mode=view" alt="Priloga">'
    else:
        raise HTTPException(415, "Datoteko tega tipa lahko samo prenesete.")
    return HTMLResponse(f"""<!doctype html><html lang="sl"><head>
      <meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
      <style>
        *{{box-sizing:border-box}} html,body{{margin:0;min-height:100%;background:#cfd6dc}}
        body{{padding:8px;display:grid;gap:8px;align-content:start}}
        img{{display:block;width:100%;max-width:1200px;height:auto;margin:0 auto;background:white;box-shadow:0 1px 5px #0003}}
        @media(max-width:600px){{body{{padding:3px;gap:3px}}}}
      </style></head><body>{pages}</body></html>""")


@app.get("/attachments/{attachment_id}/pages/{page_number}.jpg")
def attachment_pdf_page(attachment_id: int, page_number: int):
    row, path = get_attachment_file(attachment_id)
    if Path(row["original_name"]).suffix.lower() != ".pdf":
        raise HTTPException(415, "Priloga ni PDF.")
    try:
        with PDFIUM_LOCK:
            document = pdfium.PdfDocument(path)
            page = None
            bitmap = None
            try:
                if page_number < 0 or page_number >= len(document):
                    raise HTTPException(404, "Stran ne obstaja.")
                page = document[page_number]
                bitmap = page.render(scale=2.3)
                image = bitmap.to_pil().convert("RGB").copy()
            finally:
                if bitmap is not None:
                    close_pdfium_object(bitmap)
                if page is not None:
                    close_pdfium_object(page)
                close_pdfium_object(document)
        output = BytesIO()
        image.save(output, format="JPEG", quality=88, optimize=True)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(
            "Izris strani %s PDF priloge %s ni uspel.", page_number + 1, attachment_id,
            extra={"app_source": "pdf"},
        )
        raise HTTPException(422, "Strani PDF ni bilo mogoče prikazati.") from exc
    return Response(
        output.getvalue(), media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=86400"},
    )


@app.post("/sync")
async def sync_now():
    await run_sync()
    return RedirectResponse("/", status_code=303)


@app.post("/api/sync")
async def api_sync_now():
    await run_sync()
    return last_sync


@app.get("/health")
def health():
    return {"status": "ok"}
