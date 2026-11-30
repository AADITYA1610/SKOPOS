import asyncio
import ipaddress
import json
import math
import re
import socket
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx

from src.integration_models import IntegrationConfig, NormalizedEvent
from src.integration_store import integration_store
from src.stream_models import StreamSessionCreate
from src.stream_store import stream_store

MAX_RESPONSE_BYTES = 1_000_000
REQUEST_TIMEOUT_SECONDS = 10
MAX_EVENTS_PER_POLL = 500
_PATH_TOKEN = re.compile(r"(?:^|\.)([^.[\]]+)|\[(\d+)\]")


class IntegrationFetchError(ValueError):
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


def _event_timestamp(value):
    if isinstance(value, bool):
        raise IntegrationFetchError("Mapped timestamp must be ISO-8601 text or epoch seconds")
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise IntegrationFetchError("Mapped timestamp is invalid")
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (ValueError, OSError, OverflowError) as exc:
            raise IntegrationFetchError("Mapped timestamp is invalid") from exc
    if not isinstance(value, str):
        raise IntegrationFetchError("Mapped timestamp must be ISO-8601 text or epoch seconds")
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise IntegrationFetchError("Mapped timestamp is not valid ISO-8601") from exc
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise IntegrationFetchError("Mapped timestamp must include a timezone")
    return timestamp


def normalize_item(item, config: IntegrationConfig):
    if not isinstance(item, dict):
        raise IntegrationFetchError("Mapped collection entries must be JSON objects")

    mapping = config.mapping
    raw_event_id = resolve_path(item, mapping.event_id_path)
    raw_timestamp = resolve_path(item, mapping.timestamp_path)
    if raw_event_id is None or raw_timestamp is None:
        raise IntegrationFetchError("An event is missing its mapped ID or timestamp")

    source_id = (
        resolve_path(item, mapping.source_id_path)
        if mapping.source_id_path
        else config.name
    )
    if source_id is None:
        source_id = config.name

    measurements = {}
    for field, path in mapping.measurement_paths.items():
        value = resolve_path(item, path)
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, (int, float))
        ):
            raise IntegrationFetchError(
                f"Mapped measurement '{field}' must be numeric or null"
            )
        if value is not None and not math.isfinite(value):
            raise IntegrationFetchError(f"Mapped measurement '{field}' must be finite")
        measurements[field] = value

    attributes = {
        field: resolve_path(item, path)
        for field, path in mapping.attribute_paths.items()
    }

    try:
        return NormalizedEvent(
            event_id=str(raw_event_id),
            timestamp=_event_timestamp(raw_timestamp),
            source_id=str(source_id),
            measurements=measurements,
            attributes=attributes,
        )
    except (TypeError, ValueError) as exc:
        raise IntegrationFetchError(f"Could not normalize an event: {exc}") from exc


async def fetch_events(config: IntegrationConfig, credential: str | None = None):
    _validate_destination(config.url)
    headers = {"Accept": "application/json"}
    if config.auth.mode == "bearer":
        if not credential:
            raise IntegrationFetchError("A bearer credential is required")
        headers["Authorization"] = f"Bearer {credential}"
    elif config.auth.mode == "api_key":
        if not credential:
            raise IntegrationFetchError("An API key is required")
        headers[config.auth.header_name] = credential

    try:
        async with httpx.AsyncClient(
            timeout=REQUEST_TIMEOUT_SECONDS,
            follow_redirects=False,
        ) as client:
            async with client.stream("GET", config.url, headers=headers) as response:
                if 300 <= response.status_code < 400:
                    raise IntegrationFetchError("Integration endpoint redirects are not allowed")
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
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise IntegrationFetchError("Integration endpoint did not return valid JSON") from exc

    collection = resolve_path(payload, config.collection_path)
    if isinstance(collection, dict):
        collection = [collection]
    if not isinstance(collection, list):
        raise IntegrationFetchError("Collection path must resolve to a JSON object or array")
    if len(collection) > MAX_EVENTS_PER_POLL:
        raise IntegrationFetchError("Integration returned more than 500 events in one poll")
    return [normalize_item(item, config) for item in collection]


def _config_from_record(record):
    return IntegrationConfig(
        name=record["name"],
        url=record["url"],
        interval_seconds=record["interval_seconds"],
        collection_path=record["collection_path"],
        auth={
            "mode": record["auth"]["mode"],
            "credential": record["credential"],
            "header_name": record["auth"]["header_name"],
        },
        mapping=record["mapping"],
    )


class IntegrationPoller:
    def __init__(self):
        self._tasks = {}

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
        task = asyncio.create_task(self._run(integration_id, session_id))
        self._tasks[integration_id] = task
        return record, session_id

    async def stop(self, owner_id: int, integration_id: str):
        integration_store.get(owner_id, integration_id)
        task = self._tasks.pop(integration_id, None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        integration_store.set_enabled(integration_id, False)
        return integration_store.get(owner_id, integration_id)

    async def delete(self, owner_id: int, integration_id: str):
        integration_store.get(owner_id, integration_id)
        task = self._tasks.pop(integration_id, None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        integration_store.delete(owner_id, integration_id)

    async def shutdown(self):
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, integration_id: str, session_id: str):
        while True:
            try:
                record = integration_store.get_for_polling(integration_id)
                config = _config_from_record(record)
                events = await fetch_events(config, record["credential"])
                for event in events:
                    stream_store.add_event(session_id, event)
                integration_store.set_result(integration_id)
                interval = record["interval_seconds"]
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                integration_store.set_result(
                    integration_id, f"{type(exc).__name__}: {exc!s}"[:500]
                )
                try:
                    interval = integration_store.get_for_polling(integration_id)[
                        "interval_seconds"
                    ]
                except Exception:
                    interval = 30
            await asyncio.sleep(interval)


integration_poller = IntegrationPoller()
