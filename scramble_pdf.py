#!/usr/bin/env python3
"""Scramble text in banking PDFs and CSV statements while keeping numbers, currencies, and layout intact.

Features:
- Advances dates by a configurable offset (e.g. "3d 5m & 22y").
- Scrambles names and alphabetic text with a keyed Vigenere-style substitution,
  preserving token count, character length, case, and cross-document consistency.
- Replaces valid IBANs deterministically with valid test IBANs (configurable).
- Keeps all numbers, currency amounts (dot/comma/apostrophe separated), and
  adjacent (or standalone CSV) ISO currency codes intact so totals still validate.
- Redacts original text from PDF content streams while preserving lines,
  shading, images, and table column alignment.
- Scrubs CSV statements with the exact same rules while preserving delimiter,
  quoting style, encoding/BOM, and line endings.
"""

import argparse
import calendar
import collections
import csv
import datetime
import hashlib
import io
import os
import re
import sys
import tempfile
import unicodedata
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Set, Tuple, Union

import fitz  # PyMuPDF
import re2


class DateOffset(NamedTuple):
    days: int = 0
    months: int = 0
    years: int = 0


_OFFSET_SEP_RE = re.compile(r"[\s,&]+|\band\b", re.IGNORECASE)
_OFFSET_PART_RE = re.compile(
    r"([+-]?\d+)\s*(years?|y|months?|m|days?|d)", re.IGNORECASE
)


def parse_date_offset(spec: str) -> DateOffset:
    """Parse a date offset string like '3d 5m & 22y' or '+22y -5m +3d'."""
    if spec is None:
        raise ValueError("Date offset cannot be None")
    cleaned = spec.strip()
    if not cleaned:
        raise ValueError("Date offset cannot be empty")

    days = 0
    months = 0
    years = 0
    pos = 0
    matched_any = False

    while pos < len(cleaned):
        sep_match = _OFFSET_SEP_RE.match(cleaned, pos)
        if sep_match:
            pos = sep_match.end()
            continue

        part_match = _OFFSET_PART_RE.match(cleaned, pos)
        if not part_match:
            raise ValueError(
                "Invalid date offset token near {!r} in {!r}".format(
                    cleaned[pos:], spec
                )
            )

        value = int(part_match.group(1))
        unit = part_match.group(2).lower()
        # Ensure the unit is not immediately followed by stray letters
        end = part_match.end()
        if end < len(cleaned) and cleaned[end].isalpha():
            # Allow compact forms like "22y5m3d" (only fail if trailing alpha is not a separator/and)
            # In compact form, next token starts with digit or sign, never a letter.
            # Check if it's the word "and" glued on? No, require word boundary for "and".
            raise ValueError(
                "Invalid date offset unit near {!r} in {!r}".format(
                    cleaned[pos:], spec
                )
            )

        if unit.startswith("y"):
            years += value
        elif unit.startswith("m"):
            months += value
        elif unit.startswith("d"):
            days += value
        else:
            raise ValueError("Unknown date offset unit {!r}".format(unit))

        matched_any = True
        pos = end

    if not matched_any:
        raise ValueError("Date offset {!r} contains no offset values".format(spec))

    return DateOffset(days=days, months=months, years=years)


def shift_date(
    year: int, month: int, day: int, offset: DateOffset
) -> Tuple[int, int, int]:
    """Shift a calendar date by years, months (clamped to end of month), then days."""
    total_months = year * 12 + (month - 1) + offset.years * 12 + offset.months
    new_year, zero_month = divmod(total_months, 12)
    new_month = zero_month + 1
    max_day = calendar.monthrange(new_year, new_month)[1]
    clamped_day = min(day, max_day)
    result = datetime.date(new_year, new_month, clamped_day) + datetime.timedelta(
        days=offset.days
    )
    return result.year, result.month, result.day


# ---------------------------------------------------------------------------
# Keyed Vigenere text scrambler
# ---------------------------------------------------------------------------

_ALPHA_TOKEN_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿßẞĀ-ſ]+")

_SPECIAL_CHAR_MAP: Dict[str, str] = {
    "ß": "s",
    "ẞ": "S",
    "ø": "o",
    "Ø": "O",
    "ł": "l",
    "Ł": "L",
    "đ": "d",
    "Đ": "D",
    "æ": "a",
    "Æ": "A",
    "œ": "o",
    "Œ": "O",
    "þ": "t",
    "Þ": "T",
    "ð": "d",
    "Ð": "D",
}


def _to_ascii_letter(ch: str) -> Tuple[Optional[str], bool]:
    """Return (lowercase_ascii_letter, is_upper) for a Latin letter, else (None, False)."""
    if "a" <= ch <= "z":
        return ch, False
    if "A" <= ch <= "Z":
        return ch.lower(), True
    if ch in _SPECIAL_CHAR_MAP:
        mapped = _SPECIAL_CHAR_MAP[ch]
        return mapped.lower(), mapped.isupper() or ch.isupper()
    is_upper = ch.isupper()
    decomposed = unicodedata.normalize("NFD", ch)
    for dch in decomposed:
        low = dch.lower()
        if "a" <= low <= "z":
            return low, is_upper
    return None, is_upper


class VigenereScrambler:
    """Length- and case-preserving keyed Vigenere substitution scrambler."""

    def __init__(
        self,
        key: str,
        stream_mode: bool = False,
        keep_words: Optional[Set[str]] = None,
    ) -> None:
        if not key:
            raise ValueError("Scrambling key must not be empty")
        self.key = key
        self.stream_mode = stream_mode
        self.keep_words: Set[str] = {w.lower() for w in (keep_words or set()) if w}
        self._shifts = self._build_shifts(key)
        self._key_index = 0

    @staticmethod
    def _build_shifts(key: str) -> List[int]:
        ascii_letters = [c.lower() for c in key if "a" <= c.lower() <= "z"]
        if ascii_letters:
            # Guaranteed non-zero shift in 1..25 so no letter maps to itself
            return [1 + ((ord(c) - ord("a")) % 25) for c in ascii_letters]
        raw = key.encode("utf-8")
        return [1 + (b % 25) for b in raw]

    def reset(self) -> None:
        self._key_index = 0

    def _scramble_token(self, token: str) -> str:
        if token.lower() in self.keep_words:
            return token

        shifts = self._shifts
        shift_len = len(shifts)
        idx = self._key_index if self.stream_mode else 0
        out: List[str] = []

        for ch in token:
            base, is_upper = _to_ascii_letter(ch)
            if base is None:
                out.append(ch)
                continue
            shift = shifts[idx % shift_len]
            idx += 1
            shifted = chr(ord("a") + ((ord(base) - ord("a") + shift) % 26))
            out.append(shifted.upper() if is_upper else shifted)

        if self.stream_mode:
            self._key_index = idx
        return "".join(out)

    def scramble_text(self, text: str) -> str:
        return _ALPHA_TOKEN_RE.sub(lambda m: self._scramble_token(m.group(0)), text)


# ---------------------------------------------------------------------------
# Date and currency code detection & transformation
# ---------------------------------------------------------------------------

_EN_FULL = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
]
_EN_ABBR = [
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
]
_DE_FULL = [
    "Januar",
    "Februar",
    "März",
    "April",
    "Mai",
    "Juni",
    "Juli",
    "August",
    "September",
    "Oktober",
    "November",
    "Dezember",
]
_DE_ABBR = [
    "Jan",
    "Feb",
    "Mär",
    "Apr",
    "Mai",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Okt",
    "Nov",
    "Dez",
]

# Maps lowercase month token -> (month_number, lang, is_full)
_MONTH_MAP: Dict[str, Tuple[int, str, bool]] = {}
for _i, _name in enumerate(_EN_FULL, 1):
    _MONTH_MAP[_name.lower()] = (_i, "en", True)
