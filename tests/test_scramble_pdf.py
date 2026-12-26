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


class TestKeepRegexRE2(unittest.TestCase):
    IBAN_REGEX = r"\b[A-Z]{2}\d{2}(?: [A-Z0-9]{4}(?: \d{4}){1,6}(?: \d{1,4})?|[A-Z0-9]{11,30})\b"
    DE_IBAN_REGEX = r"\bDE\d{2}(?: ?\d{4}){4} ?\d{2}\b"

    def setUp(self):
        self.scrambler = sp.VigenereScrambler("RegexKey")
        self.offset = sp.parse_date_offset("3d 5m & 22y")

    def _xform(self, text, keep_regexes):
        return sp.transform_text(
            text,
            scrambler=self.scrambler,
            date_offset=self.offset,
            reference_year=2024,
            keep_regexes=keep_regexes,
        )

    def test_international_iban_regex_case_insensitive(self):
        ibans = [
            "DE89 3704 0044 0532 0130 00",
            "de89 3704 0044 0532 0130 00",
            "DE89370400440532013000",
            "GB29 NWBK 6016 1331 9268 19",
            "NL91 ABNA 0417 1643 00",
            "IT60 X054 2811 1010 0000 0123 456",
            "CH93 0076 2011 6238 5295 7",
            "FR76 3000 6000 0112 3456 7890 189",
            "NO93 8601 1117 947",
            "BE68 5390 0754 7034",
        ]
        for iban in ibans:
            self.assertEqual(
                self._xform(iban, [self.IBAN_REGEX]),
                iban,
                msg="IBAN was not preserved: {!r}".format(iban),
            )

    def test_german_iban_shorthand_regex(self):
        for iban in (
            "DE89 3704 0044 0532 0130 00",
            "de89 3704 0044 0532 0130 00",
            "DE89370400440532013000",
        ):
            self.assertEqual(self._xform(iban, [self.DE_IBAN_REGEX]), iban)

    def test_iban_regex_does_not_swallow_trailing_words(self):
        cases = [
            ("AT61 1904 3002 3457 3201 BIC", "AT61 1904 3002 3457 3201", ("BIC",)),
            (
                "AT61 1904 3002 3457 3201 Frau Müller",
                "AT61 1904 3002 3457 3201",
                ("Frau", "Müller"),
            ),
            (
                "DE89 3704 0044 0532 0130 00 Max Mustermann",
                "DE89 3704 0044 0532 0130 00",
                ("Max", "Mustermann"),
            ),
        ]
        for text, iban, should_scramble in cases:
            out = self._xform(text, [self.IBAN_REGEX])
            self.assertTrue(
                out.startswith(iban + " "),
                msg="Expected IBAN prefix {!r} in {!r}".format(iban, out),
            )
            for word in should_scramble:
                self.assertNotIn(word, out)

    def test_keep_regex_priority_over_date_shifting(self):
        out = self._xform("ref-2024-01-31", [r"REF-\d{4}-\d{2}-\d{2}"])
        self.assertEqual(out, "ref-2024-01-31")

    def test_zero_length_regex_match_ignored(self):
        out = self._xform("Max Mustermann", [r"\b", r"^"])
        self.assertNotIn("Max", out)
        self.assertNotIn("Mustermann", out)
        self.assertEqual(len(out), len("Max Mustermann"))

    def test_invalid_or_non_re2_regex_raises_value_error(self):
        for bad in (r"(?=foo)bar", r"[unclosed", r"(a)\1"):
            with self.assertRaises(ValueError, msg="Should reject: {!r}".format(bad)):
                self._xform("foobar", [bad])

    def test_cli_keep_regex_and_file_end_to_end(self):
        script = os.path.join(SCRIPT_DIR, "scramble_pdf.py")
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "iban.pdf")
            out = os.path.join(tmp, "iban_out.pdf")
            regex_file = os.path.join(tmp, "keep.re2")

            doc = fitz.open()
            page = doc.new_page(width=595, height=842)
            page.insert_text(
                fitz.Point(50, 80),
                "DE89 3704 0044 0532 0130 00 Max Mustermann",
                fontsize=10,
                fontname="helv",
            )
            page.insert_text(
                fitz.Point(50, 100),
                "de89 3704 0044 0532 0130 00 Erika Musterfrau",
                fontsize=10,
                fontname="helv",
            )
            page.insert_text(
                fitz.Point(50, 120),
                "Referenz ref-2024-01-31",
                fontsize=10,
                fontname="helv",
            )
            doc.set_metadata(
                {
                    "title": "Konto DE89 3704 0044 0532 0130 00 Max Mustermann",
                }
            )
            doc.save(inp)
            doc.close()

            with open(regex_file, "w", encoding="utf-8") as fh:
                fh.write("# Keep custom reference codes with dates intact\n")
                fh.write("\n")
                fh.write(r"REF-\d{4}-\d{2}-\d{2}" + "\n")

            subprocess.run(
                [
                    sys.executable,
                    script,
                    inp,
                    "-o",
                    out,
                    "-k",
                    "CliRegexKey",
                    "-d",
                    "3d 5m & 22y",
                    "--keep-regex",
                    self.IBAN_REGEX,
                    "--keep-regex-file",
                    regex_file,
                ],
                capture_output=True,
                text=True,
                check=True,
            )

            res = fitz.open(out)
            extracted = res[0].get_text("text")
            raw_content = res[0].read_contents().decode("latin-1", errors="ignore")
            meta_title = res.metadata.get("title", "")
            res.close()

            self.assertIn("DE89 3704 0044 0532 0130 00", extracted)
            self.assertIn("de89 3704 0044 0532 0130 00", extracted)
            self.assertIn("ref-2024-01-31", extracted)
            self.assertIn("DE89 3704 0044 0532 0130 00", meta_title)
            for secret in ("Max", "Mustermann", "Erika", "Musterfrau", "Referenz"):
                self.assertNotIn(secret, extracted)
                self.assertNotIn(secret, raw_content)
            self.assertNotIn("Mustermann", meta_title)

            # Invalid / non-RE2 regex via CLI must exit with code 1
            bad_proc = subprocess.run(
                [
                    sys.executable,
                    script,
                    inp,
                    "-o",
                    os.path.join(tmp, "bad.pdf"),
                    "-k",
                    "CliRegexKey",
                    "--keep-regex",
                    r"(?=DE)DE89",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(bad_proc.returncode, 1)
            self.assertIn("RE2", bad_proc.stderr)


class TestIBANReplacement(unittest.TestCase):
    def setUp(self):
        self.scrambler = sp.VigenereScrambler("IbanKey")
        self.offset = sp.parse_date_offset("3d 5m & 22y")

    def _xform(self, text, **kwargs):
        return sp.transform_text(
            text,
            scrambler=self.scrambler,
            date_offset=self.offset,
            reference_year=2024,
            **kwargs,
        )

    def test_default_test_ibans_are_valid(self):
        self.assertEqual(len(sp.DEFAULT_TEST_IBANS), 4)
        for iban in sp.DEFAULT_TEST_IBANS:
            self.assertTrue(
                sp.is_valid_iban(iban), msg="Invalid default test IBAN: {!r}".format(iban)
            )

    def test_replaces_valid_ibans_deterministically_preserving_format_and_case(self):
        spaced = "DE89 3704 0044 0532 0130 00"
        compact = "DE89370400440532013000"
        lower_spaced = "de89 3704 0044 0532 0130 00"

        out_spaced = self._xform(spaced)
        out_compact = self._xform(compact)
        out_lower = self._xform(lower_spaced)

        # Originals must be replaced
        self.assertNotEqual(out_spaced, spaced)
        self.assertNotEqual(out_compact, compact)
        self.assertNotEqual(out_lower, lower_spaced)

        # All replacements must be valid IBANs in the default pool
        canon_spaced = "".join(out_spaced.split()).upper()
        canon_compact = "".join(out_compact.split()).upper()
        canon_lower = "".join(out_lower.split()).upper()
        self.assertIn(canon_spaced, sp.DEFAULT_TEST_IBANS)
        self.assertTrue(sp.is_valid_iban(out_spaced))
        self.assertTrue(sp.is_valid_iban(out_compact))
        self.assertTrue(sp.is_valid_iban(out_lower))

        # Same original IBAN always maps to the same canonical test IBAN
        self.assertEqual(canon_spaced, canon_compact)
        self.assertEqual(canon_spaced, canon_lower)

        # Formatting (spaced vs compact) and case preserved
        self.assertIn(" ", out_spaced)
        self.assertNotIn(" ", out_compact)
        self.assertTrue(out_lower.islower())
        self.assertTrue(out_spaced.isupper())

        # Multiple distinct valid IBANs also get valid replacements from the pool
        for iban in (
            "GB29 NWBK 6016 1331 9268 19",
            "AT61 1904 3002 3457 3201",
            "CH93 0076 2011 6238 5295 7",
        ):
            out = self._xform(iban)
            self.assertNotEqual(out, iban)
            self.assertTrue(sp.is_valid_iban(out))
            self.assertIn("".join(out.split()).upper(), sp.DEFAULT_TEST_IBANS)

    def test_trailing_words_still_scrambled(self):
        out = self._xform("AT61 1904 3002 3457 3201 Frau Müller")
        self.assertNotIn("AT61", out)
        self.assertNotIn("Frau", out)
        self.assertNotIn("Müller", out)
        # Replaced IBAN at the start passes MOD-97
        parts = out.split()
        iban_part = " ".join(parts[:-2])
        self.assertTrue(sp.is_valid_iban(iban_part))

    def test_non_iban_ids_not_replaced_with_test_iban(self):
        for non_iban in ("DE98ZZZ09999999999", "RE202401010000123"):
            out = self._xform(non_iban)
            canon = "".join(out.split()).upper()
            self.assertNotIn(canon, sp.DEFAULT_TEST_IBANS)

    def test_keep_regex_precedence_over_iban_replacement(self):
        iban = "DE89 3704 0044 0532 0130 00"
        out = self._xform(iban, keep_regexes=[sp.IBAN_RE2_PATTERN])
        self.assertEqual(out, iban)

    def test_disable_replace_ibans_scrambles_letters(self):
        iban = "DE89 3704 0044 0532 0130 00"
        out = self._xform(iban, replace_ibans=False)
        self.assertNotIn("DE89", out)
        canon = "".join(out.split()).upper()
        self.assertNotIn(canon, sp.DEFAULT_TEST_IBANS)

    def test_custom_test_ibans_and_validation(self):
        custom = ["BE68539007547034"]
        out = self._xform("DE89 3704 0044 0532 0130 00", test_ibans=custom)
        self.assertEqual(out, "BE68 5390 0754 7034")
        with self.assertRaises(ValueError):
            self._xform("DE89 3704 0044 0532 0130 00", test_ibans=["DE00123456789012345678"])
        with self.assertRaises(ValueError):
            self._xform("DE89 3704 0044 0532 0130 00", test_ibans=[])

    def test_cli_iban_replacement_end_to_end(self):
        script = os.path.join(SCRIPT_DIR, "scramble_pdf.py")
        orig_spaced = "DE89 3704 0044 0532 0130 00"
        orig_compact = "DE89370400440532013000"
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "stmt_iban.pdf")
            out = os.path.join(tmp, "stmt_iban_out.pdf")

            doc = fitz.open()
            page = doc.new_page(width=595, height=842)
            page.insert_text(
                fitz.Point(50, 80),
                "IBAN: " + orig_spaced,
                fontsize=10,
                fontname="helv",
            )
            page.insert_text(
                fitz.Point(50, 100),
                "Ref: " + orig_compact + " Max Mustermann",
                fontsize=10,
                fontname="helv",
            )
            page.insert_text(
                fitz.Point(420, 100),
                "1.234,56 EUR",
                fontsize=10,
                fontname="helv",
            )
            doc.set_metadata({"title": "Auszug " + orig_spaced})
            doc.save(inp)
            doc.close()

            subprocess.run(
                [
                    sys.executable,
                    script,
                    inp,
                    "-o",
                    out,
                    "-k",
                    "CliIbanKey",
                    "-d",
                    "3d 5m & 22y",
                ],
                capture_output=True,
                text=True,
                check=True,
            )

            res = fitz.open(out)
            extracted = res[0].get_text("text")
            raw_content = res[0].read_contents().decode("latin-1", errors="ignore")
            meta_title = res.metadata.get("title", "")
            res.close()

            expected_canon = "".join(
                sp._select_test_iban(orig_compact, "CliIbanKey", sp.DEFAULT_TEST_IBANS).split()
            ).upper()
            expected_spaced = " ".join(
                expected_canon[i : i + 4] for i in range(0, len(expected_canon), 4)
            )

            self.assertNotIn(orig_spaced, extracted)
            self.assertNotIn(orig_compact, extracted)
            self.assertNotIn(orig_spaced, raw_content)
            self.assertNotIn(orig_compact, raw_content)
            self.assertNotIn(orig_spaced, meta_title)
            self.assertIn(expected_spaced, extracted)
            self.assertIn(expected_canon, extracted)
            self.assertIn(expected_spaced, meta_title)
            self.assertIn("1.234,56 EUR", extracted)
            self.assertNotIn("Max", extracted)
            self.assertNotIn("Mustermann", extracted)

            # Invalid custom test IBAN via CLI must exit with code 1
            bad_proc = subprocess.run(
                [
                    sys.executable,
                    script,
                    inp,
                    "-o",
                    os.path.join(tmp, "bad.pdf"),
                    "-k",
                    "CliIbanKey",
                    "--test-ibans",
                    "DE00123456789012345678",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(bad_proc.returncode, 1)
            self.assertIn("MOD-97", bad_proc.stderr)


class TestCSVScrambling(unittest.TestCase):
    def test_german_bank_csv_cp1252_semicolon_quote_all_crlf(self):
        import csv

        orig_spaced_iban = "DE89 3704 0044 0532 0130 00"
        orig_compact_iban = "AT611904300234573201"
        sepa_creditor_id = "DE98ZZZ09999999999"

        rows = [
            ["Umsatzexport", "01.01.2024-31.01.2024", "", "", "", ""],
            ["Datum", "Valuta", "Name", "IBAN", "Verwendungszweck", "Betrag", "Währung"],
            ["15.01.2024", "15.01.", "Jörg Groß-Schäfer", orig_spaced_iban, "Gehalt Acme GmbH", "2.500,00", "EUR"],
            ["18.01.2024", "18.01.", "Miete Müller", orig_compact_iban, "SEPA " + sepa_creditor_id + " 20 €", "-1.150,50", "EUR"],
            ["22.01.2024", "22.01.", "Supermarkt Süd", orig_spaced_iban, "Einkauf", "-89,50", "EUR"],
        ]

        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "de_bank.csv")
            out = os.path.join(tmp, "de_bank_out.csv")
            buf = "\r\n".join(
                ";".join('"' + c.replace('"', '""') + '"' for c in r) for r in rows
            ) + "\r\n"
            with open(inp, "wb") as fh:
                fh.write(buf.encode("cp1252"))

            offset = sp.parse_date_offset("3d 5m & 22y")
            changes = sp.scramble_csv(
                input_path=inp,
                output_path=out,
                key="CsvParityKey",
                date_offset=offset,
            )
            self.assertGreater(len(changes), 0)

            with open(out, "rb") as fh:
                raw_out = fh.read()

            # Must remain cp1252, CRLF, QUOTE_ALL, semicolon-delimited
            self.assertIn(b"\r\n", raw_out)
            text_out = raw_out.decode("cp1252")
            self.assertNotIn("b'\xef\xbb\xbf'", repr(raw_out[:3]))
            lines_out = [ln for ln in text_out.split("\r\n") if ln]
            self.assertEqual(len(lines_out), len(rows))
            for ln in lines_out:
                self.assertTrue(ln.startswith('"') and ln.endswith('"'))
                self.assertIn(";", ln)

            parsed_rows = list(csv.reader(lines_out, delimiter=";", quotechar='"'))
            # Date range and full/short dates shifted
            self.assertEqual(parsed_rows[0][1], "04.06.2046-03.07.2046")
            self.assertEqual(parsed_rows[2][0], "18.06.2046")
            self.assertEqual(parsed_rows[2][1], "18.06.")
            self.assertEqual(parsed_rows[3][0], "21.06.2046")
            self.assertEqual(parsed_rows[4][0], "25.06.2046")

            # No umlaut/eszett leakage in scrambled names
            for forbidden in ("ö", "ß", "ä", "ü", "Jörg", "Müller", "Süd", "Gehalt"):
                self.assertNotIn(forbidden, parsed_rows[2][2] + parsed_rows[3][2] + parsed_rows[4][2])

            # Amounts intact and exact sum validates
            amounts = [
                Decimal(r[5].replace(".", "").replace(",", "."))
                for r in parsed_rows[2:]
            ]
            self.assertEqual(amounts, [Decimal("2500.00"), Decimal("-1150.50"), Decimal("-89.50")])
            self.assertEqual(sum(amounts), Decimal("1260.00"))
            self.assertIn("20 €", parsed_rows[3][4])

            # Standalone EUR currency column preserved
            for r in parsed_rows[2:]:
                self.assertEqual(r[6], "EUR")

            # Valid IBANs deterministically replaced; formatting preserved
            rep_spaced_1 = parsed_rows[2][3]
            rep_spaced_2 = parsed_rows[4][3]
            rep_compact = parsed_rows[3][3]
            self.assertEqual(rep_spaced_1, rep_spaced_2)
            self.assertIn(" ", rep_spaced_1)
            self.assertNotIn(" ", rep_compact)
            self.assertTrue(sp.is_valid_iban(rep_spaced_1))
            self.assertTrue(sp.is_valid_iban(rep_compact))
            self.assertNotEqual(rep_spaced_1, orig_spaced_iban)
            self.assertNotEqual(rep_compact, orig_compact_iban)

            # Non-IBAN SEPA Creditor ID not replaced by a test IBAN
            for test_iban in sp.DEFAULT_TEST_IBANS:
                self.assertNotIn(test_iban, parsed_rows[3][4])

            # With keep_currency_codes=False, standalone EUR is scrambled
            out_no_curr = os.path.join(tmp, "de_bank_nocurr.csv")
            sp.scramble_csv(
                input_path=inp,
                output_path=out_no_curr,
                key="CsvParityKey",
                date_offset=offset,
                keep_currency_codes=False,
            )
            with open(out_no_curr, "r", encoding="cp1252", newline="") as fh:
                nocurr_rows = list(csv.reader(fh, delimiter=";", quotechar='"'))
            self.assertNotEqual(nocurr_rows[2][6], "EUR")
            self.assertEqual(len(nocurr_rows[2][6]), 3)

    def test_us_csv_utf8_bom_lf_multiline_and_keep_header(self):
        import csv

        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "us_bank.csv")
            out = os.path.join(tmp, "us_bank_out.csv")
            content = (
                "Date,Description,Memo,Amount\n"
                '03/05/2026,Acme Payroll,"Line one Max\nPaid on 03/05/2026","$1,234.56"\n'
            )
            with open(inp, "wb") as fh:
                fh.write(content.encode("utf-8-sig"))

            sp.scramble_csv(
                input_path=inp,
                output_path=out,
                key="UsCsvKey",
                date_offset=sp.parse_date_offset("3d 5m & 22y"),
                date_order="mdy",
                keep_header=True,
            )

            with open(out, "rb") as fh:
                raw_out = fh.read()
            self.assertTrue(raw_out.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r\n", raw_out)
            text_out = raw_out.decode("utf-8-sig")

            rows_out = list(csv.reader(text_out.splitlines(keepends=True), delimiter=",", quotechar='"'))
            # Header preserved verbatim
            self.assertEqual(rows_out[0], ["Date", "Description", "Memo", "Amount"])
            # MDY date shifted: 03/05/2026 + 3d 5m 22y -> 08/08/2048
            self.assertEqual(rows_out[1][0], "08/08/2048")
            self.assertNotIn("Acme", rows_out[1][1])
            self.assertNotIn("Payroll", rows_out[1][1])
            # Multiline memo remained a single cell with newline, scrambled text, shifted date
            self.assertIn("\n", rows_out[1][2])
            self.assertNotIn("Max", rows_out[1][2])
            self.assertIn("08/08/2048", rows_out[1][2])
            # Currency amount intact
            self.assertEqual(rows_out[1][3], "$1,234.56")

    def test_csv_keep_regex_keep_words_and_iban_options(self):
        import csv

        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "opts.csv")
            out = os.path.join(tmp, "opts_out.csv")
            content = (
                "IBAN,Ref,Owner,Amount\n"
                "DE89 3704 0044 0532 0130 00,ref-2024-01-31,KeepMe Max,100.00 USD\n"
            )
            with open(inp, "w", encoding="utf-8", newline="") as fh:
                fh.write(content)

            sp.scramble_csv(
                input_path=inp,
                output_path=out,
                key="OptKey",
                date_offset=sp.parse_date_offset("3d 5m & 22y"),
                keep_header=True,
                keep_words={"KeepMe"},
                keep_regexes=[r"REF-\d{4}-\d{2}-\d{2}"],
                test_ibans=["BE68539007547034"],
            )
            with open(out, "r", encoding="utf-8", newline="") as fh:
                rows = list(csv.reader(fh))
            self.assertEqual(rows[1][0], "BE68 5390 0754 7034")
            self.assertEqual(rows[1][1], "ref-2024-01-31")
            self.assertTrue(rows[1][2].startswith("KeepMe "))
            self.assertNotIn("Max", rows[1][2])
            self.assertEqual(rows[1][3], "100.00 USD")

            # Disable IBAN replacement
            out_no_iban = os.path.join(tmp, "opts_no_iban.csv")
            sp.scramble_csv(
                input_path=inp,
                output_path=out_no_iban,
                key="OptKey",
                date_offset=sp.parse_date_offset("3d 5m & 22y"),
                keep_header=True,
                replace_ibans=False,
            )
            with open(out_no_iban, "r", encoding="utf-8", newline="") as fh:
                rows2 = list(csv.reader(fh))
            self.assertNotEqual(rows2[1][0], "DE89 3704 0044 0532 0130 00")
            self.assertNotIn(
                "".join(rows2[1][0].split()).upper(), sp.DEFAULT_TEST_IBANS
            )

    def test_cross_format_pdf_csv_parity(self):
        import csv

        name = "Jörg Groß-Schäfer"
        date_s = "15.01.2024"
        iban = "DE89 3704 0044 0532 0130 00"
        key = "SharedParityKey"
        offset = sp.parse_date_offset("3d 5m & 22y")

        with tempfile.TemporaryDirectory() as tmp:
            pdf_in = os.path.join(tmp, "p.pdf")
            pdf_out = os.path.join(tmp, "p_out.pdf")
            csv_in = os.path.join(tmp, "c.csv")
            csv_out = os.path.join(tmp, "c_out.csv")

            doc = fitz.open()
            page = doc.new_page(width=595, height=842)
            page.insert_text(fitz.Point(50, 80), date_s, fontsize=10, fontname="helv")
            page.insert_text(fitz.Point(140, 80), name, fontsize=10, fontname="helv")
            page.insert_text(fitz.Point(320, 80), iban, fontsize=10, fontname="helv")
            doc.save(pdf_in)
            doc.close()

            with open(csv_in, "w", encoding="utf-8", newline="") as fh:
                fh.write("{},{},{}\n".format(date_s, name, iban))

            sp.scramble_pdf(pdf_in, pdf_out, key=key, date_offset=offset)
            sp.scramble_csv(csv_in, csv_out, key=key, date_offset=offset)

            pdf_doc = fitz.open(pdf_out)
            pdf_text = pdf_doc[0].get_text("text")
            pdf_doc.close()

            with open(csv_out, "r", encoding="utf-8", newline="") as fh:
                csv_row = next(csv.reader(fh))

            for cell in csv_row:
                self.assertIn(cell, pdf_text)

    def test_csv_cli_default_output_dry_run_inplace_and_tsv(self):
        script = os.path.join(SCRIPT_DIR, "scramble_pdf.py")
        with tempfile.TemporaryDirectory() as tmp:
            csv_in = os.path.join(tmp, "stmt.csv")
            with open(csv_in, "w", encoding="utf-8", newline="") as fh:
                fh.write("Date,Name,Amount\n15.01.2024,Max Mustermann,42.50 EUR\n")
            with open(csv_in, "rb") as fh:
                orig_bytes = fh.read()

            # Dry run
            proc = subprocess.run(
                [sys.executable, script, csv_in, "-k", "CliCsvKey", "-d", "3d 5m & 22y", "--dry-run"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("Total changed cells:", proc.stdout)
            with open(csv_in, "rb") as fh:
                self.assertEqual(fh.read(), orig_bytes)

            # Default output <stem>_scrambled.csv
            subprocess.run(
                [sys.executable, script, csv_in, "-k", "CliCsvKey", "-d", "3d 5m & 22y", "--keep-header"],
                capture_output=True,
                text=True,
                check=True,
            )
            default_out = os.path.join(tmp, "stmt_scrambled.csv")
            self.assertTrue(os.path.exists(default_out))
            with open(default_out, "r", encoding="utf-8") as fh:
                out_text = fh.read()
            self.assertIn("Date,Name,Amount", out_text)
            self.assertIn("18.06.2046", out_text)
            self.assertIn("42.50 EUR", out_text)
            self.assertNotIn("Mustermann", out_text)

            # In-place
            subprocess.run(
                [sys.executable, script, csv_in, "--in-place", "-k", "CliCsvKey", "-d", "3d 5m & 22y"],
                capture_output=True,
                text=True,
                check=True,
            )
            with open(csv_in, "rb") as fh:
                self.assertNotEqual(fh.read(), orig_bytes)

            # --format csv on .txt and --delimiter tab on TSV
            txt_in = os.path.join(tmp, "export.txt")
            txt_out = os.path.join(tmp, "export_out.txt")
            with open(txt_in, "w", encoding="utf-8", newline="") as fh:
                fh.write("Date\tName\tAmount\n15.01.2024\tErika Musterfrau\t10.00 EUR\n")
            subprocess.run(
                [
                    sys.executable,
                    script,
                    txt_in,
                    "-o",
                    txt_out,
                    "--format",
                    "csv",
                    "--delimiter",
                    "tab",
                    "--keep-header",
                    "-k",
                    "CliCsvKey",
                    "-d",
                    "3d 5m & 22y",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            with open(txt_out, "r", encoding="utf-8") as fh:
                tsv_text = fh.read()
            self.assertIn("Date\tName\tAmount", tsv_text)
            self.assertIn("18.06.2046\t", tsv_text)
            self.assertIn("\t10.00 EUR", tsv_text)
            self.assertNotIn("Musterfrau", tsv_text)


if __name__ == "__main__":
    unittest.main()
