# 照明灯带与振子 · ESP32 HTTP 协议

每台 ESP32 在各自配置的 IP 和 TCP 端口运行 HTTP 服务。两台使用相同路径和字段，分别只驱动自身输出。Host 直接访问受控设备网络，明文 HTTP 不提供身份认证和保密性，应限制网络访问范围。现有 WLED、DDP 和星空灯协议不变。

## 请求与成功响应

| 请求 | JSON 请求体 | HTTP 200 响应示例 |
| --- | --- | --- |
| `PUT /api/power` | `{"on":true}` | `{"on":true}` |
| `PUT /api/power` | `{"on":false}` | `{"on":false}` |
| `GET /api/power` | 无 | `{"on":false}` 或 `{"on":true}` |

使用 HTTP/1.1 和 UTF-8 JSON。JSON 消息设置 `Content-Type: application/json`，状态响应正文最多 1024 字节，按实际字节数填写 `Content-Length`。Host 每次独立连接。以下为开启请求及响应示例，正文不含末尾换行。

```http
PUT /api/power HTTP/1.1
Host: 192.0.2.10:80
Content-Type: application/json
Content-Length: 12

{"on": true}
```

```http
HTTP/1.1 200 OK
Content-Type: application/json
Content-Length: 11
Cache-Control: no-store

{"on":true}
```

示例地址仅表示报文格式，现场应选用未被其他设备占用的地址。

## 固件行为

- `on` 只接受 JSON 布尔值。开启和关闭均为绝对设置，重复设置相同值不能产生反向脉冲。无效输入返回 400，保持输出。
- PUT 在执行后读取输出，GET 只读取当前输出。两者均以逻辑开关状态反馈，低电平有效的电路需在固件内换算。不要直接回显请求、使用上次目标值或返回表示已排队的成功响应。
- 若能确认输出但与目标不同，返回 200 和实际布尔值，由 Host 报告状态不符。无法取得可信输出时返回 5xx。不得重定向。无需 APP 层的 `ok` 或 `request_id`。
- 同一设备按接收顺序完成设置与读取，即使 Host 因超时断开，后续 GET 也不能越过已接收的写入。不得在之后的关闭指令执行完毕后再执行旧开启。断线或重启后不得重放旧命令。
- Host 将单次网络等待设为 1 秒。控制超时后只发一次 GET，不重发 PUT。固件应及时完成请求并结束报文，避免持续保持半截响应。

## 联调检查

分别记录两台设备请求和输出。依次执行开、开、关、关，逐次 GET 核对。改变设备输出后确认 GET 可读到变化。再验证控制已执行但回包延迟、设备掉线及恢复、快速开关。确认另一台保持可用，恢复后无历史写入。联调时同时观察实际负载，协议本身只确认控制输出。
