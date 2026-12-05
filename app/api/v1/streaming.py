from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from pydantic import ValidationError
from sqlalchemy.orm import Session
from websockets.exceptions import ConnectionClosed

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.database.session import get_db
from app.repositories.sessions import SessionRepository
from app.schemas.contracts import SessionMode, SessionStatus
from app.schemas.streaming import (
    AnalysisEventMessage,
    CaptionMessage,
    NoEventMessage,
    ObservationMessage,
    SegmentBatchMessage,
    StreamErrorMessage,
    parse_stream_response,
    stream_input_adapter,
)
from app.services.ai_stream import AIStreamClient, AIStreamUnavailable
from app.services.auth import websocket_user
from app.services.local_auth import authenticate_websocket
from app.services.streaming import (
    persist_analysis_event,
    persist_caption_event,
    persist_segment_batch,
    record_processed_frame,
)

router = APIRouter()


def get_ai_stream_client(settings: Settings = Depends(get_settings)) -> AIStreamClient:
    return AIStreamClient(settings)


async def send_error(
    websocket: WebSocket,
    code: str,
    message: str,
    close_code: int,
    details: dict[str, object] | None = None,
) -> None:
    await websocket.send_json(
        StreamErrorMessage(code=code, message=message, details=details).model_dump(mode="json")
    )
    await websocket.close(code=close_code)


@router.websocket("/api/v1/streams/{session_id}")
async def stream_frames(
    websocket: WebSocket,
    session_id: str,
    db: Session = Depends(get_db),
    ai: AIStreamClient = Depends(get_ai_stream_client),
    settings: Settings = Depends(get_settings),
) -> None:
    try:
        user_id = (authenticate_websocket(websocket, db, settings)
                   if settings.auth_mode == "local" else await websocket_user(websocket, settings))
    except AppError:
        await websocket.close(code=4401)
        return
    await websocket.accept(subprotocol="causalstream" if settings.auth_mode == "supabase" else None)
    session = SessionRepository(db).get(session_id)
    if session is None or (user_id is not None and session.owner_id != user_id):
        await send_error(websocket, "SESSION_NOT_FOUND", "Session was not found.", 4404)
        return
    if session.mode != SessionMode.LIVE:
        await send_error(
            websocket,
            "INVALID_SESSION_MODE",
            "Only LIVE sessions can stream frames.",
            4409,
        )
        return
    if session.status != SessionStatus.ACTIVE:
        await send_error(websocket, "SESSION_NOT_ACTIVE", "Session is not active.", 4409)
        return

    try:
        async with ai.connect(session_id) as upstream:
            while True:
                payload = await websocket.receive_json()
                if settings.auth_mode == "local":
                    try:
                        authenticate_websocket(websocket, db, settings)
                    except AppError:
                        await websocket.close(code=4401)
                        return
                frame = stream_input_adapter.validate_python(payload)
                if frame.stream_id != session_id:
                    await send_error(
                        websocket,
                        "STREAM_ID_MISMATCH",
                        "Message stream_id does not match the WebSocket stream.",
                        4409,
                    )
                    return
                if (
                    session.last_frame_index is not None
                    and frame.frame_index <= session.last_frame_index
                ):
                    await send_error(
                        websocket,
                        "FRAME_OUT_OF_ORDER",
                        "Frame index must increase within a stream.",
                        4409,
                    )
                    return

                await upstream.send(frame.model_dump_json())
                while True:
                    response = parse_stream_response(await upstream.recv())
                    if isinstance(response, (ObservationMessage, AnalysisEventMessage)):
                        if (response.stream_id != session_id or response.frame_index != frame.frame_index
                            or response.timestamp_ms != frame.timestamp_ms):
                            await send_error(websocket, "AI_FRAME_MISMATCH", "AI event belongs to another frame.", 4502)
                            return
                        if isinstance(response, AnalysisEventMessage):
                            if response.model_id != session.model_version:
                                await send_error(websocket, "AI_MODEL_MISMATCH", "AI event uses another model.", 4502)
                                return
                            persist_analysis_event(db, session, response)
                        await websocket.send_json(response.model_dump(mode="json"))
                        continue
                    break
                if isinstance(response, StreamErrorMessage):
                    await websocket.send_json(response.model_dump(mode="json"))
                    await websocket.close(code=4503)
                    return
                if response.stream_id != session_id:
                    await send_error(
                        websocket,
                        "AI_STREAM_MISMATCH",
                        "AI response belongs to another stream.",
                        4502,
                    )
                    return
                if isinstance(response, SegmentBatchMessage):
                    if response.frame_index != frame.frame_index or response.timestamp_ms != frame.timestamp_ms:
                        await send_error(websocket, "AI_FRAME_MISMATCH", "AI batch belongs to another frame.", 4502)
                        return
                    persist_segment_batch(db, session, response)
                elif isinstance(response, CaptionMessage):
                    if response.end_ms > frame.timestamp_ms:
                        await send_error(
                            websocket,
                            "CAUSALITY_VIOLATION",
                            "AI emitted an event that ends after the current frame.",
                            4502,
                        )
                        return
                    persist_caption_event(db, session, frame.frame_index, response)
                elif isinstance(response, ObservationMessage):
                    if response.frame_index != frame.frame_index or response.timestamp_ms != frame.timestamp_ms:
                        await send_error(websocket, "AI_OBSERVATION_MISMATCH", "AI observation belongs to another frame.", 4502)
                        return
                    if response.caption is not None:
                        if response.caption.stream_id != session_id or response.caption.end_ms > frame.timestamp_ms:
                            await send_error(websocket, "CAUSALITY_VIOLATION", "AI caption does not match the current stream or frame.", 4502)
                            return
                        persist_caption_event(db, session, frame.frame_index, response.caption)
                    else:
                        record_processed_frame(db, session, frame.frame_index)
                elif isinstance(response, NoEventMessage):
                    if response.frame_index != frame.frame_index or response.timestamp_ms != frame.timestamp_ms:
                        await send_error(websocket, "AI_FRAME_MISMATCH", "AI result belongs to another frame.", 4502)
                        return
                    record_processed_frame(db, session, frame.frame_index)
                await websocket.send_json(response.model_dump(mode="json"))
    except WebSocketDisconnect:
        return
    except ValidationError as exc:
        await send_error(
            websocket,
            "INVALID_MESSAGE",
            "Streaming message does not match contract v1.",
            4400,
            {"errors": exc.errors(include_url=False, include_context=False, include_input=False)},
        )
    except (AIStreamUnavailable, ConnectionClosed):
        await send_error(
            websocket,
            "AI_SERVICE_UNAVAILABLE",
            "AI streaming service is unavailable.",
            4503,
        )
