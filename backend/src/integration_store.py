import json
import os
from datetime import datetime, timezone
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken

from src.auth_api import get_db
from src.integration_models import IntegrationConfig


class CredentialEncryptionUnavailable(RuntimeError):
    pass


def init_integrations_db():
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS integrations (
                integration_id TEXT PRIMARY KEY,
                owner_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                url TEXT NOT NULL,
                interval_seconds INTEGER NOT NULL,
                collection_path TEXT NOT NULL,
                config_json TEXT NOT NULL,
                auth_mode TEXT NOT NULL,
                auth_header_name TEXT NOT NULL,
                encrypted_credential BLOB,
                encrypted_request BLOB,
                enabled INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'stopped',
                last_success TEXT,
                last_error TEXT,
                stream_session_id TEXT,
                fetched_records INTEGER NOT NULL DEFAULT 0,
                newly_ingested_records INTEGER NOT NULL DEFAULT 0,
                duplicate_records INTEGER NOT NULL DEFAULT 0,
                processed_records INTEGER NOT NULL DEFAULT 0,
                missing_values INTEGER NOT NULL DEFAULT 0,
                invalid_values INTEGER NOT NULL DEFAULT 0,
                outliers INTEGER NOT NULL DEFAULT 0,
                quarantined_records INTEGER NOT NULL DEFAULT 0,
                processing_latency_ms REAL,
                quality_json TEXT,
                schema_snapshot TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (owner_id) REFERENCES users(id)
            )
            """
        )
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(integrations)")
        }
        additions = {
            "encrypted_request": "BLOB",
            "fetched_records": "INTEGER NOT NULL DEFAULT 0",
            "newly_ingested_records": "INTEGER NOT NULL DEFAULT 0",
            "duplicate_records": "INTEGER NOT NULL DEFAULT 0",
            "processed_records": "INTEGER NOT NULL DEFAULT 0",
            "missing_values": "INTEGER NOT NULL DEFAULT 0",
            "invalid_values": "INTEGER NOT NULL DEFAULT 0",
            "outliers": "INTEGER NOT NULL DEFAULT 0",
            "quarantined_records": "INTEGER NOT NULL DEFAULT 0",
            "processing_latency_ms": "REAL",
            "quality_json": "TEXT",
            "schema_snapshot": "TEXT",
        }
        for column, definition in additions.items():
            if column not in columns:
                conn.execute(
                    f"ALTER TABLE integrations ADD COLUMN {column} {definition}"
                )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS integration_events (
                record_id INTEGER PRIMARY KEY AUTOINCREMENT,
                integration_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                ingested_at TEXT NOT NULL,
                is_duplicate INTEGER NOT NULL DEFAULT 0,
                raw_event_json TEXT NOT NULL,
                normalized_event_json TEXT NOT NULL,
                processed_event_json TEXT NOT NULL,
                transformations_json TEXT NOT NULL,
                quality_json TEXT NOT NULL,
                FOREIGN KEY (integration_id) REFERENCES integrations(integration_id)
                    ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS integration_observations (
                record_id INTEGER PRIMARY KEY AUTOINCREMENT,
                integration_id TEXT NOT NULL,
                observation_key TEXT NOT NULL,
                event_id TEXT NOT NULL,
                event_timestamp TEXT NOT NULL,
                source_id TEXT NOT NULL,
                ingested_at TEXT NOT NULL,
                raw_event_json TEXT NOT NULL,
                normalized_event_json TEXT NOT NULL,
                processed_event_json TEXT NOT NULL,
                transformations_json TEXT NOT NULL,
                quality_json TEXT NOT NULL,
                UNIQUE (integration_id, observation_key),
                FOREIGN KEY (integration_id) REFERENCES integrations(integration_id)
                    ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_integration_observations_time
            ON integration_observations(integration_id, event_timestamp, record_id)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS integration_poll_history (
                poll_id INTEGER PRIMARY KEY AUTOINCREMENT,
                integration_id TEXT NOT NULL,
                polled_at TEXT NOT NULL,
                metrics_json TEXT NOT NULL,
                FOREIGN KEY (integration_id) REFERENCES integrations(integration_id)
                    ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS integration_migrations (
                version TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """
        )
        migration = conn.execute(
            """
            SELECT 1 FROM integration_migrations
            WHERE version = 'persistent-tabular-observations-v1'
            """
        ).fetchone()
        if not migration:
            legacy_rows = conn.execute(
                """
                SELECT integration_id, event_id, ingested_at, raw_event_json,
                    normalized_event_json, processed_event_json,
                    transformations_json, quality_json
                FROM integration_events
                WHERE is_duplicate = 0
                ORDER BY record_id
                """
            ).fetchall()
            for row in legacy_rows:
                event = json.loads(row["normalized_event_json"])
                conn.execute(
                    """
                    INSERT OR IGNORE INTO integration_observations (
                        integration_id, observation_key, event_id,
                        event_timestamp, source_id, ingested_at,
                        raw_event_json, normalized_event_json,
                        processed_event_json, transformations_json, quality_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["integration_id"],
                        row["event_id"],
                        row["event_id"],
                        event["timestamp"],
                        event["source_id"],
                        row["ingested_at"],
                        row["raw_event_json"],
                        row["normalized_event_json"],
                        row["processed_event_json"],
                        row["transformations_json"],
                        row["quality_json"],
                    ),
                )
            conn.execute(
                """
                INSERT INTO integration_migrations (version, applied_at)
                VALUES ('persistent-tabular-observations-v1', ?)
                """,
                (datetime.now(timezone.utc).isoformat(),),
            )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_integration_poll_history_recent
            ON integration_poll_history(integration_id, poll_id DESC)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_integration_events_recent
            ON integration_events(integration_id, record_id DESC)
            """
        )


