import asyncio
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import pandas as pd
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import auth_api, mock_sensor_api
from src.auth_api import UserOut, get_current_user
from src.integration_api import router as integration_router
from src.integration_connector import (
    fetch_response,
    restore_preprocessing_state,
)
from src.integration_models import IntegrationConfig, NormalizedEvent, TimeSeriesConfig
from src.integration_store import IntegrationStore, init_integrations_db
from src.realtime_preprocessor import PreprocessingState, process_event
from src.tabular_dataset import build_dataset


class PersistentTabularTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(
            auth_api, "DB_PATH", Path(self.temp_dir.name) / "tabular.db"
        )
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
                VALUES ('tabular-owner', ?, 'now')
                """,
                (b"unused",),
            )
        self.store = IntegrationStore()
        self.config = IntegrationConfig(
            name="Deterministic sensor",
            url="https://sensor.mock/sensors/batches/0",
            interval_seconds=1800,
            collection_path="items",
            auth={"mode": "none"},
            mapping={
                "event_id_path": "id",
                "timestamp_path": "timestamp",
                "source_id_path": "sensor_id",
                "measurement_paths": {
                    "temperature": "temperature",
                    "humidity": "humidity",
                },
                "attribute_paths": {"battery_voltage": "battery_voltage"},
            },
            preprocessing={
                "enabled": True,
                "rolling_window_size": 4,
                "fields": {
                    "temperature": {
                        "value_type": "numeric",
                        "missing_strategy": "rolling_mean",
                        "outlier_method": "range",
                        "minimum": -50,
                        "maximum": 60,
                        "outlier_action": "flag",
                        "invalid_action": "flag",
                    }
                },
            },
            time_series={
                "frequency_seconds": 1800,
                "aggregation": "mean",
                "interpolation": "forward_fill",
                "interpolation_limit": 2,
            },
        )
        self.integration_id = self.store.create(1, self.config)

    def tearDown(self):
        self.env_patch.stop()
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def _ingest(self, events, state):
        counts = {"new": 0, "duplicates": 0}
        for event in sorted(events, key=lambda item: item.timestamp):
            duplicate = self.store.has_recent_event(
                self.integration_id, event.event_id, 4
            )
            processed, _ = process_event(
                event, self.config, state, duplicate=duplicate
            )
            unique = self.store.persist_event(
                self.integration_id,
                processed,
                deduplicate=True,
                deduplication_window=4,
            )
            counts["new"] += int(unique)
            counts["duplicates"] += int(not unique)
        return counts

    def test_generic_columnar_api_arrays_expand_into_time_ordered_records(self):
        config = IntegrationConfig(
            name="Columnar fixture",
            url="https://api.example.test/forecast",
            collection_format="columnar",
            collection_path="hourly",
            source_timezone="UTC",
            auth={"mode": "none"},
            mapping={
                "event_id_path": "time",
                "timestamp_path": "time",
                "measurement_paths": {"pm25": "pm2_5"},
                "attribute_paths": {},
            },
        )
        transport = httpx.MockTransport(
            lambda _request: httpx.Response(
                200,
                json={
                    "hourly": {
                        "time": ["2026-01-01T00:00", "2026-01-01T01:00"],
                        "pm2_5": [12.4, 13.1],
                    }
                },
            )
        )
        with patch("src.integration_connector._validate_destination"):
            batch = asyncio.run(
                fetch_response(config, transport=transport)
            )
        self.assertEqual(batch["fetched_count"], 2)
        self.assertEqual(
            [event.measurements["pm25"] for event in batch["events"]],
            [12.4, 13.1],
        )
        self.assertEqual(
            [event.timestamp.hour for event in batch["events"]], [0, 1]
        )

    def test_mock_api_repeated_batches_persist_and_restore_rolling_context(self):
        async def fetch(sequence):
            config = self.config.model_copy(
                update={
                    "url": (
                        "https://sensor.mock/sensors/batches/"
                        f"{sequence}"
                    )
                }
            )
            transport = httpx.ASGITransport(app=mock_sensor_api.app)
            with patch("src.integration_connector._validate_destination"):
                return await fetch_response(config, transport=transport)

        state = PreprocessingState()
        first = asyncio.run(fetch(0))
        self.assertEqual(first["fetched_count"], 3)
        first_counts = self._ingest(first["events"], state)
        self.assertEqual(first_counts, {"new": 2, "duplicates": 1})

        second = asyncio.run(fetch(1))
        second_counts = self._ingest(second["events"], state)
        self.assertEqual(second_counts, {"new": 3, "duplicates": 1})

        third = asyncio.run(fetch(2))
        third_counts = self._ingest(third["events"], state)
        self.assertEqual(third_counts, {"new": 10, "duplicates": 0})

        repeated = asyncio.run(fetch(0))
        repeated_counts = self._ingest(repeated["events"], state)
        self.assertEqual(repeated_counts, {"new": 0, "duplicates": 3})

        self.assertEqual(
            self.store.count_dataset_observations(1, self.integration_id), 15
        )
        # Reinitializing the database layer simulates a backend process restart.
        init_integrations_db()
        record = self.store.get_for_polling(self.integration_id)
        restored = restore_preprocessing_state(
            record,
            self.store.get_polling_history(self.integration_id, limit=40),
        )
        restored_values = list(
            restored.numeric_history[("sensor-a", "temperature")]
        )
        self.assertEqual(restored_values[-2:], [43.0, 44.0])

        missing_after_restart = NormalizedEvent(
            event_id="after-restart",
            timestamp="2026-01-01T08:00:00Z",
            source_id="sensor-a",
            measurements={"temperature": None},
        )
        processed, _ = process_event(
            missing_after_restart, self.config, restored
        )
        self.assertEqual(
            processed.processed_measurements["temperature"], 42.5
        )

    def test_time_order_gap_detection_causal_resampling_and_schema_drift(self):
        state = PreprocessingState()
        for sequence in range(3):
            config = self.config.model_copy(
                update={
                    "url": f"https://sensor.mock/sensors/batches/{sequence}"
                }
            )
            transport = httpx.ASGITransport(app=mock_sensor_api.app)
            with patch("src.integration_connector._validate_destination"):
                batch = asyncio.run(
                    fetch_response(config, transport=transport)
                )
            self._ingest(batch["events"], state)

        observations = self.store.get_dataset_observations(
            1, self.integration_id
        )
        dataset = build_dataset(
            observations,
            TimeSeriesConfig(
                frequency_seconds=1800,
                interpolation="forward_fill",
                interpolation_limit=2,
            ),
            limit=100,
            window_size=2,
            numeric_fields=["temperature"],
        )
        timestamps = [row["timestamp"] for row in dataset["processed_records"]]
        self.assertEqual(timestamps, sorted(timestamps))
        self.assertEqual(dataset["time_series"]["missing_interval_count"], 1)
        self.assertTrue(
            any(
                item["type"] == "new_field"
                and item["field"] == "battery_voltage"
                for item in dataset["schema_changes"]
            )
        )
        self.assertTrue(
            any(
                item["field"] == "temperature"
                for item in dataset["distribution_changes"]
            )
        )

        # The first empty half-hour uses the prior value (20), not the later 44.
        subset = [
            row for row in observations
            if row["event_id"] in {"sensor-a-001", "sensor-a-015"}
        ]
        causal = build_dataset(
            subset,
            TimeSeriesConfig(
                frequency_seconds=1800,
                interpolation="forward_fill",
                interpolation_limit=2,
            ),
            numeric_fields=["temperature"],
        )["resampled_records"]
        first_gap = next(
            row for row in causal
            if row["timestamp"] == "2026-01-01T00:30:00+00:00"
        )
        self.assertEqual(first_gap["temperature"], 20.0)

    def test_protected_dataset_exports_reuse_static_eda_and_model_evaluation(self):
        state = PreprocessingState()
        for sequence in range(3):
            config = self.config.model_copy(
                update={
                    "url": f"https://sensor.mock/sensors/batches/{sequence}"
                }
            )
            transport = httpx.ASGITransport(app=mock_sensor_api.app)
            with patch("src.integration_connector._validate_destination"):
                batch = asyncio.run(
                    fetch_response(config, transport=transport)
                )
            self._ingest(batch["events"], state)

        app = FastAPI()
        app.include_router(integration_router)
        app.dependency_overrides[get_current_user] = lambda: UserOut(
            id=1, username="tabular-owner"
        )
        with TestClient(app) as client:
            unauthenticated = FastAPI()
            unauthenticated.include_router(integration_router)
            with TestClient(unauthenticated) as guest:
                self.assertEqual(
                    guest.get(
                        f"/integrations/{self.integration_id}/dataset"
                    ).status_code,
                    401,
                )
            dataset = client.get(
                f"/integrations/{self.integration_id}/dataset?limit=20"
            )
            self.assertEqual(dataset.status_code, 200)
            self.assertEqual(dataset.json()["total_records"], 15)
            self.assertEqual(len(dataset.json()["raw_records"]), 15)

            csv_response = client.get(
                f"/integrations/{self.integration_id}/export?format=csv&view=processed"
            )
            self.assertEqual(csv_response.status_code, 200)
            frame = pd.read_csv(io.BytesIO(csv_response.content))
            self.assertEqual(len(frame), 15)
            self.assertIn("raw_payload", frame.columns)

            parquet_response = client.get(
                f"/integrations/{self.integration_id}/export?format=parquet&view=processed"
            )
            self.assertEqual(parquet_response.status_code, 200)
            self.assertEqual(
                len(pd.read_parquet(io.BytesIO(parquet_response.content))), 15
            )

            from src.eda_engine import run_eda
            from src.model_evaluator import evaluate_model
            from src.preprocessing_executor import apply_preprocessing_plan
            from src.preprocessing_planner import generate_preprocessing_plan

            eda = run_eda(frame, "humidity")
            plan = generate_preprocessing_plan(
                eda, "regression", "linear_model", frame
            )
            cleaned = apply_preprocessing_plan(frame, plan, target_col="humidity")
            evaluation = evaluate_model(
                cleaned, "humidity", "regression", "linear_model"
            )
            self.assertEqual(eda["n_rows"], 15)
            self.assertIsNotNone(evaluation)


if __name__ == "__main__":
    unittest.main()
