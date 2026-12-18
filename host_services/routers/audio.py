import asyncio
from ..bluetooth import BackendUnavailable
from fastapi import APIRouter, Request
from ..schemas import AudioSetRequest
from ..response import ok, invalid_argument, error
from .. import engine_adapter

router = APIRouter(prefix="/api/v1", tags=["Audio"])


@router.get("/audio")
def get_audio(request: Request):
    return ok(request, engine_adapter.get_audio())


@router.post("/audio/set")
async def audio_set(body: AudioSetRequest, request: Request):
    data, err = await asyncio.to_thread(
        engine_adapter.audio_set,
        body.volume, body.muted, body.transition_ms or 0,
    )
    if err == "INVALID_ARGUMENT":
        return invalid_argument(request, "at least one of volume or muted is required")
    system = engine_adapter._audio_system
    if system is not None and hasattr(system, "apply_phone_controls"):
        try:
            if await system.apply_phone_controls():
                data = data or engine_adapter.get_audio()
                data.update(phone_applied=True, accepted=True)
                if err == "MPV_UNAVAILABLE":
                    data.update(mpv_applied=False, program_error=err)
                    err = None
        except (BackendUnavailable, OSError) as exc:
            return error(request, "BLUETOOTH_UNAVAILABLE", str(exc), 503)
    if err:
        return error(request, err, f"audio_set failed: {err}", details=data)
    return ok(request, data)
