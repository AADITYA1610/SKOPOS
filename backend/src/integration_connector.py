import asyncio
import hashlib
import ipaddress
import json
import math
import re
import socket
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo
from urllib.parse import urlparse

import httpx

from src.integration_models import IntegrationConfig, NormalizedEvent
from src.integration_store import integration_store
from src.realtime_preprocessor import (
    PreprocessingState,
    numeric_history_key,
    process_event,
)
from src.stream_models import StreamSessionCreate
from src.stream_store import stream_store

MAX_RESPONSE_BYTES = 1_000_000
REQUEST_TIMEOUT_SECONDS = 10
MAX_EVENTS_PER_POLL = 500
MAX_ACTIVE_INTEGRATIONS = 25
_PATH_TOKEN = re.compile(r"(?:^|\.)([^.[\]]+)|\[(\d+)\]")


class IntegrationFetchError(ValueError):
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class IntegrationPollerCapacityError(RuntimeError):
    pass


def _validate_destination(url: str):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise IntegrationFetchError("Only absolute HTTP or HTTPS endpoints are supported")

    host = parsed.hostname
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise IntegrationFetchError("Integration URL contains an invalid port") from exc
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addresses = [
                ipaddress.ip_address(item[4][0])
                for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            ]
        except OSError as exc:
            raise IntegrationFetchError("Could not resolve the integration host") from exc

    if not addresses or any(
        not address.is_global
        for address in addresses
    ):
        raise IntegrationFetchError("Private and local network destinations are not allowed")


def resolve_path(value, path: str):
    path = path.strip()
    if not path or path == "$":
        return value
    if path.startswith("$."):
        path = path[2:]
    elif path.startswith("$"):
        path = path[1:]
    if path.startswith("."):
        path = path[1:]

    tokens = []
    for match in _PATH_TOKEN.finditer(path):
        token = match.group(1)
        if token is not None:
            tokens.append(int(token) if token.isdigit() else token)
        else:
            tokens.append(int(match.group(2)))
    if not tokens:
        raise IntegrationFetchError("Invalid JSON field path")

    current = value
    for token in tokens:
        try:
            current = current[token]
        except (KeyError, IndexError, TypeError):
            return None
    return current


def _event_timestamp(value, config: IntegrationConfig, timezone_value=None):
    if isinstance(value, bool):
        raise IntegrationFetchError(
            "Mapped timestamp must be ISO-8601 text or a numeric Unix timestamp"
        )
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise IntegrationFetchError("Mapped timestamp is invalid")
        unit = config.timestamp_unit
        if unit == "auto":
            unit = "milliseconds" if abs(value) >= 100_000_000_000 else "seconds"
        epoch = value / 1000 if unit == "milliseconds" else value
        try:
            return datetime.fromtimestamp(epoch, tz=timezone.utc)
        except (ValueError, OSError, OverflowError) as exc:
            raise IntegrationFetchError("Mapped timestamp is invalid") from exc
    if not isinstance(value, str):
        raise IntegrationFetchError(
            "Mapped timestamp must be ISO-8601 text or a numeric Unix timestamp"
        )
    if re.fullmatch(r"-?\d+(?:\.\d+)?", value.strip()):
        return _event_timestamp(float(value), config, timezone_value)
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise IntegrationFetchError("Mapped timestamp is not valid ISO-8601") from exc
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        source_timezone = timezone_value or config.source_timezone
        if not source_timezone:
            raise IntegrationFetchError(
                "Timezone-naive timestamp requires an explicit source timezone"
            )
        try:
            zone = ZoneInfo(str(source_timezone))
        except (KeyError, ValueError) as exc:
            raise IntegrationFetchError("Timestamp timezone metadata is invalid") from exc
        candidates = [
            timestamp.replace(tzinfo=zone, fold=fold)
            for fold in (0, 1)
        ]
        valid = [
            candidate
            for candidate in candidates
            if candidate.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)
            == timestamp
        ]
        if not valid:
            raise IntegrationFetchError(
                "Timezone-naive timestamp falls in a nonexistent local-time interval"
            )
        if (
            len(valid) > 1
            and valid[0].utcoffset() != valid[1].utcoffset()
        ):
            raise IntegrationFetchError(
                "Ambiguous timezone-naive timestamp requires an explicit UTC offset"
            )
        timestamp = valid[0]
    return timestamp.astimezone(timezone.utc)


def _json_safe(value):
    return json.loads(json.dumps(value, default=str, allow_nan=False))


