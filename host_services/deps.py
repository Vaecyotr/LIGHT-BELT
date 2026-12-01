"""Bearer dependency for issuing WebSocket connection tickets."""

from fastapi import Request, HTTPException
from . import auth_manager


def require_auth(request: Request):
    token = auth_manager.extract_token(request)
    claims = auth_manager.verify_access_token(token) if token else None
    if claims is None:
        expired = bool(token and auth_manager.is_token_expired(token))
        raise HTTPException(401, detail={
            "code": "TOKEN_EXPIRED" if expired else "UNAUTHORIZED",
            "message": "Access token has expired" if expired else "Missing or invalid token",
        })

    if "state:read" not in claims["scope"]:
        raise HTTPException(403, detail={"code": "FORBIDDEN", "message": "Insufficient token scope"})
    request.state.auth = claims
    return claims
