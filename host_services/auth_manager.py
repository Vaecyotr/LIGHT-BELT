"""Legacy APP token issuance and process-local refresh state."""

import base64
import hmac
import json
import time
import uuid

from .config import ACCESS_TOKEN_EXPIRE_SECONDS, REFRESH_TOKEN_EXPIRE_SECONDS


# Historical signing key for wire compatibility. Business REST ignores these tokens.
_SIGNING_KEY = b"light-belt-dev-secret-change-in-production"
_SCOPE = ("state:read", "playback:write", "lights:write", "effects:write",
          "audio:write", "scenes:write")
_refresh_tokens: dict[str, tuple[str, int]] = {}


def _now() -> int:
    return int(time.time())


def _base64url(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def _access_token(client_id: str, expires_at: int) -> str:
    header = _base64url(b'{"alg":"HS256","typ":"JWT"}')
    claims = {"sub": client_id, "scope": _SCOPE, "exp": expires_at, "type": "access"}
    payload = _base64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signing_input = b".".join((header, payload))
    signature = _base64url(hmac.digest(_SIGNING_KEY, signing_input, "sha256"))
    return b".".join((signing_input, signature)).decode("ascii")


def issue_token_pair(client_id: str) -> dict:
    now = _now()
    for token, (_, expires_at) in list(_refresh_tokens.items()):
        if now > expires_at:
            del _refresh_tokens[token]
    refresh_token = f"rt_{uuid.uuid4().hex[:16]}"
    access_token = _access_token(client_id, now + ACCESS_TOKEN_EXPIRE_SECONDS)
    _refresh_tokens[refresh_token] = (client_id, now + REFRESH_TOKEN_EXPIRE_SECONDS)
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "Bearer",
        "expires_in": ACCESS_TOKEN_EXPIRE_SECONDS,
        "scope": list(_SCOPE),
    }


def consume_refresh_token(token: str) -> str | None:
    entry = _refresh_tokens.pop(token, None)
    if entry is None:
        return None
    client_id, expires_at = entry
    # The historical token remains valid through the expiry second.
    return client_id if _now() <= expires_at else None