def _fernet() -> Fernet:
    key = os.environ.get("SKOPOS_INTEGRATION_ENCRYPTION_KEY")
    if not key:
        raise CredentialEncryptionUnavailable(
            "Set SKOPOS_INTEGRATION_ENCRYPTION_KEY to store API credentials"
        )
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise CredentialEncryptionUnavailable(
            "SKOPOS_INTEGRATION_ENCRYPTION_KEY is not a valid Fernet key"
        ) from exc


class IntegrationStore:
    def create(self, owner_id: int, config: IntegrationConfig) -> str:
        integration_id = str(uuid4())
        now = datetime.now(timezone.utc).isoformat()
        credential = self._encrypt_credential(config)
        with get_db() as conn:
            conn.execute(
                """
                INSERT INTO integrations (
                    integration_id, owner_id, name, url, interval_seconds,
                    collection_path, config_json, auth_mode, auth_header_name,
                    encrypted_credential, encrypted_request, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    integration_id,
                    owner_id,
                    config.name,
                    config.url,
                    config.interval_seconds,
                    config.collection_path,
                    self._config_json(config),
                    config.auth.mode,
                    config.auth.header_name,
                    credential,
                    self._encrypt_request(config),
                    now,
                    now,
                ),
            )
        return integration_id

    def update(self, owner_id: int, integration_id: str, config: IntegrationConfig):
        credential = self._encrypt_credential(config)
        now = datetime.now(timezone.utc).isoformat()
        with get_db() as conn:
            cur = conn.execute(
                """
                UPDATE integrations
                SET name = ?, url = ?, interval_seconds = ?, collection_path = ?,
                    config_json = ?, auth_mode = ?, auth_header_name = ?,
                    encrypted_credential = ?, encrypted_request = ?,
                    enabled = 0, status = 'stopped',
                    last_error = NULL, stream_session_id = NULL, updated_at = ?
                WHERE integration_id = ? AND owner_id = ?
                """,
                (
                    config.name,
                    config.url,
                    config.interval_seconds,
                    config.collection_path,
                    self._config_json(config),
                    config.auth.mode,
                    config.auth.header_name,
                    credential,
                    self._encrypt_request(config),
                    now,
                    integration_id,
                    owner_id,
                ),
            )
            if not cur.rowcount:
                raise KeyError("Integration not found")

    def get(self, owner_id: int, integration_id: str):
        with get_db() as conn:
            row = conn.execute(
                """
                SELECT * FROM integrations
                WHERE integration_id = ? AND owner_id = ?
                """,
                (integration_id, owner_id),
            ).fetchone()
        if not row:
            raise KeyError("Integration not found")
        return self._public_record(row)

    def get_for_polling(self, integration_id: str):
        with get_db() as conn:
            row = conn.execute(
                "SELECT * FROM integrations WHERE integration_id = ?",
                (integration_id,),
            ).fetchone()
        if not row:
            raise KeyError("Integration not found")
        record = self._public_record(row)
        record["credential"] = self._decrypt_credential(row)
        record.update(self._decrypt_request(row))
        return record

    def list_for_owner(self, owner_id: int):
        with get_db() as conn:
            rows = conn.execute(
                """
                SELECT * FROM integrations
                WHERE owner_id = ?
                ORDER BY created_at DESC
                """,
                (owner_id,),
            ).fetchall()
        return [self._public_record(row) for row in rows]

    def list_enabled(self):
        with get_db() as conn:
            rows = conn.execute(
                "SELECT integration_id FROM integrations WHERE enabled = 1"
            ).fetchall()
        return [row["integration_id"] for row in rows]

    def owns_stream_session(self, owner_id: int, session_id: str) -> bool:
        with get_db() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM integrations
                WHERE owner_id = ? AND stream_session_id = ?
                """,
                (owner_id, session_id),
            ).fetchone()
        return row is not None

    def delete(self, owner_id: int, integration_id: str):
        with get_db() as conn:
            owner = conn.execute(
                """
                SELECT 1 FROM integrations
                WHERE integration_id = ? AND owner_id = ?
                """,
                (integration_id, owner_id),
            ).fetchone()
            if not owner:
                raise KeyError("Integration not found")
            conn.execute(
                "DELETE FROM integration_observations WHERE integration_id = ?",
                (integration_id,),
            )
            conn.execute(
                "DELETE FROM integration_poll_history WHERE integration_id = ?",
                (integration_id,),
            )
            conn.execute(
                "DELETE FROM integration_events WHERE integration_id = ?",
                (integration_id,),
            )
            cur = conn.execute(
                "DELETE FROM integrations WHERE integration_id = ? AND owner_id = ?",
                (integration_id, owner_id),
            )
            if not cur.rowcount:
                raise KeyError("Integration not found")

    def set_enabled(self, integration_id: str, enabled: bool, session_id=None):
        status = "running" if enabled else "stopped"
        with get_db() as conn:
            cur = conn.execute(
                """
                UPDATE integrations
                SET enabled = ?, status = ?, last_error = NULL,
                    stream_session_id = ?, updated_at = ?
                WHERE integration_id = ?
                """,
                (
                    int(enabled),
                    status,
                    session_id if enabled else None,
                    datetime.now(timezone.utc).isoformat(),
                    integration_id,
                ),
            )
            if not cur.rowcount:
                raise KeyError("Integration not found")

    def set_result(self, integration_id: str, error: str | None = None):
        now = datetime.now(timezone.utc).isoformat()
        status = "error" if error else "running"
        with get_db() as conn:
            conn.execute(
                """
                UPDATE integrations
                SET status = ?, last_success = CASE WHEN ? IS NULL THEN ? ELSE last_success END,
                    last_error = ?, updated_at = ?
                WHERE integration_id = ?
                """,
                (status, error, now, error, now, integration_id),
            )

    def persist_event(
        self,
        integration_id: str,
        event,
        *,
        deduplicate: bool,
        deduplication_window: int,
    ) -> bool:
        event_data = event.model_dump(mode="json")
        with get_db() as conn:
            is_duplicate = False
            if deduplicate:
                prior = conn.execute(
                    """
                    SELECT 1 FROM integration_observations
                    WHERE integration_id = ? AND event_id = ?
                    LIMIT 1
                    """,
                    (integration_id, event.event_id),
                ).fetchone()
                is_duplicate = prior is not None
            event_data["duplicate"] = is_duplicate
            event_json = json.dumps(event_data, separators=(",", ":"), default=str)
            conn.execute(
                """
                INSERT INTO integration_events (
                    integration_id, event_id, ingested_at, is_duplicate,
                    raw_event_json, normalized_event_json, processed_event_json,
                    transformations_json, quality_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    integration_id,
                    event.event_id,
                    event.ingested_at.isoformat(),
                    int(is_duplicate),
                    json.dumps(event.raw_event, separators=(",", ":"), default=str),
                    event_json,
                    json.dumps(
                        {
                            "measurements": event.processed_measurements,
                            "attributes": event.processed_attributes,
                        },
                        separators=(",", ":"),
                        default=str,
                    ),
                    json.dumps(
                        event.transformations, separators=(",", ":"), default=str
                    ),
                    json.dumps(event.quality, separators=(",", ":"), default=str),
                ),
            )
            if not is_duplicate:
                observation_key = event.event_id if deduplicate else str(uuid4())
                conn.execute(
                    """
                    INSERT INTO integration_observations (
                        integration_id, observation_key, event_id,
                        event_timestamp, source_id, ingested_at,
                        raw_event_json, normalized_event_json,
                        processed_event_json, transformations_json, quality_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        integration_id,
                        observation_key,
                        event.event_id,
                        event.timestamp.isoformat(),
                        event.source_id,
                        event.ingested_at.isoformat(),
                        json.dumps(event.raw_event, separators=(",", ":"), default=str),
                        event_json,
                        json.dumps(
                            {
                                "measurements": event.processed_measurements,
                                "attributes": event.processed_attributes,
                            },
                            separators=(",", ":"),
                            default=str,
                        ),
                        json.dumps(
                            event.transformations, separators=(",", ":"), default=str
                        ),
                        json.dumps(event.quality, separators=(",", ":"), default=str),
                    ),
                )
            conn.execute(
                """
                DELETE FROM integration_events
                WHERE integration_id = ? AND record_id NOT IN (
                    SELECT record_id FROM integration_events
                    WHERE integration_id = ?
                    ORDER BY record_id DESC LIMIT 10000
                )
                """,
                (integration_id, integration_id),
            )
        return not is_duplicate

    def has_recent_event(self, integration_id: str, event_id: str, window: int):
        del window
        with get_db() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM integration_observations
                WHERE integration_id = ? AND event_id = ?
                LIMIT 1
                """,
                (integration_id, event_id),
            ).fetchone()
        return row is not None

    def record_poll_metrics(self, integration_id: str, metrics: dict):
        now = datetime.now(timezone.utc).isoformat()
        with get_db() as conn:
            row = conn.execute(
                "SELECT schema_snapshot FROM integrations WHERE integration_id = ?",
                (integration_id,),
            ).fetchone()
            previous_schema = json.loads(row["schema_snapshot"] or "{}") if row else {}
            schema = metrics.get("schema")
            if schema:
                previous_schema = schema
            quality = metrics.get("quality")
            conn.execute(
                """
                UPDATE integrations
                SET fetched_records = fetched_records + ?,
                    newly_ingested_records = newly_ingested_records + ?,
                    duplicate_records = duplicate_records + ?,
                    processed_records = processed_records + ?,
                    missing_values = missing_values + ?,
                    invalid_values = invalid_values + ?,
                    outliers = outliers + ?,
                    quarantined_records = quarantined_records + ?,
                    processing_latency_ms = ?,
                    quality_json = ?,
                    schema_snapshot = ?,
                    updated_at = ?
                WHERE integration_id = ?
                """,
                (
                    metrics.get("fetched_records", 0),
                    metrics.get("newly_ingested_records", 0),
                    metrics.get("duplicate_records", 0),
                    metrics.get("processed_records", 0),
                    metrics.get("missing_values", 0),
                    metrics.get("invalid_values", 0),
                    metrics.get("outliers", 0),
                    metrics.get("quarantined_records", 0),
                    metrics.get("processing_latency_ms"),
                    json.dumps(quality) if quality is not None else None,
                    json.dumps(previous_schema) if previous_schema else None,
                    now,
                    integration_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO integration_poll_history (
                    integration_id, polled_at, metrics_json
                ) VALUES (?, ?, ?)
                """,
                (integration_id, now, json.dumps(metrics, separators=(",", ":"))),
            )

    def get_event_history(self, owner_id: int, integration_id: str, limit=100):
        self.get(owner_id, integration_id)
        limit = max(1, min(int(limit), 500))
        with get_db() as conn:
            rows = conn.execute(
                """
                SELECT record_id, event_id, ingested_at, is_duplicate,
                    raw_event_json, normalized_event_json, processed_event_json,
                    transformations_json, quality_json
                FROM integration_events
                WHERE integration_id = ?
                ORDER BY record_id DESC LIMIT ?
                """,
                (integration_id, limit),
            ).fetchall()
        return [
            {
                "record_id": row["record_id"],
                "event_id": row["event_id"],
                "ingested_at": row["ingested_at"],
                "duplicate": bool(row["is_duplicate"]),
                "raw_event": json.loads(row["raw_event_json"]),
                "normalized_event": json.loads(row["normalized_event_json"]),
                "processed_event": json.loads(row["processed_event_json"]),
                "transformations": json.loads(row["transformations_json"]),
                "quality": json.loads(row["quality_json"]),
            }
            for row in rows
        ]

    def get_dataset_observations(
        self, owner_id: int, integration_id: str, *, limit=100000
    ):
        self.get(owner_id, integration_id)
        limit = max(1, min(int(limit), 100000))
        with get_db() as conn:
            rows = conn.execute(
                """
                SELECT record_id, event_id, event_timestamp, source_id, ingested_at,
                    raw_event_json, normalized_event_json, processed_event_json,
                    transformations_json, quality_json
                FROM integration_observations
                WHERE integration_id = ?
                ORDER BY event_timestamp DESC, record_id DESC
                LIMIT ?
                """,
                (integration_id, limit),
            ).fetchall()
        return [
            {
                "record_id": row["record_id"],
                "event_id": row["event_id"],
                "timestamp": row["event_timestamp"],
                "source_id": row["source_id"],
                "ingested_at": row["ingested_at"],
                "raw_event": json.loads(row["raw_event_json"]),
                "normalized_event": json.loads(row["normalized_event_json"]),
                "processed_event": json.loads(row["processed_event_json"]),
                "transformations": json.loads(row["transformations_json"]),
                "quality": json.loads(row["quality_json"]),
            }
            for row in reversed(rows)
        ]

    def count_dataset_observations(self, owner_id: int, integration_id: str):
        self.get(owner_id, integration_id)
        with get_db() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS count FROM integration_observations
                WHERE integration_id = ?
                """,
                (integration_id,),
            ).fetchone()
        return row["count"]

    def get_polling_history(self, integration_id: str, limit=1000):
        limit = max(1, min(int(limit), 100000))
        with get_db() as conn:
            rows = conn.execute(
                """
                SELECT event_timestamp, source_id, normalized_event_json,
                    processed_event_json
                FROM integration_observations
                WHERE integration_id = ?
                ORDER BY event_timestamp DESC, record_id DESC
                LIMIT ?
                """,
                (integration_id, limit),
            ).fetchall()
        return [
            {
                "timestamp": row["event_timestamp"],
                "source_id": row["source_id"],
                "normalized_event": json.loads(row["normalized_event_json"]),
                "processed_event": json.loads(row["processed_event_json"]),
            }
            for row in reversed(rows)
        ]

    def get_poll_history(self, owner_id: int, integration_id: str, limit=200):
        self.get(owner_id, integration_id)
        limit = max(1, min(int(limit), 1000))
        with get_db() as conn:
            rows = conn.execute(
                """
                SELECT poll_id, polled_at, metrics_json
                FROM integration_poll_history
                WHERE integration_id = ?
                ORDER BY poll_id DESC LIMIT ?
                """,
                (integration_id, limit),
            ).fetchall()
        return [
            {
                "poll_id": row["poll_id"],
                "polled_at": row["polled_at"],
                **json.loads(row["metrics_json"]),
            }
            for row in reversed(rows)
        ]

    def _encrypt_credential(self, config: IntegrationConfig):
        if config.auth.mode == "none":
            return None
        credential = config.auth.credential.get_secret_value()
        return _fernet().encrypt(credential.encode("utf-8"))

    def _decrypt_credential(self, row):
        encrypted = row["encrypted_credential"]
        if not encrypted:
            if row["auth_mode"] == "none":
                return None
            raise CredentialEncryptionUnavailable(
                "Stored API credential is unavailable"
            )
        try:
            return _fernet().decrypt(encrypted).decode("utf-8")
        except InvalidToken as exc:
            raise CredentialEncryptionUnavailable(
                "Could not decrypt the stored API credential; verify the encryption key"
            ) from exc

    def _config_json(self, config: IntegrationConfig):
        return json.dumps(config.model_dump(
            exclude={
                "auth": {"credential": True},
                "request_headers": True,
                "query_params": True,
                "request_body": True,
            },
            mode="json",
        ))

    def _encrypt_request(self, config: IntegrationConfig):
        request = {
            "request_headers": config.request_headers,
            "query_params": config.query_params,
            "request_body": config.request_body,
        }
        if not request["request_headers"] and not request["query_params"] and (
            request["request_body"] is None
        ):
            return None
        return _fernet().encrypt(json.dumps(request).encode("utf-8"))

    def _decrypt_request(self, row):
        encrypted = row["encrypted_request"]
        if not encrypted:
            return {
                "request_headers": {},
                "query_params": {},
                "request_body": None,
            }
        try:
            return json.loads(_fernet().decrypt(encrypted).decode("utf-8"))
        except (InvalidToken, ValueError) as exc:
            raise CredentialEncryptionUnavailable(
                "Could not decrypt stored request configuration; verify the encryption key"
            ) from exc

    def _public_record(self, row):
        config = json.loads(row["config_json"])
        config["request_headers"] = {}
        config["query_params"] = {}
        config["request_body"] = None
        config["auth"] = {
            "mode": row["auth_mode"],
            "header_name": row["auth_header_name"],
            "key_location": config.get("auth", {}).get("key_location", "header"),
            "key_name": config.get("auth", {}).get("key_name", "api_key"),
            "credential_configured": bool(row["encrypted_credential"]),
        }
        return {
            "integration_id": row["integration_id"],
            **config,
            "enabled": bool(row["enabled"]),
            "status": row["status"],
            "last_success": row["last_success"],
            "last_error": row["last_error"],
            "stream_session_id": row["stream_session_id"],
            "fetched_records": row["fetched_records"],
            "newly_ingested_records": row["newly_ingested_records"],
            "duplicate_records": row["duplicate_records"],
            "processed_records": row["processed_records"],
            "missing_values": row["missing_values"],
            "invalid_values": row["invalid_values"],
            "outliers": row["outliers"],
            "quarantined_records": row["quarantined_records"],
            "processing_latency_ms": row["processing_latency_ms"],
            "quality": json.loads(row["quality_json"]) if row["quality_json"] else None,
            "schema": json.loads(row["schema_snapshot"]) if row["schema_snapshot"] else {},
            "request_configured": bool(row["encrypted_request"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }


integration_store = IntegrationStore()
