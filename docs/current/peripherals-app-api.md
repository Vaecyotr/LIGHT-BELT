# 照明灯带与振子 · APP 接口

通过现有 [Host HTTPS 服务](../reference/host-api-v1.md) 访问，沿用其证书校验、网络访问边界及请求 ID 规则。APP 不传 ESP32 地址。设备地址见[部署说明](rk3588-bootstrap.md#独立照明灯带与振子)。

| 设备 | 查询 | 开关 |
| --- | --- | --- |
| 照明灯带 | `GET /api/v1/peripherals/illumination/power` | `PUT /api/v1/peripherals/illumination/power` |
| 振子 | `GET /api/v1/peripherals/vibrator/power` | `PUT /api/v1/peripherals/vibrator/power` |

GET 无请求体，直接读取对应 ESP32。PUT 使用 `Content-Type: application/json`，仅接受 `{"on":true}`（开启）或 `{"on":false}`（关闭）。重复设置相同值不翻转。没有汇总接口或外设状态推送，页面可并行查询两台，分别刷新结果。

## 调用示例

`HOST` 为带端口的 HTTPS 服务地址，`CA` 为现场信任的证书文件路径。下例只操作振子。

```sh
curl --cacert "$CA" -X PUT "$HOST/api/v1/peripherals/vibrator/power" -H 'Content-Type: application/json' -H 'X-Request-Id: switch-1' -d '{"on":true}'
curl --cacert "$CA" "$HOST/api/v1/peripherals/vibrator/power"
curl --cacert "$CA" -X PUT "$HOST/api/v1/peripherals/vibrator/power" -H 'Content-Type: application/json' -d '{"on":false}'
```

开启成功时 HTTP 200，查询成功使用同一格式。

```json
{"ok":true,"request_id":"switch-1","data":{"on":true}}
```

`data.on` 表示 ESP32 确认的控制输出，无法证明灯带发光或振子实际振动。原有灯光全关、场景和节目停止均不会关闭这两个设备，需要分别发送关闭请求。

## 失败和恢复

```json
{"ok":false,"request_id":"switch-1","error":{"code":"DEVICE_TIMEOUT","message":"Device request timed out","details":{"on":null}}}
```

| HTTP | error.code | APP 处理 |
| --- | --- | --- |
| 400 | INVALID_ARGUMENT | 检查布尔字段及请求体 |
| 404 | NOT_FOUND | 检查设备 ID |
| 409 | DEVICE_STATE_MISMATCH | 目标未达到，按 `error.details.on` 显示读到的布尔状态 |
| 502 | DEVICE_CONNECTION_ERROR | 连接或传输失败，状态未知 |
| 502 | DEVICE_HTTP_ERROR | 设备未返回 HTTP 200，状态未知 |
| 502 | DEVICE_INVALID_RESPONSE | 无法读取有效布尔输出，状态未知 |
| 503 | DEVICE_NOT_CONFIGURED / DEVICE_INVALID_CONFIG | 检查对应设备的 IP 和端口，两台不能使用完全相同的地址 |
| 504 | DEVICE_TIMEOUT | 本次无法确认输出 |

依据错误码处理，提示文字可变。设备错误中 `error.details.on` 为 `null` 表示未知，禁止当成关闭。400、404 不提供设备状态。APP 自身断网或等待超时也不能据此判断开关。

Host 对同一设备顺序处理。控制超时后只追加一次 GET，按该次读数返回成功、409 或查询错误。普通 GET 不重试。单次网络等待设置为 1 秒，APP 应给控制加读回及传输留出余量，避免同一设备重复排队。网络恢复后重新 GET，Host 不自动重发旧指令。
