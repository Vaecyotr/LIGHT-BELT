"""
集中配置，相当于 Spring 的 application.yml。
本地测试时不需要改任何值；部署 RK3588 时按注释调整。
"""

import os

# ── 网络 ──
HOST = "0.0.0.0"
PORT = 8443

# ── WebSocket ──
WS_TICKET_EXPIRE_SECONDS = 60
HEARTBEAT_INTERVAL_SECONDS = 5
STATE_PUBLISH_INTERVAL_SECONDS = 1
WS_SEND_TIMEOUT_SECONDS = 2.0

# ── 场景 ──
SCENE_MAX_COUNT = 32
SCENE_FILE_PATH = "data/scenes.json"    # 运行时数据，不进 git

# ── 节目单 ──
# 保留的兼容声明；当前 engine_adapter 调用 loader 默认发现入口，未传此值。
# 实际节目先从 assets/ 发现，再使用 loader 的可选清单覆盖层。
SHOWS_MANIFEST_PATH = "data/shows_manifest.json"  # 运行时数据，不进 git

# ── 引擎 ──
import pathlib as _pl
_REPO_ROOT = _pl.Path(__file__).resolve().parent.parent
WLED_RUNTIME_PROFILE = _REPO_ROOT / "config" / "runtime" / "wled-ddp-mdns.yaml"
WLED_TEMPLATE_PROFILE = _REPO_ROOT / "config" / "profiles" / "rk3588-host-service.yaml"
_DEFAULT_PROFILE = str(WLED_RUNTIME_PROFILE)
ENGINE_PROFILE_PATH: str = os.environ.get("ENGINE_PROFILE_PATH", _DEFAULT_PROFILE)
# "mock" (default, in-memory) or "real" (subprocess light_engine)
ENGINE_ADAPTER: str = os.environ.get("ENGINE_ADAPTER", "mock")
if ENGINE_ADAPTER not in {"mock", "real"}:
    raise ValueError(f"Unsupported ENGINE_ADAPTER: {ENGINE_ADAPTER}")

PAIRING_CODE = "123456"
ACCESS_TOKEN_EXPIRE_SECONDS = 3600
REFRESH_TOKEN_EXPIRE_SECONDS = 86400

# ── TLS（生产部署用，本地默认关闭） ──
ENABLE_TLS = os.environ.get("LIGHT_BELT_TLS") == "1"
TLS_CERTFILE = os.getenv("LIGHT_BELT_TLS_CERTFILE", "/etc/light-belt/cert.pem")
TLS_KEYFILE = os.getenv("LIGHT_BELT_TLS_KEYFILE", "/etc/light-belt/key.pem")

# ── mpv IPC（生产环境用；可用环境变量覆盖，本地调试可设 /tmp/mpv.sock） ──
MPV_SOCKET_PATH = os.environ.get("MPV_SOCKET_PATH", "/run/light-belt/mpv.sock")
# mpv 视频输出的 DISPLAY；仅当进程环境未设置 DISPLAY 时生效
MPV_DISPLAY = os.environ.get("MPV_DISPLAY", ":0")
# X11 兼容默认值；当前 pi 生产服务显式提供 MPV_XAUTHORITY，见 systemd unit。
# 仅当进程环境未设置 XAUTHORITY 时使用适配器选定的认证路径。
MPV_XAUTHORITY = os.environ.get("MPV_XAUTHORITY", os.path.expanduser("~/.Xauthority"))
# 保留的历史兼容设置。当前 mpv 启动使用 --fullscreen，不注入 --geometry；
# 修改此值不会改变当前播放器窗口，历史几何策略见 Git 记录。
MPV_GEOMETRY = os.environ.get("MPV_GEOMETRY", "1920x1080+0+0")

# 是否启用 xrandr 视频输出检测（mock 模式默认关闭以免测试环境报错）
VIDEO_DETECT_ENABLED: bool = ENGINE_ADAPTER == "real"
MANAGED_PULSE_AUDIO = ENGINE_ADAPTER == "real" and os.getenv("LIGHT_BELT_MANAGED_PULSE_AUDIO") == "1"


def uses_wayland() -> bool:
    return (os.environ.get("MPV_GPU_CONTEXT") == "wayland"
            or os.environ.get("XDG_SESSION_TYPE") == "wayland"
            or bool(os.environ.get("WAYLAND_DISPLAY")))


