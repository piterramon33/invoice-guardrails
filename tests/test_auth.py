"""API keys and settings: nothing starts open, and no error shows a key."""

import pytest
from pydantic import ValidationError

from invoice_guardrails.auth import find_caller, parse_api_keys
from invoice_guardrails.config import Settings

ANA, JUAN = "a" * 24, "j" * 24


def test_a_key_gives_the_name_of_its_owner():
    keys = parse_api_keys(f"ana:{ANA}, juan:{JUAN}")
    assert find_caller(keys, ANA) == "ana" and find_caller(keys, JUAN) == "juan"
    for wrong in ("", "ana", ANA[:-1], ANA + "a", ANA.upper(), f"ana:{ANA}", "ñ"):
        assert find_caller(keys, wrong) is None
    assert ANA.encode() not in keys.values()


@pytest.mark.parametrize(
    "raw",
    [
        "",
        " ",
        ",",
        ANA,
        f"ana:{ANA},",
        f"ana {ANA}",
        "ana:",
        "ana:short",
        f"a na:{ANA}",
        f":{ANA}",
        f"ana:{ANA} x",
        f"ana:{ANA}ñ",
        f"ana:{ANA},ana:{JUAN}",
        f"ana:{ANA},juan:{ANA}",
    ],
)
def test_malformed_keys_are_refused_without_showing_them(raw):
    with pytest.raises(ValueError) as caught:
        parse_api_keys(raw)
    assert ANA not in str(caught.value)


@pytest.fixture
def clean(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # away from any .env
    for name in ("API_KEYS", "DATABASE_URL", "MODEL", "EFFORT"):
        monkeypatch.delenv(f"INVOICE_{name}", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return monkeypatch


def test_it_does_not_start_without_keys_or_a_database(clean):
    with pytest.raises(ValidationError, match="api_keys"):
        Settings()
    clean.setenv("INVOICE_API_KEYS", f"ana:{ANA}")
    with pytest.raises(ValidationError, match="database_url"):
        Settings()
    clean.setenv("INVOICE_DATABASE_URL", "sqlite://")
    assert Settings().model == "claude-opus-5-5"


def test_no_setting_shows_its_secrets(clean):
    clean.setenv("INVOICE_API_KEYS", f"ana:{ANA}")
    clean.setenv("INVOICE_DATABASE_URL", "postgresql://app:hunter2@db/invoices")
    clean.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    shown = repr(Settings()) + str(Settings().model_dump())
    for secret in (ANA, "hunter2", "not-a-real-key"):
        assert secret not in shown
    clean.setenv("INVOICE_API_KEYS", f"ana {ANA}")
    with pytest.raises(ValidationError) as caught:
        Settings()
    assert ANA not in str(caught.value)
