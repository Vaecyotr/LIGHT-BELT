# LIGHT-BELT 阶段 00 · 运行环境与可信基线

执行日期为 2026-11-29（Asia/Singapore）。实施分支为 `1125-full-update`，初始工作树干净，HEAD 为 `58b39e4188145a5fde3dc0081414b2cae6420374`。`git ls-remote` 核实 `origin/1126` 同指该提交，`origin/1125-full-update` 为 `bb535dc3ac962df01b5be434751dea8fd98e7045`。阶段改动留在原工作树，未暂存、提交或推送。[审计参考提交](https://github.com/Vaecyotr/LIGHT-BELT/commit/58b39e4188145a5fde3dc0081414b2cae6420374)

NanoPC-T6 的运行提交、BSP、安装包和有效配置等待现场采集。软件证据来自 Windows x64 共享工作区解释器 Python 3.11.9。相关安装版本为 NumPy 2.4.6、SciPy 1.17.1、OpenCV 5.0.0.93、SoundFile 0.14.0、FastAPI 0.141.1、Uvicorn 0.52.4、websockets 17.0.1、pytest 9.1.1、httpx 0.28.1，FFmpeg/ffprobe 为 8.0.1。目标安装声明为 Python 3.11.14 下载版本与 uv 0.9.5，经 `uv.lock` 同步 `host` extra。Windows 样本中的 FastAPI、Uvicorn 和 websockets 与锁不同。**NOT HARDWARE VERIFIED**。

既有隔离 WSL 镜像为 Ubuntu 22.04.5 x86_64，实装 mpv `0.34.1-1ubuntu3`、PulseAudio 与 `pulseaudio-utils` `1:15.99.1+dfsg1-1ubuntu2.2`、systemd `249.11-0ubuntu3.23`。`dpkg-query` 和 PATH 同时确认缺少 FFmpeg 工具，且 `/usr/bin/parec` 归属 `pulseaudio-utils`。该镜像中的 mpv 能以 null AO/VO 解码同一个 H.264/AAC 样本，返回 0，用时 4.99 s，拒绝损坏样本，返回 2。这为“mpv 可用时 ffprobe 仍可能缺失”提供了真实 Jammy 软件对照。

## 判决

| 问题 | 判决 | 机制与证据 |
| --- | --- | --- |
| N04 · D/S1 | **已确认并修复源码缺口**，干净及已部署目标镜像待验 | `setup-system.sh` 原来不声明 `ffmpeg`，`verify-install.sh` 漏查工具是否可执行。原 `shows_loader._probe_duration_ms` 把缺工具、超时、探测失败统一变为 `0`。播放预检原来统一记为素材缺失或不可解码。现由 bootstrap 声明系统包、默认验收检查命令运行、Host 细分日志原因。缺包的实际镜像范围未知。 |
| N05 · C/S2 | **保留现行合同**，运行环境与正式 APP 待验 | `ready` 用于软件部署和更新健康门。普通 Host REST 路由不读取该聚合值作为前置条件。生命周期用例在音频软件故障导致 `ready=false` 时，通过 `/control/lighting` 确认关灯意图写入并送达模拟 renderer。原 R/S1 所指全业务误阻断未在 Host 源码和该软件对照中成立。正式 APP 及设备级交叉故障保持待验。 |

N04 保留节目列表、manifest 覆盖优先级、主媒体失败时的 `CONTENT_NOT_READY`、失败替换前保留旧节目、外部音轨预检失败时继续视频与现有内轨选择。诊断在 Host 日志及原有外音轨诊断字段。探测得到的是容器时长，播放器负责实际加载。无素材仍允许部署。

源码与回归入口见 [节目发现](../../host_services/shows_loader.py)、[播放预检](../../host_services/engine_adapter.py)、[播放契约回归](../../tests/test_host_playback_contracts.py)、[安装验收回归](../../tests/test_rk3588_bootstrap.py)、[Host 生命周期](../../tests/test_host_runtime_lifecycle.py)、[更新健康判据](../../tests/test_host_update_health.py)和[更新事务回归](../../tests/test_update_transaction.py)。

`scripts/maintenance/update.sh` 只同步锁定的 Python 环境、服务单元和既有音频策略。旧镜像进入含 N04 修复的批准版本前，须确认已具备 FFmpeg 或按 [RK3588 一键部署迁移流程](../current/rk3588-bootstrap.md)补齐系统包。仅执行历史事务更新器时仍可能出现 `ready=true` 而 `ffprobe` 缺失，不能用该结果签发升级镜像。回滚使用已批准的旧源码与原有事务流程，新增系统包无须跟随源码回滚移除。

## 依赖来源和消费者

| 依赖 | 安装来源与生效入口 | 消费者、可核对的事实 |
| --- | --- | --- |
| Python/uv 与 Python 包 | `setup-python.sh` → `lib/python-env.sh` → `uv sync --locked --no-dev --extra host`。`requirements.txt` 为兼容导出 | `.venv/bin/python -m host_services`。记录 Python、uv 和关键包版本，核对锁、进程和启动身份。 |
| `ffprobe` / `ffmpeg` | Jammy arm64 `ffmpeg`，bootstrap 按缺失包安装 | `shows_loader.py` 和 `engine_adapter.py` 使用 `ffprobe`。`ffmpeg` 用于 H3 PCM 分析、解码证据和素材工具。Jammy mpv 使用 `libav*`，探测 CLI 来自独立系统包。 |
| mpv | Jammy arm64 `mpv` 或现场已批准 BSP 包。由 `engine_adapter` 启动，使用 `--no-config` 和按运行态选择的 Wayland、IPC、AO 参数 | 实际音轨、进程身份、IPC 事件和媒体时钟。null AO 可以维持播放，扬声器输出需另取证。 |
| `pactl`、`parec`、BlueZ | `pulseaudio-utils`、`pulseaudio`、`pulseaudio-module-bluetooth`、`bluez`。用户级 PA 与系统 BlueZ | `bluez_backend` 读取并协调有效模块、默认 Agent、路由。`light_engine/analysis/pulse_capture.py` 运行 `parec` 取定向 PCM。`pactl info` 同时核对原生 PA 服务名和进程。 |
| Wayland 与 WLED | systemd 用户 unit、可选 `host.env`、GNOME 登录项、Avahi。Host 默认读生成的 WLED runtime profile，unit 通过 `ENGINE_PROFILE_PATH` 选择 | 显示独立等候活跃会话。WLED 发现按节点启用，运行期核对解析、DDP 提交/readback 与显光。 |

BSP 实包版本以现场 `dpkg-query` 为准。[Ubuntu FFmpeg arm64 文件列表](https://packages.ubuntu.com/jammy-updates/arm64/ffmpeg/filelist) · [Ubuntu mpv arm64 包依赖](https://packages.ubuntu.com/jammy/arm64/mpv) · [Ubuntu PulseAudio 工具文件列表](https://packages.ubuntu.com/jammy/arm64/pulseaudio-utils/filelist) · [mpv 0.34.1 参数](https://github.com/mpv-player/mpv/blob/v0.34.1/DOCS/man/options.rst) · [ffprobe 容器探测说明](https://ffmpeg.org/ffprobe.html)

## 功能健康矩阵

| 判据 | 命题、证据有效期与消费方 | 误放行 / 误拒绝 |
| --- | --- | --- |
| 系统包和命令 | `setup-system.sh` 依赖已安装；`verify-install.sh` 当次 PATH 中三项工具能运行版本查询。Bootstrap 默认验收消费 | 误放行导致播放或采集首次使用失败。素材和外设缺失不应使这项软件检查失败。 |
| systemd unit 和运行身份 | `verify-install` 查启用、活动、加载 unit。`runtime_health.host_software_ready` 核对 real、版本 1、`ready`、启动时捕获的 clean 和预期完整提交。Bootstrap 和 updater 都消费，updater 在更新前、更新后及回滚后取样 | 误放行可能留下旧实例或故障发布。误拒绝可能阻止更新或触发回滚。身份随进程启动冻结，checkout 变化后须核对重启及新 PID。 |
| 聚合软件 `ready` | `main._update_readiness` 在启动、音频通知、关键任务退出和媒体轮询后汇总。要求 AudioSystem 软件健康、managed lighting 无软件故障、关键任务存活。BlueZ/PA 软件故障与物理外设缺失分别报告。轮询或通知滞后会使最近一次汇总变旧 | 将真实设施冲突算作就绪会掩盖安全路由问题。将无显示、无已连接手机、无 WLED 作为条件会阻断独立安装和更新。systemd `Restart=on-failure` 以进程退出为依据，活进程内 worker 停止仍需监测。 |
| 显示就绪 | `--require-wayland` 检查会话、compositor、物理连接和 mpv IPC/VO，另核对唯一进程及参数。当前会话、设备插接及 mpv 进程变化会使样本失效 | 没有当前输出却通过会漏掉黑屏，把它用于默认部署会误拒绝无屏安装。 |
| 节目音频就绪 | `--require-program-audio` 检查当前节目、音轨、gate、mpv/PulseAudio mute、音量、PID/sink、流身份和读回，观察年龄须在现有 3 秒范围内 | 只看音量请求或 null AO 会误报音响有效。没有有声节目时，该项是未运行或不适用，独立部署可继续。 |
| 功能和物理输出 | REST `accepted` 表示受理。状态与适配器读回用于判断实际应用。媒体时间、有效 PCM、WLED 节点读回与现场屏幕、出声、显光分别取样 | 将接口请求、节点可达或 UDP 提交直接当作物理结果会误判。各功能随着会话、路由、设备和媒体代际重新核验。 |

记录控制请求的值（requested）、接口受理（accepted）、状态所有者提交的变更（applied）、外部组件读回（observed）及用户可用效果（effective）。无外设、工具退出失败、观测超时和当前不适用分别记为缺失、失败、未知和不适用。例如未播有声节目时跳过节目音频验收，节目正在播放而 PA 核验失败时保留故障或未知状态。

Host 启动后，应用状态端点上报聚合 `ready`，播放、灯光、蓝牙各自判断功能前置条件。当前仓库只有正式 APP 的 Host 接口与 H4 验收约定，正式客户端的 UI 是否以 `ready` 禁用功能要以已发布客户端的行为为准。安装器的现行 `host_local_json` 使用回环探测，TLS fallback 使用 `curl -k`。正式 TLS 证据使用下方可信地址采集，更新器显式配置的 `LIGHT_BELT_HEALTH_URL` 也按正常证书验证。

## 本地证据与延迟对照

日志和可重放探针在工作树的 `tmp/phase00-evidence/`（Git 忽略）。初始沙箱 `pytest -q --suite full -ra` 输出 1843 通过、64 失败、1 跳过，254.19 s，进程返回 `-1073741816`。64 项涉及 Git Bash 无法创建 MSYS 对象或 Windows junction 权限。沙箱外同版本定向基线 81 通过，91.87 s，退出码 0。

修复后的中央完整 suite 使用下列命令，退出码 0。1914 通过、1 跳过、1 告警，用时 834.49 s。跳过项需要目录 symlink，告警来自 Starlette TestClient 的 `httpx` 弃用提示。`full` 包括 fast、production、维护及历史测试。设定 Git Bash 路径使 shell 用例使用本机已验证的实现。

```powershell
$env:LIGHT_BELT_BASH='A:\Git\Git\bin\bash.exe'
.\.python\Scripts\python.exe -m pytest -q --suite full -ra --tb=short --basetemp tmp/phase00-full
.\.python\Scripts\python.exe -m tmp.phase00-evidence.local_probes
```

部署文档回归 `pytest -q -ra --basetemp tmp/phase00-docs tests/test_current_deployment_docs.py tests/test_rk3588_bluetooth_deployment.py::test_deployment_docs_preserve_hardware_status_semantics` 为 10 通过，0.58 s，退出码 0。`git diff --check` 通过，`git diff --stat` 为 9 个已跟踪文件，135 行新增、28 行删除。阶段报告是另一个未跟踪文件。

真实 `ffprobe` 将生成的 WAV 识别为 500 ms，并拒绝损坏 MP4（退出 1）。空素材目录不调用探测器。FFmpeg 8.0.1 解码现有 Energy Wakeup MP4 的 H.264 1080p 和 AAC 前两秒到 null 输出，退出 0。相同命令拒绝损坏 MP4。缺工具和超时在 `subprocess.run` 边界注入，旧实现的 4 个日志断言失败，退出 1，2.44 s。隔离 Bash 对照证明旧版本既漏装 `ffmpeg` 又接受存在但无法执行的 `ffprobe`，两项失败，退出 1，17.48 s。

[`tests/integration/audio-real-components`](../../tests/integration/audio-real-components/README.md) 在现有 Jammy WSL 的隔离网络、挂载及进程命名空间运行，使用真实 mpv、PulseAudio 和两个临时虚拟 sink。37.77 s，退出码 0。定向 PCM 的目标、诱饵、门控、释放后 RMS 分别为 1135.17、0、0、1163.36。恢复、订阅与虚拟手机切换用例通过。日志 `tmp/phase00-evidence/jammy-audio.log` 的系统模式与临时 cookie 告警属于该测试服务配置，现场合同仍要求 `pi` 的原生用户级 PulseAudio。

Windows FastAPI TestClient 同进程读取路由，每个场景每路由 20 次。单个 WLED 查询通过 `urlopen` 替身延迟 750 ms，60 个请求均在该查询结束前返回 HTTP 200。数值包含 TestClient 调度开销，供阶段 08 复测，单位为 ms。

| 路由 | 正常中位数 / 最大 | WLED 查询延迟中位数 / 最大 |
| --- | ---: | ---: |
| `/api/v1/status` | 4.65 / 5.74 | 4.48 / 5.41 |
| `/api/v1/state` | 4.72 / 5.93 | 4.35 / 5.63 |
| `/control/state` | 5.68 / 6.32 | 5.58 / 7.86 |

## 现场采集与放行条件

在干净镜像和已部署的升级镜像分别用 `pi` 执行，并记录日期、boot ID、返回码及耗时。先按 [部署手册](../current/rk3588-bootstrap.md)核对批准提交和适用路径。对 TLS 用证书匹配的可信域名，按现场 CA 配置验证。

```bash
cd ~/LIGHT-BELT
git status --short --branch
git rev-parse HEAD
cat /proc/sys/kernel/random/boot_id
uname -a
cat /etc/os-release
dpkg-query -W mpv ffmpeg pulseaudio pulseaudio-utils pulseaudio-module-bluetooth bluez \
  pipewire pipewire-pulse wireplumber systemd avahi-daemon avahi-utils
apt-cache depends mpv
dpkg-query -S "$(command -v ffprobe)" "$(command -v ffmpeg)" "$(command -v parec)"
ffprobe -version
ffmpeg -version
ffmpeg -buildconf
parec --version
mpv --version
.venv/bin/python --version
.venv/bin/python -c 'from importlib.metadata import version; print({n: version(n) for n in ("fastapi", "uvicorn", "websockets", "dbus-next", "numpy", "opencv-python", "soundfile")})'
"$HOME/.local/bin/uv" --version
systemctl --user show light-belt-host.service -p MainPID -p NRestarts -p ExecStart -p FragmentPath -p NeedDaemonReload
systemctl --user cat light-belt-host.service pulseaudio.service pulseaudio.socket
systemctl --user is-active pulseaudio.service pipewire-pulse.service wireplumber.service
pid=$(systemctl --user show light-belt-host.service -p MainPID --value)
if [ "$pid" -gt 0 ]; then
  readlink "/proc/$pid/exe"
  tr '\0' '\n' < "/proc/$pid/environ" | grep -E '^(ENGINE_ADAPTER|ENGINE_PROFILE_PATH|LIGHT_BELT_MANAGED_PULSE_AUDIO|MPV_GPU_CONTEXT|WAYLAND_DISPLAY|XDG_RUNTIME_DIR|PULSE_SERVER)='
fi
loginctl show-user "$USER" -p Linger -p Display
pactl info
pactl get-default-sink
pactl list short modules
cat /proc/asound/cards
bluetoothctl --version
bluetoothctl show
avahi-resolve -4 -n wled-strip-31.local
ss -ltnp 'sport = :8443'
# 本机明文模式。TLS 模式用匹配证书的 https:// 主机地址替换。
base=http://127.0.0.1:8443
curl --fail --show-error --silent --write-out '\nhttp=%{http_code} total_s=%{time_total}\n' "$base/api/v1/status"
curl --fail --show-error --silent --write-out '\nhttp=%{http_code} total_s=%{time_total}\n' "$base/control/state"
```

- **配置和身份。** 比对 `/api/v1/status` 的 `commit`、`source_clean`、`adapter`、`software_health_version`、`ready` 与批准提交及本次启动。确认 `pactl info`、PA 进程、加载模块与 `a2dp_source=false` 一致。按实际 `default.pa` include 和 unit 环境核对音频、Wayland 及 profile。附 `pactl --format=json list cards`、`sinks`、`sources`、`sink-inputs`、`source-outputs` 在相关事件前后的脱敏差异。原生日志用 `journalctl --user -u light-belt-host.service -b --no-pager -n 200` 和 `journalctl -u bluetooth.service -b --no-pager -n 100`。只保留本次断言相关的属性，去掉密钥、配对身份、证书私钥、完整环境和个人信息。
- **媒体。** 空素材在软件验收通过后列表可为空。对有音轨的批准小 MP4 执行 `ffprobe -v error -show_entries format=duration:stream=codec_name,codec_type -of json "$media"` 和 `ffmpeg -nostdin -v error -xerror -i "$media" -t 2 -map 0:v:0 -map 0:a:0 -f null -`，分别确认正时长、预期音视频流和解码退出码 0。对现场支持的其他容器、编码及无音轨视频，用对应流映射复测。正常素材交给 Host，观察 mpv 加载后位置推进与暂停、恢复、替换、停止。损坏样本应报具体日志，失败替换应保留正在运行的节目。缺工具和超时在隔离测试运行，使用上面的 Python/Bash 回归，线上系统包及 PATH 保持原状。
- **外设隔离。** 按 [H1–H6](../current/rk3588-unified-acceptance.md) 先取正常对照。裸机未接 WLED、屏幕、手机时默认软件安装和启动可通过。隔离副本上的 Agent 注册故障须使软件健康报错，同时核对手动灯光命令、视频时间与音频 gate。WLED 断开时分别验证视频时间与手机声音。退出图形会话后核对手机声音和灯光，再登录并复测视频。每项保存状态、命令/API 返回码和对应的现场效果。安全路由证据不确定时节目音频受 gate 保护。正式 APP 以脱敏请求和操作轨迹确认启用、冷启动、恢复与重连。
- **后续依赖。** 阶段 01–05 的源码调查和隔离软件回归可继续。需要现场 BlueZ/PA/会话或 WLED 特定机制的结论，先取得上述对应版本与有效配置样本。阶段 08 可复用本地读延迟对照，现场需要相同路由、样本数、并发、耗时及故障窗口。阶段 11 现场发布验收需两种目标镜像、实际运行身份、正式 APP 和真实声光视频证据。
