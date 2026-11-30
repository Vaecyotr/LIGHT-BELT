# LIGHT-BELT 阶段 03 · 播放器生命周期、显示会话与停止控制

实施日期 2026-11-30（Asia/Singapore）。分支 `1125-full-update`，起点为干净工作树 `251007d4b9fca731ffa3676140ab4a3842e1dfb9`。远端同名分支实查为 `bb535dc3ac962df01b5be434751dea8fd98e7045`，审计参考 `1126` 为 `58b39e4188145a5fde3dc0081414b2cae6420374`。阶段 00 的功能独立健康判据、阶段 01 的实际 PulseAudio 图与定向 PCM、阶段 02 的手机准入及获选路由是本阶段验收依据。APP V1 路由、控制意图和 Phase 40 Show 作者合同继续适用。 [阶段 00](stage-00-runtime-baseline.md) · [阶段 01](stage-01-audio-output-policy.md) · [阶段 02](stage-02-bluetooth-admission-and-recovery.md)

## 技术判决

| 问题 | 判决 | 证据与处理 |
| --- | --- | --- |
| N09 · D/S1 | **修复停止故障传播和成功误报。** | 旧实现遇到 `on_playback_stop` 抛错即返回，跳过 mpv。生产 `ManagedAdapter.on_playback_stop` 负责星空顶触发线程及 UDP 提交，真正的 sender 退出在 `_reconcile_lighting`，旧包装器会将后者的故障吞成停止成功。现在撤销节目代际，先独立停止节目媒体，再收敛灯光角色并收尾辅助设备。真实 mpv 先读回 `idle-active`。IPC 拒绝、读回不可用或没有进入 idle 时，仅回收 Host 拥有的进程。灯光收尾拒绝仍返回 `ENGINE_UNAVAILABLE`，未确认媒体停止返回 `MPV_UNAVAILABLE`。星空顶 UDP 提交失败沿用 `auxiliary_error` 和 WS 错误事件。重试可继续收尾。 |
| F06 · D/S2 与 C/S2 | **修复换片事件锁阻塞，保留切换合同。** | 旧播放器 `end-file(stop)` 或 `idle` 先到时，观察线程会等持锁的开播请求，阻塞真正的新 `file-loaded`。读取线程现在先处理加载所需事件，忽略与当前 entry 无关的消息；其余终止或暂停更新仍由会话锁保护。切换前预检失败让 A 继续。B 已受理后的失败回待机或报明确错误。恢复 A 属于产品选择，当前由用户重新选择。 |
| N06 · C/S2 | **保留显示会话和黑幕合同，修复已换会话的播放器复用。** | 无图形会话时 Host、PA、手机与手动灯光各自可用。首次本地节目播放（含纯音频）仍使用同一全屏黑幕播放器。Jammy 的真实无视频 mpv/PA 已证明纯音频解码与 AO 本身可脱离显示。允许无屏首播将改变部署产品合同，当前保留显示门槛。确认新图形会话后，旧会话播放器被回收。仅检测到断屏时，已存播放器和时钟可以继续。 |
| N12 · D/S1 | **修复 1×1 误放行，软件可控降级通过验证。** | 启动、复用、例行观察和安装专项统一加入实际 OSD 窗口宽高。已连接且存在逻辑输出时，当前选中视频的同一媒体代际连续两次看到单像素边，退役拥有的播放器并发出播放中断。新播放器只恢复到黑幕待机，用户可重新开播。真实 Weston 1×1 启动被拒绝，正常窗口截图 800×600 与 960×540 通过。现场触发机制及 NanoPC 物理恢复仍 **NOT HARDWARE VERIFIED**。 |

生产入口 [playback router](../../host_services/routers/playback.py) · [播放器与会话](../../host_services/engine_adapter.py) · [辅助设备与 sender](../../host_services/managed_adapter.py) · [验收判定](../../host_services/runtime_health.py)

## 状态及所有者

```mermaid
stateDiagram-v2
    [*] --> Waiting
    Waiting --> Idle: 有效图形会话与输出，IPC 和 VO 就绪
    Idle --> Loading: 预检通过，建立新代际
    Playing --> Loading: 切换或重播，建立新代际
    Paused --> Loading: 切换或重播，建立新代际
    Loading --> Playing: 当前 entry 已加载，选轨、定位和灯光准备，释放 pause
    Loading --> Idle: 失败并确认媒体清理
    Loading --> Error: 失败且清理未确认
    Playing --> Paused: pause
    Paused --> Playing: resume
    Playing --> Playing: seek，重置追随准备
    Playing --> Idle: Stop 或当前 entry EOF
    Paused --> Idle: Stop
    Playing --> Error: 进程退出或持续退化窗口
    Paused --> Error: 进程丢失或持续退化窗口
    Error --> Idle: 清理或恢复待机窗口
    Error --> Loading: 用户明确重新开播
```

