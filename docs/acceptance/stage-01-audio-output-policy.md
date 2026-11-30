# LIGHT-BELT 阶段 01 · 声卡输出与系统音频策略

执行日期 2026-11-29 至 11-30（Asia/Singapore）。工作分支 `1125-full-update`，HEAD `58b39e4188145a5fde3dc0081414b2cae6420374`。执行前重新核实 `origin/1126` 为同一提交，`origin/1125-full-update` 为 `bb535dc3ac962df01b5be434751dea8fd98e7045`。阶段 00 的 9 个已跟踪文件改动与交接报告保留在工作树。阶段 01 变更留在同一工作树，未暂存、提交或推送。阶段 00 的独立功能健康合同、`ffmpeg` 安装和 `ffprobe` 诊断继续生效。[阶段 00 基线](stage-00-runtime-baseline.md)

## 判决

| 问题 | 技术判决 | 观察与验收边界 |
| --- | --- | --- |
| N01 · D/S1 | **已确认并修复 Host 恢复逻辑。** 连续三次未发布 sink 时，旧逻辑永久阻断同代际、同卡、同 profile 的下一次尝试。新逻辑保留初始 2 s 沉降间隔，第三次后每 30 s 至多尝试一次。该卡已有 PA 录音流连接时暂停 profile 变更。 | Windows 反证覆盖同身份解故障和保护录音。Jammy 真实 `parec` 和虚拟 sink 验证保护与恢复，恢复后的 RMS 为 6364.06。卡与 profile 控制边界受注入，RK3588 ALSA、RT5616 和声学验收待现场。 |
| N02 · D/S1 | **已确认并修复跨 sink 误判。** 旧扫描从整个 PA 图推断目标冲突，并可能把原生协议模块下的不同 client 相互关联。新判据从实际输出回溯播放、监视器和转发模块。正常运行中发现目标竞争时，Host 保持节目门控并让出自有的手机路由。 | Windows 判别用例覆盖独立 sink、只录不播、同目标竞争、未知 capture、图变化与转发。Jammy 对照由真实 mpv、PulseAudio 和 PCM 给出，实际蓝牙耳机、手机和 RT5616 待现场。 |

## 拓扑、默认行为与保护理由

