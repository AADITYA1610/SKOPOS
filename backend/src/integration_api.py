import io
import re
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response

from src.auth_api import UserOut, get_current_user
from src.integration_connector import (
    IntegrationFetchError,
    IntegrationPollerCapacityError,
    fetch_response,
    integration_poller,
)
from src.integration_models import IntegrationConfig
from src.integration_store import (
    CredentialEncryptionUnavailable,
    integration_store,
)
from src.integration_models import TimeSeriesConfig
from src.tabular_dataset import build_dataset, _row_from_observation


router = APIRouter(prefix="/integrations", tags=["Integrations"])


def _not_found():
    return HTTPException(status_code=404, detail="Integration not found")


@router.post("", status_code=status.HTTP_201_CREATED)
def create_integration(
    config: IntegrationConfig,
    user: UserOut = Depends(get_current_user),
):
    try:
        integration_id = integration_store.create(user.id, config)
        return integration_store.get(user.id, integration_id)
    except CredentialEncryptionUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("")
def list_integrations(user: UserOut = Depends(get_current_user)):
    return integration_store.list_for_owner(user.id)


@router.post("/test")
async def test_integration(
    config: IntegrationConfig,
    user: UserOut = Depends(get_current_user),
):
    del user
    credential = (
        config.auth.credential.get_secret_value()
        if config.auth.credential is not None
        else None
    )
    try:
        batch = await fetch_response(config, credential)
    except IntegrationFetchError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Connection test failed: {exc!s}",
        ) from exc
    return {
        "event_count": batch["fetched_count"],
        "sample_events": [
            event.model_dump(mode="json") for event in batch["events"][:5]
        ],
        "raw_response_preview": batch["raw_response"],
        "extracted_records": batch["extracted_records"],
        "normalized_events": [
            event.model_dump(mode="json") for event in batch["events"][:5]
        ],
        "mapping_errors": batch["mapping_errors"][:20],
    }


@router.put("/{integration_id}")
async def update_integration(
    integration_id: str,
    config: IntegrationConfig,
    user: UserOut = Depends(get_current_user),
):
    try:
        await integration_poller.stop(user.id, integration_id)
        integration_store.update(user.id, integration_id, config)
        return integration_store.get(user.id, integration_id)
    except KeyError:
        raise _not_found() from None
    except CredentialEncryptionUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.delete("/{integration_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_integration(
    integration_id: str,
    user: UserOut = Depends(get_current_user),
):
    try:
        await integration_poller.delete(user.id, integration_id)
    except KeyError:
        raise _not_found() from None


@router.post("/{integration_id}/start")
async def start_integration(
    integration_id: str,
    user: UserOut = Depends(get_current_user),
):
    try:
        return await integration_poller.start(user.id, integration_id)
    except KeyError:
        raise _not_found() from None
    except IntegrationPollerCapacityError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except CredentialEncryptionUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/{integration_id}/stop")
async def stop_integration(
    integration_id: str,
    user: UserOut = Depends(get_current_user),
):
    try:
        return await integration_poller.stop(user.id, integration_id)
    except KeyError:
        raise _not_found() from None


@router.get("/{integration_id}/events")
def integration_events(
    integration_id: str,
    limit: int = 100,
    user: UserOut = Depends(get_current_user),
):
    try:
        integration = integration_store.get(user.id, integration_id)
        return {
            "integration_id": integration_id,
            "retention_limit": 10000,
            "metrics": integration,
            "events": integration_store.get_event_history(
                user.id, integration_id, limit
            ),
            "metrics_history": integration_store.get_poll_history(
                user.id, integration_id
            ),
        }
    except KeyError:
        raise _not_found() from None


@router.get("/{integration_id}/dataset")
def integration_dataset(
    integration_id: str,
    limit: int = Query(default=200, ge=1, le=1000),
    user: UserOut = Depends(get_current_user),
):
    try:
        integration = integration_store.get(user.id, integration_id)
        total = integration_store.count_dataset_observations(
            user.id, integration_id
        )
        observations = integration_store.get_dataset_observations(
            user.id, integration_id, limit=100000
        )
        data = build_dataset(
            observations,
            TimeSeriesConfig(**integration.get("time_series", {})),
            limit=limit,
            window_size=integration.get("preprocessing", {}).get(
                "rolling_window_size", 20
            ),
            numeric_fields=[
                field
                for field, rule in integration.get("preprocessing", {})
                .get("fields", {})
                .items()
                if rule.get("value_type") == "numeric"
            ],
        )
        return {
            "integration_id": integration_id,
            "total_records": total,
            "truncated": total > len(observations),
            **data,
        }
    except KeyError:
        raise _not_found() from None


@router.get("/{integration_id}/export")
def export_integration_dataset(
    integration_id: str,
    format: Literal["csv", "parquet"] = "csv",
    view: Literal["raw", "processed"] = "processed",
    user: UserOut = Depends(get_current_user),
):
    try:
        integration = integration_store.get(user.id, integration_id)
        total = integration_store.count_dataset_observations(
            user.id, integration_id
        )
        if total > 100000:
            raise HTTPException(
                status_code=413,
                detail="Export is limited to 100,000 observations per request.",
            )
        observations = integration_store.get_dataset_observations(
            user.id, integration_id, limit=100000
        )
    except KeyError:
        raise _not_found() from None

    rows = [_row_from_observation(item, view) for item in observations]
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "-", integration["name"]).strip("-")
    filename = f"{safe_name or 'integration'}-{view}.{format}"
    if format == "csv":
        import pandas as pd

        content = pd.DataFrame(rows).to_csv(index=False).encode("utf-8")
        media_type = "text/csv; charset=utf-8"
    else:
        import pandas as pd

        buffer = io.BytesIO()
        try:
            frame = pd.DataFrame(rows)
            metadata_columns = {
                "event_id",
                "source_id",
                "timestamp",
                "ingested_at",
                "raw_payload",
                "quality",
                "transformations",
            }
            for column in frame.columns:
                if not pd.api.types.is_object_dtype(frame[column].dtype):
                    continue
                if column in metadata_columns:
                    continue
                nonmissing = frame[column].notna()
                numeric = pd.to_numeric(frame[column], errors="coerce")
                if nonmissing.any() and (
                    numeric.notna().sum() >= 0.8 * nonmissing.sum()
                ):
                    frame[column] = numeric
            frame.to_parquet(buffer, index=False)
        except ImportError as exc:
            raise HTTPException(
                status_code=503,
                detail="Parquet export requires the installed pyarrow dependency.",
            ) from exc
        content = buffer.getvalue()
        media_type = "application/vnd.apache.parquet"
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
