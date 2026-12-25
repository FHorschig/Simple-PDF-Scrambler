# Simple PDF Scrambler

A small Python 3.8+ CLI tool to anonymize banking PDFs for parser testing.

> [!IMPORTANT]
> **Monetary values and numbers are intentionally NOT scrambled.** All digits, decimal/thousands/apostrophe separators (`.` / `,` / `'`), signs, parentheses, percentages, currency symbols (`€`, `$`, `£`, ...), and adjacent ISO currency codes (`EUR`, `USD`, `CHF`, etc.) remain completely intact so statement sums and parser validations still add up. Do not rely on this tool to hide balances, transaction amounts, or account numbers.

## What It Does

- **Keyed Vigenère scrambling**: preserves token count, exact character length (1-to-1, including umlauts/`ß` mapped to base ASCII before shifting so no characters leak), and per-character case. Resets the key per token by default so identical names map consistently across documents (`--stream-key` advances continuously instead).
- **Non-zero shifts**: key characters map to shifts in `1..25`, so even a key like `"a"` never leaves letters unchanged.
- **Date shifting**: parses flexible offsets such as `"3d 5m & 22y"`, `"+22y -5m +3d"`, `"22y5m3d"`, or `"-10d"` (clamping month-end/leap days before adding days). Supports:
  - ISO (`YYYY-MM-DD`, `YYYY/MM/DD`)
  - Dot full (`DD.MM.YYYY`, `DD.MM.YY`, including hyphenated ranges like `01.01.2024-31.01.2024`)
  - Slash/hyphen (`DD/MM/YYYY`, `MM/DD/YYYY`, etc., configurable via `--date-order dmy|mdy`, auto-resolving when one part is > 12)
  - Short dot banking dates (`DD.MM.`) using an auto-detected dominant year (or `--reference-year`)
  - German and English full/abbreviated month names (e.g., `25. Dezember 2026`, `15. Mär. 2024`, `January 31, 2024`)
- **Monetary values & numbers left intact**: leaves all digits, decimal/thousand/apostrophe separators (`.` / `,` / `'`), signs, parentheses, percentages, and currency symbols unchanged, plus adjacent ISO currency codes (`EUR`, `USD`, `CHF`, etc.) unless `--no-keep-currency-codes` is passed.
  - Standalone currency labels with no adjacent numeric amount (e.g., `Saldo EUR`) are scrambled unless passed via `--keep EUR`.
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
| `--no-keep-currency-codes` | Also scramble ISO currency codes (`EUR`, `USD`, etc.) |
| `--stream-key` | Advance Vigenère key continuously instead of resetting per token |
| `--no-scrub-metadata` | Do not modify PDF document metadata |
| `--dry-run` | Print original vs. scrambled segments without saving |

## Tests

```bash
python3 -m unittest discover -s tests -v
```
