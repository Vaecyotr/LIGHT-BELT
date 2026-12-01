"""Pair and refresh endpoints for legacy APP versions."""

from fastapi import APIRouter, Request

from .. import auth_manager
from ..config import PAIRING_CODE
from ..response import error, invalid_argument, ok
from ..schemas import AuthErrorResponse, PairRequest, RefreshRequest, TokenPairResponse


router = APIRouter(
    prefix="/api/v1/auth",
    tags=["Auth"],
    responses={
        400: {"model": AuthErrorResponse, "description": "Invalid request"},
        "default": {"model": AuthErrorResponse, "description": "Host error"},
    },
)
_VALID_CLIENT_TYPES = {"tablet", "phone", "debug"}


@router.post("/pair", response_model=TokenPairResponse)
async def pair(body: PairRequest, request: Request):
    if body.client_type not in _VALID_CLIENT_TYPES:
        return invalid_argument(request, f"Invalid client_type: {body.client_type}")
    if body.pairing_code != PAIRING_CODE:
        return error(request, "PAIRING_CODE_INVALID", "Invalid pairing code", 400)
    return ok(request, auth_manager.issue_token_pair(body.client_id))


@router.post(
    "/refresh", response_model=TokenPairResponse,
    responses={401: {"model": AuthErrorResponse, "description": "Invalid or expired refresh token"}},
)
async def refresh(body: RefreshRequest, request: Request):
    client_id = auth_manager.consume_refresh_token(body.refresh_token)
    if client_id is None:
        return error(request, "UNAUTHORIZED", "Invalid or expired refresh token", 401)
    return ok(request, auth_manager.issue_token_pair(client_id))
