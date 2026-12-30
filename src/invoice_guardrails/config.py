"""The API's settings, from environment variables or a local .env file."""

from __future__ import annotations

from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from invoice_guardrails.auth import parse_api_keys
from invoice_guardrails.extract import DEFAULT_EFFORT, DEFAULT_MODEL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="INVOICE_",
        extra="ignore",
        # Otherwise a validation error prints the value it rejects, which may be a key.
        hide_input_in_errors=True,
    )

    # name:key pairs, as "ana:<key>,juan:<key>". Required: this API holds tax data, spends money on
    # Claude and decides what is saved, so it doesn't start open to everyone.
    api_keys: SecretStr
    # Required too. It should log in as the role that setup_database creates.
    database_url: SecretStr
    # Empty or unset, the SDK looks for credentials on its own.
    anthropic_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("ANTHROPIC_API_KEY")
    )
    model: str = DEFAULT_MODEL
    effort: Literal["low", "medium", "high", "xhigh", "max"] = DEFAULT_EFFORT

    @field_validator("api_keys")
    @classmethod
    def _check_api_keys(cls, value: SecretStr) -> SecretStr:
        parse_api_keys(value.get_secret_value())
        return value
