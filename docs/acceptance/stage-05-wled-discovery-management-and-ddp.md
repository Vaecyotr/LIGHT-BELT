# LIGHT-BELT 阶段 05 · WLED 网络发现、管理与实时输出

实施依据为最新版《05_WLED网络发现、管理与实时输出.md》，日期为 2026-12-01（Asia/Singapore）。工作树为 `light-belt-cleanup-1108`，分支为 `1125-full-update`，实施起点为干净的 `b9d02ff57f468bf0703ebd6328d6c8bed342b6ef`。父链依次为阶段 04 `b9d02ff`、03 `655e604`、02 `251007d`、01 `ce7d36a`、00 `93b33cc`，随后是审计参考 `58b39e4`。远端实查 `origin/1125-full-update` 为 `bb535dc`，`origin/1126` 为 `58b39e4`，`origin/1130-provisional` 为 `655e604`。本报告所属本地提交可用 `git log -1 --format=%H -- docs/acceptance/stage-05-wled-discovery-management-and-ddp.md` 查询。

## 判决

| 问题 | 判决 | 证据范围 |
| --- | --- | --- |
| F04 · D/S1，HTTP 中断屏蔽 DDP | **已修复软件输出链路。** 有效设备映射直接决定 DDP 目的地。首次发现、HTTP 超时和恢复期间，sender 按当前灯光意图持续输出。已删除首次准入、退准入、重新准入和以关灯及读回为前提的流程。 | 在包含 PR #14 的修复前基线 `aa65640`，HTTP 503 时独立接收器在 20 秒内收不到任何 DDP。修复使用真实 managed sender 和独立 UDP 接收器复验。 |
| F04 · D/S1，HTTP 恢复、换址及迟到请求 | **已修复 Host 管理流程。** 正亮度和关灯由独立 HTTP 工作者处理。同一地址的写入按顺序执行，映射或意图变化后取消未发出的旧操作，丢弃旧读回。周期查询重试未确认的当前写入并校正读回偏差。 | 验证恢复期间的 DDP 连续性、有效路由更新、零亮度黑帧、主动关灯和节目结束。HTTP 对端可在客户端超时后应用已收到的旧 POST。此时周期读回发现偏差后重申当前意图。 |
| F10 · D/S2 | **已确认并修复串行等待及无界写入资源增长。** 九节点中的八个超时曾把健康节点排到约 8 秒后。查询和写入现在各用最多 16 个并行 HTTP 任务。节点数仍由 Profile 决定。 | 真 TCP 连接和独立响应端测量。保留单轮快照发布、每节点结果与写后读回。大于并发窗口时仍会分批。 |
| F11 · C/S3 | **保留当前生产 Profile 合同。** 一节点一输出、`strip_<label>` 推导 mDNS。 | 通用 Layout、PhysicalMapping、DDP 输出和维护 Profile 各自保有原有表达能力。 |
| 生产像素 · D/S2 | **已实施五项明确配置。** `12/22/32/43/44` 为 `75/75/19/35/35`。 | 清单 42 的配置经用户确认归属现有 `strip_44`。模板、生成配置、物理映射和 DDP 长度在软件层核对。 |
| 动态显光 · R/S1–S2 | **待现场证实。** 暂停、持续静态帧、正常空间量化、内容停滞和网络收包间隔分开统计。 | 当前已知只是效果／sender 至软件接收器的结果。WLED 收包、刷新与光学输出待测。 |

## 身份、输出和兼容

DDP 路径由生产模板、Avahi 解析器、Host 有效设备映射、managed sender 和 DDP writer 组成。HTTP 查询发布管理可达性，独立的管理工作者处理正亮度和关灯。POST 提交、管理读回、Host UDP 提交、接收端收到数据和物理显光各有独立判据。 [Host 路由](../../host_services/engine_adapter.py) · [HTTP 管理](../../host_services/wled_brightness.py) · [DDP writer](../../light_engine/outputs/ddp_output.py)

[阶段 00](stage-00-runtime-baseline.md) 的部署软件健康与外设独立性、[阶段 01](stage-01-audio-output-policy.md) 的原生 PulseAudio 图及录音保护、[阶段 02](stage-02-bluetooth-admission-and-recovery.md) 的配对准入和唯一手机路由沿用原验收。阶段 05 的生产行为修改集中在设备轮询、管理写入与端点状态，媒体时钟、PA/BlueZ 和播放器控制仍由原实现负责。APP V1、Phase 40 作者语言、冻结节目与维护 Profile 的兼容由相关专项和回归核对。

