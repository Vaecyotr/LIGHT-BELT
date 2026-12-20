import json
from http.client import HTTPConnection, HTTPException
from ipaddress import IPv6Address, ip_address

from .config import PERIPHERALS, peripheral_address


# 与舱内现有 HTTP 控制采用相同的单次等待时间，控制超时后只读回一次。
TIMEOUT_S = 1.0
# 正常正文只有一个布尔字段，限制异常设备或错误地址返回的响应占用。
MAX_RESPONSE_BYTES = 1024


class DeviceError(Exception):
    def __init__(self, code, message, on=None):
        super().__init__(message)
        self.code = code
        self.on = on


def _parse_address(host, port):
    try:
        address = ip_address(host)
        if isinstance(address, IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        number = int(port)
    except ValueError:
        return None
    if 1 <= number <= 65535:
        return str(address), number
    return None


def _endpoint(device_id):
    host, port = peripheral_address(device_id)
    if not host and not port:
        raise DeviceError("DEVICE_NOT_CONFIGURED", "Device address not configured")
    endpoint = _parse_address(host, port)
    if endpoint is None:
        raise DeviceError("DEVICE_INVALID_CONFIG", "Invalid device IP or port")
    # 两台设备使用同一路径，地址相同时无法区分控制对象。
    for other in PERIPHERALS:
        if other != device_id and _parse_address(*peripheral_address(other)) == endpoint:
            raise DeviceError("DEVICE_INVALID_CONFIG", "Duplicate peripheral address")
    return endpoint


def _request(endpoint, on=None):
    connection = HTTPConnection(*endpoint, timeout=TIMEOUT_S)
    try:
        if on is None:
            connection.request("GET", "/api/power")
        else:
            connection.request("PUT", "/api/power", json.dumps({"on": on}),
                               {"Content-Type": "application/json"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise DeviceError("DEVICE_HTTP_ERROR", f"Device returned HTTP {response.status}")
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES or response.length:
                raise DeviceError("DEVICE_INVALID_RESPONSE", "Oversized or incomplete device response")
            data = json.loads(raw)
    except TimeoutError as exc:
        raise DeviceError("DEVICE_TIMEOUT", "Device request timed out") from exc
    except (OSError, HTTPException) as exc:
        raise DeviceError("DEVICE_CONNECTION_ERROR", "Device communication failed") from exc
    except (ValueError, RecursionError) as exc:
        raise DeviceError("DEVICE_INVALID_RESPONSE", "Invalid device JSON") from exc
    finally:
        connection.close()
    if not isinstance(data, dict) or not isinstance(data.get("on"), bool):
        raise DeviceError("DEVICE_INVALID_RESPONSE", "Expected boolean output state")
    return data["on"]


def get_power(device_id):
    return _request(_endpoint(device_id))


def set_power(device_id, on):
    endpoint = _endpoint(device_id)
    try:
        actual = _request(endpoint, on)
    except DeviceError as exc:
        if exc.code != "DEVICE_TIMEOUT":
            raise
        # 写入可能已经生效。只查询同一地址，不重发旧指令。
        actual = _request(endpoint)
    if actual != on:
        raise DeviceError("DEVICE_STATE_MISMATCH", "Output differs from requested state", actual)
    return actual
