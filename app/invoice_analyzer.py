from dataclasses import dataclass, fields
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.etree import ElementTree as ET

import pypdfium2 as pdfium
import zxingcpp

from .config import settings
from .db import connection, now_iso
from .pdf_runtime import PDFIUM_LOCK, close_pdfium_object
from .partner_names import normalized_partner


@dataclass
class InvoiceData:
    partner: str = ""
    partner_street: str = ""
    partner_city: str = ""
    payer_name: str = ""
    payer_street: str = ""
    payer_city: str = ""
    amount: str = ""
    due_date: str = ""
    purpose: str = ""
    reference: str = ""
    iban: str = ""
    purpose_code: str = ""
    number: str = ""
    source: str = ""
    qr_payload: str = ""


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def child_text(element: ET.Element, name: str) -> str:
    for child in element.iter():
        if local_name(child.tag) == name and child.text:
            return child.text.strip()
    return ""


def segments(root: ET.Element, name: str):
    return (element for element in root.iter() if local_name(element.tag) == name)


def qualified_value(root: ET.Element, segment: str, qualifier_tag: str,
                    qualifier: str, value_tag: str) -> str:
    for element in segments(root, segment):
        if child_text(element, qualifier_tag) == qualifier:
            return child_text(element, value_tag)
    return ""


def normalize_amount(value: str) -> str:
    try:
        return f"{float(value.replace(',', '.')):.2f}"
    except ValueError:
        return value


def parse_eslog(path: Path) -> InvoiceData | None:
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return None
    if local_name(root.tag).lower() != "invoice":
        return None
    message_type = next((el.text.strip() for el in root.iter()
                         if local_name(el.tag) == "D_0065" and el.text), "")
    if message_type and message_type.upper() != "INVOIC":
        return None

    partner = qualified_value(root, "S_NAD", "D_3035", "SE", "D_3036")
    partner_street = qualified_value(root, "S_NAD", "D_3035", "SE", "D_3042")
    partner_city = qualified_value(root, "S_NAD", "D_3035", "SE", "D_3164")
    payer_name = qualified_value(root, "S_NAD", "D_3035", "BY", "D_3036")
    payer_street = qualified_value(root, "S_NAD", "D_3035", "BY", "D_3042")
    payer_city = qualified_value(root, "S_NAD", "D_3035", "BY", "D_3164")
    amount = qualified_value(root, "S_MOA", "D_5025", "9", "D_5004")
    due_date = qualified_value(root, "S_DTM", "D_2005", "13", "D_2380")
    reference = qualified_value(root, "S_RFF", "D_1153", "PQ", "D_1154")
    iban = qualified_value(root, "S_FII", "D_3035", "RB", "D_3194")
    purpose = qualified_value(root, "S_FTX", "D_4451", "PMD", "D_4440")
    number = next((el.text.strip() for el in root.iter()
                   if local_name(el.tag) == "D_1004" and el.text), "")
    if not purpose:
        purpose = f"Plačilo računa {number}" if number else "Plačilo računa"
    if not partner or not amount:
        return None
    return InvoiceData(partner=partner, partner_street=partner_street,
                       partner_city=partner_city, payer_name=payer_name,
                       payer_street=payer_street, payer_city=payer_city,
                       amount=normalize_amount(amount), due_date=due_date,
                       purpose=purpose, reference=reference, iban=iban,
                       purpose_code="OTHR", number=number, source="e-SLOG XML")


def parse_upn_qr(payload: str) -> InvoiceData | None:
    lines = payload.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if len(lines) < 19 or lines[0].strip().upper() != "UPNQR":
        return None
    try:
        amount = f"{int(lines[8].strip()) / 100:.2f}"
    except ValueError:
        return None
    try:
        due_date = datetime.strptime(lines[13].strip(), "%d.%m.%Y").date().isoformat()
    except ValueError:
        due_date = lines[13].strip()
    return InvoiceData(
        partner=lines[16].strip(), partner_street=lines[17].strip(),
        partner_city=lines[18].strip(), payer_name=lines[5].strip(),
        payer_street=lines[6].strip(), payer_city=lines[7].strip(),
        amount=amount, due_date=due_date,
        purpose=lines[12].strip(), reference=lines[15].strip(),
        iban=lines[14].replace(" ", "").strip(), purpose_code=lines[11].strip(),
        source="UPN QR", qr_payload=payload.strip(),
    )