解析器使用 IPv4 正向 mDNS，并在同一运行快照有重复 IP 时禁用冲突节点。单节点未解析时保留 APP target，移除该节点 DDP；地址变化后由 Host 更新 sender 的目标快照，新地址立即接收当前意图产生的 DDP 数据。周期发现仍为启动后约 5 秒、正常轮次之后再等 15 秒。系统级 resolver 执行错误保留错误并退避。当前实现保留最近已安装的路由快照，直至下一份有效的发现结果，无法证明故障窗口内旧 IP 的实际持有者。另需验证同一 mDNS 名称由两台物理设备争用时实际 Avahi 的结果；生产使用 `avahi-resolve -4 -n` 返回的单次解析答案。无新增 HTTP 设备身份识别规则。 [Avahi 0.8 命令源码](https://github.com/avahi/avahi/blob/v0.8/avahi-utils/avahi-resolve.c)

生产使用 RGB24，以下字节数为 DDP 负载，每包另有 10 字节头。各目标继续使用对应 `wled-strip-<label>.local`，节点仍为一条 `output_id: 1`。GPIO16 是配置元数据。解析入口和 `one_output_wled` 校验共同保证生产约束，通用 DDP 按 output ID 拼接多个逻辑输出，单包 1,440 字节通道分块，维护 Profile 另有现行协议。实际更换板应先确认铭牌、mDNS 和电气输出对应。

| 节点 | 逻辑条带 | 视频区 | 逻辑像素 | DDP 负载字节 |
| --- | --- | --- | ---: | ---: |
| 1 | 32 | left | 19 | 57 |
| 2 | 41 | right | 10 | 30 |
| 3 | 44 | right | 35 | 105 |
| 4 | 12 | top | 75 | 225 |
| 5 | 22 | bottom | 75 | 225 |
| 6 | 31 | left | 10 | 30 |
| 7 | 43 | right | 35 | 105 |
| 8 | 11 | top | 10 | 30 |
| 9 | 21 | bottom | 10 | 30 |

共 279 组。清单中标为 42 的像素要求归属现有节点 3 的 `strip_44`，其 mDNS 名称为 `wled-strip-44.local`，继续使用右侧视频区及现有节目和 APP 目标。节点 3 的完整 DDP 数据报为 10 字节头加 105 字节 RGB24 负载。阶段 04 的 AV 探针按目标绑定三个 UDP 接收地址，使 12 与 22 在长度相同后仍各自独立判色。

## F04 软件验收补充

回环使用生产 resolver 的地址判定、Host 控制入口、managed Engine 子进程及真实 UDP sender。独立 UDP 接收器核验 RGB24 长度、PUSH、序号和移动像素轨迹。HTTP 对端使用可控故障夹具。

| 用例 | 独立观测 |
| --- | --- |
| 首次发现与请求未返回 | HTTP 503 时两节点各收到 17 帧，均有 9 个不同像素位置。HTTP 查询等待时各收到 18 帧。 |
| HTTP 中断与恢复 | 恢复窗口跨过 HTTP 状态切换，两节点各收到 22 帧，所测最大包间隔 48.86 ms。待处理亮度恢复到 64，恢复窗口未出现关灯或退出 realtime 的写入。 |
| 换址、禁用和冲突 | 新地址收到正确灯带长度与轨迹，旧地址、禁用地址和冲突地址在检查窗口内无 UDP 报文。单节点禁用时其余有效节点持续输出。 |
| 零亮度、主动关灯、迟到请求和节目结束 | POST 挂起期间两节点继续接收动态帧。零亮度首个黑帧分别在 17.50、17.64 ms 到达。旧 POST 在新 OFF 确认后才应用的故障注入中，后续探测恢复 OFF，DDP 没有重启。注入 sender 停止异常时，路由仍撤销。Host 自然结束路径发送黑帧并停止。 |

Windows 四组回环退出 0，用时 60.62 s。相同探针的 `--core startup` 在旧基线 `aa65640` 退出 1，用时 23.62 s。该轮 sender 进程持续存活，独立接收器在 20 s 内没有收到有效彩色帧。Jammy 的 `--core intent` 退出 0，用时 23.90 s。生产 sender 从受控 mpv IPC 读取推进中的 Show 时钟，两节点各收到 23 帧，并在 EOF 后发出末尾黑帧及停止。受影响模块既有专项加准备失败回归共 188 项通过，退出 0，用时 64.27 s。测试窗口的回环时序描述本次软件测量。现场设备由固件决定如何处理已收取的旧 POST，持续观测负责纠正设备本地状态漂移。

```powershell
$env:PYTHONPATH = (Get-Location).Path
$env:OPENBLAS_NUM_THREADS = '1'
$env:OMP_NUM_THREADS = '1'
.\.python\Scripts\python.exe tests/integration/audio-real-components/probe_wled_management.py --lifecycle
```

## WLED 与显示组件证据

现有交付和演示记录未识别在用九块 WLED 的确切 firmware tag、构建与有效设置。以公开 `v0.14.4` 作一个版本化参考。该版本 DDP 解码读取字节偏移和长度、识别 RGB/RGBW、按配置过滤部分迟到序号并更新实时状态。PUSH 设置待刷新标记；主循环在距上次 `show()` 大于 15 ms 时处理这个标记，超时时退回。多个包可能在一次 show 前更新缓冲区。LED bus 的驱动可能异步发出，并应用电流限制。设备报告的 FPS 来源于 `show()` 时基。 [DDP 接收](https://github.com/wled/WLED/blob/v0.14.4/wled00/e131.cpp#L9-L48) · [实时进入、退出和调度](https://github.com/wled/WLED/blob/v0.14.4/wled00/udp.cpp#L143-L218) · [主循环和本地效果](https://github.com/wled/WLED/blob/v0.14.4/wled00/wled.cpp#L31-L112) · [LED 输出与 FPS](https://github.com/wled/WLED/blob/v0.14.4/wled00/FX_fcn.cpp#L1244-L1282)

参考版本从关灯进入实时模式时可取回 `briLast`，`force max brightness`、主分段及 override 也可改变效果。JSON `live:false` 在该版本显式退出实时模式，和喂 DDP 后自然超时是不同动作。主动关灯和无后续灯光角色的节目结束会独立提交 `on:false`、`live:false`，继续以 `state.on=false` 且 `info.live=false` 确认管理结果。零亮度继续由 managed 黑帧表达。现场的 15000 ms realtime timeout 保持原配置。 [JSON 源码](https://github.com/wled/WLED/blob/v0.14.4/wled00/json.cpp#L344-L358) · [WLED Settings](https://kno.wled.ge/features/settings/) · [DDP 规范入口](https://kno.wled.ge/interfaces/ddp/)

[阶段 03](stage-03-player-display-and-stop.md) 的 Jammy WSL 私有 headless Weston 9.0、Mesa 软件 GL 与实际 mpv 0.34.1 已用 800×600/960×540 客户端窗口、黑幕像素及受控 1×1 反例验证 Wayland 客户端与播放器生命周期。[阶段 04](stage-04-program-audio-and-av-sync.md) 在同一隔离环境用真实 PulseAudio、定向 PCM、私有 D-Bus 和独立 DDP 观察验证媒体轨和灯光来源。X11 或父 Wayland 上再嵌套 Weston 可进一步验证 compositor 更换和客户端窗口生命周期。实际 NanoPC-T6 为 ARM64 RK3588，Mali GPU、板级 BSP、DRM/KMS 扫描输出、EDID、连接器与用户 GNOME/seat/电源策略均需独立观测。软件窗口截图不证明面板物理出光。 [NanoPC-T6 厂方规格](https://wiki.friendlyelec.com/wiki/index.php/NanoPC-T6/zh)

## 复跑与实测

复跑结果见下文和工作树 `tmp/stage05-*.log`。以下原阶段命令和测量对应历史实现。下方原阶段测量来自检查点 `53a515a` 的 254 像素 Profile。用户确认 `strip_44` 后的 279 像素配置另见本文末尾验收记录。

```powershell
$env:PYTHONPATH = (Get-Location).Path
.\.python\Scripts\python.exe tests/integration/audio-real-components/probe_wled_management.py
.\.python\Scripts\python.exe tests/integration/audio-real-components/probe_wled_management.py --lifecycle
.\.python\Scripts\python.exe tests/integration/audio-real-components/probe_wled_management.py --lifecycle --ignore-live
.\.python\Scripts\python.exe tests/integration/audio-real-components/probe_wled_motion.py
```

管理计时通过独立进程监听 TCP，故障节点在 GET 等待 1.25 s，Host 实际 socket timeout 为 1 s。用同一探针在相同主机依次加载阶段 04 与阶段 05 的管理模块运行。UDP 子测量始终通过真实 `DdpOutput` 和独立回环 socket，使用独立运动输入与 30 Hz 发送计划。线程峰值包括主线程和两个 UDP 测量线程。设备读回、包到达及实际灯光分别评价。

| 节点 / 超时 | 查询发布 前 → 后，ms | 管理写完成 前 → 后，ms | 最后健康节点 POST 应用 前 → 后，ms | 写入峰值线程 前 → 后 |
| --- | ---: | ---: | ---: | ---: |
| 9 / 0 | 90.0 → 534.0 | 44.8 → 534.4 | 27.5 → 18.8 | 12 → 12 |
| 9 / 8 | 8116.7 → 1016.4 | 1044.1 → 1539.9 | 11.7 → 16.2 | 12 → 12 |
| 9 / 9 | 9117.7 → 1037.6 | 1024.2 → 1542.5 | — | 12 → 12 |
| 32 / 24 | 24437.0 → 2541.3 | 1556.9 → 2058.3 | 42.1 → 1055.1 | 35 → 19 |

九节点混合故障样本把健康状态的整轮发布缩短到一次超时附近。健康样本的整轮查询耗时增加；九节点写入仍采用相同并发数，其子样本有明显波动。32 节点排在第一批后方的健康节点多等待约一个超时周期，扣除观测线程后写入 worker 峰值由 32 降到 16。此处 16 是本次选定的并发折中。更大 Profile 按批运行。32 节点混合故障的 UDP 采集查询期间 P95 为 46.8 → 46.9 ms，最大值为 79.1 → 47.8 ms；写入期间 P95 为 46.0 → 46.9 ms，最大值为 46.9 → 47.8 ms。这是一对 Windows 软件样本，旁边有另一回归进程。阶段 08 应复测主机负载、socket fd 和实际设备生效。Windows 未提供 Linux `/proc/self/fd` 计数；探针在 Linux 可记录它。日志 `tmp/stage05-final-management-before.log` 和 `tmp/stage05-final-management-after.log`。两次退出均为 0，分别用时 48.79 s 和 13.54 s。

生命周期探针启动真实 Host 适配器和 managed 子进程。TCP 端提供可控的 WLED API 状态，UDP 由多个独立 socket 接收。首次 `on=false/live=true` 的节点被拒绝，健康节点接收当前颜色。读回恢复后迟到节点加入。其后单节点 TCP 停顿、健康节点 UDP 接收器退出和重建、地址替换、零亮度和显式关灯逐步核对。抑制 `info.live` 判据后，预期以 `READBACK_ADMISSION_ORACLE` 退出，证明探针能独立发现禁止的输出。该证据涵盖 Host、管理协议和回环报文。

动态探针使用独立手工编码的恒色和运动参考，以及单个真实 managed 子进程经生产九节点映射发送的恒色、10 像素/秒 `single_dot` 和静止负对照。接收器分别绑定九个回环地址，按头字段、完整像素、内容哈希和位置判别。恒色阶段各节点在 942–987 ms 收到 23–24 帧，只有一个 RGB 内容。运动约 3.177 s，各节点收到 74 帧（实收约 23 帧/s），包间隔 P50 为 46.32–46.48 ms，P95 为 50.44–51.14 ms，最大 55.24 ms。像素内容每秒变化约 9.76 次，最长重复载荷 97.58–99.04 ms，九节点轨迹误差不超过一像素。静止负对照仍收到新序号，运动判据成功拒绝。实收率与 30 FPS 配置之间的差值需在阶段 08 复测。移动效果空间量化会影响内容更新间隔。探针退出 0，用时 15.10 s，日志 `tmp/stage05-final-motion.log`。

```powershell
$env:LIGHT_BELT_BASH = 'A:\Git\Git\bin\bash.exe'
.\.python\Scripts\python.exe -m pytest -q --suite fast --tb=short --basetemp tmp/stage05-fast
.\.python\Scripts\python.exe -m pytest -q --tb=short --basetemp tmp/stage05-post-review tests/test_control_api.py tests/test_host_wled_brightness.py tests/test_host_wled_profile_resolution.py tests/test_host_runtime_lifecycle.py tests/test_managed_adapter.py tests/test_app_host_api_v1_freeze.py tests/test_resolve_nodes.py tests/test_wled_nine_node_profiles.py
.\.python\Scripts\python.exe -m pytest -q tests/test_wled_nine_node_profiles.py tests/test_single_strip_live_showcase.py --basetemp=tmp/pytest-profile-final
.\.python\Scripts\python.exe -m light_engine benchmark --effect video_audio_fusion --frames 1800
$env:PYTHONPYCACHEPREFIX = "$PWD/tmp/stage05-full-pyc"
$env:OPENBLAS_NUM_THREADS = '1'
$env:OMP_NUM_THREADS = '1'
.\.python\Scripts\python.exe -m pytest -q --suite full -ra --tb=short --durations=12 --basetemp tmp/stage05-final-full
```

| Windows 检查 | 返回码和实测 |
| --- | --- |
| 修改前 WLED 专项，对应 `tests/test_host_wled_brightness.py tests/test_host_wled_profile_resolution.py tests/test_wled_nine_node_profiles.py tests/test_phase32_topology_ddp.py` | 0，45 通过，8.64 s。仓库解释器验证输出为 `PROJECT_PYTHON_OK`。 |
| 关灯换址与亮度绕行的旧实现反例 | 各退出 1。换址 9.63 s，旧实现未发送必要关灯；亮度 10.32 s，旧实现把 `on:true` 操作送往未准入节点。 |
| Host/控制/APP V1/发现最终专项 | 0，73 通过，27.20 s，1 条 Starlette TestClient 的 `httpx` 弃用提示。 |
| 像素及单灯带专项 | 0，10 通过，25.26 s。 |
| fast | 0，386 通过，8.66 s。 |
| 最终 full | 0，1955 通过、1 跳过、1 告警，1097.08 s。包含生产、维护与历史套件。日志 `tmp/stage05-final-full.log`。 |
| 生命周期探针与独立负对照 | 正向 0，12.27 s。忽略 `info.live` 预期退出 1，8.11 s。 |
| AV 三路收包判据 | 0。实发不同地址、同为 225 字节的合法报文，接收器分别保留两个颜色。错误长度的反例被拒。 |
| 1800 帧基准 | 0，60.82 s，131.6 FPS，P50/P95/P99 为 7.23/11.03/14.91 ms。使用默认基准布局和 null 输出，计量渲染处理容量。 |

沙箱内首次 `--suite full` 在收集时报 3 个 Git Bash 初始化错误。使用本机 Git Bash 的首轮 full 退出 1，1950 通过、3 失败、1 跳过、1 告警，1397.11 s。失败为 Git Bash 托管音频探测超过 20 s，以及两次 FFmpeg 子进程创建失败（`WinError 1455`）。同一 Bash 用例及两个媒体用例独立复跑退出 0，3 通过，7.69 s。跳过项需要可用的目录 symlink。日志 `tmp/stage05-full.log`、`tmp/stage05-verified-full.log` 与 `tmp/stage05-affected-failures.log`。

### Jammy 真实组件与 Linux 套接字

```powershell
$distro = 'LightBelt-Audio-Jammy-20261129'
$repo = '/mnt/a/BaiduNetdiskDownload/LIGHT-BELT/.agent-worktrees/light-belt-cleanup-1108'
wsl.exe -d $distro -u root -- unshare --mount --net --pid --fork --mount-proc bash "$repo/tmp/stage04-wsl.sh" $repo av
wsl.exe -d $distro -u root -- unshare --mount --net --pid --fork --mount-proc bash "$repo/tmp/stage05-wsl.sh" $repo
wsl.exe -d $distro -u root -- unshare --mount --net --pid --fork --mount-proc bash "$repo/tmp/stage04-wsl.sh" $repo av output
```

私有 Jammy 环境第一次启动返回 Windows HCS `0x800705aa`。之后重试恢复，实际 AV 正向退出 0，日志覆盖约 125.38 s。实装 mpv 0.34.1、PulseAudio/parec 15.99.1、Weston 9.0.0 和 FFmpeg/ffprobe 4.4.2。定向 PCM 先后识别约 1800、300、1800 Hz，三路 UDP 独立判色。换轨到观察正确灯光用时约 3498 ms，seek 约 1409 ms，定向采集重启约 1643 ms。自然静音 RMS 为 0，融合蓝色码由 83 恢复至 146。AV 复跑使用真实私有 PA 服务、受控手机信号和软件 compositor。[复跑入口](../../tests/integration/audio-real-components/README.md)

独立 Linux 实际 TCP 查询与 DDP 测量中，九节点全正常、八超时及全超时的发布用时分别为 25.5、1015.1、1015.7 ms。32 节点中 24 个超时，整轮查询 2019.2 ms、管理写入 2046.3 ms，最后健康节点 POST 实际应用约 1060.7 ms。查询和写入峰值均为 19 个线程、24 个 fd，分别包含 3 个常驻观测相关线程和 8 个基线 fd。该负载下 UDP 查询期间 P95 33.7 ms、最大 33.8 ms，写入期间 P95 33.8 ms、最大 34.9 ms。九节点八超时对应 16/17 个峰值 fd，正常短窗口没有足够 UDP 样本。此 Jammy 镜像未安装 `avahi-utils`，发现映射由独立的 resolver 软件回归覆盖，现场 Avahi 版本和真实 mDNS 仍待采集。

Jammy WLED 正向全部退出 0，用时 36.27 s。节点 1 的实际 managed 动态样本在 3185.36 ms 内收到 92 帧，包间隔 P50/P95/最大为 33.80/38.53/39.40 ms，内容约 10.05 更新/s，最长重复 143.32 ms。静止负对照持续收到新序号，运动判据检出载荷停滞。AV 负对照抑制实际 DDP 输出，同时 sender 仍报告 `applied`。独立 `DDP_EXTERNAL_ORACLE` 检出无报文，预期退出 1，用时 31.55 s。一次 Linux 测量的夹具继承了忽略 SIGTERM 的进程设置，报告数值后退出超时。最终复跑已用可确定退出的测试夹具。原始证据在 `tmp/stage05-jammy-av.log`、`tmp/stage05-jammy-wled-final.log` 与 `tmp/stage05-jammy-av-negative.log`。

## 现场验证与阶段 08 交接

**NOT HARDWARE VERIFIED。** 授权台架先依照 [H5/H6](../current/rk3588-unified-acceptance.md) 核对运行提交、有效 Profile、实际网络接口和设备身份。逐节点记录 `avahi-resolve -4 -n wled-strip-<label>.local` 的 IP、主机和接收端的同时间窗 UDP 4048 抓包、HTTP `GET /json/si` 的 `info.ver/vid/arch/leds/live/lm/lip` 和 `state.on/bri/lor`（字段按版本实际提供）。从 WLED UI 核对固件构建、输出引脚、类型、分组/起点、色序、驱动/RMT/I²S、限流、刷新目标、实时超时、offset、gamma、force max brightness、override、同步配置以及 Wi-Fi 省电。保存相关字段与时序，完整设备配置可能包含凭据。

1. 用单节点先验证 WLED 本地恒定纯色和本地动态灯效。然后在同一节点单独输入恒定 RGB 与可预测连续移动轨迹的参考 DDP，最后分别测试 LIGHT-BELT 普通动态和影音联动。固定色阶段光学信号不应出现黑闪或串色。移动参考以插值的轨迹计算质心和明显停顿／跳跃，合法暂停与静态段分别核对。以同一外部时基记录参考像素、接收包和光学信号，可用接收端抓包加同步摄像，必要时加 GPIO/灯带信号和供电观测。
2. 其他节点正常时分别限制一个节点的 TCP 管理和 UDP 4048，保持另一通道可用。分别覆盖播放中、首次发现、离线重入、同名冲突、DHCP 换址与旧址重用、网络换接及 Host 重启。未受影响节点应持续接收当前正确内容，已确认新地址后旧地址不再收当前帧。对应的零亮度应接收全黑数据，自主离开实时模式之后也应核对现场。显式关灯先检查没有后续旧非黑帧，再确认当代 `state.on=false`、`info.live=false` 与实际熄灭，含关灯期间加入、外部 WLED 操作和迟到控制。只在批准的隔离台架进行故障注入。
3. 分别记录第一个缺失的边界。渲染序号与内容时间落后先查 Host；Host 发出而 WLED 未收先查网络；接收正确而 GPIO 未刷新查实时模式／WLED；总线数据正确但显光不一致查像素映射、电源、接地、信号或灯带。重跑九节点负载与 WLED Audio Sync 组播对照，采集 `mpv time-pos`、主机单调时钟、内容时间/校验、DDP 提交和接收序号与时间、设备刷帧及光学时间。阶段 08 按采样窗口报告重复内容最长持续、P50/P95/P99/最大间隔、跨节点偏差、HTTP 从发起到设备实际应用的时间、批次发布及 Host 持锁时长。正式体验阈值仍由阶段 08 的目标负载和现场数据决定。

阶段 00–04 的现场未结项按各自报告继续保留。F04 的实机显光连续性、现场固件构建和实际关灯，及节点 3 的物理像素映射仍需各自证据。部署沿用现有生成快照机制与正常重启流程。回滚到批准版本时重新生成该版本的 runtime Profile，成对核对实际灯带配置和模板组数。

## 修改文件

- Host 管理和周期轮询使用 `host_services/engine_adapter.py`、`host_services/main.py`、`host_services/wled_brightness.py`。
- 生产拓扑由 `config/profiles/rk3588-host-service.yaml` 声明。随之校正的现行文档为 `CLAUDE.md`、`README.md`、`docs/CLOSED_LOOP_SPEC.md`、`docs/IMPLEMENTATION_PLAN.md`、`docs/current/README.md`、`docs/current/SHOW_AUTHORING_TEAMMATE_MANUAL.md`、`docs/current/cabin-lighting-v3-operator-guide.md`。
- 回归使用 `tests/test_control_api.py`、`tests/test_single_strip_live_showcase.py`、`tests/test_wled_nine_node_profiles.py`。真实组件和回环探针位于 `tests/integration/audio-real-components/` 的 `probe_av_sync.py`、`probe_wled_management.py`、`probe_wled_motion.py`。
- 阶段记录为本报告。原始时间序列和复跑日志在工作树的忽略目录 `tmp/`，不影响部署和回滚。

## 节点 3 像素配置补充验收

基线 `53a515a07c6348f1d09c92444b2c55ce221bd48b`。设备清单 42 的 35 像素要求经确认归属现有 `strip_44`。生产模板调整节点 3 的逻辑像素数并同步现行文档。发布时由正常的 Avahi 发现入口从模板生成 runtime Profile。现场验收应读取该节点的实际 WLED 像素配置，并确认 35 组全长从首像素到尾像素按正确顺序显光。**NOT HARDWARE VERIFIED。**

- 配置前专项退出 0，6 通过，3.86 s。将独立期望改为 35 后，旧模板的生成配置回归按预期退出 1，用时 2.62 s，唯一差异为 `strip_44` 仍为 10。
- 配置、mDNS 生成、DDP 字节、单灯带节目与 APP V1 专项退出 0，60 通过，38.25 s。生成 Profile 到接收地址的逐节点断言核对节点 3 的完整 RGB24 负载为 105 字节。
- 九节点 Windows 动态回环退出 0，用时 16.51 s。生产 managed sender 到节点 3 的独立接收器收到 77 个动态帧，覆盖 32 个不同像素位置，轨迹误差至多一像素。静止负对照被检出。
- 最终 Windows 默认生产套件退出 0，1652 通过、1 跳过、1 告警，211.96 s。跳过项依赖目录 symlink。对生产模板另做 YAML 结构比较，唯一差异为 `strip_44.pixel_count` 从 10 改为 35。

```powershell
$env:LIGHT_BELT_BASH = 'A:\Git\Git\bin\bash.exe'
$env:PYTHONPYCACHEPREFIX = "$PWD/tmp/stage05-full-pyc"
$env:OPENBLAS_NUM_THREADS = '1'
$env:OMP_NUM_THREADS = '1'
.\.python\Scripts\python.exe -m pytest -q --tb=short tests/test_wled_nine_node_profiles.py tests/test_resolve_nodes.py tests/test_single_strip_live_showcase.py tests/test_phase32_topology_ddp.py tests/test_current_deployment_docs.py tests/test_app_host_api_v1_freeze.py --basetemp tmp/stage05-strip44-target
.\.python\Scripts\python.exe -m pytest -q -ra --tb=short --basetemp tmp/stage05-strip44-production
$env:PYTHONPATH = (Get-Location).Path
.\.python\Scripts\python.exe tests/integration/audio-real-components/probe_wled_motion.py
```

工作树原始日志为 `tmp/stage05-strip44-target.log`、`tmp/stage05-strip44-production.log` 和 `tmp/stage05-strip44-motion.log`。
