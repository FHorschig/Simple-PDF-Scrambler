import datetime
import os
import re
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal

import fitz

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import scramble_pdf as sp


class TestDateOffsetAndShifting(unittest.TestCase):
    def test_parse_date_offset_variants(self):
        self.assertEqual(sp.parse_date_offset("3d 5m & 22y"), sp.DateOffset(3, 5, 22))
        self.assertEqual(sp.parse_date_offset("+3d -5m +22y"), sp.DateOffset(3, -5, 22))
        self.assertEqual(sp.parse_date_offset("22y5m3d"), sp.DateOffset(3, 5, 22))
        self.assertEqual(sp.parse_date_offset("-10d"), sp.DateOffset(-10, 0, 0))
        self.assertEqual(sp.parse_date_offset("0d"), sp.DateOffset(0, 0, 0))
        self.assertEqual(
            sp.parse_date_offset("1 year, 2 months and 3 days"),
            sp.DateOffset(3, 2, 1),
        )
        self.assertEqual(sp.parse_date_offset("1y 2y 3d -1d"), sp.DateOffset(2, 0, 3))

    def test_parse_date_offset_invalid(self):
        for bad in ("", "   ", "3w", "abc", "3d foo", "5x 2d", "3daysfoo"):
            with self.assertRaises(ValueError, msg="Should fail: {!r}".format(bad)):
                sp.parse_date_offset(bad)

    def test_shift_date_edge_cases(self):
        # Leap year clamping
        self.assertEqual(
            sp.shift_date(2024, 1, 31, sp.DateOffset(0, 1, 0)), (2024, 2, 29)
        )
        # Non-leap year clamping
        self.assertEqual(
            sp.shift_date(2023, 1, 31, sp.DateOffset(0, 1, 0)), (2023, 2, 28)
        )
        # Combined offset requested by user
        self.assertEqual(
            sp.shift_date(2026, 12, 25, sp.DateOffset(3, 5, 22)), (2049, 5, 28)
        )
        # Negative offset crossing year boundary
        self.assertEqual(
            sp.shift_date(2024, 1, 2, sp.DateOffset(-5, -1, 0)), (2023, 11, 27)
        )


class TestVigenereScrambler(unittest.TestCase):
    def test_token_count_length_case_and_consistency(self):
        s = sp.VigenereScrambler("SecretKey")
        orig = "Max Mustermann"
        out1 = s.scramble_text(orig)
        out2 = s.scramble_text(orig)
        self.assertEqual(out1, out2)
        self.assertNotEqual(out1, orig)
        self.assertEqual(len(out1), len(orig))
        self.assertEqual(len(out1.split()), len(orig.split()))
        for a, b in zip(orig, out1):
            if a.isalpha():
                self.assertTrue(b.isalpha())
                self.assertEqual(a.isupper(), b.isupper())
            else:
                self.assertEqual(a, b)

    def test_key_a_is_not_identity(self):
        s = sp.VigenereScrambler("a")
        self.assertNotEqual(s.scramble_text("Anna"), "Anna")

    def test_umlauts_and_eszett(self):
        s = sp.VigenereScrambler("BankingKey")
        orig = "Jörg Groß-Schäfer"
        out = s.scramble_text(orig)
        self.assertEqual(len(out), len(orig))
        self.assertIn("-", out)
        # No umlauts or eszett should leak
        for forbidden in ("ö", "ß", "ä", "ü", "Ö", "Ä", "Ü"):
            self.assertNotIn(forbidden, out)
        self.assertTrue(out.isascii())

    def test_keep_words(self):
        s = sp.VigenereScrambler("Key", keep_words={"IBAN", "Saldo"})
        out = s.scramble_text("IBAN Saldo Max")
        tokens = out.split()
        self.assertEqual(tokens[0], "IBAN")
        self.assertEqual(tokens[1], "Saldo")
        self.assertNotEqual(tokens[2], "Max")
        self.assertEqual(len(tokens[2]), 3)

    def test_stream_mode(self):
        s = sp.VigenereScrambler("Key", stream_mode=True)
        out = s.scramble_text("Anna Anna")
        parts = out.split()
        self.assertEqual(len(parts[0]), 4)
        self.assertEqual(len(parts[1]), 4)
        # In stream mode, repeated identical tokens shift differently when key len doesn't divide token len
        self.assertNotEqual(parts[0], parts[1])

    def test_empty_key_raises(self):
        with self.assertRaises(ValueError):
            sp.VigenereScrambler("")


