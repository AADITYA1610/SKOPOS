import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from cryptography.fernet import Fernet

from src import auth_api
from src.auth_api import UserOut, activity_router, auth_router, get_current_user
from src.integration_connector import (
    IntegrationFetchError,
    _validate_destination,
    fetch_events,
    fetch_response,
    normalize_item,
    resolve_path,
)
from src.integration_api import router as integration_router
from src.integration_models import IntegrationConfig, NormalizedEvent
from src.realtime_preprocessor import PreprocessingState, process_event
from src.integration_store import (
    CredentialEncryptionUnavailable,
    IntegrationStore,
    init_integrations_db,
)
from src.stream_api import router as stream_router
from src.stream_quality import summarize_window


def build_config(**overrides):
    values = {
        "name": "Example source",
        "url": "https://api.example.test/v1/events",
        "interval_seconds": 30,
        "collection_path": "data.items",
        "auth": {"mode": "none"},
        "mapping": {
            "event_id_path": "id",
            "timestamp_path": "created_at",
            "source_id_path": "device.id",
            "measurement_paths": {
                "temperature": "metrics.temperature",
                "co2": "metrics.co2",
            },
            "attribute_paths": {"location": "site"},
        },
    }
    values.update(overrides)
    return IntegrationConfig(**values)


class JsonMappingTests(unittest.TestCase):
    def test_resolves_nested_fields_and_array_indexes(self):
        payload = {"events": [{"values": [{"amount": 12}]}]}
        self.assertEqual(resolve_path(payload, "events[0].values.0.amount"), 12)
        self.assertEqual(resolve_path(payload, "$.events.0.values.0.amount"), 12)

    def test_normalizes_source_specific_shapes_into_generic_event(self):
        config = build_config()
        item = {
            "id": "evt-17",
            "created_at": "2026-11-30T06:24:00Z",
            "device": {"id": "device-2"},
            "metrics": {"temperature": 21.5, "co2": None},
            "site": "north",
        }

        event = normalize_item(item, config)

        self.assertEqual(event.event_id, "evt-17")
        self.assertEqual(event.source_id, "device-2")
        self.assertEqual(event.measurements, {"temperature": 21.5, "co2": None})
        self.assertEqual(event.attributes, {"location": "north"})
        self.assertIsNotNone(event.timestamp.utcoffset())

    def test_supports_different_api_field_layouts(self):
        first = normalize_item(
            {"id": 1, "created_at": "2026-11-30T06:24:00Z", "metrics": {"temperature": 20}},
            build_config(
                name="Weather",
                mapping={
                    "event_id_path": "id",
                    "timestamp_path": "created_at",
                    "measurement_paths": {"temperature": "metrics.temperature"},
                },
            ),
        )
        second = normalize_item(
            {"uuid": "b-2", "time": 1796020000, "reading": {"score": 0.75}},
            build_config(
                name="Scores",
                mapping={
                    "event_id_path": "uuid",
                    "timestamp_path": "time",
                    "measurement_paths": {"score": "reading.score"},
                },
            ),
        )

        self.assertEqual(first.measurements, {"temperature": 20})
        self.assertEqual(second.measurements, {"score": 0.75})
        self.assertEqual(first.source_id, "Weather")
        self.assertEqual(second.source_id, "Scores")

    def test_rejects_non_numeric_measurement_and_private_destination(self):
        config = build_config()
        event = normalize_item(
            {
                "id": "evt",
                "created_at": "2026-11-30T06:24:00Z",
                "metrics": {"temperature": "hot"},
            },
            config,
        )
        self.assertEqual(event.measurements["temperature"], "hot")
        with self.assertRaises(IntegrationFetchError):
            _validate_destination("http://127.0.0.1:8000/data")

    def test_normalizes_timestamp_variants_and_explicit_ingestion_time(self):
        naive_config = build_config(
            source_timezone="America/Denver",
            mapping={
                "event_id_path": "id",
                "timestamp_path": "created_at",
                "measurement_paths": {},
                "attribute_paths": {},
            },
        )
        naive = normalize_item(
            {"id": "naive", "created_at": "2025-01-01T12:00:00"},
            naive_config,
        )
        seconds = normalize_item(
            {"id": "seconds", "created_at": 1735732800},
            naive_config,
        )
        milliseconds = normalize_item(
            {"id": "millis", "created_at": 1735732800000},
            naive_config,
        )
        self.assertEqual(naive.timestamp.isoformat(), "2025-01-01T19:00:00+00:00")
        self.assertEqual(seconds.timestamp, milliseconds.timestamp)
        self.assertEqual(seconds.source_timestamp, 1735732800)

        ingestion_config = build_config(
            mapping={
                "event_id_path": "id",
                "event_id_strategy": "source",
                "timestamp_strategy": "ingestion",
                "measurement_paths": {},
                "attribute_paths": {},
            },
        )
        ingested = normalize_item({"id": "post-1"}, ingestion_config)
        self.assertEqual(ingested.timestamp_origin, "ingestion")
        self.assertIsNone(ingested.source_timestamp)
        self.assertEqual(ingested.timestamp, ingested.ingested_at)

    def test_supports_nested_weather_and_timestamp_free_post_shapes(self):
        weather_payload = {
            "timezone": "GMT",
            "current": {
                "time": "2025-01-01T12:00",
                "temperature_2m": 8.5,
                "relative_humidity_2m": 61,
            },
        }
        weather_config = build_config(
            collection_path="current",
            timezone_path="timezone",
            mapping={
                "event_id_strategy": "content_hash",
                "timestamp_path": "time",
                "measurement_paths": {"temperature": "temperature_2m"},
                "attribute_paths": {"humidity": "relative_humidity_2m"},
            },
        )
        weather = normalize_item(
            weather_payload["current"], weather_config, root=weather_payload
        )
        self.assertEqual(weather.timestamp.isoformat(), "2025-01-01T12:00:00+00:00")
        self.assertEqual(weather.measurements, {"temperature": 8.5})

        posts_config = build_config(
            collection_path="",
            mapping={
                "event_id_path": "id",
                "timestamp_strategy": "ingestion",
                "attribute_paths": {"title": "title", "body": "body"},
                "measurement_paths": {},
            },
        )
        post = normalize_item(
            {"id": 1, "title": "Example", "body": "Post body"},
            posts_config,
        )
        self.assertEqual(post.timestamp_origin, "ingestion")
        self.assertEqual(post.source_timestamp, None)
        self.assertEqual(post.attributes["title"], "Example")

    def test_rejects_ambiguous_naive_source_timestamp(self):
        config = build_config(
            mapping={
                "event_id_path": "id",
                "timestamp_path": "created_at",
                "measurement_paths": {},
                "attribute_paths": {},
            }
        )
        with self.assertRaisesRegex(
            IntegrationFetchError, "explicit source timezone"
        ):
            normalize_item(
                {"id": "naive", "created_at": "2025-01-01T12:00:00"},
                config,
            )

    def test_rejects_dst_ambiguous_or_nonexistent_naive_timestamps(self):
        config = build_config(
            source_timezone="America/New_York",
            mapping={
                "event_id_path": "id",
                "timestamp_path": "created_at",
                "measurement_paths": {},
                "attribute_paths": {},
            },
        )
        with self.assertRaisesRegex(IntegrationFetchError, "Ambiguous"):
            normalize_item(
                {"id": "ambiguous", "created_at": "2024-11-03T01:30:00"},
                config,
            )
        with self.assertRaisesRegex(IntegrationFetchError, "nonexistent"):
            normalize_item(
                {"id": "nonexistent", "created_at": "2024-03-10T02:30:00"},
                config,
            )