for _i, _name in enumerate(_EN_ABBR, 1):
    _MONTH_MAP.setdefault(_name.lower(), (_i, "en", False))
for _i, _name in enumerate(_DE_FULL, 1):
    _MONTH_MAP.setdefault(_name.lower(), (_i, "de", True))
for _i, _name in enumerate(_DE_ABBR, 1):
    _MONTH_MAP.setdefault(_name.lower(), (_i, "de", False))

# Common German/English variants
_MONTH_MAP["sept"] = (9, "en", False)
_MONTH_MAP["mrz"] = (3, "de", False)
_MONTH_MAP["maerz"] = (3, "de", True)
_MONTH_MAP["jänner"] = (1, "de", True)
_MONTH_MAP["jän"] = (1, "de", False)

_MONTH_PATTERN = "|".join(
    sorted((re.escape(k) for k in _MONTH_MAP.keys()), key=len, reverse=True)
)

# ISO 4217 codes to preserve when adjacent to a numeric amount
_CURRENCY_CODES: Set[str] = {
    "EUR",
    "USD",
    "GBP",
    "CHF",
    "JPY",
    "CAD",
    "AUD",
    "SEK",
    "NOK",
    "DKK",
    "PLN",
    "CZK",
    "HUF",
    "CNY",
    "INR",
    "BRL",
    "MXN",
    "ZAR",
    "TRY",
    "RON",
    "BGN",
    "ISK",
    "NZD",
    "SGD",
    "HKD",
}
_CURR_PATTERN = "|".join(sorted(_CURRENCY_CODES))

_AMOUNT_CORE = r"[+\-\(]?\d(?:[\d.,'’\s]*\d)?[+\-\)]?"

_CURR_BEFORE_RE = re.compile(
    r"(?<![A-Za-zÀ-ÖØ-öø-ÿ])(?P<code>"
    + _CURR_PATTERN
    + r")(?![A-Za-zÀ-ÖØ-öø-ÿ])(?=\s*"
    + r"[+\-\(]?\d)",
    re.IGNORECASE,
)
_CURR_AFTER_RE = re.compile(
    r"(?<=\d)(?:[+\-\)]?\s*)(?P<code>"
    + _CURR_PATTERN
    + r")(?![A-Za-zÀ-ÖØ-öø-ÿ])",
    re.IGNORECASE,
)

# Date regexes ordered roughly by specificity
_ISO_DATE_RE = re.compile(
    r"(?<!\d)(?<!\d[-/])(?P<y>\d{4})(?P<sep>[-/])(?P<m>\d{1,2})(?P=sep)(?P<d>\d{1,2})(?!\d)(?![-/]\d)"
)
_DOT_FULL_DATE_RE = re.compile(
    r"(?<!\d)(?<!\d\.)(?P<d>\d{1,2})\.(?P<m>\d{1,2})\.(?P<y>\d{4}|\d{2})(?!\d)(?!\.\d)"
)
_SEP_FULL_DATE_RE = re.compile(
    r"(?<!\d)(?<!\d[-/])(?P<a>\d{1,2})(?P<sep>[-/])(?P<b>\d{1,2})(?P=sep)(?P<y>\d{4}|\d{2})(?!\d)(?![-/]\d)"
)
_DOT_SHORT_DATE_RE = re.compile(
    r"(?<!\d)(?<!\d\.)(?P<d>\d{2})\.(?P<m>\d{2})\.(?!\d)"
)
_TEXT_DMY_RE = re.compile(
    r"(?<!\d)(?P<d>\d{1,2})(?P<after_d>\.?\s+|[-])(?P<mon>"
    + _MONTH_PATTERN
    + r")(?P<after_mon>\.?)(?P<sep>\s+|[-])(?P<y>\d{4}|\d{2})(?!\d)(?![A-Za-z])",
    re.IGNORECASE,
)
_TEXT_MDY_RE = re.compile(
    r"(?<![A-Za-zÀ-ÖØ-öø-ÿ])(?P<mon>"
    + _MONTH_PATTERN
    + r")(?P<after_mon>\.?)(?P<sep1>\s+)(?P<d>\d{1,2})(?P<sep2>,?\s+)(?P<y>\d{4}|\d{2})(?!\d)",
    re.IGNORECASE,
)

# Used to auto-detect dominant 4-digit year from date-like patterns
_YEAR_HINT_RE = re.compile(
    r"(?:\d{1,2}\.\d{1,2}\.(?P<y1>(?:19|20)\d{2}))"
    r"|(?:\b(?P<y2>(?:19|20)\d{2})[-/]\d{1,2}[-/]\d{1,2}\b)"
    r"|(?:\d{1,2}[-/]\d{1,2}[-/](?P<y3>(?:19|20)\d{2})\b)"
    r"|(?:\b(?:19|20)\d{2}\b)"
)


def _expand_year(year_str: str) -> Tuple[int, bool]:
    """Return (full_year, is_two_digit)."""
    y = int(year_str)
    if len(year_str) == 2:
        return (2000 + y if y <= 69 else 1900 + y), True
    return y, False


def _format_year(year: int, is_two_digit: bool) -> str:
    if is_two_digit:
        return "{:02d}".format(year % 100)
    return "{:04d}".format(year)


def _format_num_part(value: int, orig: str) -> str:
    if len(orig) >= 2 and orig.startswith("0"):
        return "{:02d}".format(value)
    if len(orig) == 2:
        return "{:02d}".format(value)
    return str(value)


def _is_valid_date(year: int, month: int, day: int) -> bool:
    if not (1900 <= year <= 2199):
        return False
    try:
        datetime.date(year, month, day)
        return True
    except ValueError:
        return False


def _apply_case(template: str, text: str) -> str:
    if template.isupper():
        return text.upper()
    if template.islower():
        return text.lower()
    if template[0].isupper():
        return text[0].upper() + text[1:].lower()
    return text


def _format_month_name(month: int, orig_token: str) -> str:
    info = _MONTH_MAP.get(orig_token.lower())
    if info is None:
        return orig_token
    _, lang, is_full = info
    if lang == "de":
        base = _DE_FULL[month - 1] if is_full else _DE_ABBR[month - 1]
        if orig_token.lower() == "maerz" and month == 3:
            base = "Maerz"
    else:
        base = _EN_FULL[month - 1] if is_full else _EN_ABBR[month - 1]
    return _apply_case(orig_token, base)


class _ReplacementSpan(NamedTuple):
    start: int
    end: int
    replacement: str
    priority: int  # lower is higher priority