class TestTransformText(unittest.TestCase):
    def setUp(self):
        self.scrambler = sp.VigenereScrambler("TestKey")
        self.offset = sp.parse_date_offset("3d 5m & 22y")

    def _xform(self, text, **kwargs):
        return sp.transform_text(
            text,
            scrambler=self.scrambler,
            date_offset=self.offset,
            reference_year=kwargs.pop("reference_year", 2026),
            **kwargs,
        )

    def test_date_formats_and_non_dates(self):
        # DD.MM.YYYY
        self.assertEqual(self._xform("25.12.2026"), "28.05.2049")
        # DD.MM.YY
        self.assertEqual(self._xform("25.12.26"), "28.05.49")
        # DD.MM. short banking date
        self.assertEqual(self._xform("25.12."), "28.05.")
        # ISO YYYY-MM-DD and YYYY/MM/DD
        self.assertEqual(self._xform("2026-12-25"), "2049-05-28")
        self.assertEqual(self._xform("2026/12/25"), "2049/05/28")
        # Slash dates DMY vs MDY
        self.assertEqual(self._xform("05/03/2026", date_order="dmy"), "08/08/2048")
        self.assertEqual(self._xform("03/05/2026", date_order="mdy"), "08/08/2048")
        # Auto-resolve when > 12
        self.assertEqual(self._xform("12/25/2026", date_order="dmy"), "05/28/2049")
        # Date range with hyphen
        self.assertEqual(
            self._xform("01.01.2024-31.01.2024"), "04.06.2046-03.07.2046"
        )
        # German text month dates
        self.assertEqual(self._xform("25. Dezember 2026"), "28. Mai 2049")
        self.assertEqual(self._xform("15. Mär. 2024"), "18. Aug. 2046")
        self.assertEqual(self._xform("15. OKTOBER 2024"), "18. MÄRZ 2047")
        # English text month dates
        self.assertEqual(self._xform("December 25, 2026"), "May 28, 2049")
        self.assertEqual(self._xform("15 Jan 2024"), "18 Jun 2046")
        self.assertEqual(self._xform("Jan 5, 2024"), "Jun 8, 2046")
        # Non-dates untouched
        self.assertEqual(self._xform("1.234,56"), "1.234,56")
        self.assertEqual(self._xform("35.14.2024"), "35.14.2024")
        self.assertEqual(self._xform("1.2."), "1.2.")

    def test_currency_and_numbers_preserved(self):
        samples = [
            "1.234,56 EUR",
            "-45,00 €",
            "1.234,56-",
            "$1,234.56",
            "($99.95)",
            "USD 50.00",
            "CHF 1'200.50",
            "EUR 987,65",
            "1.234,56- EUR",
            "42.5%",
            "1234567890",
        ]
        for s in samples:
            self.assertEqual(self._xform(s), s, msg="Mismatch for {!r}".format(s))

    def test_currency_code_scrambled_when_disabled(self):
        out = self._xform("1.234,56 EUR", keep_currency_codes=False)
        self.assertTrue(out.startswith("1.234,56 "))
        self.assertNotEqual(out.split()[1], "EUR")
        self.assertEqual(len(out.split()[1]), 3)

    def test_currency_word_not_matched_inside_word(self):
        out = self._xform("EUROPE 100")
        self.assertFalse(out.startswith("EUR"))
        self.assertTrue(out.endswith(" 100"))