class RealtimePreprocessingTests(unittest.TestCase):
    def test_numeric_imputation_requires_a_finite_numeric_constant(self):
        with self.assertRaisesRegex(ValueError, "finite number"):
            build_config(
                preprocessing={
                    "enabled": True,
                    "fields": {
                        "temperature": {
                            "value_type": "numeric",
                            "missing_strategy": "constant",
                            "constant": "unknown",
                        }
                    },
                }
            )

    def test_invalid_numeric_field_is_retained_and_reported(self):
        config = build_config(
            preprocessing={
                "enabled": True,
                "fields": {
                    "temperature": {
                        "value_type": "numeric",
                        "invalid_action": "quarantine",
                    }
                },
            }
        )
        event = normalize_item(
            {
                "id": "bad-reading",
                "created_at": "2025-01-01T00:00:00Z",
                "metrics": {"temperature": "not-a-number", "co2": 1},
            },
            config,
        )

        processed, metrics = process_event(
            event, config, PreprocessingState()
        )

        self.assertEqual(processed.measurements["temperature"], "not-a-number")
        self.assertEqual(processed.processed_measurements["temperature"], "not-a-number")
        self.assertEqual(metrics["invalid_values"], 1)
        self.assertEqual(metrics["quarantined"], 1)
        self.assertTrue(processed.quarantined)
        self.assertEqual(processed.quality["issues"][0]["type"], "invalid_numeric")

    def test_numeric_conversion_improves_processed_validity_with_audit(self):
        config = build_config(
            preprocessing={
                "enabled": True,
                "fields": {"temperature": {"value_type": "numeric"}},
            }
        )
        event = normalize_item(
            {
                "id": "numeric-string",
                "created_at": "2025-01-01T00:00:00Z",
                "metrics": {"temperature": "21.5", "co2": 1},
            },
            config,
        )

        processed, _ = process_event(event, config, PreprocessingState())

        self.assertEqual(processed.processed_measurements["temperature"], 21.5)
        self.assertFalse(processed.quality["raw_valid"])
        self.assertTrue(processed.quality["processed_valid"])
        self.assertEqual(
            processed.transformations[0]["operation"], "numeric_conversion"
        )

    def test_configured_missing_imputation_records_reason_and_keeps_raw_value(self):
        config = build_config(
            preprocessing={
                "enabled": True,
                "fields": {
                    "temperature": {
                        "value_type": "numeric",
                        "missing_strategy": "constant",
                        "constant": 0,
                    }
                },
            }
        )
        event = normalize_item(
            {
                "id": "missing-reading",
                "created_at": "2025-01-01T00:00:00Z",
                "metrics": {"temperature": None, "co2": 1},
            },
            config,
        )

        processed, _ = process_event(event, config, PreprocessingState())

        self.assertIsNone(processed.measurements["temperature"])
        self.assertEqual(processed.processed_measurements["temperature"], 0)
        self.assertEqual(processed.transformations[0]["operation"], "constant")

    def test_detects_nested_source_schema_type_changes(self):
        config = build_config()
        state = PreprocessingState()
        first = normalize_item(
            {
                "id": "one",
                "created_at": "2025-01-01T00:00:00Z",
                "metrics": {"temperature": 20, "co2": 1},
                "metadata": {"source": "fixture"},
            },
            config,
        )
        second = normalize_item(
            {
                "id": "two",
                "created_at": "2025-01-01T00:01:00Z",
                "metrics": {"temperature": 20, "co2": 1},
                "metadata": {"source": {"name": "fixture"}},
            },
            config,
        )
        process_event(first, config, state)
        changed, metrics = process_event(second, config, state)

        self.assertIn(
            {
                "type": "type_change",
                "section": "source",
                "field": "metadata.source",
                "from": "string",
                "to": "object",
            },
            metrics["schema_changes"],
        )
        self.assertEqual(changed.quality["schema_changes"], metrics["schema_changes"])

    def test_outlier_quarantine_is_explicit_and_preserves_input(self):
        config = build_config(
            preprocessing={
                "enabled": True,
                "fields": {
                    "temperature": {
                        "value_type": "numeric",
                        "minimum": -10,
                        "maximum": 50,
                        "outlier_method": "range",
                        "outlier_action": "quarantine",
                    }
                },
            }
        )
        event = normalize_item(
            {
                "id": "hot",
                "created_at": "2025-01-01T00:00:00Z",
                "metrics": {"temperature": 100, "co2": 1},
            },
            config,
        )

        processed, metrics = process_event(event, config, PreprocessingState())

        self.assertTrue(processed.quarantined)
        self.assertEqual(processed.measurements["temperature"], 100)
        self.assertEqual(processed.processed_measurements["temperature"], 100)
        self.assertEqual(metrics["quarantined"], 1)

    def test_authenticated_credentials_require_https(self):
        with self.assertRaisesRegex(ValueError, "require HTTPS"):
            build_config(
                url="http://api.example.test/v1",
                auth={"mode": "bearer", "credential": "token"},
            )
        with self.assertRaisesRegex(ValueError, "credentials"):
            build_config(
                url="https://api.example.test/v1?client_secret=private-value"
            )


class FetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetches_json_with_auth_and_maps_collection(self):
        requests = []

        class FakeResponse:
            status_code = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def aiter_bytes(self):
                yield json.dumps({
                    "data": {
                        "items": [[{
                            "id": "a1",
                            "created_at": "2026-11-30T06:24:00Z",
                            "metrics": {"temperature": 19.2, "co2": 420},
                        }]]
                    }
                }).encode()

        class FakeClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            def stream(self, method, url, headers):
                requests.append((method, url, headers))
                return FakeResponse()

        config = build_config(
            auth={"mode": "bearer", "credential": "test-token"},
        )
        with patch("src.integration_connector._validate_destination"), patch(
            "src.integration_connector.httpx.AsyncClient", FakeClient
        ):
            events = await fetch_events(config, "test-token")

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].measurements["temperature"], 19.2)
        self.assertEqual(requests[0][0], "GET")
        self.assertEqual(requests[0][2]["Authorization"], "Bearer test-token")

    async def test_post_request_configuration_and_api_key_query_auth(self):
        requests = []

        class FakeResponse:
            status_code = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def aiter_bytes(self):
                yield b'{"data":{"items":[]},"message":"echo private-key"}'

        class FakeClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            def stream(self, method, url, **kwargs):
                requests.append((method, url, kwargs))
                return FakeResponse()

        config = build_config(
            method="POST",
            request_headers={"X-Client": "fixture"},
            query_params={"page": "2"},
            request_body={"filter": "recent"},
            auth={
                "mode": "api_key",
                "credential": "private-key",
                "key_location": "query",
                "key_name": "access_key",
            },
        )
        with patch("src.integration_connector._validate_destination"), patch(
            "src.integration_connector.httpx.AsyncClient", FakeClient
        ):
            batch = await fetch_response(config, "private-key")

        self.assertEqual(batch["fetched_count"], 0)
        self.assertEqual(requests[0][0], "POST")
        self.assertEqual(requests[0][2]["params"], {
            "page": "2",
            "access_key": "private-key",
        })
        self.assertEqual(requests[0][2]["json"], {"filter": "recent"})
        self.assertEqual(requests[0][2]["headers"]["X-Client"], "fixture")
        self.assertNotIn("private-key", json.dumps(batch["raw_response"]))

    async def test_rejects_redirects(self):
        class FakeResponse:
            status_code = 302

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

        class FakeClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            def stream(self, *_args, **_kwargs):
                return FakeResponse()

        with patch("src.integration_connector._validate_destination"), patch(
            "src.integration_connector.httpx.AsyncClient", FakeClient
        ):
            with self.assertRaisesRegex(IntegrationFetchError, "redirects"):
                await fetch_events(build_config())

    async def test_rate_limit_preserves_bounded_retry_delay(self):
        class FakeResponse:
            status_code = 429
            headers = {"Retry-After": "7"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

        class FakeClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            def stream(self, *_args, **_kwargs):
                return FakeResponse()

        with patch("src.integration_connector._validate_destination"), patch(
            "src.integration_connector.httpx.AsyncClient", FakeClient
        ):
            with self.assertRaises(IntegrationFetchError) as raised:
                await fetch_response(build_config())

        self.assertEqual(raised.exception.retry_after, 7)


class GenericQualityTests(unittest.TestCase):
    def test_generic_quality_handles_missing_fields_and_duplicates(self):
        readings = [
            {
                "event_id": "e1",
                "source_id": "sensor-a",
                "received_at": "now-1",
                "measurements": {"temperature": 10.0, "pressure": None},
            },
            {
                "event_id": "e1",
                "source_id": "sensor-a",
                "received_at": "now-2",
                "measurements": {"temperature": 11.0},
            },
        ]

        result = summarize_window(readings)

        self.assertEqual(result["missing_counts"], {"pressure": 2, "temperature": 0})
        self.assertEqual(result["duplicate_extra_records"], 1)
        self.assertEqual(result["completeness_percentage"], 50.0)
        self.assertEqual(result["out_of_range_counts"], {})

    def test_empty_api_session_does_not_apply_sensor_rules(self):
        result = summarize_window([], generic=True)
        self.assertEqual(result["missing_counts"], {})
        self.assertEqual(result["demo_ranges"], {})

    def test_sensor_quality_rules_remain_unchanged(self):
        result = summarize_window([{
            "event_id": "sensor-event",
            "sensor_id": "sensor-a",
            "temperature": 85,
            "humidity": None,
            "received_at": "now",
        }])
        self.assertEqual(result["missing_counts"]["humidity"], 1)
        self.assertEqual(result["out_of_range_counts"]["temperature"], 1)


class IntegrationPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "integrations.db"
        self.db_patch = patch.object(auth_api, "DB_PATH", self.db_path)
        self.db_patch.start()
        self.env_patch = patch.dict(
            os.environ,
            {"SKOPOS_INTEGRATION_ENCRYPTION_KEY": Fernet.generate_key().decode()},
        )
        self.env_patch.start()
        auth_api.init_auth_db()
        init_integrations_db()
        with auth_api.get_db() as conn:
            conn.execute(
                """
                INSERT INTO users (username, password_hash, created_at)
                VALUES ('owner@example.test', ?, 'now')
                """,
                (b"not-used",),
            )
        self.store = IntegrationStore()

    def tearDown(self):
        self.env_patch.stop()
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_credentials_are_encrypted_and_redacted_per_owner(self):
        config = build_config(
            auth={"mode": "bearer", "credential": "private-token"},
            request_headers={"X-Private": "private-header"},
            query_params={"key": "private-query"},
            request_body={"secret": "private-body"},
        )
        integration_id = self.store.create(1, config)

        public = self.store.get(1, integration_id)
        polling = self.store.get_for_polling(integration_id)
        with auth_api.get_db() as conn:
            stored = conn.execute(
                "SELECT encrypted_credential, encrypted_request FROM integrations WHERE integration_id = ?",
                (integration_id,),
            ).fetchone()

        self.assertNotIn("credential", public["auth"])
        self.assertTrue(public["auth"]["credential_configured"])
        self.assertEqual(polling["credential"], "private-token")
        self.assertNotIn(b"private-token", stored["encrypted_credential"])
        self.assertNotIn(b"private-header", stored["encrypted_request"])
        self.assertNotIn(b"private-query", stored["encrypted_request"])
        self.assertNotIn(b"private-body", stored["encrypted_request"])
        self.assertEqual(polling["request_headers"]["X-Private"], "private-header")
        self.assertEqual(polling["query_params"]["key"], "private-query")
        self.assertNotIn("private-header", json.dumps(public))
        with self.assertRaises(KeyError):
            self.store.get(2, integration_id)

    def test_event_audit_marks_duplicates_and_preserves_both_value_sets(self):
        integration_id = self.store.create(1, build_config())
        event = NormalizedEvent(
            event_id="same-event",
            timestamp="2025-01-01T00:00:00Z",
            source_id="fixture",
            measurements={"value": 1},
            processed_measurements={"value": 2},
            raw_event={"value": 1},
            transformations=[{"operation": "fixture"}],
        )

        self.assertTrue(
            self.store.persist_event(
                integration_id,
                event,
                deduplicate=True,
                deduplication_window=10,
            )
        )
        self.assertFalse(
            self.store.persist_event(
                integration_id,
                event,
                deduplicate=True,
                deduplication_window=10,
            )
        )
        records = self.store.get_event_history(1, integration_id, 10)
        self.assertEqual([record["duplicate"] for record in records], [True, False])
        self.assertEqual(records[0]["raw_event"], {"value": 1})
        self.assertEqual(
            records[0]["processed_event"]["measurements"], {"value": 2}
        )

    def test_persists_an_explicit_empty_json_request_body(self):
        integration_id = self.store.create(
            1,
            build_config(method="POST", request_body={}),
        )

        self.assertEqual(
            self.store.get_for_polling(integration_id)["request_body"], {}
        )

    def test_authenticated_integrations_require_encryption_key(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SKOPOS_INTEGRATION_ENCRYPTION_KEY", None)
            with self.assertRaises(CredentialEncryptionUnavailable):
                self.store.create(
                    1,
                    build_config(auth={"mode": "bearer", "credential": "secret"}),
                )

    def test_api_persists_integrations_and_enforces_owner_scope(self):
        app = FastAPI()
        app.include_router(integration_router)
        app.dependency_overrides[get_current_user] = lambda: UserOut(
            id=1, username="owner@example.test"
        )

        with TestClient(app) as client:
            response = client.post(
                "/integrations",
                json=build_config().model_dump(mode="json"),
            )
            self.assertEqual(response.status_code, 201)
            integration = response.json()
            self.assertEqual(integration["name"], "Example source")
            self.assertNotIn("credential", integration["auth"])
            self.assertEqual(client.get("/integrations").json()[0]["integration_id"],
                             integration["integration_id"])
            self.assertEqual(
                client.get(
                    f"/integrations/{integration['integration_id']}/events"
                ).status_code,
                200,
            )

            app.dependency_overrides[get_current_user] = lambda: UserOut(
                id=2, username="other@example.test"
            )
            self.assertEqual(client.get("/integrations").json(), [])
            self.assertEqual(
                client.delete(
                    f"/integrations/{integration['integration_id']}"
                ).status_code,
                404,
            )
            self.assertEqual(
                client.get(
                    f"/integrations/{integration['integration_id']}/events"
                ).status_code,
                404,
            )


class IntegrationAuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(
            auth_api, "DB_PATH", Path(self.temp_dir.name) / "auth.db"
        )
        self.db_patch.start()
        self.env_patch = patch.dict(
            os.environ,
            {"SKOPOS_INTEGRATION_ENCRYPTION_KEY": Fernet.generate_key().decode()},
        )
        self.env_patch.start()
        auth_api.init_auth_db()
        init_integrations_db()

        self.app = FastAPI()
        self.app.include_router(auth_router)
        self.app.include_router(activity_router)
        self.app.include_router(integration_router)
        self.app.include_router(stream_router)
        self.client_context = TestClient(self.app)
        self.client = self.client_context.__enter__()

    def tearDown(self):
        self.client_context.__exit__(None, None, None)
        self.env_patch.stop()
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_integration_routes_reject_missing_invalid_and_expired_tokens(self):
        config = build_config().model_dump(mode="json")
        self.assertEqual(self.client.get("/integrations").status_code, 401)
        self.assertEqual(
            self.client.post("/integrations", json=config).status_code, 401
        )
        self.assertEqual(
            self.client.post("/integrations/test", json=config).status_code, 401
        )

        invalid_headers = {"Authorization": "Bearer not-a-jwt"}
        self.assertEqual(
            self.client.get("/integrations", headers=invalid_headers).status_code,
            401,
        )

        with patch.object(auth_api, "ACCESS_TOKEN_EXPIRE_DAYS", -1):
            expired_token = auth_api.create_access_token(1, "owner@example.test")
        expired_headers = {"Authorization": f"Bearer {expired_token}"}
        self.assertEqual(
            self.client.get("/integrations", headers=expired_headers).status_code,
            401,
        )

    def test_login_restores_protected_integration_test_save_and_poll_workflow(self):
        registration = self.client.post(
            "/auth/register",
            json={"username": "owner", "password": "valid-password-123"},
        )
        self.assertEqual(registration.status_code, 200)

        login = self.client.post(
            "/auth/login",
            json={"email": "owner", "password": "valid-password-123"},
        )
        self.assertEqual(login.status_code, 200)
        token = login.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        me = self.client.get("/auth/me", headers=headers)
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["username"], "owner")
        self.assertEqual(self.client.get("/integrations", headers=headers).json(), [])

        event = NormalizedEvent(
            event_id="github-event-1",
            timestamp="2026-11-30T06:24:00Z",
            source_id="123",
            attributes={
                "event_type": "PushEvent",
                "actor": "octocat",
                "repository": "octocat/hello-world",
            },
        )
        config = {
            "name": "GitHub Public Events",
            "url": "https://api.github.com/events?per_page=5",
            "interval_seconds": 5,
            "collection_path": "",
            "auth": {"mode": "none"},
            "mapping": {
                "event_id_path": "id",
                "timestamp_path": "created_at",
                "source_id_path": "repo.id",
                "measurement_paths": {},
                "attribute_paths": {
                    "event_type": "type",
                    "actor": "actor.login",
                    "repository": "repo.name",
                },
            },
        }
        response_batch = {
            "fetched_count": 1,
            "events": [event],
            "mapping_errors": [],
            "raw_response": [],
            "extracted_records": [],
        }
        with patch(
            "src.integration_api.fetch_response",
            new=AsyncMock(return_value=response_batch),
        ):
            tested = self.client.post(
                "/integrations/test", json=config, headers=headers
            )
        self.assertEqual(tested.status_code, 200)
        self.assertEqual(tested.json()["event_count"], 1)
        self.assertEqual(
            tested.json()["sample_events"][0]["attributes"]["actor"], "octocat"
        )

        saved = self.client.post("/integrations", json=config, headers=headers)
        self.assertEqual(saved.status_code, 201)
        integration = saved.json()
        self.assertEqual(integration["name"], "GitHub Public Events")
        self.assertEqual(
            self.client.get("/integrations", headers=headers).json()[0][
                "integration_id"
            ],
            integration["integration_id"],
        )

        with patch(
            "src.integration_connector.fetch_response",
            new=AsyncMock(return_value=response_batch),
        ):
            started = self.client.post(
                f"/integrations/{integration['integration_id']}/start",
                headers=headers,
            )
            self.assertEqual(started.status_code, 200)
            session_id = started.json()["stream_session_id"]
            for _ in range(10):
                session = self.client.get(
                    f"/streams/sessions/{session_id}", headers=headers
                ).json()
                if session["readings"]:
                    break
                time.sleep(0.02)
            self.assertEqual(session["total_received"], 1)
            self.assertEqual(
                session["readings"][0]["attributes"]["repository"],
                "octocat/hello-world",
            )
            audit = self.client.get(
                f"/integrations/{integration['integration_id']}/events",
                headers=headers,
            )
            self.assertEqual(audit.status_code, 200)
            self.assertEqual(len(audit.json()["events"]), 1)
            self.assertEqual(
                audit.json()["events"][0]["normalized_event"]["event_id"],
                "github-event-1",
            )
            self.assertEqual(
                self.client.get(
                    f"/integrations/{integration['integration_id']}/events"
                ).status_code,
                401,
            )
            stopped = self.client.post(
                f"/integrations/{integration['integration_id']}/stop",
                headers=headers,
            )
        self.assertEqual(stopped.status_code, 200)
        self.assertFalse(stopped.json()["enabled"])
        self.assertEqual(
            self.client.post(
                f"/integrations/{integration['integration_id']}/start"
            ).status_code,
            401,
        )

    def test_multiple_pollers_isolate_failures_and_apply_per_source_rules(self):
        registration = self.client.post(
            "/auth/register",
            json={"username": "owner", "password": "valid-password-123"},
        )
        headers = {
            "Authorization": f"Bearer {registration.json()['access_token']}"
        }
        event = NormalizedEvent(
            event_id="dirty-1",
            timestamp="2025-01-01T00:00:00Z",
            source_id="fixture",
            measurements={"temperature": None},
            raw_event={"temperature": None},
        )
        healthy_batch = {
            "fetched_count": 1,
            "events": [event],
            "mapping_errors": [],
            "raw_response": [],
            "extracted_records": [],
        }

        def make_config(name, *, preprocess):
            return build_config(
                name=name,
                preprocessing={
                    "enabled": preprocess,
                    "fields": {
                        "temperature": {
                            "value_type": "numeric",
                            "missing_strategy": "constant",
                            "constant": 18,
                        }
                    },
                },
                mapping={
                    "event_id_path": "id",
                    "timestamp_path": "created_at",
                    "measurement_paths": {"temperature": "temperature"},
                    "attribute_paths": {},
                },
            ).model_dump(mode="json")

        healthy = self.client.post(
            "/integrations",
            json=make_config("Healthy source", preprocess=True),
            headers=headers,
        ).json()
        failing = self.client.post(
            "/integrations",
            json=make_config("Failing source", preprocess=False),
            headers=headers,
        ).json()

        async def fetch_by_source(config, _credential):
            if config.name == "Failing source":
                raise IntegrationFetchError("fixture failure")
            return healthy_batch

        with patch(
            "src.integration_connector.fetch_response",
            new=AsyncMock(side_effect=fetch_by_source),
        ):
            first_start = self.client.post(
                f"/integrations/{healthy['integration_id']}/start",
                headers=headers,
            )
            duplicate_start = self.client.post(
                f"/integrations/{healthy['integration_id']}/start",
                headers=headers,
            )
            failing_start = self.client.post(
                f"/integrations/{failing['integration_id']}/start",
                headers=headers,
            )
            self.assertEqual(first_start.status_code, 200)
            self.assertEqual(duplicate_start.status_code, 200)
            self.assertEqual(
                first_start.json()["stream_session_id"],
                duplicate_start.json()["stream_session_id"],
            )
            self.assertEqual(failing_start.status_code, 200)

            for _ in range(25):
                healthy_audit = self.client.get(
                    f"/integrations/{healthy['integration_id']}/events",
                    headers=headers,
                ).json()
                sources = self.client.get(
                    "/integrations", headers=headers
                ).json()
                failing_current = next(
                    item for item in sources
                    if item["integration_id"] == failing["integration_id"]
                )
                if healthy_audit["events"] and failing_current["status"] == "error":
                    break
                time.sleep(0.02)

            self.assertEqual(len(healthy_audit["events"]), 1)
            self.assertEqual(
                healthy_audit["events"][0]["processed_event"]["measurements"][
                    "temperature"
                ],
                18,
            )
            self.assertGreater(
                healthy_audit["metrics"]["quality"]["processed_score"],
                healthy_audit["metrics"]["quality"]["raw_score"],
            )
            self.assertEqual(failing_current["status"], "error")
            self.client.post(
                f"/integrations/{healthy['integration_id']}/stop",
                headers=headers,
            )
            self.client.post(
                f"/integrations/{failing['integration_id']}/stop",
                headers=headers,
            )

    def test_authenticated_test_rejects_invalid_urls_and_mapping_shapes(self):
        registration = self.client.post(
            "/auth/register",
            json={"username": "owner", "password": "valid-password-123"},
        )
        headers = {"Authorization": f"Bearer {registration.json()['access_token']}"}
        config = build_config().model_dump(mode="json")

        invalid_url = {**config, "url": "file:///etc/passwd"}
        self.assertEqual(
            self.client.post(
                "/integrations/test", json=invalid_url, headers=headers
            ).status_code,
            422,
        )

        malformed_mapping = {
            **config,
            "mapping": {**config["mapping"], "attribute_paths": []},
        }
        self.assertEqual(
            self.client.post(
                "/integrations/test", json=malformed_mapping, headers=headers
            ).status_code,
            422,
        )


class AppStartupTests(unittest.TestCase):
    def test_app_starts_without_importing_analytics_or_scipy(self):
        import sys

        backend_path = str(Path(__file__).resolve().parents[1])
        sys.path.insert(0, backend_path)
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(auth_api, "DB_PATH", Path(temp_dir) / "app.db"):
                import main

                with TestClient(main.app) as client:
                    self.assertEqual(client.get("/").status_code, 200)
                    self.assertIn(
                        "/integrations",
                        client.get("/openapi.json").json()["paths"],
                    )

        self.assertNotIn("src.eda_engine", sys.modules)
        self.assertFalse(any(name == "scipy" or name.startswith("scipy.") for name in sys.modules))


if __name__ == "__main__":
    unittest.main()
