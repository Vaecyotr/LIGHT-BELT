# 独立设备控制软件验证记录

2026-12-20，基于 Friday 分支 `36a3e152` 的本地修改。Windows 使用项目 Python 3.11，Ubuntu 22.04 WSL2 使用本机 Python 3.11.18 和 mpv。未部署 RK3588，未连接现场 ESP32、APP 或负载。

## 测试结果

| 范围 | 结果 | 证据范围 |
| --- | --- | --- |
| 最终外设专项 | 24 通过 | Host 路由与两台本地 TCP/HTTP 服务，含地址冲突、超时读回、连续开关、错误响应和原有业务隔离 |
| 原有 Host 专项及接口契约 | 78 项 Host 用例、6 项接口契约通过 | 生产接口、星空灯、亮度、播放、场景、Markdown 与 OpenAPI 一致性 |
| 部署脚本 | 20 通过 | Windows 沙箱内无法启动 Git Bash，沙箱外复测通过 |
| 默认生产回归 | 2023 通过、2 跳过、0 失败 | 接口文档同步后执行。晚于该轮的同址识别、响应长度限制等改动由最终专项覆盖。重复全套已中止，不计为通过 |
| Ubuntu 本地 HTTPS | 四个接口通过 | 受信临时证书、Uvicorn Host、两个回环 HTTP 服务、真实 mpv 空输出 |

专项复现命令为 `.\.python\Scripts\python.exe -X utf8 -m pytest -q tests/test_host_peripherals.py`。默认生产回归命令为 `.\.python\Scripts\python.exe -X utf8 -m pytest -q -rs --tb=short`。两项跳过分别为仅支持 Linux 的 PLC 串口 API 和 Windows 目录符号链接不可用。现有 Starlette TestClient 对 httpx 有一条弃用警告。

## 故障与隔离

- 首轮回归发现 API 路径清单缺少新增接口。保留历史基线，更新现行手册、OpenAPI 及测试对同路径多方法的比对，复测通过。
- 独立只读审查指出同址误配会让两个逻辑设备操作同一输出。复现后增加配置冲突处理，复核通过。专项也覆盖 IPv4 映射地址、超长正文、截断 JSON 报文及缺配置启动。
- 本地 HTTPS 逐台开关及读取样本耗时 44.0–48.6 毫秒。分别延迟两台设备的控制和读回，约 2011 和 2012 毫秒返回 504，状态未知。期间另一路查询及 Host 状态请求先完成，故障消除后 GET 恢复。耗时仅代表本机样本。
- WSL 使用临时 IPC、FFmpeg 生成的 30 秒媒体和 mpv 空输出。首轮空输出与 Wayland 窗口检查冲突，改为无图形会话的测试进程后，播放、暂停、恢复、停止依次返回 playing、paused、playing、stopped。期间两个测试端均收到零条外设请求。未验证 GNOME Wayland 实际显示或音频。

## 现场待验

按[部署说明](rk3588-bootstrap.md#独立照明灯带与振子)配置独立地址，按 [APP 接口](peripherals-app-api.md) 分别控制并对照 [ESP32 协议](peripherals-esp32-http.md) 检查输出和实际负载。断开其中一路，验证另一路、全关、节目、场景和原有灯效。恢复后先查询，再执行快速开关并确认固件不会延后执行旧指令。分别记录 APP 返回、设备输出和物理结果。