def wayland_display_available() -> bool:
    display = os.environ.get("WAYLAND_DISPLAY")
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not display or not runtime:
        return False
    path = _pl.Path(display)
    return (path if path.is_absolute() else _pl.Path(runtime) / path).is_socket()


class WaylandSessionProbeError(RuntimeError):
    """The current graphical session could not be established from logind."""


def wayland_session_environment() -> dict[str, str] | None:
    """Read the current pi user's graphical environment from systemd-logind's user manager."""
    import subprocess

    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        try:
            import pwd
            uid = pwd.getpwnam(os.environ.get("USER", "pi")).pw_uid
        except (ImportError, KeyError):
            return None
        runtime = f"/run/user/{uid}"
    bus = _pl.Path(runtime) / "bus"
    if not bus.exists():
        return None
    env = {**os.environ, "XDG_RUNTIME_DIR": runtime,
           "DBUS_SESSION_BUS_ADDRESS": f"unix:path={bus}"}
    try:
        uid = os.getuid()
        display_session = subprocess.run(
            ["loginctl", "show-user", str(uid), "--property=Display", "--value"],
            capture_output=True, text=True, timeout=2, env=env, check=True,
        ).stdout.strip()
        if not display_session:
            return None
        facts = subprocess.run(
            ["loginctl", "show-session", display_session, "--property=User",
             "--property=Type", "--property=Class", "--property=Active"],
            capture_output=True, text=True, timeout=2, env=env, check=True,
        )
        properties = dict(line.split("=", 1) for line in facts.stdout.splitlines() if "=" in line)
        if any(properties.get(key) != wanted for key, wanted in (
            ("User", str(uid)), ("Type", "wayland"), ("Class", "user"), ("Active", "yes"),
        )):
            return None
        result = subprocess.run(["systemctl", "--user", "show-environment"],
                                capture_output=True, text=True, timeout=2, env=env, check=True)
    except (AttributeError, OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise WaylandSessionProbeError(str(exc)) from exc
    values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    display = values.get("WAYLAND_DISPLAY")
    if not display or values.get("XDG_SESSION_TYPE") != "wayland":
        return None
    imported_session = values.get("XDG_SESSION_ID")
    if imported_session and imported_session != display_session:
        return None
    return {key: values[key] for key in ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY") if key in values} | {
        "XDG_RUNTIME_DIR": runtime, "XDG_SESSION_ID": display_session,
        "XDG_SESSION_TYPE": "wayland", "DBUS_SESSION_BUS_ADDRESS": f"unix:path={bus}",
    }


def wayland_display_socket(environment: dict[str, str] | None = None) -> bool:
    environment = environment or os.environ
    display = environment.get("WAYLAND_DISPLAY")
    runtime = environment.get("XDG_RUNTIME_DIR")
    if not display or not runtime:
        return False
    path = _pl.Path(display)
    return (path if path.is_absolute() else _pl.Path(runtime) / path).is_socket()


def mutter_has_logical_output(reply: str) -> bool | None:
    """Parse GetCurrentState's third tuple member, the enabled logical-monitor array."""
    if not isinstance(reply, str):
        return None
    opening = reply.find("(")
    if opening < 0:
        return None
    fields, start = [], opening + 1
    depth = 0
    quoted = escaped = False
    for index in range(start, len(reply)):
        char = reply[index]
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == "'":
                quoted = False
            continue
        if char == "'":
            quoted = True
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            if char == ")" and depth == 0:
                fields.append(reply[start:index].strip())
                break
            depth -= 1
        elif char == "," and depth == 0:
            fields.append(reply[start:index].strip())
            start = index + 1
    else:
        return None
    if len(fields) != 4:
        return None
    logical_monitors = fields[2]
    array = logical_monitors[logical_monitors.find("["):] if "[" in logical_monitors else ""
    if not array.endswith("]"):
        return None
    return bool(array[1:-1].strip())

# ── 亮度乘数 ──
BRIGHTNESS_SCALE_DEFAULT: float = 0.5
WLED_HTTP_TIMEOUT_S: float = 1.0

# ── 版本信息 ──
SERVICE_NAME = "light-belt-host"
HOST_ID = "rk3588-main"
API_VERSION = "1.0"
SERVICE_VERSION = "1.0.0"
