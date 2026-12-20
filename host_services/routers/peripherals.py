from functools import partial

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, StrictBool

from ..async_work import run_in_thread
from ..config import PERIPHERALS
from ..peripherals import DeviceError, get_power, set_power
from ..response import error, not_found, ok


router = APIRouter(prefix="/api/v1/peripherals", tags=["Peripherals"])
_STATUS = {
    "DEVICE_NOT_CONFIGURED": 503,
    "DEVICE_INVALID_CONFIG": 503,
    "DEVICE_TIMEOUT": 504,
    "DEVICE_STATE_MISMATCH": 409,
}


class PowerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on: StrictBool


async def _power(request, device_id, operation):
    if device_id not in PERIPHERALS:
        return not_found(request, "Unknown peripheral")
    # 同一设备的写入与超时读回必须连续，等待期间不占用其他设备的工作线程。
    async with request.app.state.peripheral_locks[device_id]:
        try:
            on = await run_in_thread(operation)
        except DeviceError as exc:
            return error(request, exc.code, str(exc), _STATUS.get(exc.code, 502), {"on": exc.on})
    return ok(request, {"on": on})


@router.get("/{device_id}/power")
async def read_power(request: Request, device_id: str):
    return await _power(request, device_id, partial(get_power, device_id))


@router.put("/{device_id}/power")
async def write_power(request: Request, device_id: str, body: PowerRequest):
    return await _power(request, device_id, partial(set_power, device_id, body.on))
