from fastapi import APIRouter, Depends, HTTPException
from fastapi import status

from src.auth_api import UserOut, get_optional_current_user
from src.integration_store import integration_store
from src.stream_models import SensorReading, StreamSessionCreate
from src.stream_quality import summarize_window
from src.stream_store import stream_store


router = APIRouter(prefix="/streams", tags=["Streams"])


def session_with_quality(session_id: str, user: UserOut | None = None):
    try:
        session = stream_store.get_session(session_id)
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail="Stream session not found",
        ) from None

    if session["source_type"] == "api":
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Sign in to view API integration events",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if not integration_store.owns_stream_session(user.id, session_id):
            raise HTTPException(status_code=404, detail="Stream session not found")

    session["quality_summary"] = summarize_window(
        session["readings"],
        generic=session["source_type"] == "api",
    )
    return session


@router.post("/sessions", status_code=201)
def create_stream_session(settings: StreamSessionCreate):
    session = stream_store.create_session(settings)
    session["quality_summary"] = summarize_window(
        session["readings"],
        generic=session["source_type"] == "api",
    )
    return session


@router.post("/sessions/{session_id}/readings", status_code=201)
def submit_reading(session_id: str, reading: SensorReading):
    try:
        return stream_store.add_reading(session_id, reading)
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail="Stream session not found",
        ) from None


@router.get("/sessions/{session_id}")
def get_stream_session(
    session_id: str,
    user: UserOut | None = Depends(get_optional_current_user),
):
    return session_with_quality(session_id, user)