def _collect_date_spans(
    text: str,
    date_offset: DateOffset,
    date_order: str,
    reference_year: int,
) -> List[_ReplacementSpan]:
    spans: List[_ReplacementSpan] = []

    # 1. Text-month DMY (priority 2)
    for m in _TEXT_DMY_RE.finditer(text):
        d_str = m.group("d")
        mon_str = m.group("mon")
        y_str = m.group("y")
        mon_info = _MONTH_MAP.get(mon_str.lower())
        if not mon_info:
            continue
        day = int(d_str)
        month = mon_info[0]
        year, is_2d = _expand_year(y_str)
        if not _is_valid_date(year, month, day):
            continue
        ny, nm, nd = shift_date(year, month, day, date_offset)
        repl = "{}{}{}{}{}{}".format(
            _format_num_part(nd, d_str),
            m.group("after_d"),
            _format_month_name(nm, mon_str),
            m.group("after_mon"),
            m.group("sep"),
            _format_year(ny, is_2d),
        )
        spans.append(_ReplacementSpan(m.start(), m.end(), repl, 2))

    # 2. Text-month MDY (priority 2)
    for m in _TEXT_MDY_RE.finditer(text):
        mon_str = m.group("mon")
        d_str = m.group("d")
        y_str = m.group("y")
        mon_info = _MONTH_MAP.get(mon_str.lower())
        if not mon_info:
            continue
        day = int(d_str)
        month = mon_info[0]
        year, is_2d = _expand_year(y_str)
        if not _is_valid_date(year, month, day):
            continue
        ny, nm, nd = shift_date(year, month, day, date_offset)
        repl = "{}{}{}{}{}{}".format(
            _format_month_name(nm, mon_str),
            m.group("after_mon"),
            m.group("sep1"),
            _format_num_part(nd, d_str),
            m.group("sep2"),
            _format_year(ny, is_2d),
        )
        spans.append(_ReplacementSpan(m.start(), m.end(), repl, 2))

    # 3. ISO YYYY-MM-DD / YYYY/MM/DD (priority 3)
    for m in _ISO_DATE_RE.finditer(text):
        y_str, sep, m_str, d_str = m.group("y"), m.group("sep"), m.group("m"), m.group("d")
        year, month, day = int(y_str), int(m_str), int(d_str)
        if not _is_valid_date(year, month, day):
            continue
        ny, nm, nd = shift_date(year, month, day, date_offset)
        repl = "{:04d}{}{}{}{}".format(
            ny, sep, _format_num_part(nm, m_str), sep, _format_num_part(nd, d_str)
        )
        spans.append(_ReplacementSpan(m.start(), m.end(), repl, 3))

    # 4. Dot full DD.MM.YYYY / DD.MM.YY (priority 3)
    for m in _DOT_FULL_DATE_RE.finditer(text):
        d_str, m_str, y_str = m.group("d"), m.group("m"), m.group("y")
        day, month = int(d_str), int(m_str)
        year, is_2d = _expand_year(y_str)
        if not _is_valid_date(year, month, day):
            continue
        ny, nm, nd = shift_date(year, month, day, date_offset)
        repl = "{}.{}.{}".format(
            _format_num_part(nd, d_str),
            _format_num_part(nm, m_str),
            _format_year(ny, is_2d),
        )
        spans.append(_ReplacementSpan(m.start(), m.end(), repl, 3))

    # 5. Slash/hyphen DD/MM/YYYY, MM/DD/YYYY, DD-MM-YYYY, etc. (priority 4)
    for m in _SEP_FULL_DATE_RE.finditer(text):
        a_str, b_str, sep, y_str = m.group("a"), m.group("b"), m.group("sep"), m.group("y")
        a, b = int(a_str), int(b_str)
        year, is_2d = _expand_year(y_str)
        if a > 12 and b <= 12:
            day, month, order_used = a, b, "dmy"
        elif b > 12 and a <= 12:
            month, day, order_used = a, b, "mdy"
        elif date_order == "mdy":
            month, day, order_used = a, b, "mdy"
        else:
            day, month, order_used = a, b, "dmy"

        if not _is_valid_date(year, month, day):
            continue
        ny, nm, nd = shift_date(year, month, day, date_offset)
        if order_used == "mdy":
            repl = "{}{}{}{}{}".format(
                _format_num_part(nm, a_str),
                sep,
                _format_num_part(nd, b_str),
                sep,
                _format_year(ny, is_2d),
            )
        else:
            repl = "{}{}{}{}{}".format(
                _format_num_part(nd, a_str),
                sep,
                _format_num_part(nm, b_str),
                sep,
                _format_year(ny, is_2d),
            )
        spans.append(_ReplacementSpan(m.start(), m.end(), repl, 4))

    # 6. Short dot banking dates DD.MM. (priority 5)
    for m in _DOT_SHORT_DATE_RE.finditer(text):
        d_str, m_str = m.group("d"), m.group("m")
        day, month = int(d_str), int(m_str)
        if not _is_valid_date(reference_year, month, day):
            continue
        _, nm, nd = shift_date(reference_year, month, day, date_offset)
        repl = "{:02d}.{:02d}.".format(nd, nm)
        spans.append(_ReplacementSpan(m.start(), m.end(), repl, 5))

    return spans


def _make_re2_options() -> re2.Options:
    opts = re2.Options()
    opts.case_sensitive = False
    opts.log_errors = False
    return opts


DEFAULT_TEST_IBANS: Tuple[str, ...] = (
    "DE75512108001245126199",
    "AT483200000012345864",
    "CH5604835012345678009",
    "FR7630006000011234567890189",
)

IBAN_RE2_PATTERN = (
    r"\b[A-Z]{2}\d{2}(?: [A-Z0-9]{4}(?: \d{4}){1,6}(?: \d{1,4})?|[A-Z0-9]{11,30})\b"
)
_IBAN_RE2 = re2.compile(IBAN_RE2_PATTERN, options=_make_re2_options())


def is_valid_iban(iban: str) -> bool:
    """Validate an IBAN string using length, structure, and ISO 13616 MOD-97."""
    s = "".join(iban.split()).upper()
    if not (15 <= len(s) <= 34):
        return False
    if not (s[:2].isalpha() and s[2:4].isdigit() and s.isalnum()):
        return False
    if not all("0" <= c <= "9" or "A" <= c <= "Z" for c in s):
        return False
    rearranged = s[4:] + s[:4]
    digits = "".join(str(ord(c) - 55) if "A" <= c <= "Z" else c for c in rearranged)
    return int(digits) % 97 == 1


def _normalize_test_ibans(ibans: Optional[Sequence[str]]) -> Tuple[str, ...]:
    if ibans is None:
        return DEFAULT_TEST_IBANS
    normalized: List[str] = []
    for raw in ibans:
        canon = "".join(raw.split()).upper()
        if not is_valid_iban(canon):
            raise ValueError("Invalid test IBAN (failed MOD-97 check): {!r}".format(raw))
        normalized.append(canon)
    if not normalized:
        raise ValueError("Test IBAN pool must not be empty")
    return tuple(normalized)


def _format_replacement_iban(canonical_replacement: str, original_match: str) -> str:
    if " " in original_match:
        formatted = " ".join(
            canonical_replacement[i : i + 4]
            for i in range(0, len(canonical_replacement), 4)
        )
    else:
        formatted = canonical_replacement
    if original_match[:2].islower():
        return formatted.lower()
    return formatted


def _select_test_iban(raw_iban: str, key: str, pool: Sequence[str]) -> str:
    canonical = "".join(raw_iban.split()).upper()
    digest = hashlib.sha256((key + "\0" + canonical).encode("utf-8")).digest()
    chosen = pool[int.from_bytes(digest[:8], "big") % len(pool)]
    return _format_replacement_iban(chosen, raw_iban)


def _collect_iban_spans(
    text: str, key: str, test_ibans: Sequence[str]
) -> List[_ReplacementSpan]:
    spans: List[_ReplacementSpan] = []
    for m in _IBAN_RE2.finditer(text):
        raw = m.group(0)
        if not is_valid_iban(raw):
            continue
        repl = _select_test_iban(raw, key, test_ibans)
        spans.append(_ReplacementSpan(m.start(), m.end(), repl, 1))
    return spans


def _compile_keep_regexes(
    patterns: Optional[Sequence[Union[str, Any]]]
) -> List[Any]:
    if not patterns:
        return []
    opts = _make_re2_options()
    compiled: List[Any] = []
    for item in patterns:
        if isinstance(item, str):
            try:
                compiled.append(re2.compile(item, options=opts))
            except re2.error as exc:
                raise ValueError(
                    "Invalid RE2 keep-regex pattern {!r}: {}".format(item, exc)
                )
        else:
            compiled.append(item)
    return compiled


def _collect_keep_regex_spans(
    text: str, keep_regexes: Sequence[Any]
) -> List[_ReplacementSpan]:
    spans: List[_ReplacementSpan] = []
    for pat in keep_regexes:
        for m in pat.finditer(text):
            if m.start() == m.end():
                continue
            spans.append(_ReplacementSpan(m.start(), m.end(), m.group(0), 0))
    return spans


