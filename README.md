# Simple PDF Scrambler

A small Python 3.8+ CLI tool to anonymize banking PDFs and CSV statements for parser testing.

> [!IMPORTANT]
> **Monetary values and plain numbers are intentionally NOT scrambled.** All digits, decimal/thousands/apostrophe separators (`.` / `,` / `'`), signs, parentheses, percentages, currency symbols (`€`, `$`, `£`, ...), and adjacent ISO currency codes (`EUR`, `USD`, `CHF`, etc.) remain completely intact so statement sums and parser validations still add up. Valid **IBANs** are automatically replaced with deterministic MOD-97-valid test IBANs by default; plain numeric account numbers, balances, and transaction amounts are not hidden.

## What It Does

- **Keyed Vigenère scrambling**: preserves token count, exact character length (1-to-1, including umlauts/`ß` mapped to base ASCII before shifting so no characters leak), and per-character case. Resets the key per token by default so identical names map consistently across documents (`--stream-key` advances continuously instead).
- **Non-zero shifts**: key characters map to shifts in `1..25`, so even a key like `"a"` never leaves letters unchanged.
- **Date shifting**: parses flexible offsets such as `"3d 5m & 22y"`, `"+22y -5m +3d"`, `"22y5m3d"`, or `"-10d"` (clamping month-end/leap days before adding days). Supports:
  - ISO (`YYYY-MM-DD`, `YYYY/MM/DD`)
  - Dot full (`DD.MM.YYYY`, `DD.MM.YY`, including hyphenated ranges like `01.01.2024-31.01.2024`)
  - Slash/hyphen (`DD/MM/YYYY`, `MM/DD/YYYY`, etc., configurable via `--date-order dmy|mdy`, auto-resolving when one part is > 12)
  - Short dot banking dates (`DD.MM.`) using an auto-detected dominant year (or `--reference-year`)
  - German and English full/abbreviated month names (e.g., `25. Dezember 2026`, `15. Mär. 2024`, `January 31, 2024`)
- **Valid IBAN replacement**: automatically detects MOD-97-valid IBANs (compact or 4-character space-grouped, case-insensitive RE2) and deterministically replaces each unique IBAN (keyed by `--key`) with one of the 4 built-in valid test IBANs (`DE75512108001245126199`, `AT483200000012345864`, `CH5604835012345678009`, `FR7630006000011234567890189`), preserving spaced vs. compact formatting and case. Use `--test-ibans` to supply your own pool or `--no-replace-ibans` to disable replacement. Any `--keep-regex` match takes precedence over IBAN replacement.
- **Monetary values & numbers left intact**: leaves all digits, decimal/thousand/apostrophe separators (`.` / `,` / `'`), signs, parentheses, percentages, and currency symbols unchanged, plus adjacent ISO currency codes (`EUR`, `USD`, `CHF`, etc.) unless `--no-keep-currency-codes` is passed.
  - Standalone currency labels with no adjacent numeric amount (e.g., `Saldo EUR`) are scrambled unless passed via `--keep EUR`.
- **CSV statement support**: obfuscates CSV/TSV statements with the exact same rules as PDFs, auto-detecting encoding/BOM (`utf-8-sig`, `utf-8`, `cp1252`, `latin-1`), delimiter (`;`, `,`, `\t`, `|`), quoting style (`QUOTE_ALL` vs `QUOTE_MINIMAL`), and line endings (CRLF vs LF). Standalone uppercase ISO currency columns (e.g., `EUR`) stay intact unless `--no-keep-currency-codes` is passed, and `--keep-header` keeps the first non-empty row untouched.
- **Layout-preserving redaction**: groups spans into horizontal segments (preserving table column X-coordinates), expands dirty bounding boxes to avoid deleting adjacent text, redacts originals with `fill=False` while keeping lines/shading/images intact, re-inserts text with DejaVu fonts (scaling down only if a transformed string would overflow), and scrubs/shifts PDF metadata (`title`, `author`, `subject`, `keywords`, `creationDate`, `modDate`).

## Install

Requires Python 3.8+.

```bash
pip3 install --user -r requirements.txt
```

## Usage

Write to `<input>_scrambled.pdf`:

```bash
python3 scramble_pdf.py statement.pdf -k "my-secret-key" -d "3d 5m & 22y"
```

Specify an explicit output file:

```bash
python3 scramble_pdf.py statement.pdf out.pdf --key "my-secret-key" --date-offset "3d 5m & 22y"
```

Overwrite in place atomically (via a temporary file):

```bash
python3 scramble_pdf.py statement.pdf --in-place -k "my-secret-key" -d "+22y +5m +3d"
```

Preview changes without modifying anything, keeping parser label words intact:

```bash
python3 scramble_pdf.py statement.pdf -k "my-secret-key" -d "3d 5m & 22y" --keep IBAN BIC Saldo --dry-run
```

