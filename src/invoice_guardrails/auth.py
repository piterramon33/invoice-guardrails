"""API keys: who may call the API, and under which name.

`INVOICE_API_KEYS` holds `name:key` pairs separated by commas. The name isn't secret: it signs every
event in the audit trail. Keys are compared by their SHA-256, and no error here ever shows one.
"""

from __future__ import annotations

import hashlib
import re
import secrets

MIN_KEY_CHARS = 20
_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _digest(key: str) -> bytes:
    return hashlib.sha256(key.encode()).digest()


def parse_api_keys(raw: str) -> dict[str, bytes]:
    """`{name: digest of its key}`. Anything malformed is a ValueError, and so is no key at all.

    Skipping a bad entry could lock somebody out without a word. Errors give its position and not
    its text, because a malformed entry may be a key.
    """
    keys: dict[str, bytes] = {}
    for i, entry in enumerate(raw.split(","), start=1):
        name, _, key = entry.strip().partition(":")
        if not key or not _NAME.fullmatch(name):
            raise ValueError(
                f"entry {i} must look like name:key, with a name of letters, digits, - or _"
            )
        if len(key) < MIN_KEY_CHARS:
            raise ValueError(f"the key in entry {i} is shorter than {MIN_KEY_CHARS} characters")
        if not re.fullmatch(r"[!-~]+", key):
            raise ValueError(f"the key in entry {i} has spaces or non-ASCII characters")
        if name in keys:
            raise ValueError(f"entry {i} repeats a name used earlier")
        if _digest(key) in keys.values():
            raise ValueError(f"entry {i} repeats a key used earlier")
        keys[name] = _digest(key)
    return keys


def find_caller(keys: dict[str, bytes], presented: str) -> str | None:
    """The name this key belongs to, or None. It always compares with every key."""
    digest = _digest(presented)
    caller = None
    for name, expected in keys.items():
        if secrets.compare_digest(digest, expected):
            caller = name
    return caller