def _collect_currency_spans(text: str) -> List[_ReplacementSpan]:
    spans: List[_ReplacementSpan] = []
    for m in _CURR_BEFORE_RE.finditer(text):
        spans.append(
            _ReplacementSpan(m.start("code"), m.end("code"), m.group("code"), 6)
        )
    for m in _CURR_AFTER_RE.finditer(text):
        spans.append(
            _ReplacementSpan(m.start("code"), m.end("code"), m.group("code"), 6)
        )
    return spans


def _select_non_overlapping(spans: List[_ReplacementSpan]) -> List[_ReplacementSpan]:
    # Sort by priority (lower first), longest match first, earliest start first
    ordered = sorted(spans, key=lambda s: (s.priority, -(s.end - s.start), s.start))
    chosen: List[_ReplacementSpan] = []
    for cand in ordered:
        if any(not (cand.end <= c.start or cand.start >= c.end) for c in chosen):
            continue
        chosen.append(cand)
    chosen.sort(key=lambda s: s.start)
    return chosen


def transform_text_with_mapping(
    text: str,
    scrambler: VigenereScrambler,
    date_offset: DateOffset,
    date_order: str = "dmy",
    reference_year: Optional[int] = None,
    keep_currency_codes: bool = True,
    keep_regexes: Optional[Sequence[Union[str, Any]]] = None,
    replace_ibans: bool = True,
    test_ibans: Optional[Sequence[str]] = None,
) -> Tuple[str, List[Tuple[int, int, int, int]]]:
    """Transform text and return (new_text, piece_map).

    Each tuple in piece_map is (old_start, old_end, new_start, new_end).
    """
    if not text:
        return "", []

    ref_year = (
        reference_year if reference_year is not None else datetime.date.today().year
    )
    compiled_regexes = _compile_keep_regexes(keep_regexes)
    candidates = _collect_date_spans(text, date_offset, date_order, ref_year)
    if compiled_regexes:
        candidates.extend(_collect_keep_regex_spans(text, compiled_regexes))
    if replace_ibans:
        iban_pool = _normalize_test_ibans(test_ibans)
        candidates.extend(_collect_iban_spans(text, scrambler.key, iban_pool))
    if keep_currency_codes:
        candidates.extend(_collect_currency_spans(text))
    protected = _select_non_overlapping(candidates)

    out_parts: List[str] = []
    piece_map: List[Tuple[int, int, int, int]] = []
    old_pos = 0
    new_pos = 0

    for span in protected:
        if span.start > old_pos:
            chunk = text[old_pos : span.start]
            scrambled = scrambler.scramble_text(chunk)
            out_parts.append(scrambled)
            piece_map.append((old_pos, span.start, new_pos, new_pos + len(scrambled)))
            new_pos += len(scrambled)
            old_pos = span.start

        repl = span.replacement
        out_parts.append(repl)
        piece_map.append((span.start, span.end, new_pos, new_pos + len(repl)))
        new_pos += len(repl)
        old_pos = span.end

    if old_pos < len(text):
        chunk = text[old_pos:]
        scrambled = scrambler.scramble_text(chunk)
        out_parts.append(scrambled)
        piece_map.append((old_pos, len(text), new_pos, new_pos + len(scrambled)))

    return "".join(out_parts), piece_map


def transform_text(
    text: str,
    scrambler: VigenereScrambler,
    date_offset: DateOffset,
    date_order: str = "dmy",
    reference_year: Optional[int] = None,
    keep_currency_codes: bool = True,
    keep_regexes: Optional[Sequence[Union[str, Any]]] = None,
    replace_ibans: bool = True,
    test_ibans: Optional[Sequence[str]] = None,
) -> str:
    """Shift dates, replace IBANs, preserve currency codes/numbers/regex matches, and scramble text."""
    new_text, _ = transform_text_with_mapping(
        text,
        scrambler=scrambler,
        date_offset=date_offset,
        date_order=date_order,
        reference_year=reference_year,
        keep_currency_codes=keep_currency_codes,
        keep_regexes=keep_regexes,
        replace_ibans=replace_ibans,
        test_ibans=test_ibans,
    )
    return new_text


# ---------------------------------------------------------------------------
# PDF font helpers
# ---------------------------------------------------------------------------

_DEJAVU_FONT_PATHS: Dict[Tuple[str, bool], str] = {
    ("sans", False): "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ("sans", True): "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ("serif", False): "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
    ("serif", True): "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
    ("mono", False): "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    ("mono", True): "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
}

_BASE14_FONTS: Dict[Tuple[str, bool], str] = {
    ("sans", False): "helv",
    ("sans", True): "hebo",
    ("serif", False): "tiro",
    ("serif", True): "tibo",
    ("mono", False): "cour",
    ("mono", True): "cobo",
}


class _FontSpec(NamedTuple):
    fontname: str
    fontfile: Optional[str]


_FONT_OBJECT_CACHE: Dict[Tuple[str, Optional[str]], fitz.Font] = {}


def _classify_font(font_name: str, flags: int) -> Tuple[str, bool]:
    low = (font_name or "").lower()
    is_bold = bool(flags & (1 << 4)) or any(
        tok in low for tok in ("bold", "black", "heavy", "demi", "semibold", "hebo", "cobo", "tibo")
    )
    is_mono = bool(flags & (1 << 3)) or any(
        tok in low for tok in ("mono", "courier", "cour", "consol", "menlo", "cobo")
    )
    is_serif = bool(flags & (1 << 2)) or any(
        tok in low for tok in ("serif", "times", "tiro", "tibo", "georgia", "garamond", "cambria")
    )
    if is_mono:
        family = "mono"
    elif is_serif and "sans" not in low:
        family = "serif"
    else:
        family = "sans"
    return family, is_bold


def _resolve_font(font_name: str, flags: int) -> _FontSpec:
    variant = _classify_font(font_name, flags)
    path = _DEJAVU_FONT_PATHS.get(variant)
    if path and os.path.exists(path):
        alias = "djv_{}_{}".format(variant[0], "b" if variant[1] else "r")
        return _FontSpec(fontname=alias, fontfile=path)
    return _FontSpec(fontname=_BASE14_FONTS[variant], fontfile=None)


def _get_fitz_font(spec: _FontSpec) -> fitz.Font:
    key = (spec.fontname, spec.fontfile)
    cached = _FONT_OBJECT_CACHE.get(key)
    if cached is not None:
        return cached
    if spec.fontfile:
        font = fitz.Font(fontfile=spec.fontfile)
    else:
        font = fitz.Font(fontname=spec.fontname)
    _FONT_OBJECT_CACHE[key] = font
    return font


def _int_color_to_rgb(color: int) -> Tuple[float, float, float]:
    r = ((color >> 16) & 0xFF) / 255.0
    g = ((color >> 8) & 0xFF) / 255.0
    b = (color & 0xFF) / 255.0
    return (r, g, b)


# ---------------------------------------------------------------------------
# PDF layout grouping & transformation
# ---------------------------------------------------------------------------

class _SpanEntry:
    __slots__ = ("span", "bbox", "proj_start", "proj_end", "size", "font_spec", "color")

    def __init__(self, span: dict, dx: float, dy: float) -> None:
        self.span = span
        bbox = fitz.Rect(span["bbox"])
        self.bbox = bbox
        corners = [
            (bbox.x0, bbox.y0),
            (bbox.x1, bbox.y0),
            (bbox.x0, bbox.y1),
            (bbox.x1, bbox.y1),
        ]
        projections = [cx * dx + cy * dy for cx, cy in corners]
        self.proj_start = min(projections)
        self.proj_end = max(projections)
        self.size = float(span.get("size", 10.0))
        self.font_spec = _resolve_font(span.get("font", ""), int(span.get("flags", 0)))
        self.color = _int_color_to_rgb(int(span.get("color", 0)))


