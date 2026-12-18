from fastapi import APIRouter, Request
from ..response import ok
from .. import engine_adapter

router = APIRouter(tags=["State"])


@router.get("/state", include_in_schema=False)
@router.get("/api/v1/state")
async def get_state(request: Request):
    return ok(request, engine_adapter.get_state())
