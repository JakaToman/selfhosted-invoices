import re
from email.utils import parseaddr
from html.parser import HTMLParser

from .db import connection


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() in {"br", "p", "div", "tr", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")
        for name, value in attrs:
            if name.lower() == "href" and value and value.lower().startswith("mailto:"):
                self.parts.append(f" <{value[7:].split('?', 1)[0]}>")

    def handle_endtag(self, tag):
        if tag.lower() in {"p", "div", "tr", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)

    def text(self) -> str:
        return "".join(self.parts)


HEADER_RE = re.compile(
    r"(?im)^\s*(?:od|from|sender|pošiljatelj)\s*:\s*(?P<value>[^\r\n]{1,500})"
)


def _html_text(value: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(value)
        parser.close()
        return parser.text()
    except Exception:
        return ""


def extract_original_sender(text_body: str, html_body: str) -> str | None:
    """Vrne prvotnega pošiljatelja posredovanega sporočila ali varno None."""
    sources = [text_body or "", _html_text(html_body or "")]
    for source in sources:
        for match in HEADER_RE.finditer(source):
            candidate = " ".join(match.group("value").split()).strip()
            name, address = parseaddr(candidate)
            if address and "@" in address:
                return f"{name} <{address}>" if name else address
    return None


def backfill_original_senders() -> int:
    with connection() as db:
        rows = db.execute(
            "SELECT id, text_body, html_body FROM emails WHERE original_sender IS NULL"
        ).fetchall()
        updated = 0
        for row in rows:
            sender = extract_original_sender(row["text_body"], row["html_body"])
            if sender:
                db.execute("UPDATE emails SET original_sender=? WHERE id=?", (sender, row["id"]))
                updated += 1
    return updated