class _Segment:
    __slots__ = (
        "entries",
        "dir",
        "rotate",
        "bbox",
        "old_text",
        "new_text",
        "piece_map",
        "span_slices",
        "dirty",
    )

    def __init__(
        self,
        entries: List[_SpanEntry],
        line_dir: Tuple[float, float],
        rotate: int,
    ) -> None:
        self.entries = entries
        self.dir = line_dir
        self.rotate = rotate
        bbox = fitz.Rect(entries[0].bbox)
        for e in entries[1:]:
            bbox |= e.bbox
        self.bbox = bbox

        parts: List[str] = []
        span_slices: List[Tuple[int, int]] = []
        cursor = 0
        for idx, entry in enumerate(entries):
            if idx > 0:
                prev = entries[idx - 1]
                gap = entry.proj_start - prev.proj_end
                max_sz = max(prev.size, entry.size)
                prev_text = prev.span.get("text", "")
                curr_text = entry.span.get("text", "")
                if (
                    gap > max_sz * 0.15
                    and prev_text
                    and curr_text
                    and not prev_text[-1].isspace()
                    and not curr_text[0].isspace()
                ):
                    parts.append(" ")
                    cursor += 1
            txt = entry.span.get("text", "")
            parts.append(txt)
            span_slices.append((cursor, cursor + len(txt)))
            cursor += len(txt)

        self.old_text = "".join(parts)
        self.new_text = self.old_text
        self.piece_map: List[Tuple[int, int, int, int]] = []
        self.span_slices = span_slices
        self.dirty = False


def _dir_to_rotate(line_dir: Tuple[float, float]) -> int:
    dx, dy = line_dir
    if abs(dx) >= abs(dy):
        return 0 if dx >= 0 else 180
    return 90 if dy < 0 else 270


def _extract_segments(page: fitz.Page) -> List[_Segment]:
    text_dict = page.get_text("dict", flags=fitz.TEXTFLAGS_DICT)
    segments: List[_Segment] = []

    for block in text_dict.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            raw_spans = [s for s in line.get("spans", []) if s.get("text", "")]
            if not raw_spans:
                continue
            ldir = line.get("dir", (1.0, 0.0))
            dx, dy = float(ldir[0]), float(ldir[1])
            norm = (dx * dx + dy * dy) ** 0.5
            if norm > 0:
                dx, dy = dx / norm, dy / norm
            else:
                dx, dy = 1.0, 0.0
            rotate = _dir_to_rotate((dx, dy))

            entries = [_SpanEntry(s, dx, dy) for s in raw_spans]
            entries.sort(key=lambda e: e.proj_start)

            current_group: List[_SpanEntry] = [entries[0]]
            for entry in entries[1:]:
                prev = current_group[-1]
                gap = entry.proj_start - prev.proj_end
                max_sz = max(prev.size, entry.size)
                if gap > max_sz * 1.0:
                    segments.append(_Segment(current_group, (dx, dy), rotate))
                    current_group = [entry]
                else:
                    current_group.append(entry)
            segments.append(_Segment(current_group, (dx, dy), rotate))

    return segments


def _detect_reference_year_from_text(text: str) -> int:
    date_years: collections.Counter = collections.Counter()
    fallback_years: collections.Counter = collections.Counter()
    for m in _YEAR_HINT_RE.finditer(text):
        if m.group("y1"):
            date_years[int(m.group("y1"))] += 1
        elif m.group("y2"):
            date_years[int(m.group("y2"))] += 1
        elif m.group("y3"):
            date_years[int(m.group("y3"))] += 1
        else:
            fallback_years[int(m.group(0))] += 1
    if date_years:
        return date_years.most_common(1)[0][0]
    if fallback_years:
        return fallback_years.most_common(1)[0][0]
    return datetime.date.today().year


def _detect_reference_year(doc: fitz.Document) -> int:
    combined = "\n".join(page.get_text("text") for page in doc)
    return _detect_reference_year_from_text(combined)


def _map_old_index(
    idx: int, piece_map: List[Tuple[int, int, int, int]], is_end: bool = False
) -> int:
    if not piece_map:
        return idx
    for old_s, old_e, new_s, new_e in piece_map:
        if old_s <= idx < old_e:
            old_len = old_e - old_s
            new_len = new_e - new_s
            if old_len == new_len:
                return new_s + (idx - old_s)
            if is_end:
                return new_e
            return new_s + int(round((idx - old_s) * new_len / float(old_len)))
        if is_end and idx == old_e:
            return new_e
    return piece_map[-1][3]


def _slice_new_text_for_spans(seg: _Segment) -> List[str]:
    if len(seg.new_text) == len(seg.old_text):
        return [seg.new_text[s:e] for s, e in seg.span_slices]

    # When lengths changed (e.g. "Mai" -> "Oktober"), map span boundaries cleanly
    result: List[str] = []
    n_spans = len(seg.span_slices)
    prev_new_end = 0
    for i, (old_s, old_e) in enumerate(seg.span_slices):
        if i == 0:
            new_s = 0
        else:
            mapped_s = _map_old_index(old_s, seg.piece_map, is_end=False)
            new_s = max(prev_new_end, mapped_s)
        if i == n_spans - 1:
            new_e = len(seg.new_text)
        else:
            mapped_e = _map_old_index(old_e, seg.piece_map, is_end=True)
            new_e = max(new_s, mapped_e)
        # Preserve inter-span whitespace gap if original had one
        if i > 0 and new_s > prev_new_end:
            gap_text = seg.new_text[prev_new_end:new_s]
            if gap_text and not gap_text.isspace():
                result[-1] = result[-1] + gap_text
        result.append(seg.new_text[new_s:new_e])
        prev_new_end = new_e
    return result


def _expand_dirty_segments(segments: List[_Segment], margin: float = 0.5) -> None:
    dirty_indices = {i for i, s in enumerate(segments) if s.dirty}
    changed = True
    while changed:
        changed = False
        dirty_rects = [
            fitz.Rect(
                segments[i].bbox.x0 - margin,
                segments[i].bbox.y0 - margin,
                segments[i].bbox.x1 + margin,
                segments[i].bbox.y1 + margin,
            )
            for i in dirty_indices
        ]
        for i, seg in enumerate(segments):
            if i in dirty_indices:
                continue
            if any(seg.bbox.intersects(dr) for dr in dirty_rects):
                seg.dirty = True
                dirty_indices.add(i)
                changed = True


def _uniform_style(seg: _Segment) -> bool:
    first = seg.entries[0]
    ref = (first.font_spec, round(first.size, 1), first.color)
    for e in seg.entries[1:]:
        if (e.font_spec, round(e.size, 1), e.color) != ref:
            return False
    return True