def _flatten_collection(value):
    if not isinstance(value, list):
        return [value]
    flattened = []
    pending = list(reversed(value))
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(reversed(item))
        else:
            flattened.append(item)
    return flattened


def _columnar_records(value):
    if not isinstance(value, dict):
        raise IntegrationFetchError(
            "Columnar collection path must resolve to a JSON object of arrays"
        )
    columns = {key: item for key, item in value.items() if isinstance(item, list)}
    if not columns:
        raise IntegrationFetchError("Columnar collection has no array fields")
    lengths = {len(column) for column in columns.values()}
    if len(lengths) != 1:
        raise IntegrationFetchError(
            "Columnar collection arrays must have matching lengths"
        )
    count = lengths.pop()
    return [
        {
            key: column[index] if isinstance(column, list) else column
            for key, column in value.items()
        }
        for index in range(count)
    ]


def normalize_item(
    item,
    config: IntegrationConfig,
    *,
    root=None,
    ingested_at: datetime | None = None,
):
    if not isinstance(item, dict):
        raise IntegrationFetchError("Mapped collection entries must be JSON objects")

    mapping = config.mapping
    for path in mapping.required_fields:
        if resolve_path(item, path) is None:
            raise IntegrationFetchError(f"Required mapped field '{path}' is missing")

    raw_event_id = (
        resolve_path(item, mapping.event_id_path)
        if mapping.event_id_path
        else None
    )
    if mapping.event_id_strategy == "source":
        if raw_event_id is None:
            raise IntegrationFetchError(
                f"Source event ID at '{mapping.event_id_path}' is missing"
            )
        event_id = str(raw_event_id)
    else:
        canonical = json.dumps(item, sort_keys=True, separators=(",", ":"), default=str)
        event_id = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    raw_timestamp = (
        resolve_path(item, mapping.timestamp_path)
        if mapping.timestamp_path
        else None
    )
    ingested_at = ingested_at or datetime.now(timezone.utc)
    if mapping.timestamp_strategy == "ingestion":
        timestamp = ingested_at
        timestamp_origin = "ingestion"
    else:
        if raw_timestamp is None:
            raise IntegrationFetchError(
                f"Source timestamp at '{mapping.timestamp_path}' is missing"
            )
        timezone_value = None
        if config.timezone_path:
            timezone_value = resolve_path(item, config.timezone_path)
            if timezone_value is None and root is not None:
                timezone_value = resolve_path(root, config.timezone_path)
        try:
            timestamp = _event_timestamp(raw_timestamp, config, timezone_value)
        except IntegrationFetchError:
            raise
        timestamp_origin = "source"

    source_id = (
        resolve_path(item, mapping.source_id_path)
        if mapping.source_id_path
        else config.name
    )
    if source_id is None:
        source_id = config.name

    measurements = {}
    for field, path in mapping.measurement_paths.items():
        measurements[field] = resolve_path(item, path)

    attributes = {
        field: resolve_path(item, path)
        for field, path in mapping.attribute_paths.items()
    }

    try:
        return NormalizedEvent(
            event_id=event_id,
            timestamp=timestamp,
            source_timestamp=_json_safe(raw_timestamp),
            timestamp_origin=timestamp_origin,
            ingested_at=ingested_at,
            source_id=str(source_id),
            measurements=measurements,
            attributes=attributes,
            raw_event=_json_safe(item),
            processed_measurements=measurements.copy(),
            processed_attributes=attributes.copy(),
        )
    except (TypeError, ValueError, RecursionError) as exc:
        raise IntegrationFetchError(f"Could not normalize an event: {exc}") from exc


