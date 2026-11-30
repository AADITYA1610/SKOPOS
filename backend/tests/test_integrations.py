import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from cryptography.fernet import Fernet

from src import auth_api
from src.auth_api import UserOut, get_current_user
from src.integration_connector import (
    IntegrationFetchError,
    _validate_destination,
    fetch_events,
    normalize_item,
    resolve_path,
)
from src.integration_api import router as integration_router
from src.integration_models import IntegrationConfig
from src.integration_store import (
    CredentialEncryptionUnavailable,
    IntegrationStore,
    init_integrations_db,
)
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
        with self.assertRaises(IntegrationFetchError):
            normalize_item(
                {
                    "id": "evt",
                    "created_at": "2026-11-30T06:24:00Z",
                    "metrics": {"temperature": "hot"},
                },
                config,
            )
        with self.assertRaises(IntegrationFetchError):
            _validate_destination("http://127.0.0.1:8000/data")

    def test_authenticated_credentials_require_https(self):
        with self.assertRaisesRegex(ValueError, "require HTTPS"):
            build_config(
                url="http://api.example.test/v1",
                auth={"mode": "bearer", "credential": "token"},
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
                        "items": [{
                            "id": "a1",
                            "created_at": "2026-11-30T06:24:00Z",
                            "metrics": {"temperature": 19.2, "co2": 420},
                        }]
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
        )
        integration_id = self.store.create(1, config)

        public = self.store.get(1, integration_id)
        polling = self.store.get_for_polling(integration_id)
        with auth_api.get_db() as conn:
            stored = conn.execute(
                "SELECT encrypted_credential FROM integrations WHERE integration_id = ?",
                (integration_id,),
            ).fetchone()["encrypted_credential"]

        self.assertNotIn("credential", public["auth"])
        self.assertTrue(public["auth"]["credential_configured"])
        self.assertEqual(polling["credential"], "private-token")
        self.assertNotIn(b"private-token", stored)
        with self.assertRaises(KeyError):
            self.store.get(2, integration_id)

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