Load kept words from a file (one per line, `#` comments ignored):

```bash
python3 scramble_pdf.py statement.pdf -k "my-secret-key" -d "3d 5m & 22y" --keep-file keep_words.txt
```

### Valid IBAN Replacement

Valid IBANs are replaced automatically by default using the built-in DE/AT/CH/FR test IBAN pool (always mapping the same original IBAN to the same test IBAN for a given `--key`).

Override the replacement pool or disable IBAN replacement:

```bash
python3 scramble_pdf.py statement.pdf -k "my-secret-key" -d "3d 5m & 22y" \
  --test-ibans DE75512108001245126199 AT483200000012345864

python3 scramble_pdf.py statement.pdf -k "my-secret-key" -d "3d 5m & 22y" \
  --no-replace-ibans
```

### Keeping Fields by Regex (Case-Insensitive RE2)

All `--keep-regex` and `--keep-regex-file` patterns are compiled as **case-insensitive RE2** (`google-re2`) regexes (no lookaheads, lookbehinds, or backreferences). Matches take highest priority over IBAN replacement, scrambling, and date shifting.

Example — keep IBANs verbatim instead of replacing them (international compact or 4-character space-grouped, RE2-safe so trailing words like `BIC` or account holder names are not swallowed):

```bash
python3 scramble_pdf.py statement.pdf -k "my-secret-key" -d "3d 5m & 22y" \
  --keep-regex '\b[A-Z]{2}\d{2}(?: [A-Z0-9]{4}(?: \d{4}){1,6}(?: \d{1,4})?|[A-Z0-9]{11,30})\b'
```

Shorthand example — German-only IBAN (RE2):

```bash
python3 scramble_pdf.py statement.pdf -k "my-secret-key" -d "3d 5m & 22y" \
  --keep-regex '\bDE\d{2}(?: ?\d{4}){4} ?\d{2}\b'
```

Load multiple RE2 patterns from a file (one pattern per line, `#` comments ignored):

```bash
python3 scramble_pdf.py statement.pdf -k "my-secret-key" -d "3d 5m & 22y" \
  --keep-regex-file keep_patterns.txt
```

### CSV Statements

`.csv` and `.tsv` files are detected automatically (or force with `--format csv`). All scrambling, date shifting, IBAN replacement, currency preservation, and keep-word/regex rules behave identically to PDFs:

```bash
# Auto-detect encoding, delimiter, quoting, and line endings -> statement_scrambled.csv
python3 scramble_pdf.py statement.csv -k "my-secret-key" -d "3d 5m & 22y" --keep-header

# Explicit delimiter/encoding and atomic in-place edit
python3 scramble_pdf.py statement.csv --in-place -k "my-secret-key" -d "3d 5m & 22y" \
  --delimiter ';' --encoding cp1252 --keep-header
```

## Options

| Flag | Description |
| --- | --- |
| `-o, --output` | Output PDF path (default: `<input>_scrambled.pdf`) |
| `-i, --in-place` | Overwrite input PDF atomically |
| `-k, --key` | Required Vigenère scrambling key |
| `-d, --date-offset` | Offset such as `"3d 5m & 22y"`, `"-10d"`, `"22y5m3d"` (default: `0d`) |
| `--date-order` | `dmy` (default) or `mdy` for ambiguous numeric dates |
| `--reference-year` | Override auto-detected year used for short `DD.MM.` dates |
| `--keep WORD [...]` | Case-insensitive words to leave unscrambled (repeatable) |
| `--keep-file PATH` | File with one kept word per line (`#` comments ignored) |
| `--keep-regex PATTERN` | Case-insensitive RE2 regex pattern whose matches are kept unscrambled (repeatable) |
| `--keep-regex-file PATH` | File with one case-insensitive RE2 regex per line (`#` comments ignored) |
| `--test-ibans IBAN [...]` | Valid test IBAN pool for replacing detected IBANs (default: built-in DE/AT/CH/FR pool) |
| `--no-replace-ibans` | Disable automatic replacement of detected IBANs |
| `--no-keep-currency-codes` | Also scramble ISO currency codes (`EUR`, `USD`, etc.) |
| `--stream-key` | Advance Vigenère key continuously instead of resetting per token |
| `--no-scrub-metadata` | Do not modify PDF document metadata |
| `--format {auto,pdf,csv}` | Input file format (default: `auto` by extension/header) |
| `--delimiter CHAR` | CSV delimiter override, e.g. `';'`, `','`, or `'tab'` (default: auto-detect) |
| `--encoding ENC` | CSV text encoding, e.g. `utf-8`, `utf-8-sig`, `cp1252` (default: auto-detect) |
| `--keep-header` | Keep the first non-empty row of a CSV unscrambled |
| `--dry-run` | Print original vs. scrambled segments/cells without saving |

## Tests

```bash
python3 -m unittest discover -s tests -v
```