def _insert_segment(page: fitz.Page, seg: _Segment) -> None:
    first = seg.entries[0]
    dx, dy = seg.dir
    orig_width = max(0.0, seg.entries[-1].proj_end - seg.entries[0].proj_start)

    if _uniform_style(seg):
        text = seg.new_text
        if not text:
            return
        font_obj = _get_fitz_font(first.font_spec)
        size = first.size
        measured = font_obj.text_length(text, fontsize=size)
        if orig_width > 0 and measured > orig_width * 1.02:
            size = max(4.0, size * (orig_width / measured))
        origin = fitz.Point(first.span["origin"])
        page.insert_text(
            origin,
            text,
            fontname=first.font_spec.fontname,
            fontfile=first.font_spec.fontfile,
            fontsize=size,
            color=first.color,
            rotate=seg.rotate,
        )
        return

    # Mixed styles inside one segment
    span_texts = _slice_new_text_for_spans(seg)
    cursor_x, cursor_y = first.span["origin"]
    # Estimate total width to optionally scale down if wider than original segment
    total_measured = 0.0
    for entry, txt in zip(seg.entries, span_texts):
        if txt:
            fobj = _get_fitz_font(entry.font_spec)
            total_measured += fobj.text_length(txt, fontsize=entry.size)
    scale = 1.0
    if orig_width > 0 and total_measured > orig_width * 1.02:
        scale = max(4.0 / max(e.size for e in seg.entries), orig_width / total_measured)

    for idx, (entry, txt) in enumerate(zip(seg.entries, span_texts)):
        if not txt:
            continue
        size = max(4.0, entry.size * scale)
        ox, oy = entry.span["origin"]
        if idx == 0:
            pos_x, pos_y = ox, oy
        else:
            # Keep original origin if it does not collide with previous inserted text
            orig_proj = ox * dx + oy * dy
            curr_proj = cursor_x * dx + cursor_y * dy
            if orig_proj >= curr_proj:
                pos_x, pos_y = ox, oy
            else:
                pos_x, pos_y = cursor_x, cursor_y

        page.insert_text(
            fitz.Point(pos_x, pos_y),
            txt,
            fontname=entry.font_spec.fontname,
            fontfile=entry.font_spec.fontfile,
            fontsize=size,
            color=entry.color,
            rotate=seg.rotate,
        )
        fobj = _get_fitz_font(entry.font_spec)
        advance = fobj.text_length(txt, fontsize=size)
        cursor_x = pos_x + dx * advance
        cursor_y = pos_y + dy * advance


# ---------------------------------------------------------------------------
# Metadata scrubbing
# ---------------------------------------------------------------------------

_PDF_DATE_RE = re.compile(
    r"^(D:)(\d{4})(\d{2})(\d{2})(.*)$"
)


def _shift_pdf_date(value: str, offset: DateOffset) -> str:
    m = _PDF_DATE_RE.match(value.strip())
    if not m:
        return value
    prefix, y_s, m_s, d_s, tail = m.groups()
    y, mo, d = int(y_s), int(m_s), int(d_s)
    if not _is_valid_date(y, mo, d):
        return value
    ny, nm, nd = shift_date(y, mo, d, offset)
    return "{}{:04d}{:02d}{:02d}{}".format(prefix, ny, nm, nd, tail)


def _scrub_metadata(
    doc: fitz.Document,
    scrambler: VigenereScrambler,
    date_offset: DateOffset,
    date_order: str,
    reference_year: int,
    keep_currency_codes: bool,
    keep_regexes: Optional[Sequence[Any]] = None,
    replace_ibans: bool = True,
    test_ibans: Optional[Sequence[str]] = None,
) -> None:
    meta = dict(doc.metadata or {})
    if not meta:
        return
    for field in ("title", "author", "subject", "keywords"):
        val = meta.get(field)
        if val:
            meta[field] = transform_text(
                val,
                scrambler=scrambler,
                date_offset=date_offset,
                date_order=date_order,
                reference_year=reference_year,
                keep_currency_codes=keep_currency_codes,
                keep_regexes=keep_regexes,
                replace_ibans=replace_ibans,
                test_ibans=test_ibans,
            )
    for field in ("creationDate", "modDate"):
        val = meta.get(field)
        if val:
            meta[field] = _shift_pdf_date(val, date_offset)
    doc.set_metadata(meta)


# ---------------------------------------------------------------------------
# Main PDF scrambling entry point
# ---------------------------------------------------------------------------

def scramble_pdf(
    input_path: str,
    output_path: Optional[str],
    key: str,
    date_offset: DateOffset,
    date_order: str = "dmy",
    reference_year: Optional[int] = None,
    keep_words: Optional[Set[str]] = None,
    keep_currency_codes: bool = True,
    keep_regexes: Optional[Sequence[Union[str, Any]]] = None,
    replace_ibans: bool = True,
    test_ibans: Optional[Sequence[str]] = None,
    stream_mode: bool = False,
    scrub_metadata: bool = True,
    in_place: bool = False,
    dry_run: bool = False,
) -> List[Tuple[int, str, str]]:
    """Scramble a PDF file and return a list of (page_number, old_text, new_text) changes."""
    if not os.path.isfile(input_path):
        raise FileNotFoundError("Input PDF not found: {}".format(input_path))

    compiled_keep_regexes = _compile_keep_regexes(keep_regexes)
    normalized_test_ibans = (
        _normalize_test_ibans(test_ibans) if replace_ibans else None
    )
    scrambler = VigenereScrambler(
        key=key,
        stream_mode=stream_mode,
        keep_words=keep_words,
    )

    doc = fitz.open(input_path)
    changes: List[Tuple[int, str, str]] = []
    try:
        ref_year = (
            reference_year
            if reference_year is not None
            else _detect_reference_year(doc)
        )

        for page_idx in range(len(doc)):
            page = doc[page_idx]
            segments = _extract_segments(page)

            for seg in segments:
                new_text, piece_map = transform_text_with_mapping(
                    seg.old_text,
                    scrambler=scrambler,
                    date_offset=date_offset,
                    date_order=date_order,
                    reference_year=ref_year,
                    keep_currency_codes=keep_currency_codes,
                    keep_regexes=compiled_keep_regexes,
                    replace_ibans=replace_ibans,
                    test_ibans=normalized_test_ibans,
                )
                seg.new_text = new_text
                seg.piece_map = piece_map
                if new_text != seg.old_text:
                    seg.dirty = True
                    changes.append((page_idx + 1, seg.old_text, new_text))

            if dry_run:
                continue

            dirty_segs = [s for s in segments if s.dirty]
            if not dirty_segs:
                continue

            _expand_dirty_segments(segments, margin=0.5)
            dirty_segs = [s for s in segments if s.dirty]

            for seg in dirty_segs:
                page.add_redact_annot(seg.bbox, fill=False)

            page.apply_redactions(
                images=fitz.PDF_REDACT_IMAGE_NONE,
                graphics=fitz.PDF_REDACT_LINE_ART_NONE,
            )

            for seg in dirty_segs:
                _insert_segment(page, seg)

        if dry_run:
            return changes

        if scrub_metadata:
            _scrub_metadata(
                doc,
                scrambler=scrambler,
                date_offset=date_offset,
                date_order=date_order,
                reference_year=ref_year,
                keep_currency_codes=keep_currency_codes,
                keep_regexes=compiled_keep_regexes,
                replace_ibans=replace_ibans,
                test_ibans=normalized_test_ibans,
            )

        try:
            doc.subset_fonts()
        except Exception:
            pass

        if in_place:
            parent = os.path.dirname(os.path.abspath(input_path))
            fd, tmp_path = tempfile.mkstemp(prefix=".scramble_", suffix=".pdf", dir=parent)
            os.close(fd)
            try:
                doc.save(tmp_path, garbage=4, deflate=True, clean=True)
                doc.close()
                os.replace(tmp_path, input_path)
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
        else:
            if not output_path:
                stem, ext = os.path.splitext(input_path)
                output_path = "{}_scrambled{}".format(stem, ext or ".pdf")
            doc.save(output_path, garbage=4, deflate=True, clean=True)
            doc.close()
    finally:
        if not doc.is_closed:
            doc.close()

    return changes


# ---------------------------------------------------------------------------
# CSV scrambling helpers & entry point
# ---------------------------------------------------------------------------

def _detect_input_format(input_path: str, fmt: str = "auto") -> str:
    if fmt in ("pdf", "csv"):
        return fmt
    ext = os.path.splitext(input_path)[1].lower()
    if ext == ".pdf":
        return "pdf"
    if ext in (".csv", ".tsv"):
        return "csv"
    with open(input_path, "rb") as fh:
        header = fh.read(5)
    return "pdf" if header == b"%PDF-" else "csv"


