import unittest

from app.sender_parser import extract_original_sender


class SenderParserTests(unittest.TestCase):
    def test_extracts_slovenian_forwarded_header(self):
        body = "Posredovano sporočilo\nOd: Partner d.o.o. <racuni@partner.si>\nZa: uporabnik@gmail.com"
        self.assertEqual(
            extract_original_sender(body, ""),
            "Partner d.o.o. <racuni@partner.si>",
        )

    def test_extracts_sender_from_html_fallback(self):
        body = '<div><b>From:</b> Partner <a href="mailto:bill@example.com">bill@example.com</a></div>'
        self.assertIn("bill@example.com", extract_original_sender("", body))

    def test_unknown_format_is_safe(self):
        self.assertIsNone(extract_original_sender("Navadno sporočilo", "<p>Brez glave</p>"))


if __name__ == "__main__":
    unittest.main()
