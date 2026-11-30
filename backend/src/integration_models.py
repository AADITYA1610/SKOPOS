from datetime import datetime
from ipaddress import ip_address
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)


class IntegrationAuth(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["none", "bearer", "api_key"] = "none"
    credential: SecretStr | None = Field(default=None, repr=False)
    header_name: str = Field(default="X-API-Key", min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_credential(self):
        if self.mode == "none" and self.credential is not None:
            raise ValueError("Credentials are not allowed when auth mode is none")
        if self.mode != "none" and (
            self.credential is None or not self.credential.get_secret_value().strip()
        ):
            raise ValueError("A credential is required for the selected auth mode")
        return self

    @field_validator("header_name")
    @classmethod
    def validate_header_name(cls, value: str) -> str:
        value = value.strip()
        if not value or any(char in value for char in "\r\n:"):
            raise ValueError("Invalid API key header name")
        return value


class EventMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id_path: str = Field(min_length=1, max_length=300)
    timestamp_path: str = Field(min_length=1, max_length=300)
    source_id_path: str | None = Field(default=None, max_length=300)
    measurement_paths: dict[str, str] = Field(default_factory=dict, max_length=50)
    attribute_paths: dict[str, str] = Field(default_factory=dict, max_length=50)

    @field_validator("event_id_path", "timestamp_path", "source_id_path")
    @classmethod
    def validate_paths(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Field paths cannot be blank")
        return value.strip() if value is not None else None

    @field_validator("measurement_paths", "attribute_paths")
    @classmethod
    def validate_mapping(cls, value: dict[str, str]) -> dict[str, str]:
        for field_name, path in value.items():
            if not field_name.strip() or len(field_name) > 100:
                raise ValueError("Mapped field names must be 1 to 100 characters")
            if not path.strip() or len(path) > 300:
                raise ValueError("Mapped paths must be 1 to 300 characters")
        return value


class IntegrationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    url: str = Field(min_length=1, max_length=2048)
    interval_seconds: int = Field(default=30, ge=5, le=3600)
    collection_path: str = Field(default="", max_length=300)
    auth: IntegrationAuth = Field(default_factory=IntegrationAuth)
    mapping: EventMapping

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Integration name cannot be blank")
        return value

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        value = value.strip()
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("URL must be an absolute HTTP or HTTPS address")
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("URL contains an invalid port") from exc
        if parsed.username or parsed.password:
            raise ValueError("Credentials must be configured using the auth fields")
        try:
            ip = ip_address(parsed.hostname)
        except ValueError:
            ip = None
        if ip and (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved):
            raise ValueError("Private and local network addresses are not allowed")
        return value

    @model_validator(mode="after")
    def require_https_for_credentials(self):
        if self.auth.mode != "none" and urlparse(self.url).scheme != "https":
            raise ValueError("Authenticated integrations require HTTPS")
        return self

    @field_validator("collection_path")
    @classmethod
    def normalize_collection_path(cls, value: str) -> str:
        return value.strip().removeprefix("$.")


class NormalizedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1, max_length=200)
    timestamp: datetime
    source_id: str = Field(min_length=1, max_length=200)
    measurements: dict[str, float | None] = Field(default_factory=dict)
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("event_id", "source_id")
    @classmethod
    def validate_identifiers(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Identifiers cannot be blank")
        return value

    @field_validator("timestamp")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Timestamp must include a timezone")
        return value
