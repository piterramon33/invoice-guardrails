"""Whether a value is what its source text says.

Claude gives both: the text as printed, "12.100,00", and the value, 12100.00. This is the only
place where the two can be compared, and it catches a value that was corrected, or converted wrong,
while its text was copied faithfully. It can't catch a misread that is the same in both.

A text with more than one possible reading accepts any of them: "1.234" may be 1234 or 1.234. The
arithmetic decides between those.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from enum import Enum

ILLEGIBLE = "?"  # what Claude is asked to write for a character it can't make out
_NUMBER = re.compile(r"\d(?:[\d.,]*\d)?")
_DAY_FIRST = re.compile(r"(?<!\d)(\d{1,2})\s?[/.-]\s?(\d{1,2})\s?[/.-]\s?(\d{4}|\d{2})(?!\d)")
_YEAR_FIRST = re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)")


def numbers_in(text: str) -> set[Decimal]:
    """Every number the text may say, written with commas or points for either purpose."""
    found: set[Decimal] = set()
    # Some programs leave a space between thousands: "1 234,50".
    for token in _NUMBER.findall(text) + _NUMBER.findall(re.sub(r"(?<=\d) (?=\d{3})", "", text)):
        marks = re.findall(r"[.,]", token)
        digits = re.sub(r"[.,]", "", token)
        last = max(token.rfind("."), token.rfind(","))
        decimal = (
            Decimal(f"{re.sub('[.,]', '', token[:last])}.{token[last + 1 :]}") if marks else None
        )
        if not marks:
            found.add(Decimal(digits))
        elif len(set(marks)) == 2:
            if marks.count(token[last]) == 1:
                found.add(decimal)
        elif len(marks) == 1:
            found.add(decimal)
            if len(token) - last == 4:
                found.add(Decimal(digits))
        else:
            found.add(Decimal(digits))
    return found


def dates_in(text: str) -> set[date]:
    """Every date the text says, day first as in Argentina, or as ISO."""
    parts = [(int(y), int(m), int(d)) for d, m, y in _DAY_FIRST.findall(text)]
    parts += [(int(y), int(m), int(d)) for y, m, d in _YEAR_FIRST.findall(text)]
    found = set()
    for year, month, day in parts:
        try:
            found.add(date(year + 2000 if year < 100 else year, month, day))
        except ValueError:
            continue
    return found


def _says(text: str, value: str) -> bool:
    """Whether a tax id, a code or a name is in the text, whatever separators it is printed with."""
    text, value = text.upper(), value.upper()
    if value in text and not any(c.isdigit() for c in value):
        return True
    joined = re.sub(r"(?<=[0-9A-Z])[.\-](?=[0-9A-Z])", "", text)
    bare = re.sub(r"[^0-9A-Z]", "", value)
    # Whole numbers only: 1 isn't in 1200. Spaces may be separators, or stand between two numbers.
    whole = rf"(?<!\d){bare}(?!\d)"
    return bool(bare) and any(re.search(whole, t) for t in (joined, re.sub(r"\s", "", joined)))


def supports(text: str, value: object) -> bool:
    """Whether the text says this value. Options and legends have nothing to compare."""
    if isinstance(value, bool | Enum):
        return True
    if ILLEGIBLE in text:
        # What is left of "2?0,00" reads as a zero. Half a number says nothing, and half a name
        # is for a person to complete.
        return False
    if isinstance(value, date):
        return value in dates_in(text)
    if isinstance(value, int):
        return value in {int(digits) for digits in re.findall(r"\d+", text)}
    if isinstance(value, Decimal):
        if value < 0 and not re.search(r"[-\u2212(]", text):
            return False
        return abs(value) in numbers_in(text)
    return str(value) == text or _says(text, str(value))
