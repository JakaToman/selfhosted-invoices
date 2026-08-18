import re
import unicodedata


LEGAL_FORM_TOKENS = {
    "D", "O", "DOO", "DD", "S", "P", "SP", "LTD", "LIMITED", "INC", "LLC", "GMBH",
}


def partner_words(value: str) -> list[str]:
    ascii_value = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode()
    words = re.findall(r"[A-Z0-9]+", ascii_value.upper())
    return [word for word in words if word not in LEGAL_FORM_TOKENS]


def normalized_partner(value: str) -> str:
    """Trajni ključ partnerja brez šumnikov, pravne oblike, ločil in presledkov."""
    return "".join(partner_words(value))
