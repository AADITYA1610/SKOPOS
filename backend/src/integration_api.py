from fastapi import APIRouter, Depends, HTTPException, status

from src.auth_api import UserOut, get_current_user
from src.integration_connector import (
    IntegrationFetchError,
    fetch_events,
    integration_poller,
)
from src.integration_models import IntegrationConfig
from src.integration_store import (
    CredentialEncryptionUnavailable,
    integration_store,
)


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
        events = await fetch_events(config, credential)
    except IntegrationFetchError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Connection test failed: {exc!s}",
        ) from exc
    return {
        "event_count": len(events),
        "sample_events": [
            event.model_dump(mode="json") for event in events[:5]
        ],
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