现场预期链路为板级 I²S/codec 与 ALSA PCM/control → 用户级 PulseAudio `module-udev-detect`/`module-alsa-card` → card/profile/port → sink → 耳机插孔及下游音响。输入路径反向经 ALSA source 对应 PA source。UCM 若命中该卡的配置，会选择 verb、PCM 与 mixer 路径，并在相应配置下把 jack control 映射为 port 状态。无可用 UCM 时，PA 使用自己的 profile set 和 mixer paths，具体可见的 profile/port 取决于实际 BSP、ALSA 与发行版配置。FriendlyElec `nanopi6-v6.1.y` 的一个 NanoPC-T6N 板级文件把 RT5616 接到 I²S，给出独立插孔检测 GPIO 和麦克风路由。对应 codec 驱动含双向 DAI、DAPM 和 suspend/resume regcache 流程。板号、正在运行的设备树、codec 供电和插孔是否真的改变可用性须现场核对。[ALSA UCM 规范](https://www.alsa-project.org/alsa-doc/alsa-lib/group__ucm__conf.html) · [PA ALSA 模块 15.99.1](https://github.com/pulseaudio/pulseaudio/blob/v15.99.1/src/modules/alsa/module-alsa-card.c) · [FriendlyElec 板级源码](https://github.com/friendlyarm/kernel-rockchip/blob/nanopi6-v6.1.y/arch/arm64/boot/dts/rockchip/rk3588-nanopi6-rev08.dts) · [FriendlyElec RT5616 驱动](https://github.com/friendlyarm/kernel-rockchip/blob/nanopi6-v6.1.y/sound/soc/codecs/rt5616.c)

Jammy WSL 是 22.04.5 x86_64，PulseAudio/工具为 `1:15.99.1+dfsg1-1ubuntu2.2`，libasound2 为 `1.2.6.1-1ubuntu1.3`，mpv 为 `0.34.1-1ubuntu3`。该实例没有 `/proc/asound/cards`，无可供验证的 RK3588 或 UCM 卡配置。包内 `/etc/pulse/default.pa` 依次有 device/stream/card restore、port available、Ubuntu 热插拔切换和 udev 探测，后续加载默认设备恢复、idle suspend、phone role cork 与 `/etc/pulse/default.pa.d`。Ubuntu 启用的 `switch-on-connect` 会影响新增硬件，15.99.1 默认忽略虚拟设备及匹配 `hdmi` 的名字。`switch-on-port-available` 另按端口可用性处理切换。idle suspend 是节能状态，已发布且端口未明确不可用的 sink 仍可被选中。角色 cork 会影响相应角色的流，现场核对实际 `media.role` 与模块参数。版本不同或存在用户配置与 include 时应重新读取有效模块。WirePlumber 的 BlueZ seat monitoring 只用于识别另一套音频栈的行为。当前生产要求原生 PA，`pactl` 可用只证明 Pulse 协议可达。[Ubuntu 包](https://packages.ubuntu.com/jammy/pulseaudio) · [连接切换](https://github.com/pulseaudio/pulseaudio/blob/v15.99.1/src/modules/module-switch-on-connect.c) · [端口切换](https://github.com/pulseaudio/pulseaudio/blob/v15.99.1/src/modules/module-switch-on-port-available.c) · [空闲挂起](https://github.com/pulseaudio/pulseaudio/blob/v15.99.1/src/modules/module-suspend-on-idle.c) · [角色策略](https://github.com/pulseaudio/pulseaudio/blob/v15.99.1/src/modules/module-role-cork.c) · [WirePlumber 文档](https://pipewire.pages.freedesktop.org/wireplumber/daemon/configuration/bluetooth.html)

同一个普通 PA stream ID 在私有用户级 daemon 的三次启动中测试。第一次显式移动到 `old`、音量设 25%、静音，默认输出仍为 `program`。第二次 daemon cookie 更新，隐式目标的复用流仍恢复到 `old`，保持 25% 与静音。第三次显式指定 `program` 成功回到目标，25% 与静音仍被恢复。停止 daemon 时的连接终止是预期观测。保留平台数据库和模块；Host 的用户静音偏好与临时 gate 独立，原有已绑定 mpv 流和自有 loopback 的音量、静音及路由读回仍负责纠正继承状态。`module-card-restore` 也可能记住 profile/port，故中途失败、Host 重启和 PA 重启都需要根据当时 active profile 和实际 sink 重新判断。[PA 默认设备](https://wiki.freedesktop.org/Software/PulseAudio/Documentation/User/DefaultDevice/) · [stream restore 15.99.1](https://github.com/pulseaudio/pulseaudio/blob/v15.99.1/src/modules/module-stream-restore.c) · [card restore 15.99.1](https://github.com/pulseaudio/pulseaudio/blob/v15.99.1/src/modules/module-card-restore.c)

`63faa9b` 把生产 RT5616 协调迁到 Host，替换独立 default-sink 服务。`d2c114b` 增加同代际三次上限和节目图保护，当时测试记录了命令返回后仍可能没有 sink，因此需要等发布并抑制重复切换。历史脚本继续提供安装及现场诊断参考。Jammy 上游 `module-bluetooth-policy` 对匹配蓝牙协议的 A2DP source 默认可创建 loopback。部署通过 `a2dp_source=false` 禁用这一行为，同时保留蓝牙发现。部署诊断继续检查外部旧 loopback 与旧服务。运行时软件健康仍检查自动策略配置，自有路由开启及持续运行检查目标是否有竞争，节目 gate 根据当前实际图决定。外部设备可在两次快照间自行改变拓扑，Host 在观察到竞争后只关闭自己拥有的路由。[历史音频计划](../../AUDIO_SYSTEM_UPGRADE_PLAN.md) · [PA 蓝牙策略 15.99.1](https://github.com/pulseaudio/pulseaudio/blob/v15.99.1/src/modules/bluetooth/module-bluetooth-policy.c)

## 判据与失效边界

- **输出与 profile。** `LIGHT_BELT_AUDIO_SINK` 显式配置优先，默认自动模式以 RT5616 前缀与实际选中 sink 为准，临时 HDMI/DP 默认不能替代。`available` 是当次看到目标 sink、可用状态且活动 port 未明确不可用。选择 profile 返回 0 仅表示请求被接受。真实 sink 发布与 PA 控制读回仍需下一次观察。候选消失、卡/服务器代际变化或正常 sink 恢复时重新收敛。降频是运行策略，按现有 Host 轮询执行，30 s 是冷却时间，并非现场恢复时限。它避免无事件故障永久停在三次后，也限制持续故障的 profile 修改频率。保护基于 PA 报告的同卡 source/录音流，无法确认直接打开 ALSA 的外部程序，也无原子锁覆盖从 PA 快照到 profile 命令的瞬间。若卡完全缺失、持续录音或 UCM 无输出路径，节目保持无音频，视频、灯光及软件健康分别观察。[Host 输出与恢复](../../host_services/bluez_backend.py)
- **实际竞争。** 先读取当前 Host 可用节目目标，再沿目标 sink-input 的 `sink`、路由模块或 client、source-output 的 `source`、source 的名称/属性回溯。PA `pactl` 的 sink/source index 是 JSON 数字，部分 owner/client 是十进制字符串。Jammy 实测 mpv 和独立录音都属 native-protocol owner `0`，client ID 各不相同。`monitor_source` 和虚拟 sink 的处理模块可以形成上游边，遍历遇到已见 sink 即跳过。只录不播及无连路的另外一个 sink 不触发节目门控。目标关联的蓝牙或未知 capture 暂不放行，清除后下一份有效观察允许恢复。订阅出现流 `change` 时重读端点，只有端点发生变化才使前次图失效，音量变更保留判定进度。多次读取与解除静音之间仍存在竞态窗口，第三方进程间桥接需结合实际模块取证。[PA 15.99.1 JSON](https://github.com/pulseaudio/pulseaudio/blob/v15.99.1/src/utils/pactl.c) · [PA 组合 sink](https://github.com/pulseaudio/pulseaudio/blob/v15.99.1/src/modules/module-combine-sink.c) · [PA 图检查](../../host_services/audio_routing.py) · [门控和自有路由消费方](../../host_services/bluetooth.py)

## 软件证据与复跑

Windows 使用仓库 `\.python\Scripts\python.exe` 对应 Python 3.11.9。阶段 00 记录的 Windows FastAPI `0.141.1`、Uvicorn `0.52.4`、websockets `17.0.1` 与 `uv.lock` 的 `0.139.2`、`0.51.0`、`16.1.1` 不同。WSL 探针直接验证 Host 的 PA/mpv 边界，完整部署锁由 NanoPC-T6 升级与干净镜像验收核对。

| 检查 | 退出码、计数与耗时 |
| --- | --- |
| `pytest -q --basetemp tmp/phase01-baseline tests/test_bluez_backend.py tests/test_audio_routing.py tests/test_audio_observation.py tests/test_program_audio_recovery.py` | 0，98 通过，13.89 s |
| N01 调整前 `pytest -q --basetemp tmp/phase01-n01-red tests/test_bluez_backend.py -k 'profile_command_is_not_success or missing_rt5616_sink_leaves'` | 1，预期两项失败，35 deselected，8.12 s |
| N01 及健康 `pytest -q --basetemp tmp/phase01-n01-target tests/test_bluez_backend.py tests/test_host_runtime_lifecycle.py tests/test_deployment_audio_output.py` | 0，61 通过，1 告警，26.41 s |
| N02 图移动和组合 sink 调整前 `pytest -q --tb=short --basetemp tmp/phase01-n02-move-red tests/test_audio_routing.py -k 'combined_sink or rechecks_endpoint_change'` | 1，两个预期失败，音量事件对照通过，1.35 s |
| N02 已占用路由调整前 `pytest -q --basetemp tmp/phase01-active-conflict-red tests/test_audio_routing.py::test_competing_route_releases_owned_output_and_recovers_after_conflict_clears --tb=short` | 1，原路径保持了已竞争的自有路由，1.52 s |
| 最终专项 `pytest -q --basetemp tmp/phase01-active-target -ra tests/test_audio_routing.py tests/test_audio_observation.py tests/test_bluez_backend.py tests/test_program_audio_recovery.py tests/test_host_update_health.py tests/test_host_runtime_lifecycle.py tests/test_managed_audio_preflight.py tests/test_current_deployment_docs.py` | 0，142 通过，1 告警，68.88 s |
| Jammy 独立 `jammy.sh <wsl_repo> profile` | 0，14.10 s，真实 capture 连接时未变更，三次发布抑制后未报告可用，同身份恢复获实际 PCM |
| Jammy 独立 `jammy.sh <wsl_repo> restore` | 0，19.81 s，三次用户 daemon 启动、历史设备/音量/静音复用 |
| Jammy 独立 `jammy.sh <wsl_repo> restart` | 0，28.85 s。同一 mpv 进程经历真实 PA daemon 退出与重启，订阅代际和 server cookie 更新。失联时门控确认静音，恢复后定向 RMS 从 765.72 恢复到 765.69。 |
| Jammy 最终集成 `jammy.sh <wsl_repo>` | 0，61.73 s。节目竞争时定向 RMS 0.00，输出总 RMS 6366.95，解除后定向 RMS 1160.48。覆盖 monitor 转发、组合 sink、播放/采集端移动和已占用扬声器时的竞争恢复。N01 恢复后 RMS 6364.06。 |
| Jammy 负对照 `jammy.sh <wsl_repo> suppress-mute` | 1，46.35 s。仅在隔离探针中抑制实际 mpv 静音调用，门控变量仍置位，定向 RMS 1168.38 导致 PCM 断言失败。 |
| 首次全量 `pytest -q --suite full -ra --tb=short --basetemp tmp/phase01-full` | 0，1922 通过，1 跳过，1 告警，784.62 s。此结果早于持续运行的竞争保护，供增量对照。 |
| 中间全量 `pytest -q --suite full -ra --tb=short --basetemp tmp/phase01-full-acceptance` | 2，30.22 s。收集期在导入 SciPy 的既有 `.pyc` 校验路径出现 `SystemError`。复跑使用工作树内独立 `PYTHONPYCACHEPREFIX`，依赖和锁文件保持原样。 |
| 最终全量 `pytest -q --suite full -ra --tb=short --basetemp tmp/phase01-full-final` | 0，1923 通过、1 跳过、1 告警，800.65 s。跳过项需要目录 symlink，告警为 Starlette TestClient 的 `httpx` 弃用提示。`PYTHONPYCACHEPREFIX` 指向工作树 `tmp/phase01-final-pyc`。先用同一解释器成功导入 `scipy.signal`。 |
| `git diff --check`、`git diff --cached --quiet`、`git diff --stat` | 均为 0。索引无暂存改动。 |

Windows 表中 pytest 命令通过 `.\.python\Scripts\python.exe -m` 调用。部署用例设置 `LIGHT_BELT_BASH=A:\Git\Git\bin\bash.exe`。Jammy 复用阶段 00 已安装发行版和 Docker 集成入口，在隔离网络、挂载、PID 命名空间内以只读工作树运行。真实音频探针用独立系统模式 PA socket，daemon 的系统模式和临时 cookie 告警为该配置所致。历史恢复另用临时用户和私有 socket。音频样本、PA 和 mpv 进程均在隔离环境中运行。在手机实验中，BlueZ 设备身份和已部署策略模块的配置行受控注入，PA 回放、录音、转发和 PCM 来自真实组件。证据保存在工作树 `tmp/phase01-evidence/`。[集成探针和 Docker 复跑](../../tests/integration/audio-real-components/README.md)

从 Windows 工作树根目录执行 WSL 探针时使用如下命令，替换 `$mode` 可使用 `profile`、`restore`、`restart` 或 `suppress-mute`。

```powershell
$distro = 'LightBelt-Audio-Jammy-20261129'
$wslRepo = '/mnt/a/BaiduNetdiskDownload/LIGHT-BELT/.agent-worktrees/light-belt-cleanup-1108'
$mode = ''
wsl.exe -d $distro -u root -- unshare --mount --net --pid --fork --mount-proc bash "$wslRepo/tmp/phase01-evidence/jammy.sh" "$wslRepo" $mode
```

## 现场待验与移交

**NOT HARDWARE VERIFIED**。复用 [阶段 00 现场采集](stage-00-runtime-baseline.md#现场采集与放行条件) 和 [H1–H6](../current/rk3588-unified-acceptance.md)。在经批准的测试机上，每次变更记录同一时间点的 PA cookie、card/index/profile/port、sink/index、capture/playback 两端以及实际声光输出。下列只读命令在 `pi` 的图形或 linger 会话下运行，设备和用户属性脱敏后入档。

```bash
cat /proc/sys/kernel/random/boot_id /proc/asound/cards
uname -a
dpkg-query -W libasound2 alsa-ucm-conf pulseaudio pulseaudio-utils pulseaudio-module-bluetooth
aplay -l
arecord -l
alsaucm listcards
systemctl --user status pulseaudio.service pulseaudio.socket pipewire-pulse.service wireplumber.service
pactl info
pactl get-default-sink
pactl list short modules
for kind in cards sinks sources sink-inputs source-outputs; do
  pactl --format=json list "$kind"
done
journalctl --user -b -u pulseaudio.service -u light-belt-host.service --no-pager -n 200
```

- **N01。** 在 HDMI/DP 先出现、RT5616 延迟/插拔、PA 重启、开机到 GDM 登录、注销及休眠唤醒前后取样，可另开 `pactl subscribe`。每次用同一可识别节目重复播放。RT5616 恢复后须确认播放流落在正确 sink，同时现场出声。观察独立灯光与 MPV 时钟，核对临时输出无误出声。优先用自然变化验证端口和流身份。持续故障、same-card 发布注入或 PA 重启在批准台架操作。保持一条录音时核对 Host 不主动切换该卡，关闭录音且约束解除后再验证恢复。若 sink 已发布却无声，按物理端口、ALSA mute/mixer、I²S/DAPM 和放大器逐层取证，使用 `amixer -c <card> contents` 只读核对。按不同板版和 BSP 记录实际 UCM 命中。
- **N02。** 在现场支持的真实耳机及手机组合上，先核对同一物理端点，再做同目标、无连路的另一输出、纯录音、迁移以及转发对照。从 `program_audio` 获得实际节目 sink-input，分别取该流定向 PCM、目标总 monitor、另一 sink 的总 monitor，并实听。未知关联和并发移动关注现有 gate 的重新收敛时间。竞争存在时节目定向 PCM 必须静音。有手机已占用输出时，Host 应确认关闭自身路由，竞争解除后可重新取得扬声器。无获选手机且用户未静音时，节目 PCM 与声音应恢复。用户持久静音在重连、重启后仍应生效。
- **后续。** 阶段 02 可复用 `audio_output` 与独立 PA 图判据，阶段 04 可复用 `program_audio_facts(converge=False)` 和带 PA/流代际的 `program_pcm`。两项后续源码调查可独立推进，现场放行仍依赖实际拓扑、持续使用与真实出声证据。

阶段 01 无新增配置键、数据库迁移或依赖变更。需要回滚时选择此前批准发布，按部署的原有事务流程重启及验证；保留用户 PA 和 Host 偏好数据。阶段 00 的新系统包安装要求仍按其交接执行。

## 工作树交付

- Host 输出与竞争路由：[bluez_backend.py](../../host_services/bluez_backend.py)、[audio_routing.py](../../host_services/audio_routing.py)、[bluetooth.py](../../host_services/bluetooth.py)。
- Windows 回归：[test_bluez_backend.py](../../tests/test_bluez_backend.py)、[test_audio_routing.py](../../tests/test_audio_routing.py)。
- Jammy 集成：[run.sh](../../tests/integration/audio-real-components/run.sh)、[probe.py](../../tests/integration/audio-real-components/probe.py)、[probe_rt5616.py](../../tests/integration/audio-real-components/probe_rt5616.py)、[运行说明](../../tests/integration/audio-real-components/README.md)。
- 现场交接：[RK3588 部署指南](../current/rk3588-bootstrap.md)和本报告。

`git diff --stat` 含阶段 00 的工作树改动，共 17 个已跟踪文件、636 行新增、114 行删除。另有三个未跟踪交付文件，即阶段 00 和阶段 01 报告及 N01 的 Jammy 探针。
