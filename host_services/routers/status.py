from fastapi import APIRouter, Request
from ..response import ok
from .. import engine_adapter
from ..runtime_health import SOFTWARE_HEALTH_VERSION

router = APIRouter(prefix="/api/v1", tags=["Status"])


@router.get("/status")
async def status(request: Request):
    data = engine_adapter.get_status()
    data.update(request.app.state.runtime_identity)
    data["ready"] = request.app.state.ready
    data["adapter"] = engine_adapter.ENGINE_ADAPTER
    data["software_health_version"] = SOFTWARE_HEALTH_VERSION
    if engine_adapter.ENGINE_ADAPTER == "real":
        data["software_health"] = request.app.state.software_health
    return ok(request, data)