def _decode_csv_bytes(raw: bytes, encoding: str = "auto") -> Tuple[str, str]:
    if encoding != "auto":
        return raw.decode(encoding), encoding
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig"), "utf-8-sig"
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("cp1252"), "cp1252"
    except UnicodeDecodeError:
        pass
    return raw.decode("latin-1"), "latin-1"


def _normalize_delimiter(delimiter: Optional[str]) -> Optional[str]:
    if delimiter is None:
        return None
    if delimiter in ("\\t", "tab", "TAB"):
        return "\t"
    if len(delimiter) != 1:
        raise ValueError(
            "CSV delimiter must be a single character (or 'tab'/'\\t')"
        )
    return delimiter


def _split_logical_csv_records(
    text: str, quotechar: str = '"', limit: int = 50
) -> List[str]:
    records: List[str] = []
    buf: List[str] = []
    in_quotes = False
    i = 0
    n = len(text)
    while i < n and len(records) < limit:
        ch = text[i]
        if ch == quotechar:
            buf.append(ch)
            if in_quotes and i + 1 < n and text[i + 1] == quotechar:
                buf.append(quotechar)
                i += 2
                continue
            in_quotes = not in_quotes
        elif not in_quotes and ch in ("\r", "\n"):
            rec = "".join(buf)
            if rec.strip():
                records.append(rec)
            buf = []
            if ch == "\r" and i + 1 < n and text[i + 1] == "\n":
                i += 1
        else:
            buf.append(ch)
        i += 1
    if buf and len(records) < limit:
        rec = "".join(buf)
        if rec.strip():
            records.append(rec)
    return records


def _count_unquoted_char(record: str, target: str, quotechar: str = '"') -> int:
    count = 0
    in_quotes = False
    i = 0
    n = len(record)
    while i < n:
        ch = record[i]
        if ch == quotechar:
            if in_quotes and i + 1 < n and record[i + 1] == quotechar:
                i += 2
                continue
            in_quotes = not in_quotes
        elif not in_quotes and ch == target:
            count += 1
        i += 1
    return count


def _split_raw_csv_fields(
    record: str, delimiter: str, quotechar: str = '"'
) -> List[str]:
    fields: List[str] = []
    buf: List[str] = []
    in_quotes = False
    i = 0
    n = len(record)
    while i < n:
        ch = record[i]
        if ch == quotechar:
            buf.append(ch)
            if in_quotes and i + 1 < n and record[i + 1] == quotechar:
                buf.append(quotechar)
                i += 2
                continue
            in_quotes = not in_quotes
        elif not in_quotes and ch == delimiter:
            fields.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    fields.append("".join(buf))
    return fields


def _detect_csv_dialect(
    text: str, delimiter: Optional[str] = None
) -> Tuple[str, str, int, str]:
    lineterminator = "\r\n" if "\r\n" in text else "\n"
    quotechar = '"'
    records = _split_logical_csv_records(text, quotechar=quotechar, limit=50)

    if delimiter is not None:
        delim = delimiter
    else:
        best_delim: Optional[str] = None
        best_score = (0, 0)
        for cand in (";", ",", "\t", "|"):
            counts = [
                _count_unquoted_char(rec, cand, quotechar=quotechar) for rec in records
            ]
            nonzero = [c for c in counts if c > 0]
            if not nonzero:
                continue
            modal_count, modal_freq = collections.Counter(nonzero).most_common(1)[0]
            score = (modal_freq, modal_freq * modal_count)
            if score > best_score:
                best_score = score
                best_delim = cand
        if best_delim is not None:
            delim = best_delim
        else:
            try:
                sample = "\n".join(records[:20])
                delim = csv.Sniffer().sniff(sample, delimiters=";,|\t").delimiter
            except csv.Error:
                delim = ","

    total_fields = 0
    quoted_fields = 0
    for rec in records:
        for raw_field in _split_raw_csv_fields(rec, delim, quotechar=quotechar):
            if not raw_field:
                continue
            total_fields += 1
            if (
                len(raw_field) >= 2
                and raw_field[0] == quotechar
                and raw_field[-1] == quotechar
            ):
                quoted_fields += 1

    quoting = (
        csv.QUOTE_ALL
        if total_fields >= 2 and (quoted_fields / float(total_fields)) >= 0.8
        else csv.QUOTE_MINIMAL
    )
    return delim, quotechar, quoting, lineterminator


def _transform_csv_cell(
    cell: str,
    scrambler: VigenereScrambler,
    date_offset: DateOffset,
    date_order: str,
    reference_year: int,
    keep_currency_codes: bool,
    keep_regexes: Sequence[Any],
    replace_ibans: bool,
    test_ibans: Optional[Sequence[str]],
) -> str:
    if keep_currency_codes and cell.strip() in _CURRENCY_CODES:
        return cell
    return transform_text(
        cell,
        scrambler=scrambler,
        date_offset=date_offset,
        date_order=date_order,
        reference_year=reference_year,
        keep_currency_codes=keep_currency_codes,
        keep_regexes=keep_regexes,
        replace_ibans=replace_ibans,
        test_ibans=test_ibans,
    )