def build_upn_qr_payload(invoice) -> str:
    """Sestavi 20-vrstični UPN QR zapis po tehničnem standardu ZBS."""
    try:
        cents = int((Decimal(str(invoice["invoice_amount"])) * 100).quantize(Decimal("1")))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("Račun nima veljavnega zneska.")
    if cents < 0:
        raise ValueError("UPN QR ne podpira negativnega zneska.")
    try:
        due_date = datetime.fromisoformat(invoice["invoice_due_date"]).strftime("%d.%m.%Y")
    except (TypeError, ValueError):
        due_date = ""

    def clean(value, maximum):
        return (value or "").replace("\r", " ").replace("\n", " ").strip()[:maximum]

    fields_1_to_19 = [
        "UPNQR", "", "", "", "",
        clean(invoice["invoice_payer_name"], 33),
        clean(invoice["invoice_payer_street"], 33),
        clean(invoice["invoice_payer_city"], 33),
        f"{cents:011d}", "", "",
        clean(invoice["invoice_purpose_code"] or "OTHR", 4).upper(),
        clean(invoice["invoice_purpose"] or "Plačilo računa", 42),
        due_date,
        clean(invoice["invoice_iban"], 34).replace(" ", ""),
        clean(invoice["invoice_reference"], 26).replace(" ", ""),
        clean(invoice["invoice_partner"], 33),
        clean(invoice["invoice_partner_street"], 33),
        clean(invoice["invoice_partner_city"], 33),
    ]
    required = (fields_1_to_19[14], fields_1_to_19[16])
    if not all(required):
        raise ValueError("Za UPN QR manjkata IBAN ali naziv prejemnika.")
    checksum = sum(len(value.encode("iso-8859-2")) + 1 for value in fields_1_to_19)
    return "\n".join(fields_1_to_19 + [f"{checksum:03d}"]) + "\n"


def qr_from_pdf(path: Path) -> InvoiceData | None:
    with PDFIUM_LOCK:
        document = pdfium.PdfDocument(path)
        try:
            for page_index in range(min(len(document), 8)):
                page = document[page_index]
                bitmap = None
                try:
                    bitmap = page.render(scale=4)
                    image = bitmap.to_pil().copy()
                finally:
                    if bitmap is not None:
                        close_pdfium_object(bitmap)
                    close_pdfium_object(page)
                for barcode in zxingcpp.read_barcodes(image):
                    parsed = parse_upn_qr(barcode.text)
                    if parsed:
                        return parsed
        finally:
            close_pdfium_object(document)
    return None


def merge(primary: InvoiceData, secondary: InvoiceData) -> InvoiceData:
    result = InvoiceData()
    for field in fields(InvoiceData):
        setattr(result, field.name,
                getattr(primary, field.name) or getattr(secondary, field.name))
    if primary.source and secondary.source and primary.source != secondary.source:
        result.source = f"{primary.source} + {secondary.source}"
    return result


def analyze_email(email_id: int) -> InvoiceData | None:
    with connection() as db:
        attachments = db.execute(
            "SELECT * FROM attachments WHERE email_id = ? ORDER BY id", (email_id,)
        ).fetchall()
    found: InvoiceData | None = None
    errors = []
    for attachment in attachments:
        path = settings.data_dir / "attachments" / str(email_id) / attachment["stored_name"]
        try:
            parsed = parse_eslog(path) if attachment["original_name"].lower().endswith(".xml") else None
            if parsed:
                found = parsed if not found else merge(found, parsed)
        except Exception as exc:
            errors.append(f"{attachment['original_name']}: {exc}")
    for attachment in attachments:
        if not attachment["original_name"].lower().endswith(".pdf"):
            continue
        path = settings.data_dir / "attachments" / str(email_id) / attachment["stored_name"]
        try:
            parsed = qr_from_pdf(path)
            if parsed:
                found = parsed if not found else merge(found, parsed)
                break
        except Exception as exc:
            errors.append(f"{attachment['original_name']}: {exc}")

    values = found or InvoiceData()
    with connection() as db:
        row = db.execute("SELECT category_manual FROM emails WHERE id = ?", (email_id,)).fetchone()
        if not row:
            return found
        category_sql = "category = category" if row["category_manual"] else "category = ?"
        params = ([] if row["category_manual"] else ["invoice" if found else "other"])
        params.extend([
            values.partner or None, normalized_partner(values.partner) or None,
            values.partner_street or None, values.partner_city or None,
            values.payer_name or None, values.payer_street or None, values.payer_city or None,
            values.amount or None, values.due_date or None,
            values.purpose or None, values.reference or None, values.iban or None,
            values.purpose_code or None, values.number or None, values.source or None,
            values.qr_payload or None, now_iso(), "; ".join(errors) or None, email_id,
        ])
        db.execute(f"""UPDATE emails SET {category_sql},
            invoice_partner=?, invoice_partner_key=?, invoice_partner_street=?, invoice_partner_city=?,
            invoice_payer_name=?, invoice_payer_street=?, invoice_payer_city=?,
            invoice_amount=?, invoice_due_date=?, invoice_purpose=?,
            invoice_reference=?, invoice_iban=?, invoice_purpose_code=?, invoice_number=?,
            invoice_source=?, upn_qr_payload=?, analyzed_at=?, analysis_error=? WHERE id=?""", params)
    return found


def analyze_all(force: bool = False) -> tuple[int, int]:
    with connection() as db:
        where = "" if force else "WHERE analyzed_at IS NULL"
        ids = [row[0] for row in db.execute(f"SELECT id FROM emails {where} ORDER BY id")]
    invoices = sum(analyze_email(email_id) is not None for email_id in ids)
    return len(ids), invoices
