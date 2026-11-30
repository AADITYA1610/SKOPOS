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
                enabled INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'stopped',
                last_success TEXT,
                last_error TEXT,
                stream_session_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (owner_id) REFERENCES users(id)
            )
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
                    encrypted_credential, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    encrypted_credential = ?, enabled = 0, status = 'stopped',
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

    def delete(self, owner_id: int, integration_id: str):
        with get_db() as conn:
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
            exclude={"auth": {"credential"}},
            mode="json",
        ))

    def _public_record(self, row):
        config = json.loads(row["config_json"])
        config["auth"] = {
            "mode": row["auth_mode"],
            "header_name": row["auth_header_name"],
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
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }


integration_store = IntegrationStore()