def scramble_csv(
    input_path: str,
    output_path: Optional[str],
    key: str,
    date_offset: DateOffset,
    date_order: str = "dmy",
    reference_year: Optional[int] = None,
    keep_words: Optional[Set[str]] = None,
    keep_currency_codes: bool = True,
    keep_regexes: Optional[Sequence[Union[str, Any]]] = None,
    replace_ibans: bool = True,
    test_ibans: Optional[Sequence[str]] = None,
    stream_mode: bool = False,
    delimiter: Optional[str] = None,
    encoding: str = "auto",
    keep_header: bool = False,
    in_place: bool = False,
    dry_run: bool = False,
) -> List[Tuple[int, str, str]]:
    """Scramble a CSV file with the same rules as PDF and return (row_num, old_cell, new_cell) changes."""
    if not os.path.isfile(input_path):
        raise FileNotFoundError("Input CSV not found: {}".format(input_path))

    compiled_keep_regexes = _compile_keep_regexes(keep_regexes)
    normalized_test_ibans = (
        _normalize_test_ibans(test_ibans) if replace_ibans else None
    )
    norm_delim = _normalize_delimiter(delimiter)
    scrambler = VigenereScrambler(
        key=key,
        stream_mode=stream_mode,
        keep_words=keep_words,
    )

    with open(input_path, "rb") as fh:
        raw_bytes = fh.read()
    text, used_encoding = _decode_csv_bytes(raw_bytes, encoding=encoding)
    delim, quotechar, quoting, lineterminator = _detect_csv_dialect(
        text, delimiter=norm_delim
    )
    ref_year = (
        reference_year
        if reference_year is not None
        else _detect_reference_year_from_text(text)
    )

    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delim, quotechar=quotechar)
    out_rows: List[List[str]] = []
    changes: List[Tuple[int, str, str]] = []
    seen_non_empty_row = False

    for row_idx, row in enumerate(reader):
        has_content = any(c.strip() for c in row)
        if keep_header and not seen_non_empty_row and has_content:
            seen_non_empty_row = True
            out_rows.append(list(row))
            continue
        if has_content:
            seen_non_empty_row = True

        new_row: List[str] = []
        for cell in row:
            new_cell = _transform_csv_cell(
                cell,
                scrambler=scrambler,
                date_offset=date_offset,
                date_order=date_order,
                reference_year=ref_year,
                keep_currency_codes=keep_currency_codes,
                keep_regexes=compiled_keep_regexes,
                replace_ibans=replace_ibans,
                test_ibans=normalized_test_ibans,
            )
            if new_cell != cell:
                changes.append((row_idx + 1, cell, new_cell))
            new_row.append(new_cell)
        out_rows.append(new_row)

    if dry_run:
        return changes

    out_buf = io.StringIO(newline="")
    writer = csv.writer(
        out_buf,
        delimiter=delim,
        quotechar=quotechar,
        quoting=quoting,
        lineterminator=lineterminator,
    )
    writer.writerows(out_rows)
    encoded = out_buf.getvalue().encode(used_encoding)

    if in_place:
        parent = os.path.dirname(os.path.abspath(input_path))
        fd, tmp_path = tempfile.mkstemp(prefix=".scramble_", suffix=".csv", dir=parent)
        os.close(fd)
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(encoded)
            os.replace(tmp_path, input_path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    else:
        if not output_path:
            stem, ext = os.path.splitext(input_path)
            output_path = "{}_scrambled{}".format(stem, ext or ".csv")
        with open(output_path, "wb") as fh:
            fh.write(encoded)

    return changes


def _load_keep_words(
    keep_args: Optional[Sequence[Sequence[str]]], keep_file: Optional[str]
) -> Set[str]:
    words: Set[str] = set()
    if keep_args:
        for group in keep_args:
            for item in group:
                stripped = item.strip()
                if stripped:
                    words.add(stripped.lower())
    if keep_file:
        with open(keep_file, "r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                words.add(stripped.lower())
    return words


def _load_keep_regexes(
    regex_args: Optional[Sequence[str]], regex_file: Optional[str]
) -> List[Any]:
    patterns: List[str] = []
    if regex_args:
        for pat in regex_args:
            if pat:
                patterns.append(pat)
    if regex_file:
        with open(regex_file, "r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.rstrip("\r\n")
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                patterns.append(line)
    return _compile_keep_regexes(patterns)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Scramble text in a banking PDF or CSV statement using a keyed Vigenere "
            "substitution while keeping numbers and currency amounts intact, "
            "replacing valid IBANs, and shifting dates."
        )
    )
    parser.add_argument("input", help="Path to the input PDF or CSV file.")
    parser.add_argument(
        "output_pos",
        nargs="?",
        metavar="output",
        help="Optional output path (default: <input_stem>_scrambled.<ext>).",
    )
    out_group = parser.add_mutually_exclusive_group()
    out_group.add_argument(
        "-o", "--output", help="Output PDF or CSV path."
    )
    out_group.add_argument(
        "-i",
        "--in-place",
        action="store_true",
        help="Overwrite the input file atomically.",
    )
    parser.add_argument(
        "--format",
        choices=("auto", "pdf", "csv"),
        default="auto",
        help="Input file format (default: auto-detect by extension/header).",
    )
    parser.add_argument(
        "--delimiter",
        default=None,
        metavar="CHAR",
        help="CSV delimiter override, e.g. ';', ',', or 'tab' (default: auto-detect).",
    )
    parser.add_argument(
        "--encoding",
        default="auto",
        metavar="ENC",
        help="CSV text encoding, e.g. utf-8, utf-8-sig, cp1252 (default: auto-detect).",
    )
    parser.add_argument(
        "--keep-header",
        action="store_true",
        help="Keep the first non-empty row of a CSV unscrambled.",
    )
    parser.add_argument(
        "-k",
        "--key",
        required=True,
        help="Key for Vigenere-style length-preserving text scrambling.",
    )
    parser.add_argument(
        "-d",
        "--date-offset",
        default="0d",
        help='Date offset to apply, e.g. "3d 5m & 22y" or "-10d" (default: 0d).',
    )
    parser.add_argument(
        "--date-order",
        choices=("dmy", "mdy"),
        default="dmy",
        help="Day/month order for ambiguous slash/hyphen dates (default: dmy).",
    )
    parser.add_argument(
        "--reference-year",
        type=int,
        default=None,
        help="Reference year for short DD.MM. dates (default: auto-detected from PDF).",
    )
    parser.add_argument(
        "--keep",
        nargs="+",
        action="append",
        default=None,
        help="Words to keep unscrambled (case-insensitive, repeatable).",
    )
    parser.add_argument(
        "--keep-file",
        default=None,
        help="File with one word per line to keep unscrambled (# comments allowed).",
    )
    parser.add_argument(
        "--keep-regex",
        action="append",
        default=None,
        metavar="PATTERN",
        help="Case-insensitive RE2 regex pattern whose matches are kept unscrambled (repeatable).",
    )
    parser.add_argument(
        "--keep-regex-file",
        default=None,
        metavar="PATH",
        help="File with one case-insensitive RE2 regex per line to keep unscrambled (# comments allowed).",
    )
    parser.add_argument(
        "--test-ibans",
        nargs="+",
        default=None,
        metavar="IBAN",
        help="Valid test IBAN pool used to replace detected IBANs (default: built-in DE/AT/CH/FR test IBANs).",
    )
    parser.add_argument(
        "--no-replace-ibans",
        action="store_true",
        help="Do not replace detected IBANs with test IBANs.",
    )
    parser.add_argument(
        "--no-keep-currency-codes",
        action="store_true",
        help="Scramble ISO currency codes (EUR, USD, etc.) instead of keeping them.",
    )
    parser.add_argument(
        "--stream-key",
        action="store_true",
        help="Advance the Vigenere key continuously instead of resetting per token.",
    )
    parser.add_argument(
        "--no-scrub-metadata",
        action="store_true",
        help="Leave PDF document metadata untouched.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show original vs. scrambled text changes without writing a PDF.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.in_place and args.output_pos:
        parser.error("Cannot specify both positional output path and --in-place.")
    if args.output and args.output_pos:
        parser.error("Cannot specify both positional output path and -o/--output.")

    output_path = args.output or args.output_pos
    try:
        input_fmt = _detect_input_format(args.input, args.format)
        offset = parse_date_offset(args.date_offset)
        keep_words = _load_keep_words(args.keep, args.keep_file)
        keep_regexes = _load_keep_regexes(args.keep_regex, args.keep_regex_file)
        if input_fmt == "csv":
            changes = scramble_csv(
                input_path=args.input,
                output_path=output_path,
                key=args.key,
                date_offset=offset,
                date_order=args.date_order,
                reference_year=args.reference_year,
                keep_words=keep_words,
                keep_currency_codes=not args.no_keep_currency_codes,
                keep_regexes=keep_regexes,
                replace_ibans=not args.no_replace_ibans,
                test_ibans=args.test_ibans,
                stream_mode=args.stream_key,
                delimiter=args.delimiter,
                encoding=args.encoding,
                keep_header=args.keep_header,
                in_place=args.in_place,
                dry_run=args.dry_run,
            )
        else:
            changes = scramble_pdf(
                input_path=args.input,
                output_path=output_path,
                key=args.key,
                date_offset=offset,
                date_order=args.date_order,
                reference_year=args.reference_year,
                keep_words=keep_words,
                keep_currency_codes=not args.no_keep_currency_codes,
                keep_regexes=keep_regexes,
                replace_ibans=not args.no_replace_ibans,
                test_ibans=args.test_ibans,
                stream_mode=args.stream_key,
                scrub_metadata=not args.no_scrub_metadata,
                in_place=args.in_place,
                dry_run=args.dry_run,
            )
    except Exception as exc:
        print("Error: {}".format(exc), file=sys.stderr)
        return 1

    prefix = "r" if input_fmt == "csv" else "p"
    unit = "cells" if input_fmt == "csv" else "segments"
    if args.dry_run:
        for loc_num, old_txt, new_txt in changes:
            print("[{}{}] {!r} -> {!r}".format(prefix, loc_num, old_txt, new_txt))
        print("Total changed {}: {}".format(unit, len(changes)))
    else:
        default_ext = ".csv" if input_fmt == "csv" else ".pdf"
        stem, ext = os.path.splitext(args.input)
        target = args.input if args.in_place else (
            output_path
            or "{}_scrambled{}".format(stem, ext or default_ext)
        )
        print("Wrote {} ({} changed {})".format(target, len(changes), unit))
    return 0


if __name__ == "__main__":
    sys.exit(main())
