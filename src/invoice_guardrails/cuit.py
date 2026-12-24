"""The CUIT check digit.

No ARCA document spelling out this algorithm was found. It is the widely published one, modulo 11,
tested against the CUITs ARCA itself prints: see "Where each rule comes from" in the README.
"""

from __future__ import annotations

import re

_WEIGHTS = (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)


def is_valid_cuit(cuit: str) -> bool:
    """Whether an 11-digit CUIT (or CUIL) matches its last digit. Says nothing about it existing."""
    if not re.fullmatch(r"[0-9]{11}", cuit):
        return False
    remainder = sum(int(d) * w for d, w in zip(cuit, _WEIGHTS, strict=False)) % 11
    # A remainder of 1 would need a check digit of 10, so no valid number has it.
    return remainder != 1 and int(cuit[10]) == (11 - remainder) % 11
