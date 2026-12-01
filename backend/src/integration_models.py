from datetime import datetime, timezone
from ipaddress import ip_address
import math
from typing import Any, Literal
from urllib.parse import parse_qsl, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
    key_location: Literal["header", "query"] = "header"
    key_name: str = Field(default="api_key", min_length=1, max_length=100)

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

    @field_validator("key_name")
    @classmethod
    def validate_key_name(cls, value: str) -> str:
        value = value.strip()
        if not value or any(char in value for char in "\r\n"):
            raise ValueError("Invalid API key name")
        return value


class EventMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id_path: str | None = Field(default=None, max_length=300)
    event_id_strategy: Literal["source", "content_hash"] = "source"
    timestamp_path: str | None = Field(default=None, max_length=300)
    timestamp_strategy: Literal["source", "ingestion"] = "source"
    source_id_path: str | None = Field(default=None, max_length=300)
    required_fields: list[str] = Field(default_factory=list, max_length=50)
    measurement_paths: dict[str, str] = Field(default_factory=dict, max_length=50)
    attribute_paths: dict[str, str] = Field(default_factory=dict, max_length=50)

    @field_validator(
        "event_id_path", "timestamp_path", "source_id_path", mode="before"
    )
    @classmethod
    def validate_paths(cls, value: str | None) -> str | None:
        if isinstance(value, str) and not value.strip():
            raise ValueError("Field paths cannot be blank")
        return value.strip() if isinstance(value, str) else value

    @field_validator("measurement_paths", "attribute_paths")
    @classmethod
    def validate_mapping(cls, value: dict[str, str]) -> dict[str, str]:
        for field_name, path in value.items():
            if not field_name.strip() or len(field_name) > 100:
                raise ValueError("Mapped field names must be 1 to 100 characters")
            if not path.strip() or len(path) > 300:
                raise ValueError("Mapped paths must be 1 to 300 characters")
        return value

    @field_validator("required_fields")
    @classmethod
    def validate_required_fields(cls, value: list[str]) -> list[str]:
        if any(not field.strip() or len(field) > 300 for field in value):
            raise ValueError("Required field paths must be 1 to 300 characters")
        return [field.strip() for field in value]

    @model_validator(mode="after")
    def validate_strategies(self):
        if self.event_id_strategy == "source" and not self.event_id_path:
            raise ValueError("A source event ID path is required")
        if self.timestamp_strategy == "source" and not self.timestamp_path:
            raise ValueError("A source timestamp path is required")
        return self


class FieldPreprocessingRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value_type: Literal["auto", "numeric", "categorical"] = "auto"
    invalid_action: Literal["retain", "flag", "quarantine"] = "flag"
    missing_strategy: Literal[
        "flag", "leave", "forward_fill", "rolling_mean", "rolling_median", "constant"
    ] = "flag"
    constant: Any = None
    minimum: float | None = None
    maximum: float | None = None
    outlier_method: Literal["none", "range", "zscore", "iqr"] = "none"
    outlier_action: Literal["retain", "flag", "quarantine"] = "flag"
    zscore_threshold: float = Field(default=3.0, gt=0, le=20)

    @model_validator(mode="after")
    def validate_ranges(self):
        if (
            self.minimum is not None
            and self.maximum is not None
            and self.minimum > self.maximum
        ):
            raise ValueError("Minimum must not exceed maximum")
        if self.missing_strategy in ("rolling_mean", "rolling_median") and (
            self.value_type != "numeric"
        ):
            raise ValueError("Rolling imputation requires an explicitly numeric field")
        if self.outlier_method in ("range", "zscore", "iqr") and (
            self.value_type != "numeric"
        ):
            raise ValueError("Outlier detection requires an explicitly numeric field")
        if self.missing_strategy == "constant" and self.value_type == "numeric":
            if self.constant is None or isinstance(self.constant, bool):
                raise ValueError("Numeric constant replacement must be a finite number")
            try:
                constant = float(self.constant)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    "Numeric constant replacement must be a finite number"
                ) from exc
            if not math.isfinite(constant):
                raise ValueError("Numeric constant replacement must be a finite number")
            self.constant = constant
        return self


class PreprocessingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    fields: dict[str, FieldPreprocessingRule] = Field(default_factory=dict, max_length=50)
    rolling_window_size: int = Field(default=20, ge=2, le=1000)
    deduplicate: bool = True
    deduplication_window: int = Field(default=10000, ge=1, le=100000)


class TimeSeriesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    frequency_seconds: int | None = Field(default=None, ge=1, le=31_536_000)
    aggregation: Literal["mean", "median", "sum", "min", "max", "last"] = "mean"
    interpolation: Literal["none", "forward_fill"] = "none"
    interpolation_limit: int = Field(default=1, ge=1, le=1000)


class IntegrationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    url: str = Field(min_length=1, max_length=2048)
    method: Literal["GET", "POST"] = "GET"
    collection_format: Literal["records", "columnar"] = "records"
    request_headers: dict[str, str] = Field(default_factory=dict, max_length=50)
    query_params: dict[str, str] = Field(default_factory=dict, max_length=50)
    request_body: dict[str, Any] | list[Any] | None = None
    interval_seconds: int = Field(default=30, ge=5, le=3600)
    collection_path: str = Field(default="", max_length=300)
    source_timezone: str | None = Field(default=None, max_length=100)
    timezone_path: str | None = Field(default=None, max_length=300)
    timestamp_unit: Literal["auto", "seconds", "milliseconds"] = "auto"
    auth: IntegrationAuth = Field(default_factory=IntegrationAuth)
    mapping: EventMapping
    preprocessing: PreprocessingConfig = Field(default_factory=PreprocessingConfig)
    time_series: TimeSeriesConfig = Field(default_factory=TimeSeriesConfig)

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
        if any(
            any(
                marker in key.lower().replace("-", "_")
                for marker in (
                    "token",
                    "key",
                    "password",
                    "secret",
                    "authorization",
                    "credential",
                )
            )
            for key, _value in parse_qsl(parsed.query, keep_blank_values=True)
        ):
            raise ValueError(
                "Put API credentials in the encrypted authentication settings, not the URL"
            )
        try:
            ip = ip_address(parsed.hostname)
        except ValueError:
            ip = None
        if ip and (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved):
            raise ValueError("Private and local network addresses are not allowed")
        return value

    @field_validator("source_timezone")
    @classmethod
    def validate_source_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("Source timezone cannot be blank")
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("Source timezone must be a valid IANA timezone") from exc
        return value

    @field_validator("request_headers")
    @classmethod
    def validate_request_headers(cls, value: dict[str, str]) -> dict[str, str]:
        sensitive = {"authorization", "cookie", "proxy-authorization"}
        for name, header_value in value.items():
            if (
                not name.strip()
                or any(char in name for char in "\r\n:")
                or name.lower() in sensitive
            ):
                raise ValueError(
                    "Invalid or reserved request header; configure authentication separately"
                )
            if "\r" in header_value or "\n" in header_value:
                raise ValueError("Request header values cannot contain line breaks")
        return value

    @field_validator("query_params")
    @classmethod
    def validate_query_params(cls, value: dict[str, str]) -> dict[str, str]:
        if any(not key.strip() for key in value):
            raise ValueError("Query parameter names cannot be blank")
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
    source_timestamp: Any = None
    timestamp_origin: Literal["source", "ingestion"] = "source"
    ingested_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
    source_id: str = Field(min_length=1, max_length=200)
    measurements: dict[str, Any] = Field(default_factory=dict)
    attributes: dict[str, Any] = Field(default_factory=dict)
    raw_event: dict[str, Any] = Field(default_factory=dict)
    processed_measurements: dict[str, Any] = Field(default_factory=dict)
    processed_attributes: dict[str, Any] = Field(default_factory=dict)
    transformations: list[dict[str, Any]] = Field(default_factory=list)
    quality: dict[str, Any] = Field(default_factory=dict)
    quarantined: bool = False

    @field_validator("event_id", "source_id")
    @classmethod
    def validate_identifiers(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Identifiers cannot be blank")
        return value

    @field_validator("timestamp", "ingested_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Timestamp must include a timezone")
        return value.astimezone(timezone.utc)
