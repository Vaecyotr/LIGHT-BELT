"""
请求/响应模型，相当于 Java 的 DTO / VO。
字段名、类型、范围严格对齐 host_api_v1.md。
"""

from typing import Any, Literal, Optional
from pydantic import BaseModel, Field, field_validator
# ────────────────── 枚举常量 ──────────────────

VALID_WS_TYPES = {
    "session.connected", "runtime.state", "playback.progress",
    "device.status", "error.event", "heartbeat",
    "scene.applied",  # V1.1
}

class PairRequest(BaseModel):
    pairing_code: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    client_name: str = Field(min_length=1)
    client_type: str
    app_version: str = Field(min_length=1)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=1)


class TokenPairData(BaseModel):
    access_token: str
    refresh_token: str = Field(pattern=r"^rt_[0-9a-f]{16}$")
    token_type: Literal["Bearer"]
    expires_in: Literal[3600]
    scope: list[str]


class TokenPairResponse(BaseModel):
    ok: Literal[True]
    request_id: str
    data: TokenPairData


class AuthError(BaseModel):
    code: str
    message: str
    details: dict[str, Any] | None = None


class AuthErrorResponse(BaseModel):
    ok: Literal[False]
    request_id: str
    error: AuthError


class WsTicketRequest(BaseModel):
    subscribe: list[str] = Field(min_length=1)

# ────────────────── Playback ──────────────────

class PlayRequest(BaseModel):
    show_id: str = Field(min_length=1)
    start_position_ms: Optional[float] = Field(default=None, ge=0)

class SeekRequest(BaseModel):
    position_ms: float = Field(ge=0)

# ────────────────── Shared primitives ──────────────────

class RGB(BaseModel):
    r: int = Field(ge=0, le=255)
    g: int = Field(ge=0, le=255)
    b: int = Field(ge=0, le=255)

# ────────────────── Lights ──────────────────

class LightsSetRequest(BaseModel):
    target_id: str
    brightness: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    color_temperature: Optional[int] = Field(default=None, ge=2700, le=6500)
    color: Optional[RGB] = None
    transition_ms: Optional[float] = Field(default=0, ge=0)

# ────────────────── Effects ──────────────────

class EffectCommonParams(BaseModel):
    color: Optional[RGB] = None
    speed: Optional[float] = Field(default=None, ge=0.0, allow_inf_nan=False)
    intensity: Optional[float] = Field(default=None, ge=0.0, allow_inf_nan=False)

class EffectsSetRequest(BaseModel):
    target_id: str
    # Keep command input permissive. Runtime validation remains registry-based,
    # but the generated service schema must not publish that internal registry.
    effect_type: str
    params: Optional[EffectCommonParams] = None
    effect_params: Optional[dict[str, Any]] = None
    transition_ms: Optional[float] = Field(default=0, ge=0)

# ────────────────── Audio (V1.1) ──────────────────

class AudioSetRequest(BaseModel):
    @field_validator("volume", mode="before")
    @classmethod
    def slider_volume(cls, value):
        if type(value) in (int, float) and 1 < value <= 100 and int(value) == value:
            return value / 100
        return value

    volume: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    muted: Optional[bool] = None
    transition_ms: Optional[float] = Field(default=0, ge=0)

# ────────────────── Scenes (V1.1) ──────────────────

class SceneAudio(BaseModel):
    volume: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    muted: Optional[bool] = None

class SceneEntry(BaseModel):
    target_id: str
    # lights/set 字段
    brightness: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    color_temperature: Optional[int] = Field(default=None, ge=2700, le=6500)
    # effects/set 字段
    effect_type: Optional[str] = None
    params: Optional[EffectCommonParams] = None
    effect_params: Optional[dict[str, Any]] = None
    transition_ms: Optional[float] = Field(default=0, ge=0)

class SceneSaveRequest(BaseModel):
    scene_id: Optional[str] = Field(default=None, pattern=r"^[a-z0-9-]{1,64}$")
    name: str = Field(min_length=1)
    audio: Optional[SceneAudio] = None
    entries: Optional[list[SceneEntry]] = None

class SceneApplyRequest(BaseModel):
    scene_id: str = Field(min_length=1)
    transition_ms: Optional[float] = Field(default=None, ge=0)

class SceneDeleteRequest(BaseModel):
    scene_id: str = Field(min_length=1)

# ────────────────── Brightness (V1.2) ──────────────────

class BrightnessSetRequest(BaseModel):
    brightness_scale: float = Field(ge=0.0, le=1.0)
    transition_ms: Optional[float] = Field(default=0, ge=0)
