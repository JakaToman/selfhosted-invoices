import tempfile
import unittest
from pathlib import Path

from app.invoice_analyzer import build_upn_qr_payload, parse_eslog, parse_upn_qr


class InvoiceAnalyzerTests(unittest.TestCase):
    def test_parses_upn_qr(self):
        payload = (
            "UPNQR\n\n\n\n\nPLAČNIK\nULICA 1\n1000 LJUBLJANA\n"
            "00000001234\n\n\nOTHR\nPlačilo računa 42\n31.07.2026\n"
            "SI56123456789012345\nSI120000000000042\nPARTNER d.o.o.\n"
            "CESTA 2\n2000 MARIBOR\n123\n"
        )
        result = parse_upn_qr(payload)
        self.assertIsNotNone(result)
        self.assertEqual(result.amount, "12.34")
        self.assertEqual(result.due_date, "2026-07-31")
        self.assertEqual(result.partner, "PARTNER d.o.o.")
        self.assertEqual(result.reference, "SI120000000000042")

    def test_rejects_regular_qr(self):
        self.assertIsNone(parse_upn_qr("https://example.com"))

    def test_builds_valid_upn_checksum(self):
        invoice = {
            "invoice_amount": "12.34", "invoice_due_date": "2026-07-31",
            "invoice_purpose_code": "OTHR", "invoice_purpose": "Plačilo računa 42",
            "invoice_iban": "SI56123456789012345", "invoice_reference": "SI12000042",
            "invoice_partner": "PARTNER", "invoice_partner_street": "CESTA 2",
            "invoice_partner_city": "2000 MARIBOR", "invoice_payer_name": "PLAČNIK",
            "invoice_payer_street": "ULICA 1", "invoice_payer_city": "1000 LJUBLJANA",
        }
        payload = build_upn_qr_payload(invoice)
        lines = payload.splitlines()
        expected = sum(len(value.encode("iso-8859-2")) + 1 for value in lines[:19])
        self.assertEqual(len(lines), 20)
        self.assertEqual(int(lines[19]), expected)
        self.assertEqual(lines[8], "00000001234")

    def test_parses_eslog_qualifiers(self):
        xml = """<Invoice><D_0065>INVOIC</D_0065><D_1004>R-42</D_1004>
        <S_NAD><D_3035>SE</D_3035><D_3036>PARTNER</D_3036><D_3042>CESTA 2</D_3042><D_3164>MARIBOR</D_3164></S_NAD>
        <S_DTM><D_2005>13</D_2005><D_2380>2026-07-31</D_2380></S_DTM>
        <S_RFF><D_1153>PQ</D_1153><D_1154>SI1242</D_1154></S_RFF>
        <S_FII><D_3035>RB</D_3035><D_3194>SI561234</D_3194></S_FII>
        <S_MOA><D_5025>9</D_5025><D_5004>12.34</D_5004></S_MOA></Invoice>"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invoice.xml"
            path.write_text(xml, encoding="utf-8")
            result = parse_eslog(path)
        self.assertIsNotNone(result)
        self.assertEqual(result.amount, "12.34")
        self.assertEqual(result.number, "R-42")
        self.assertEqual(result.partner_street, "CESTA 2")


if __name__ == "__main__":
    unittest.main()