图中 `Waiting`、`Idle` 表示播放器状态。预检还未进入 `Loading`，拒绝时当前节目保持。恢复黑幕只改变播放器待机状态，公开播放状态可保留 `error` 供操作者看到中断，直至明确播放或停止。当前 `show_id` 和最后位置可能保留作中断诊断，实时节目所有权由 `_session_show` 和当前代际决定。

| 所有者 | 证据与生存期 |
| --- | --- |
| mpv | `time-pos`、`seeking`、`pause`、`aid`、`track-list`、`idle-active`、`current-ao` 与窗口由实际 IPC 回读。`loadfile replace` 回执是 playlist 操作，`file-loaded` 是另一事件。`start-file` 与 `end-file` 由该实例内的 `playlist_entry_id` 关联。`stop` 设置 `PT_STOP`，销毁和 idle 随播放主循环完成。 [mpv 0.34.1 命令和事件](https://github.com/mpv-player/mpv/blob/v0.34.1/DOCS/man/input.rst) · [命令实现](https://github.com/mpv-player/mpv/blob/v0.34.1/player/command.c#L4916-L4934) |
| Host | `_mpv_proc` 是被启动的子进程句柄。Linux `SO_PEERCRED` 验证同 UID 与实际 PID，拒绝外部 live socket。只清理确认为无人监听且 inode 相同的本地 IPC socket。事件 socket 在旧代际设置失效标记后主动 shutdown，避免在会话锁内等待可能需要该锁的旧 reader。 |
| Managed sender | 一个 sender 消费 `video_generation`、`seek_generation`、`await_media` 和真实 mpv IPC 时间。换片时 `hold_show_for_media_change` 让旧显示引擎等待切换；新的节目就绪再释放媒体。停止后 follow 回到当前手机音乐或空闲，手动和关灯意图继续生效。星空顶 UDP toggle 的结果需要现场独立观察。 |
| PA/用户偏好 | 实际声源由 PA 流身份、PA 再启动代际、实际 sink 和阶段 02 唯一获选手机决定。用户音量/静音属于持久偏好，临时节目门控属于路由。播放器新建仍以保护性空设备/静音开始，确认当前流和正确 sink 后读取并应用偏好。 |

## 停止与切换故障矩阵

| 输入／故障 | 软件边界上的独立结果 |
| --- | --- |
| A → 缺失或损坏 B | 真实 ffprobe 和文件检查拒绝 B。独立 IPC 的 A 路径及代际不动。 |
| A → B 的 ffprobe 通过，随后删除 B | 真实 mpv `loadfile` 接受之后发出加载失败，Host 返回 `MEDIA_NOT_READY`。读取 `idle-active=true`、`time-pos` 不可用、旧程序 sink-input 列表无该 PID。下一次播放成功。 |
| A 暂停 → B 定位播放，随后连续切换与同节目重播 | 暂停时两个 `time-pos` 样本相等。B 从请求位置开始，退出暂停。连续切换复用一个 PID，仅当前 observer 保留。注入 A 的延迟 EOF 后 B 继续。内嵌、外接和无音轨视频由实际 `track-list` 核对。 |
| seek／新 sender 启动／resume 失败 | 明确错误并清理节目。复用拥有进程的 stop 确认路径。专项受控测试覆盖拒绝及清理，Jammy 真媒体覆盖正常 seek 与实际加载失败。 |
| sender 关闭抛错 | 真 mpv 停在 idle，媒体时钟不可用，PA 移除该 PID 的输入流。接口说明灯光收尾失败，可再发停止。负对照抑制媒体停止，仍收到 `ENGINE_UNAVAILABLE`，独立 idle 断言失败。 |
| mpv 停止 IPC 拒绝 | 确认终止拥有进程并清理 socket。真实 managed sender 的同一 PID 在停止后继续发送新的红色 DDP 帧，独立本地接收器随后收到显式关灯生成的黑帧，sender 退出。下一次开播用新 mpv PID，43% 音量和用户静音继续应用。 |
| 用户停止与晚到事件 | 停止先使当代观察失效，关闭旧 reader，灯光追随节目解除。集成探针在真实换片加载前提交停止，验证已在处理的开播与停止由会话锁排序、最终实际 idle、旧 reader 退出。停止取得锁后无旧节目自动重播。已排队请求的最坏等待时间仍受 ffprobe、IPC 和 sender 等同步边界影响，交阶段 08 测量。 |
| 持续 1×1 或确认新的图形会话 | 退役拥有的当前播放器，保留其他角色和用户意图，按现有节奏等待新待机。窗口恢复负对照抑制旧进程退役，真实进程存活断言失败。 |

## 显示会话与长期运行

- **服务与用户会话。** 安装器启用 `loginctl enable-linger`。Jammy systemd 249 的 linger 使 user manager 在开机建立、登出后继续。Host 由用户 `default.target` 启动，依赖 PA socket，`Restart=on-failure` 以主进程退出为条件。SSH 会话退出与 GNOME compositor 和 user service 是不同事件。GDM 自动登录是系统独立配置，由现场核对。GNOME 登录项将当次 `WAYLAND_DISPLAY`、`XDG_SESSION_TYPE` 和可用的 `XDG_SESSION_ID` 导入 manager，既有 Host 每次查询 manager 当前值。GDM greeter 或远端 shell 本身不会满足 `Type=wayland`、`Class=user`、同 UID、`Active=yes` 与有效环境这组条件。 [Jammy loginctl](https://manpages.ubuntu.com/manpages/jammy/man1/loginctl.1.html) · [GNOME 自动登录](https://help.gnome.org/system-admin-guide/login-automatic.html) · [Host unit](../../systemd/user/light-belt-host.service) · [会话登录项](../../scripts/deploy/rk3588/start-host-session.sh)
- **连接与输出。** Wayland socket 使客户端有机会连接 compositor。Mutter `GetCurrentState` 的逻辑显示列表证明已配置逻辑输出。DRM `status=connected` 证明发现了物理连接。当前探针分别读取两项，未按 connector 逐一关联；多屏、禁用输出、锁屏、显示器电源和唤醒场景仍需观察实际选中屏幕。Mutter `42.9` 是 Jammy 参考版本，具体 RK3588 BSP 和补丁以现场为准。GNOME 42 上游 schema 的 session idle 默认 300 s，settings daemon 的 AC 无活动默认 1200 s `suspend`。Ubuntu/BSP 与用户有效配置可能覆盖 schema。部署脚本显式设置 idle-delay=0、AC sleep=0/`nothing`、禁用自动锁屏。手动锁屏、显示器电源、休眠及 compositor 退出仍是独立事件。 [Mutter 42.9](https://github.com/GNOME/mutter/blob/42.9/data/dbus-interfaces/org.gnome.Mutter.DisplayConfig.xml) · [GNOME 42 session 默认](https://github.com/GNOME/gsettings-desktop-schemas/blob/42.0/schemas/org.gnome.desktop.session.gschema.xml.in) · [GNOME 42.1 电源默认](https://github.com/GNOME/gnome-settings-daemon/blob/42.1/data/org.gnome.settings-daemon.plugins.power.gschema.xml.in) · [本机部署设置](../../scripts/deploy/rk3588/apply-kiosk-session.sh)
- **窗口与出图。** xdg-shell 的 configure/ack 与真实播放器 VO 重配置有各自的时序。mpv 0.34.1 Wayland 后端根据 xdg-toplevel、全屏目标和输出 scaling 调整窗口。`osd-dimensions` 是最后已知 VO 绘制区，隐藏或未建立时可能不可用或为占位值。`vo-configured`、`fullscreen` 和 `gpu-context` 可同时正常而窗口退化。状态观察记录尺寸，未知时 `mpv_vo=false`。刚启动沿用已有约 3 s 的 readiness 等待。运行时复用已有媒体观察周期，用两个同代际连续、明确的单像素观测排除一次 resize。没有已配置输出或实际选中视频时，不用该条件强制中止媒体。尺寸判断与内容亮度及源分辨率无关。 [xdg-shell](https://gitlab.freedesktop.org/wayland/wayland-protocols/-/blob/1.24/stable/xdg-shell/xdg-shell.xml) · [mpv 0.34.1 OSD 属性](https://github.com/mpv-player/mpv/blob/v0.34.1/DOCS/man/input.rst) · [Wayland 后端](https://github.com/mpv-player/mpv/blob/v0.34.1/video/out/wayland_common.c#L703-L817)
- **历史前提。** `b603277` 修复旧的固定窗口几何，`bd23539` 引入 GNOME 会话感知服务，`63faa9b` 把连接/逻辑输出检查纳入生产播放器准入。保留 `--no-config` 和已有 session/IPC 归属保护，分别隔离用户配置和外部进程。已有闲时播放器重试按 1–30 s 退避，支持会话后到或重建失败。`d4d9fd9` 的事件观察是用实际 `file-loaded` 避免把命令回执当完成；在生产路径修正了不相关事件阻塞加载的环节。旧现场事件线程补丁未触碰 Wayland 配置，缺少能将该补丁与黑屏触发联系起来的实测。
- **版本与观察机制。** Jammy arm64 包为 mpv 0.34.1，Noble 的 systemd 首要版本为 255，当前设备以实装包和 BSP 为准。mpv 0.38 增加了 `loadfile` 插入索引参数，后续版本的每文件选项位置不同。现有 `loadfile path replace` 可避免这一差异。从 mpv 0.33 起，目标轨不存在时会在初始化重置为 auto，旧版本的轨选择行为不同。Host 主动重置 `aid=auto`，并以 `track-list` 验证外轨。Mutter 提供 `MonitorsChanged` 可作为未来降低探测量的来源；该信号不足以证明 logind 身份、DRM 连通和 mpv 窗口。现有观察周期同时维护媒体状态与空闲恢复，对事件化重构的收益可先按阶段 08 的实际负载判断。 [Jammy mpv](https://packages.ubuntu.com/jammy/arm64/mpv) · [Noble loginctl](https://manpages.ubuntu.com/manpages/noble/man1/loginctl.1.html) · [mpv 参数变化](https://mpv.io/manual/stable/#command-interface-loadfile) · [Mutter 42.9 接口](https://github.com/GNOME/mutter/blob/42.9/data/dbus-interfaces/org.gnome.Mutter.DisplayConfig.xml)

现场 2026-11-30 的旧版本 `e6e19059` 记录了正确媒体、视频与音轨、推进的时钟、正常 VO 和有声音灯光，但 window 截图与 OSD 均为 1×1。内容截图仍为 1920×1080，8-bit 滤镜和切换 fullscreen 未恢复该实例，重启 Host 后恢复。对照中的独立播放器和强制窗口已在同一现场显示有效画面。保留开机配合、显示变化、长运行及 EGL/驱动交互为待查路径。软件修复针对已证实的失效判据和可重新取得控制的降级，现场触发根因仍待采证。

自动重新加载旧节目会在未知剩余时间、音轨、门控及用户操作下再次产生声光。当前退役再待机方案复用既有单播放器和偏好生命周期，自动恢复的单位是黑幕播放器。重复的 1×1 或会话一直不可用将继续显示错误，节目需要下一次明确请求。保留重配与无缝续播为有现场条件和明确产品合同时可比较的方案。

## 复跑与证据

Windows 使用仓库 `\.python\Scripts\python.exe`，已核验 `PROJECT_PYTHON_OK`。从工作树根目录执行。

```powershell
$env:LIGHT_BELT_BASH = 'A:\Git\Git\bin\bash.exe'
$env:PYTHONPYCACHEPREFIX = "$PWD/tmp/stage03-full-pyc"
.\.python\Scripts\python.exe -m pytest -q --suite full -ra --tb=short --basetemp tmp/stage03-final-stable-full
.\.python\Scripts\python.exe -m pytest -q --basetemp tmp/stage03-closeout-target --tb=short `
  tests/test_host_playback_contracts.py tests/test_mpv_adapter.py tests/test_rk3588_wayland.py `
  tests/test_program_audio_recovery.py tests/test_host_runtime_lifecycle.py tests/test_host_production_contract.py `
  tests/test_host_service_api.py tests/test_host_update_health.py tests/test_current_deployment_docs.py
.\.python\Scripts\python.exe -m pytest -q --basetemp tmp/stage03-final-boundary --tb=short `
  tests/test_host_ws_state.py tests/test_rk3588_wayland.py tests/test_app_host_api_v1_freeze.py
```

Jammy 环境是 Windows WSL2 的 x86_64 Ubuntu 22.04.5。使用实际 mpv `0.34.1-1ubuntu3`、PulseAudio `15.99.1`、Weston `9.0.0`、FFmpeg `4.4.2` 和私有 D-Bus。Weston 使用独立 headless backend、kiosk shell 和 Mesa 软件 GL。证据来自实际窗口 PNG 的尺寸和像素、隔离 PA 的定向 `parec`，以及真实 sender 到本地独立接收器的 DDP 数据报。受控条件是 seat、DRM 存在性、sender 故障和运行中 1×1 属性。实际退出 compositor 后分别用新会话身份和同一身份重启，核对旧 mpv 退出、新待机建立。私有 D-Bus 使用受控 BlueZ 对象。测试系统模式 PA 为隔离配置，现场使用原生用户级 PulseAudio。 [集成入口和负对照命令](../../tests/integration/audio-real-components/README.md)

隔离 WSL 复跑使用同一个 Git 中的入口。在专用 Jammy 中具备 Dockerfile 声明的包及 Python 模块后，设定 `REPO` 指向工作树的 WSL 路径，以 root 启动临时 mount/net/PID 命名空间。已运行的本机包装脚本是工作树 `tmp/stage03-wsl.sh`。它将工作树 bind 到 `/work` 并设为只读，将 `/run`、`/tmp` 挂到 tmpfs，只在当前命名空间用 `ip link set lo up` 启用回环，再运行 `/work/tests/integration/audio-real-components/run.sh`。附加参数 `1 0` 抑制节目停止，`0 1` 抑制窗口退役。Docker 路径包含相同测试与隔离。

```powershell
$distro = 'LightBelt-Audio-Jammy-20261129'
$repo = '/mnt/a/BaiduNetdiskDownload/LIGHT-BELT/.agent-worktrees/light-belt-cleanup-1108'
wsl.exe -d $distro -u root -- unshare --mount --net --pid --fork --mount-proc bash "$repo/tmp/stage03-wsl.sh" $repo
```

| 验证 | 证据 |
| --- | --- |
| 修改前专项基线 | 退出 0，114 通过、1 告警，33.24 s。 |
| 旧实现反例 | N09 停止及 sender 错误报告退出 1，2 项预期失败，4.35 s。F06 读取旧事件时退出 1，1 项预期失败，3.41 s。N12 就绪及运行时判据退出 1，4 项预期失败，6.95 s。 |
| Windows 受影响合同专项 | 退出 0，223 通过、1 告警，47.19 s。窗口/WebSocket/APP V1 边界复测退出 0，49 通过，6.93 s。 |
| Windows 完整套件中间对照 | 首次退出 1，1940 通过、2 失败、1 跳过，961.24 s。修正 idle 会话守卫后退出 1，1941 通过、1 失败、1 跳过，896.84 s。剩余失败是 WS 测试替身缺 `osd-dimensions`，补齐真实 IPC 合同后专项通过。 |
| 最终 Windows 完整套件 | 退出 0，1942 通过、1 跳过、1 告警，954.61 s。跳过原因是目录 symlink 不可用，告警来自 Starlette TestClient 的 `httpx` 弃用提示。日志 `tmp/stage03-final-full.log`。 |
| WSL 实际组件，正向第一轮 | 退出 0，110.08 s。窗口 800×600 和 960×540，Weston 1×1 启动拒绝。内嵌及外轨定向 PCM RMS 分别 795.43 和 767.06，F02 恢复后 5591.10。日志 `tmp/stage03-integration-final.log`。 |
| WSL 实际组件，加测排队停止 | 退出 0，116.59 s。停控在加载进行中提出，最终独立验证 idle、时钟不可用及观察线程退出。内嵌、外轨定向 PCM RMS 为 795.49、768.29。私有 D-Bus、路由排他和 F02 恢复均通过。日志 `tmp/stage03-closeout-integration.log`。 |
| 最终 WSL 实际组件 | 退出 0，120.70 s。内嵌、外轨定向 PCM RMS 为 795.37、767.10，F02 恢复为 5262.59。独立 UDP 验证停止故障时红帧继续、关灯后安全黑帧。同会话 compositor 重启、新会话替换、真实 1×1 启动拒绝和同素材切换前后描述符检查均通过。日志 `tmp/stage03-final-components-recheck.log`。 |
| 最终 WSL 负对照，各自直接退出 | 节目停止退出 1，25.54 s，独立 IPC `STOP_IDLE_ORACLE` 检出仍在播。窗口退役退出 1，31.71 s，`WINDOW_RECOVERY_ORACLE` 检出原进程依然存活。日志 `tmp/stage03-final-negative-stop.log`、`tmp/stage03-final-negative-window.log`。 |
| WSL 播放器压力采样 | 退出 0，100 次连续切换及 5 次暂停、停止、重播用时 18.56 s。相同活跃视频的前后样本中，Host `6` 和 mpv `13` 个文件描述符均无变化。一个 mpv PID 贯穿，停止后事件观察线程清空。常规集成也检查连续切换的相同计数。日志 `tmp/stage03-stress.log`。 |
| WSL 全黑内容对照 | 退出 0。全黑视频的实际窗口为 800×600，窗口截图解码后像素最大值为 0，两次观察均保持显示就绪及播放状态。日志 `tmp/stage03-black-content.log`。 |

## 阶段 04、08 与现场移交

- **阶段 04。** 真实时钟从 mpv `time-pos` 取样，直接读取 `pause` 与 `seeking` 获得播放器状态。REST 起播响应中的 `position_ms` 可以来自请求定位，随后的观察才提供播放器实测位置。把播放器进程、媒体 `_session_generation`、observer `audio_epoch`、PA server cookie 与流代际绑定，再检查选中音轨、实际 `current-ao`、程序 gate、用户静音和定向 PCM。用正式 control API 的 `program_audio` 观察当代状态。切换保留音轨重置与外轨选择，真实无声视频可以有有效时钟、视频与灯光。恢复待机期间没有当代节目音轨可供分析，不能复用上一代 PCM。N08/N10 的来源仲裁、PCM 完整恢复及实机出声由对应阶段验收。 [Host control API](../reference/host-control-api.md)
- **阶段 08。** 会话锁仍覆盖现有同步的预检、起播、seek 和部分故障收尾。以实际串行请求延迟、已取消 reader 的 fd 和 thread 数、状态轮询抖动及 sender 重配置时序为输入，区分阻塞控制与仅延后观察。现有 watcher 与 mpv 事件各有活跃条件，旧事件读线程导致的换片锁阻塞已在此阶段修复。
- **阶段 11 与现场放行。** **NOT HARDWARE VERIFIED**。批准的新版本和真实 `pi` GNOME 会话上做下表检查。旧版重启恢复仅说明该实例可通过重建复归。Weston 结果不能签发实际 HDMI 显像、RT5616 扬声器、WLED 或蓝牙链路。

| 在 NanoPC-T6 本地终端执行 | 观察及通过条件 |
| --- | --- |
| 无 SSH 的冷启动，未登录；GDM 自动或手动登入；登入后断开 SSH | 记录同一 boot ID、Host PID 和 PA 状态；图形登录前独立控制和手机可用，登录后会话选中、黑幕与有声视频成立。SSH 连接退出后重复节目切换。 |
| 屏幕关电／接回，HDMI 插拔，锁屏／解锁，休眠／唤醒，登出／重登，compositor 或 mpv 异常退出 | 每次选择待机、播放与暂停之一，再重复代表性的另一状态。保留 `time-pos`、`pause`、VO/尺寸、媒体代际、IPC、PA 流、实际屏幕、声音与灯光的同步样本。实际无屏有明确状态，能够保留合法声音与控制。重新获得会话后黑幕或正常画面可恢复，节目中断可重新播放。记录恢复等待、mpv/sender PID、线程与 socket 数。 |
| 1×1 回归及长稳 | 用有声且有非黑画面的已知片段；采正常黑幕、黑色视频、至少两个显示模式、短暂 resize 与长稳。若再遇黑屏，在恢复前采 window 与 video 截图、尺寸、Mutter 和 DRM、真正物理屏幕、PA 及 Kernel/Mutter 日志。核对异常不会持续报健康，退役后的正常播放真实显示。 |
| 代表性的部分停止与切换故障 | 只在批准台架执行故障注入。断开已知星空顶或 sender 的受控替身时发停止，核对实际节目静止、定向 PCM 与物理声音消失，同时独立手机和灯光控制可用。替换后核对当前画面、节目的 PA 流、获选手机、电源和显光。正常、失败、再次停止/播放各记录控制回执及物理效果。 |

在目标硬件记录已批准的运行提交、时间及实际包版本。以下命令只读取当前运行态，本机 TLS 使用可信配置的地址。现场顺序和 PCM 取样复用 [H1–H6](../current/rk3588-unified-acceptance.md) 与阶段 01、02 的台架规范。

```bash
cat /proc/sys/kernel/random/boot_id
uname -a
dpkg-query -W systemd gdm3 gnome-shell mutter gnome-settings-daemon mpv pulseaudio ffmpeg
systemctl --user show light-belt-host.service -p MainPID -p NRestarts -p ActiveState -p SubState
loginctl show-user "$USER" -p Linger -p Display
sid=$(loginctl show-user "$USER" -p Display --value)
if [ -n "$sid" ]; then
  loginctl show-session "$sid" -p Type -p Class -p Active -p State -p LockedHint -p Remote
fi
systemctl --user show-environment | grep -E '^(XDG_SESSION_ID|XDG_SESSION_TYPE|WAYLAND_DISPLAY)='
gsettings get org.gnome.desktop.session idle-delay
gsettings get org.gnome.desktop.screensaver lock-enabled
gsettings get org.gnome.settings-daemon.plugins.power sleep-inactive-ac-type
gsettings get org.gnome.settings-daemon.plugins.power sleep-inactive-ac-timeout
gdbus call --session --dest org.gnome.Mutter.DisplayConfig --object-path /org/gnome/Mutter/DisplayConfig --method org.gnome.Mutter.DisplayConfig.GetCurrentState
for f in /sys/class/drm/card*-*/status; do printf '%s ' "$f"; cat "$f"; done
ps -C mpv -o pid,ppid,etimes,nlwp,args
ss -xl | grep -E 'wayland|light-belt/mpv.sock'
.venv/bin/python -m host_services.runtime_health --mpv-socket "$XDG_RUNTIME_DIR/light-belt/mpv.sock"
host_pid=$(systemctl --user show light-belt-host.service -p MainPID --value)
if [ "$host_pid" -gt 0 ]; then find "/proc/$host_pid/fd" -maxdepth 1 -type l | wc -l; fi
curl -fsS http://127.0.0.1:8443/api/v1/status
curl -fsS http://127.0.0.1:8443/api/v1/playback/state
curl -fsS http://127.0.0.1:8443/control/state
journalctl --user -b -u light-belt-host.service --no-pager -n 200
```

节目与显示状态需要同时取样时，可用安装环境的直接 IPC 读取。在同一个 boot 中对故障前、故障后和恢复后三次运行，并与真实屏幕摄录、定向 PCM 和灯光观测对齐。

```bash
.venv/bin/python - <<'PY'
import os
from light_engine.media.mpv_adapter import MpvIPCAdapter, MpvIPCError

player = MpvIPCAdapter(f"{os.environ['XDG_RUNTIME_DIR']}/light-belt/mpv.sock")
try:
    for prop in (
        "path", "playlist", "idle-active", "time-pos", "pause", "seeking",
        "aid", "track-list", "current-ao", "mute", "volume", "vo-configured",
        "fullscreen", "display-names", "osd-dimensions",
    ):
        try:
            print(prop, player.get_property(prop))
        except MpvIPCError as exc:
            print(prop, str(exc))
finally:
    player.close()
PY
```

## 修改范围与回滚

- 播放器、停止和显示生命周期由 [engine_adapter.py](../../host_services/engine_adapter.py) 实施。安装和运行时共用 [runtime_health.py](../../host_services/runtime_health.py) 的窗口解释。操作语义更新在 [Host 控制接口](../reference/host-control-api.md)。
- Windows 回归覆盖 [播放合同](../../tests/test_host_playback_contracts.py)、[Wayland](../../tests/test_rk3588_wayland.py) 和 [WebSocket 进度](../../tests/test_host_ws_state.py)。
- Jammy 增加 [播放器集成探针](../../tests/integration/audio-real-components/probe_playback.py)，由 [run.sh](../../tests/integration/audio-real-components/run.sh) 启动。[Dockerfile](../../tests/integration/audio-real-components/Dockerfile) 声明真实组件及渲染依赖，[集成说明](../../tests/integration/audio-real-components/README.md) 记录运行和负对照。

修改不要求迁移已有配对、PA 或用户偏好数据。部署回滚按现有事务流程使用此前批准的提交。Weston 仅加入软件集成环境依赖，现场系统包跟随此前批准的部署合同。