def _sanitize_preview(value, secrets_to_redact=()):
    sensitive_keys = {
        "authorization", "password", "token", "access_token",
        "refresh_token", "api_key", "secret", "credential",
    }

    def redact_text(text):
        for secret in secrets_to_redact:
            if secret:
                text = text.replace(secret, "[REDACTED]")
        return text

    if isinstance(value, dict):
        return {
            key: (
                "[REDACTED]"
                if key.lower() in sensitive_keys
                else _sanitize_preview(item, secrets_to_redact)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_preview(item, secrets_to_redact) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


async def fetch_response(
    config: IntegrationConfig,
    credential: str | None = None,
    *,
    transport=None,
):
    _validate_destination(config.url)
    headers = {"Accept": "application/json", **config.request_headers}
    params = dict(config.query_params)
    if config.auth.mode == "bearer":
        if not credential:
            raise IntegrationFetchError("A bearer credential is required")
        headers["Authorization"] = f"Bearer {credential}"
    elif config.auth.mode == "api_key":
        if not credential:
            raise IntegrationFetchError("An API key is required")
        if config.auth.key_location == "query":
            params[config.auth.key_name] = credential
        else:
            headers[config.auth.header_name] = credential

    try:
        client_options = {
            "timeout": REQUEST_TIMEOUT_SECONDS,
            "follow_redirects": False,
            "trust_env": False,
        }
        if transport is not None:
            client_options["transport"] = transport
        async with httpx.AsyncClient(
            **client_options,
        ) as client:
            if config.request_body is not None:
                headers.setdefault("Content-Type", "application/json")
            request_options = {"headers": headers}
            if params:
                request_options["params"] = params
            if config.request_body is not None:
                request_options["json"] = config.request_body
            async with client.stream(
                config.method, config.url, **request_options
            ) as response:
                if 300 <= response.status_code < 400:
                    raise IntegrationFetchError("Integration endpoint redirects are not allowed")
                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After")
                    try:
                        retry_after = max(1.0, min(float(retry_after), 300.0))
                    except (TypeError, ValueError):
                        try:
                            retry_after = max(
                                1.0,
                                min(
                                    (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds(),
                                    300.0,
                                ),
                            )
                        except (TypeError, ValueError, OverflowError):
                            retry_after = None
                    raise IntegrationFetchError(
                        "Integration endpoint rate limited the request (HTTP 429)",
                        retry_after=retry_after,
                    )
                if response.status_code >= 400:
                    raise IntegrationFetchError(
                        f"Integration endpoint returned HTTP {response.status_code}"
                    )

                chunks = []
                body_size = 0
                async for chunk in response.aiter_bytes():
                    body_size += len(chunk)
                    if body_size > MAX_RESPONSE_BYTES:
                        raise IntegrationFetchError("Integration response exceeds the 1 MB limit")
                    chunks.append(chunk)
    except httpx.TimeoutException as exc:
        raise IntegrationFetchError("Integration request timed out") from exc
    except httpx.RequestError as exc:
        raise IntegrationFetchError("Could not reach the integration endpoint") from exc

    try:
        payload = json.loads(b"".join(chunks))
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
        raise IntegrationFetchError("Integration endpoint did not return valid JSON") from exc

    collection = resolve_path(payload, config.collection_path)
    if config.collection_format == "columnar":
        collection = _columnar_records(collection)
    elif isinstance(collection, dict):
        collection = [collection]
    if not isinstance(collection, list):
        raise IntegrationFetchError("Collection path must resolve to a JSON object or array")
    collection = _flatten_collection(collection)
    if len(collection) > MAX_EVENTS_PER_POLL:
        raise IntegrationFetchError("Integration returned more than 500 events in one poll")
    errors = []
    events = []
    received_at = datetime.now(timezone.utc)
    for index, item in enumerate(collection):
        try:
            events.append(
                normalize_item(
                    item,
                    config,
                    root=payload,
                    ingested_at=received_at,
                )
            )
        except IntegrationFetchError as exc:
            errors.append({"index": index, "error": str(exc)})

    secrets_to_redact = []
    if credential:
        secrets_to_redact.append(credential)
    raw_preview = _sanitize_preview(payload, secrets_to_redact)
    extracted_preview = _sanitize_preview(collection[:5], secrets_to_redact)
    return {
        "raw_response": raw_preview,
        "fetched_count": len(collection),
        "extracted_records": extracted_preview,
        "events": events,
        "mapping_errors": errors,
    }


async def fetch_events(config: IntegrationConfig, credential: str | None = None):
    batch = await fetch_response(config, credential)
    if batch["mapping_errors"]:
        raise IntegrationFetchError(batch["mapping_errors"][0]["error"])
    return batch["events"]


def _config_from_record(record):
    return IntegrationConfig(
        name=record["name"],
        url=record["url"],
        method=record.get("method", "GET"),
        request_headers=record.get("request_headers", {}),
        query_params=record.get("query_params", {}),
        request_body=record.get("request_body"),
        interval_seconds=record["interval_seconds"],
        collection_path=record["collection_path"],
        source_timezone=record.get("source_timezone"),
        timezone_path=record.get("timezone_path"),
        timestamp_unit=record.get("timestamp_unit", "auto"),
        auth={
            "mode": record["auth"]["mode"],
            "credential": record["credential"],
            "header_name": record["auth"]["header_name"],
            "key_location": record["auth"].get("key_location", "header"),
            "key_name": record["auth"].get("key_name", "api_key"),
        },
        mapping=record["mapping"],
        preprocessing=record.get("preprocessing", {}),
        collection_format=record.get("collection_format", "records"),
        time_series=record.get("time_series", {}),
    )


def restore_preprocessing_state(record, history_rows):
    state = PreprocessingState()
    state.schema = record.get("schema") or None
    preprocessing = record.get("preprocessing", {})
    window_size = preprocessing.get("rolling_window_size", 20)
    for history_row in history_rows:
        event = history_row["processed_event"]
        source_id = history_row.get("source_id", event.get("source_id", record["name"]))
        for field, rule in preprocessing.get("fields", {}).items():
            if rule.get("value_type") != "numeric":
                continue
            measurements = event.get(
                "processed_measurements", event.get("measurements", {})
            )
            attributes = event.get(
                "processed_attributes", event.get("attributes", {})
            )
            value = measurements[field] if field in measurements else attributes.get(field)
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
            ):
                key = numeric_history_key(source_id, field)
                state.numeric_history[key].append(float(value))
                while len(state.numeric_history[key]) > window_size:
                    state.numeric_history[key].popleft()
                state.last_valid[key] = float(value)
    return state


class IntegrationPoller:
    def __init__(self):
        self._tasks = {}
        self._states = {}
        self._locks = {}
        self._failures = {}

    async def restore_enabled(self):
        for integration_id in integration_store.list_enabled():
            try:
                await self._start(integration_id)
            except Exception as exc:
                integration_store.set_result(
                    integration_id, f"Could not restart integration: {exc!s}"[:500]
                )

    async def start(self, owner_id: int, integration_id: str):
        integration_store.get(owner_id, integration_id)
        if integration_id in self._tasks and not self._tasks[integration_id].done():
            return integration_store.get(owner_id, integration_id)
        record, session_id = await self._start(integration_id)
        integration_store.set_enabled(integration_id, True, session_id)
        return integration_store.get(owner_id, integration_id)

    async def _start(self, integration_id: str):
        lock = self._locks.setdefault(integration_id, asyncio.Lock())
        async with lock:
            return await self._start_locked(integration_id)

    async def _start_locked(self, integration_id: str):
        if integration_id not in self._tasks or self._tasks[integration_id].done():
            active_count = sum(not task.done() for task in self._tasks.values())
            if active_count >= MAX_ACTIVE_INTEGRATIONS:
                raise IntegrationPollerCapacityError(
                    f"At most {MAX_ACTIVE_INTEGRATIONS} integrations can poll concurrently"
                )
        record = integration_store.get_for_polling(integration_id)
        if integration_id in self._tasks and not self._tasks[integration_id].done():
            session_id = record["stream_session_id"]
            return record, session_id

        session_id = None
        stored_session_id = record["stream_session_id"]
        if stored_session_id:
            try:
                stream_store.get_session(stored_session_id)
                session_id = stored_session_id
            except KeyError:
                session_id = None
        if not session_id:
            session = stream_store.create_session(
                StreamSessionCreate(
                    name=record["name"],
                    source_type="api",
                    window_size=100,
                )
            )
            session_id = session["session_id"]

        integration_store.set_enabled(integration_id, True, session_id)
        if integration_id not in self._states:
            window_size = record.get("preprocessing", {}).get(
                "rolling_window_size", 20
            )
            history = integration_store.get_polling_history(
                integration_id,
                min(max(window_size * 10, window_size), 10000),
            )
            self._states[integration_id] = restore_preprocessing_state(
                record, history
            )
        task = asyncio.create_task(self._run(integration_id, session_id))
        self._tasks[integration_id] = task
        return record, session_id

    async def stop(self, owner_id: int, integration_id: str):
        integration_store.get(owner_id, integration_id)
        lock = self._locks.setdefault(integration_id, asyncio.Lock())
        async with lock:
            task = self._tasks.pop(integration_id, None)
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self._states.pop(integration_id, None)
            self._failures.pop(integration_id, None)
            integration_store.set_enabled(integration_id, False)
        return integration_store.get(owner_id, integration_id)

    async def delete(self, owner_id: int, integration_id: str):
        integration_store.get(owner_id, integration_id)
        lock = self._locks.setdefault(integration_id, asyncio.Lock())
        async with lock:
            task = self._tasks.pop(integration_id, None)
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self._states.pop(integration_id, None)
            self._failures.pop(integration_id, None)
            integration_store.delete(owner_id, integration_id)

    async def shutdown(self):
        tasks = list(self._tasks.values())
        self._tasks.clear()
        self._states.clear()
        self._failures.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, integration_id: str, session_id: str):
        while True:
            try:
                record = integration_store.get_for_polling(integration_id)
                config = _config_from_record(record)
                batch = await fetch_response(config, record["credential"])
                state = self._states.setdefault(integration_id, PreprocessingState())
                if state.schema is None and record.get("schema"):
                    state.schema = record["schema"]
                metrics = {
                    "fetched_records": batch["fetched_count"],
                    "newly_ingested_records": 0,
                    "duplicate_records": 0,
                    "processed_records": 0,
                    "missing_values": 0,
                    "invalid_values": len(batch["mapping_errors"]),
                    "outliers": 0,
                    "quarantined_records": 0,
                    "processing_latency_ms": 0.0,
                    "schema": {},
                }
                raw_scores = []
                processed_scores = []
                latest_schema = {}
                for event in sorted(batch["events"], key=lambda item: item.timestamp):
                    duplicate = config.preprocessing.deduplicate and (
                        integration_store.has_recent_event(
                            integration_id,
                            event.event_id,
                            config.preprocessing.deduplication_window,
                        )
                    )
                    processed, event_metrics = process_event(
                        event, config, state, duplicate=duplicate
                    )
                    unique = integration_store.persist_event(
                        integration_id,
                        processed,
                        deduplicate=config.preprocessing.deduplicate,
                        deduplication_window=config.preprocessing.deduplication_window,
                    )
                    metrics["duplicate_records"] += int(not unique)
                    if unique:
                        metrics["newly_ingested_records"] += 1
                        metrics["processed_records"] += 1
                        if not processed.quarantined:
                            stream_store.add_event(session_id, processed)
                    metrics["missing_values"] += event_metrics["missing_values"]
                    metrics["invalid_values"] += event_metrics["invalid_values"]
                    metrics["outliers"] += event_metrics["outliers"]
                    metrics["quarantined_records"] += event_metrics["quarantined"]
                    metrics["processing_latency_ms"] += event_metrics[
                        "processing_latency_ms"
                    ]
                    raw_scores.append(event_metrics["raw_quality"]["score"])
                    processed_scores.append(event_metrics["processed_quality"]["score"])
                    latest_schema = event_metrics["schema"]
                count = max(1, len(batch["events"]))
                metrics["processing_latency_ms"] /= count
                metrics["schema"] = latest_schema
                metrics["quality"] = {
                    "raw_score": (
                        round(sum(score for score in raw_scores if score is not None) / len(raw_scores), 2)
                        if raw_scores and any(score is not None for score in raw_scores)
                        else None
                    ),
                    "processed_score": (
                        round(sum(score for score in processed_scores if score is not None) / len(processed_scores), 2)
                        if processed_scores and any(score is not None for score in processed_scores)
                        else None
                    ),
                    "weights": {
                        "completeness": 0.35,
                        "validity": 0.25,
                        "uniqueness": 0.15,
                        "schema_consistency": 0.15,
                        "timestamp_validity": 0.10,
                    },
                }
                integration_store.record_poll_metrics(integration_id, metrics)
                if batch["mapping_errors"]:
                    integration_store.set_result(
                        integration_id,
                        f"{len(batch['mapping_errors'])} record(s) had mapping errors: "
                        f"{batch['mapping_errors'][0]['error']}"[:500],
                    )
                else:
                    integration_store.set_result(integration_id)
                self._failures[integration_id] = 0
                interval = record["interval_seconds"]
                retry_after = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                integration_store.set_result(
                    integration_id, f"{type(exc).__name__}: {exc!s}"[:500]
                )
                try:
                    record = integration_store.get_for_polling(integration_id)
                    interval = record["interval_seconds"]
                except Exception:
                    interval = 30
                failures = self._failures.get(integration_id, 0) + 1
                self._failures[integration_id] = failures
                retry_after = (
                    exc.retry_after
                    if isinstance(exc, IntegrationFetchError)
                    else None
                )
                interval = min(300, interval * (2 ** min(failures - 1, 6)))
            if retry_after is not None:
                interval = max(interval, retry_after)
            await asyncio.sleep(interval)


integration_poller = IntegrationPoller()