class TestPDFIntegration(unittest.TestCase):
    def _create_sample_statement(self, path: str) -> None:
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)

        # Shaded header rectangle and table border lines
        page.draw_rect(fitz.Rect(40, 40, 555, 90), color=(0.2, 0.3, 0.5), fill=(0.9, 0.93, 0.98))
        page.draw_line(fitz.Point(40, 180), fitz.Point(555, 180), color=(0, 0, 0), width=1)
        page.draw_line(fitz.Point(40, 290), fitz.Point(555, 290), color=(0, 0, 0), width=1)

        # Header text
        page.insert_text(
            fitz.Point(50, 62),
            "Musterbank Kontoauszug",
            fontsize=14,
            fontname="hebo",
            color=(0.1, 0.1, 0.3),
        )
        page.insert_text(
            fitz.Point(50, 80),
            "Zeitraum: 01.01.2024-31.01.2024",
            fontsize=10,
            fontname="helv",
        )

        # Account holder line with mixed bold + regular spans
        page.insert_text(fitz.Point(50, 120), "Kontoinhaber:", fontsize=10, fontname="hebo")
        page.insert_text(fitz.Point(124, 120), "Jörg Groß-Schäfer", fontsize=10, fontname="helv")
        page.insert_text(fitz.Point(50, 138), "Statement Date: January 31, 2024", fontsize=10, fontname="helv")
        page.insert_text(fitz.Point(50, 156), "Erstellt am 31. Januar 2024", fontsize=10, fontname="helv")

        # Multi-column transaction table
        rows = [
            ("15.01.", "Gehalt Acme GmbH", "2.500,00 EUR"),
            ("18.01.", "Miete Wohnung Müller", "-1.150,50 EUR"),
            ("22.01.", "Supermarkt Einkauf", "-89,50 EUR"),
            ("25.01.", "USD Card Refund", "USD 40.00"),
        ]
        y = 200
        for date_s, desc, amt in rows:
            page.insert_text(fitz.Point(50, y), date_s, fontsize=10, fontname="helv")
            # Split/kerned description spans with small gap
            mid = len(desc) // 2
            page.insert_text(fitz.Point(110, y), desc[:mid], fontsize=10, fontname="helv")
            x_mid = 110 + fitz.get_text_length(desc[:mid], fontname="helv", fontsize=10) + 0.5
            page.insert_text(fitz.Point(x_mid, y), desc[mid:], fontsize=10, fontname="helv")
            page.insert_text(fitz.Point(420, y), amt, fontsize=10, fontname="helv")
            y += 22

        # Summary row with EUR sum
        page.insert_text(fitz.Point(50, 310), "Saldo EUR", fontsize=10, fontname="hebo")
        page.insert_text(fitz.Point(420, 310), "1.260,00 EUR", fontsize=10, fontname="hebo")
        page.insert_text(fitz.Point(50, 330), "English Total: $1,234.56", fontsize=10, fontname="helv")

        doc.set_metadata(
            {
                "title": "Kontoauszug Jörg Groß-Schäfer",
                "author": "Max Mustermann",
                "subject": "Statement 2024-01-31",
                "keywords": "Banking Privatkonto",
                "creationDate": "D:20240131120000+01'00'",
                "modDate": "D:20240201083000+01'00'",
            }
        )
        doc.save(path)
        doc.close()

    def _raw_contents_text(self, page: fitz.Page) -> str:
        raw = page.read_contents()
        return raw.decode("latin-1", errors="ignore")

    def test_end_to_end_output_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "statement.pdf")
            out = os.path.join(tmp, "scrambled.pdf")
            self._create_sample_statement(inp)

            orig_doc = fitz.open(inp)
            orig_drawings = len(orig_doc[0].get_drawings())
            orig_doc.close()

            offset = sp.parse_date_offset("3d 5m & 22y")
            changes = sp.scramble_pdf(
                input_path=inp,
                output_path=out,
                key="ParserTestKey",
                date_offset=offset,
                keep_words={"Saldo"},
            )
            self.assertGreater(len(changes), 0)
            self.assertTrue(os.path.exists(out))

            doc = fitz.open(out)
            page = doc[0]
            extracted = page.get_text("text")
            raw_content = self._raw_contents_text(page)

            # Sensitive original strings must NOT appear in extracted text or raw content stream
            for secret in (
                "Musterbank",
                "Kontoauszug",
                "Jörg",
                "Groß-Schäfer",
                "Gehalt",
                "Acme",
                "Miete",
                "Wohnung",
                "Müller",
                "Supermarkt",
                "Einkauf",
                "01.01.2024",
                "31.01.2024",
                "15.01.",
                "18.01.",
                "22.01.",
                "25.01.",
                "January 31, 2024",
                "31. Januar 2024",
            ):
                self.assertNotIn(
                    secret, extracted, msg="Leaked in extracted text: {!r}".format(secret)
                )
                self.assertNotIn(
                    secret, raw_content, msg="Leaked in raw content: {!r}".format(secret)
                )

            # Shifted dates must appear (preserving original 2-digit day padding)
            for expected_date in (
                "04.06.2046-03.07.2046",
                "July 03, 2046",
                "03. Juli 2046",
                "18.06.",
                "21.06.",
                "25.06.",
                "28.06.",
            ):
                self.assertIn(
                    expected_date,
                    extracted,
                    msg="Missing shifted date {!r} in:\n{}".format(expected_date, extracted),
                )

            # Kept word & currency codes intact
            self.assertIn("Saldo", extracted)
            self.assertIn("USD 40.00", extracted)
            self.assertIn("$1,234.56", extracted)

            # Currency amounts intact and EUR sum validates exactly
            eur_amounts = re.findall(r"(-?\d{1,3}(?:\.\d{3})*,\d{2}) EUR", extracted)
            self.assertEqual(
                eur_amounts, ["2.500,00", "-1.150,50", "-89,50", "1.260,00"]
            )
            parsed = [
                Decimal(a.replace(".", "").replace(",", ".")) for a in eur_amounts
            ]
            self.assertEqual(sum(parsed[:3]), parsed[3])

            # Scrambled name preserves token count and per-token length
            scrambler = sp.VigenereScrambler("ParserTestKey", keep_words={"Saldo"})
            expected_name = scrambler.scramble_text("Jörg Groß-Schäfer")
            self.assertIn(expected_name, extracted)
            self.assertEqual(len(expected_name), len("Jörg Groß-Schäfer"))
            self.assertEqual(
                [len(t) for t in expected_name.split()],
                [len(t) for t in "Jörg Groß-Schäfer".split()],
            )

            # Table drawings (rect + lines) preserved
            self.assertEqual(len(page.get_drawings()), orig_drawings)

            # Column alignment check: description starts near x=110, amount starts near x=420
            tdict = page.get_text("dict")
            desc_x = None
            amt_x = None
            for b in tdict["blocks"]:
                for l in b.get("lines", []):
                    for s in l.get("spans", []):
                        if "2.500,00" in s["text"]:
                            amt_x = s["bbox"][0]
                        if scrambler.scramble_text("Gehalt") in s["text"]:
                            desc_x = s["bbox"][0]
            self.assertIsNotNone(desc_x)
            self.assertIsNotNone(amt_x)
            self.assertAlmostEqual(desc_x, 110, delta=5.0)
            self.assertAlmostEqual(amt_x, 420, delta=5.0)

            # Metadata scrubbed & dates shifted
            meta = doc.metadata
            self.assertNotIn("Jörg", meta["title"])
            self.assertNotIn("Mustermann", meta["author"])
            self.assertIn("2046-07-03", meta["subject"])
            self.assertTrue(meta["creationDate"].startswith("D:20460703"))
            self.assertTrue(meta["modDate"].startswith("D:20460704"))
            doc.close()

    def test_in_place_and_dry_run_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "stmt.pdf")
            self._create_sample_statement(inp)
            with open(inp, "rb") as fh:
                orig_bytes = fh.read()

            script = os.path.join(SCRIPT_DIR, "scramble_pdf.py")
            # Dry run must not modify input
            proc = subprocess.run(
                [
                    sys.executable,
                    script,
                    inp,
                    "-k",
                    "DryKey",
                    "-d",
                    "3d 5m & 22y",
                    "--dry-run",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("Total changed segments:", proc.stdout)
            with open(inp, "rb") as fh:
                self.assertEqual(fh.read(), orig_bytes)

            # In-place must modify input atomically
            subprocess.run(
                [
                    sys.executable,
                    script,
                    inp,
                    "--in-place",
                    "-k",
                    "InPlaceKey",
                    "-d",
                    "3d 5m & 22y",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            with open(inp, "rb") as fh:
                self.assertNotEqual(fh.read(), orig_bytes)
            doc = fitz.open(inp)
            extracted = doc[0].get_text("text")
            doc.close()
            self.assertNotIn("Mustermann", extracted)
            self.assertNotIn("Musterbank", extracted)
            self.assertIn("1.260,00 EUR", extracted)
            self.assertIn("04.06.2046-03.07.2046", extracted)


if __name__ == "__main__":
    unittest.main()
