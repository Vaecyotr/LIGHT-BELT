# LIGHT-BELT 阶段 04 · 节目音频恢复与声光视频联动

实施于 2026-11-30（Asia/Singapore），分支 `1125-full-update`，父提交 `655e60466dfef4efdca102b2387248d870c1f678`。起始工作树干净。远端同名分支实查为 `bb535dc3ac962df01b5be434751dea8fd98e7045`，审计参考 `origin/1126` 为 `58b39e4188145a5fde3dc0081414b2cae6420374`。本阶段沿用系统安装、实际 PA 图、唯一手机路由以及 mpv 退役和黑幕待机合同。 [阶段 00](stage-00-runtime-baseline.md) · [阶段 01](stage-01-audio-output-policy.md) · [阶段 02](stage-02-bluetooth-admission-and-recovery.md) · [阶段 03](stage-03-player-display-and-stop.md)

## 技术判决

| 问题 | 判决 | 决定依据 |
| --- | --- | --- |
| N08 · D/S1 | 修复节目分析错源、跨代际复用和已知失流仍保留旧特征。 | 旧 Host 在外轨已不获选后继续发布声明路径。真实 mpv 由 1800 Hz 外轨切至 300 Hz 内轨，节目身份和视频位置继续有效。新 Host 根据当代 mpv 选轨和已确认的节目 PA 流发布信号，独立 DDP 接收器随音轨改变。节目 PCM 绑定媒体、seek 和 AO 身份，绑定更换时重开定向采集。已知采集故障撤销旧窗，下一份有效 PCM 可恢复。 |
| N08 · D/S2 | 修复文件自然结束语义和重复位置时的来源应用报告。 | 短文件在视频继续时已读完，旧逻辑先重用有声窗，再报 stale。已确认同轨文件自然结束后返回安静窗。重复媒体位置时可复用最后完整节目画面，来源应用报告等到新信号实际参加渲染。用户明确暂停时继续保持定格。 |
| N08 · D/S2 | 使用现有采集块长请求 PA 录音片段。 | 默认 `parec` 录音由服务端选择 fragment，Jammy 虚拟 sink 观测到约 1.62 s 录音缓冲。显式请求 20 ms 后，匹配样本中的录音缓冲降到 0–0.27 ms，首块到达仍受 sink 自己的调度影响。保留原有窗口、重试和输出节奏，实际 NanoPC 时延待验。 |
| N10 · D/S1 | 修复已到恢复时点、当前 PA 持续缺流却不重建 AO。 | 双 PA 探针替换 Unix socket 的指向，同时保留旧服务和 mpv 原有连接。旧 AO 的 `ao-mute` 正常返回，新 cookie 上没有节目流，旧程序 PCM 归零。旧实现持续停在已门控状态。现用已有等待和退避重新建立 AO，确认新 PA 的实际节目流，再按最新用户音量和静音应用。 |
| N08/N10 · C/R | 保留已建立的音源、创作与设备边界。 | 文件跟随所选内容的策略独立于用户的输出静音和音量。定向 PCM 跟随该流实际样本。系统图不明确时继续保护节目出声。20 ms 是录音请求，3 s 是既有运行事实有效期，均不作声光同步的放行阈值。物理表现 **NOT HARDWARE VERIFIED**。 |

主要证据在 [Host 仲裁与恢复](../../host_services/engine_adapter.py)、[定向采集](../../light_engine/analysis/pulse_capture.py)、[分析输入](../../light_engine/analysis/managed_audio_input.py)、[单 sender](../../light_engine/managed.py)、[Jammy 端到端](../../tests/integration/audio-real-components/probe_av_sync.py)和 [PA 双服务探针](../../tests/integration/audio-real-components/probe_program_recovery.py)。

## 信号来源与生命周期

| 请求与实际条件 | Engine 输入及有效期 | 可观察结果 |
| --- | --- | --- |
| `mic`，配置的 WLED 麦克风发送端 | 实际消费 Audio Sync V2 输入。收包新鲜度与发送端由接收器检查，采集独立于 mpv 时间线。 | 合法零包为安静。断流和包不合规分别留接收诊断，继续等同一发送端。 |
| `auto`，手机路由已获选 | BlueZ 活动证据和 PA 实际 loopback → 获选设备专用 sink-input → `phone_pcm`。切换期间撤销旧输入，直到新路由读回。 | 视频自己的暂停、位置和选轨保持。音量为零、自然安静、录音进程退出都不构成让出手机播放权的证据。 |
| `auto`，节目在播，外部文件已被 mpv 选中 | 同一路径的单 PCM WAV、FLAC 或 MP3 流可按媒体时间读样本。mpv 选轨来自当代 `track-list`。 | 文件与选定内容一致，听觉音量与静音仍由输出控制。自然零窗、短边车文件结束均为安静。 |
| `auto`，节目在播，纯音频文件 | 同样在实际选轨和单轨格式可映射时用 `file`，其时间来自 mpv。 | 纯音频的灯光仍可运行，画面取色使用 Show 配置的 fallback。首播与黑幕遵从阶段 03 的播放器合同。 |
| `auto`，节目内嵌轨、其他容器、或不能证明文件索引与 mpv 选轨对应 | `program_pcm` 由当前 mpv PID、媒体代际、AO `audio_epoch`、选轨、PA cookie、流代际与目标 sink 共同授权。定向采集启动前及首个数据块再次核对 PA。 | 采集的是选定播放流，包括它的静音和音量效果。偏移、重采样、声道转换由实际播放链负责。数字输出不可用时节目仍可按视频和基础 Show 运行。 |
| `auto`，切换、无音轨、未知选轨、预热或失流 | 无可证目标时输入等待。已绑定但尚无足量新样本时为 preparing。退出或端点不符为故障，普通断续按现有新鲜度失效。 | 只见选轨不能证明有 PCM。视频独立取色。数字故障不会自动转到麦克风或总混音，用户可明确选择麦克风。 |

阶段 02 的 PA 排他路由继续决定播放权。程序静音由保存的用户 mute 与临时 route gate 共同决定。对文件来源，声音为零时依然可以随节目内容显光。对实时 PCM，零样本是合法观察，保留该源与安静状态。APP、Show 作者和传统离线分析仍使用原接口。 [原音频方案的来源合同](../../AUDIO_SYSTEM_UPGRADE_PLAN.md) · [H3 定向 PCM](../current/rk3588-unified-acceptance.md#h3--定向-pcm-与节目音频恢复) · [ColorSource 语义](../reference/color-source.md)

## 时间基准和消费者

| 时间与状态所有者 | 生产链路与有效性 |
| --- | --- |
| mpv 媒体时间 | Host 用 `time-pos` 观察实际进度，在 `seeking` 结束后核对 seek。managed 读取 mpv 的 `playback-time`、实际 pause 和 EOF。前者以秒表示当前位置，后者在文件范围内夹紧。它们支撑节目 cue、视频位置及文件窗。暂停保持媒体位置。jump 允许反向和重播。 |
| 视频输入与分析 | 独立视频 reader 根据当前 mpv 位置取解码帧，并由视频时间戳确认位置候选。视频分析默认约 10 Hz，取区域/主色。换片或 seek 建立新上下文。同一媒体位置可以继续采集独立实时输入，节目像素以 mpv 的媒体位置生成。 |
| 文件分析 | 以当前媒体位置为中心读取约 50 ms 的窗口。播放重入和 seek 丢弃旧状态；重复位置不重复产生同一文件节拍。对合法短轨超出音频尾部的时间加安静窗，不改视频时间线。 |
| 定向 PCM | `parec --monitor-stream` 从获选 sink-input 上请求 48 kHz、s16le、双声道。20 ms 用作请求片段和读取块长；运行系统决定生效的片段。PCM 用 50 ms 窗、25 ms hop，样本计数给出窗中心估计，读取时间使用主机 monotonic。活动样本窗口受缓冲容量和 250 ms 新鲜度约束。已知失流、换源、跨节目或 seek 清除对应历史。 |
| 手机和麦克风的独立时基 | 手机监视 PCM 及 WLED 接收按本机单调时钟估计。手机与麦克风的分析代际不随节目 seek 重置。播放器时间线与独立手机/麦克风输入只在渲染时组合。WLED 包的抵达时间不代表声波采样时刻。 |
| 灯效和输出 | `Content.render()` 把当前媒体时钟、区域色、音频窗和音乐状态传给 Show/效果。独立音乐按本机单调时钟。托管 sender 以既有 30 Hz 节拍读取最新完整逻辑帧，映射并套用单次亮度/量化，再由一个 DDP writer 提交。候选在帧边界校验、旧角色有限期冻结，明确 pause 的定格使用独立语义。 |

音频窗口时间、媒体位置、UDP 接收时间属于不同观察。分析落后时，采集端限量、标记不连续并清除旧节拍。渲染和 UDP 之间使用最新完整帧，控制台状态中的 wall-clock 提交时间承担诊断用途。网络发送之后的设备调度、Wi-Fi 抖动与实际显光仍需单独测量。 [mpv 0.34.1 位置与选轨](https://github.com/mpv-player/mpv/blob/v0.34.1/DOCS/man/input.rst) · [PA 流时序文档](https://www.freedesktop.org/software/pulseaudio/doxygen/streams.html) · [视频 reader](../../light_engine/media/__init__.py) · [managed sender](../../light_engine/managed.py)

## 故障恢复矩阵

| 事件 | 判据和收敛方式 | 验收观察 |
| --- | --- | --- |
| 旧 PA 仍在，新 socket 已生效 | `pactl` 连当前服务，mpv AO 读回只属于其原连接。先静音，沿既有 settle 和退避恢复。新的实际流、选中 sink 和双层 mute 读回满足时释放临时 gate。 | 两个真实 daemon 上配置同名 sink。旧端定向 PCM 为零，新端由无流到拥有同一 mpv PID 的流。保留最新用户 mute 和 47.3% 音量，显式取消静音后才获得定向 PCM。 |
| PA 探测超时或短暂缺流 | 失败读不允许新的静音释放。此前开放的同身份证明可使用其剩余期限，期限内需无身份变化及竞争。当前有效探测看到缺流时先关再等待。 | 扰动一次读取与真实短暂缺流、流归还分别对照。用 3 s 观测期限验证健康状态。 |
| sink 变化、AO 重建、流索引复用 | 实际 PA 图和目标 sink 重查，不靠默认设备名字放行。核对当代 cookie、目标/流索引、PA 流代际及 mpv 进程、音轨、AO 和用户控制。 | 真实虚拟 sink replacement 与流 move，核对新流、独立 PCM 和恢复。可读 `ao-mute` 不替代新一轮路由证明。 |
| 胶着竞争和可证失效 | 保留阶段 01 的实际图保护。唯一手机拥有有效输出时只让它出声。解除竞争后，最新用户节目音量和 mute 决定是否可听。 | 专用监视流和混音端分别取样，旧节目受抑制，实际视频连续。 |
| 外轨载入失败、换片、重复播放或 seek | 预检或音轨加载失败时按 mpv 实际内轨选择继续。绑定前确认选轨、媒体及源代际。在切换后读取新的画面和音频。 | 已知 PCM/颜色、失败后同轨重入、旧 EOF、旧采集或旧特征负对照。 |
| `parec` 退出、绑错端点、输入中断 | 已知故障撤销旧分析窗。按已有退避重连，首次故障等待从 250 ms 起，持续故障最高 8 s。新进程使用当前目标证明。 | 抑制采集进程重启时，定向节目可继续出声，灯光降为基础视频/Show，恢复判据明确失败。解除后新采集进程、音频颜色、视频颜色与收到的 DDP 恢复。 |
| 播放器异常退役、停播、显示会话变化 | 阶段 03 仍拥有播放器更换和黑幕待机。节目代际结束即失去分析资格。用户重播从当代 mpv、音轨和 PA 流重新确认。 | 新待机无有效节目；手机、手动和关灯继续按先前意图。实时程序、蓝牙和灯光仍分别观察。 |

## 依赖及有效行为

Jammy WSL x86_64 的真实组件为 mpv 0.34.1、PulseAudio及 parec 15.99.1、FFmpeg/ffprobe 4.4.2 系列和 Weston 9.0.0。阶段 01 已核验 Jammy 包 `libasound2 1.2.6.1-1ubuntu1.3` 及有效 Pulse 模块，阶段 02 核验 BlueZ 5.64 并记录 WSL 虚拟 HCI 的限制。当前集成实际运行 D-Bus、受控 BlueZ 对象、PA 虚拟 sink、软件 compositor 和本机 UDP。以现场 BSP 的软件包、ALSA UCM/mixer、PA 用户设置和实际 A2DP transport 为物理测试输入。 [包与运行证据](stage-01-audio-output-policy.md) · [BlueZ 5.64](stage-02-bluetooth-admission-and-recovery.md)

- mpv 的 `--no-config`、启动 null AO 和 `audio-fallback-to-null=yes` 沿用。较早失声时，实际 `current-ao` 可以为 null 而节目位置仍可推进。`ao-reload` 需要已存在的 AO，观察短时无 AO 时先等现有初始化和状态变化。PA 的历史设备、mute 和音量由现有读回纠正，保留用户音频数据库。 [mpv 选项](https://github.com/mpv-player/mpv/blob/v0.34.1/DOCS/man/options.rst) · [mpv reload](https://github.com/mpv-player/mpv/blob/v0.34.1/player/audio.c#L680-L710) · [AO 的 PA 读回](https://github.com/mpv-player/mpv/blob/v0.34.1/audio/out/ao_pulse.c#L622-L651)
- `ffprobe` 预检容器时长，不能证明解码、选轨和暂停状态。探针以 ffmpeg 合成 AAC/视频标记、短 PCM 文件和偏移 Matroska，分别核对 mpv 当前选轨和 PA 的真实样本。落盘文件可独立于播放增益分析，非同轨或其他容器交给已获选 PCM。 [FFmpeg 4.4.2 时间偏移](https://github.com/FFmpeg/FFmpeg/blob/n4.4.2/doc/ffmpeg.texi) · [节目发现与预检](../../host_services/shows_loader.py)
- PA 15.99.1 `parec` 在连接 record stream 之前指定监视的 sink-input。无 latency 请求时，fragment 决定权留给服务端。请求 20 ms 复用了已有消费块长。Jammy 成对观测默认三次首块 1890.9、1946.2、1950.3 ms，缓冲约 1618.6–1618.9 ms。请求 20 ms 的三次首块为 1947.5、1967.3、8.7 ms，缓冲 0–0.27 ms。请求 50 ms 的三次首块为 1966.3、39.1、38.9 ms。初次唤醒/调度仍可造成迟到。样本来自软件 sink；设备认可的实时性仍要实测。 [PA pacat 15.99.1](https://github.com/pulseaudio/pulseaudio/blob/v15.99.1/src/utils/pacat.c#L433-L465)

## 软件复跑和样本

Windows 使用仓库解释器，核验为 Python 3.11.9，输出 `PROJECT_PYTHON_OK`。以工作树根目录运行。全量包含历史、维护、生产及 fast。

```powershell
$env:LIGHT_BELT_BASH = 'A:\Git\Git\bin\bash.exe'
$env:PYTHONPYCACHEPREFIX = "$PWD/tmp/stage04-full-pyc"
.\.python\Scripts\python.exe -m pytest -q --suite full -ra --tb=short --basetemp tmp/stage04-verified-full
.\.python\Scripts\python.exe -m pytest -q --suite fast --basetemp tmp/stage04-final-fast --tb=short
.\.python\Scripts\python.exe -m pytest -q --basetemp tmp/stage04-target-confirm --tb=short -ra tests/test_managed_adapter.py tests/test_managed_audio_input.py tests/test_managed_renderer.py tests/test_parec_capture.py tests/test_program_audio_recovery.py tests/test_host_playback_contracts.py tests/test_rk3588_wayland.py tests/test_audio_routing.py tests/test_wled_audio_sync.py tests/test_app_host_api_v1_freeze.py
.\.python\Scripts\python.exe -m light_engine benchmark --effect video_audio_fusion --frames 1800
```

| 检查 | 返回码和证据 |
| --- | --- |
| 修改前 fast | 0，386 通过，11.69 s。 |
| 阶段 04 fast | 0，386 通过，11.92 s。 |
| 最终 Windows full suite | 0，1951 通过、1 跳过、1 告警，1020.54 s。跳过项依赖目录 symlink，告警为 Starlette TestClient 的 `httpx` 弃用提示。日志 `tmp/stage04-verified-full.log`。 |
| Host/分析/sender/APP V1 专项 | 0，232 通过，67.39 s。 |
| 外轨尝试前音轨读失败专项 | 0，1 通过，1.74 s。 |
| Windows 基准 | 0，1800 帧，60.73 s，处理容量 132.4 FPS。P50 7.26 ms，P95 10.16 ms，P99 15.82 ms。该命令使用本机模拟布局与 null 输出。 |
| N08 最小回归反例 | 旧路径在外轨失选后仍下发声明文件，并在外轨自然结束后继续消费旧有声窗。暂停和重复位置保留原帧，按实际消费发布来源状态。在相同位置强行重算会使 `EffectContext.delta_time=0`，真实 sender 对照验证了这一限制。 |
| N10 修改前反例 | Windows 退出 1，持久缺流时即使 `ao-mute` 可读，仍无法在恢复时点重建。Jammy 真旧/新双服务对照中，旧定向 PCM 0，新服务无流，原进程在等待后仍未恢复。另有一次短缺流对照，可在原流归还时复声。 |
| Jammy 完整集成 | 0，264.36 s。包含 AV/融合、阶段 03 停止与待机、真实 PA 移流及恢复、受控手机选择、私有 D-Bus 和新旧服务切换。 |
| 原 PA 退出再启动 | 0，21.64 s，复用阶段 01 `tmp/phase01-evidence/jammy.sh <repo> restart`。同一 mpv 的定向 RMS 从 766.96 恢复到 767.02。 |
| 错源、旧源、采集、DDP 四个 Jammy 负对照 | 四项均为预期退出 1。错源 32.67 s，旧源 37.16 s，采集 109.59 s，DDP 31.11 s。分别由 `DDP_EXTERNAL_ORACLE`、`DDP_CURRENT_TRACK_ORACLE`、`CAPTURE_RECOVERY_ORACLE`、`DDP_EXTERNAL_ORACLE` 检出。 |
| AO 重建负对照 | 预期退出 1，33.47 s。抑制实际 `ao-reload` 后，`N10_NEW_SERVER_PCM_ORACLE` 检出新 PA 服务上仍无可证节目流和 PCM。 |
| WLED 输入软件组播 | 0，3.32 s。真实本地组播接收 4 包，拒绝另一源地址 1 包，识别合法零包，断流一次后接受同发端 1100 Hz 特征。日志 `tmp/stage04-mic.log`。 |

Jammy 使用与 Docker 相同的 [集成入口](../../tests/integration/audio-real-components/README.md)。本地 WSL 包装将工作树以只读映射到 `/work`，将 `/tmp` 与 `/run` 放在临时挂载中，仅在独立 network、mount 和 PID namespace 内启用回环及启动服务。当前日志在工作树的 Git 忽略目录 `tmp/`，测试源码、素材生成和独立判据在 Git 中。

```powershell
$distro = 'LightBelt-Audio-Jammy-20261129'
$repo = '/mnt/a/BaiduNetdiskDownload/LIGHT-BELT/.agent-worktrees/light-belt-cleanup-1108'
wsl.exe -d $distro -u root -- unshare --mount --net --pid --fork --mount-proc bash "$repo/tmp/stage04-wsl.sh" $repo
wsl.exe -d $distro -u root -- unshare --mount --net --pid --fork --mount-proc bash "$repo/tmp/stage04-wsl.sh" $repo av - pcm
wsl.exe -d $distro -u root -- unshare --mount --net --pid --fork --mount-proc bash "$repo/tmp/stage04-wsl.sh" $repo av - file
wsl.exe -d $distro -u root -- unshare --mount --net --pid --fork --mount-proc bash "$repo/tmp/stage04-wsl.sh" $repo buffer
wsl.exe -d $distro -u root -- unshare --mount --net --pid --fork --mount-proc bash "$repo/tmp/stage04-wsl.sh" $repo mic
```

以独立接收器实际收到的 30、51、60 字节 RGB payload 分辨三条逻辑灯带。第一组将主频按冻结的 Show API 映射到蓝/红，第二组用同一视频蓝色阶段比较真实 `video_audio_fusion` 的增益，第三组独立读取视频均色。独立录音识别到约 1800 Hz 的外轨、约 300 Hz 的内轨、seek 后约 1800 Hz 的内轨，以及受控手机的约 300 Hz 与 1050 Hz。自然静音时定向 RMS 0，融合蓝色码值 83，恢复有声时为 146。采集退出到重新观察到定向采集与灯光为 1677.6 ms。这里的控制探针包含 PA 观察轮询和接收端采样。双服务替换复用流索引 0，8.344 s 建立新路由证明，12.607 s 完成含保持静音、显式取消静音的 PCM 采样。日志 `tmp/stage04-components.log`。

持续播放探针在媒体约第 24 和 144 秒记录切换标记。接收器从实际播放器时间过线开始计算相对偏移，同进程使用 50 ms 独立定向 PCM 观察窗及本地 UDP 到达，分别记录两个位置的差值。视频标记粒度包含 24 FPS 素材、约 10 Hz 视频采样与 DDP 输出节奏。各项检测延迟和软件队列组成采样值，两个标记的差值供排查漂移和采样抖动。测试只要求独立信号能被正确辨别，实测时间独立记录。

| 分析来源、标记 | 独立定向 PCM | 音频颜色 DDP | 画面颜色 DDP |
| --- | ---: | ---: | ---: |
| 节目 PCM，第 24 秒 | +87.0 ms | +119.4 ms | +54.5 ms |
| 节目 PCM，第 144 秒 | +45.1 ms | +66.6 ms | +99.4 ms |
| 节目 PCM，后标记减去前标记 | −41.9 ms | −52.8 ms | +44.9 ms |
| 同轨文件，第 24 秒 | +76.9 ms | +77.0 ms | +77.0 ms |
| 同轨文件，第 144 秒 | +43.6 ms | +43.7 ms | +109.6 ms |
| 同轨文件，后标记减去前标记 | −33.3 ms | −33.3 ms | +32.6 ms |

节目 PCM 与文件连续采样退出均为 0，分别用时 159.48 s 与 157.37 s。普通控制探针中，实际改变所选轨到收到正确颜色为 3895.1 ms，seek 到首次收到正确声画颜色为 1669.0 ms，采集失败前后使用同一 mpv 和 sender。持续播放结果与这些重新建立选择及分析的控制路径分别计时。

## 现场验证与阶段 08 输入

**NOT HARDWARE VERIFIED**。在批准的 NanoPC-T6 音视频台架上运行 [H3/H5/H6](../current/rk3588-unified-acceptance.md)。使用已知内外轨、前后两处时序标记和实物麦克风、显示器及 WLED 灯具。在同一采集时基记录显示器和灯具光电/高速摄录以及实际声音。同步保存 mpv `time-pos`、`audio-pts`、`aid`、`track-list`、`current-ao`、PA 原生服务标识、实际 sink/input 和 DDP 到达。先测常态，再测 PA 重启与设备重发布、两部真实手机抢占及释放、静音/音量零、seek、循环和长稳。一个台架复现严重误静音时，要取得旧/新 socket、不同 cookie、路由图和真实出声的共同证据。

按同组标记计算声音、视频、第一帧 DDP 与显光的相对延迟和抖动。长稳至少比较起始和末段多个标记，记录两标记间隔与是否重同步。若发现 GPIO/ALSA/无线、屏幕或 WLED 明显贡献，先以隔离变量复测后再决定补偿的有效范围。阶段 08 可对比本报告的解码、分析、队列、PA 命令和 UDP 样本，并测量 Host 持锁对控制请求的时间。使用 POSIX 单调时间对齐本机事件，跨设备测试用共同外部记录。

节目分析格式和恢复规则随 Stage 04 源码部署。保留配置、APP、Show、配对数据库、PulseAudio 状态和设备固件，按现有工程流程回滚至先前批准提交。复跑方法和负对照见 [集成入口](../../tests/integration/audio-real-components/README.md)。

## 修改范围

- Host 的选轨观察、恢复与参数下发由 [engine_adapter.py](../../host_services/engine_adapter.py) 和 [managed_adapter.py](../../host_services/managed_adapter.py) 实施。来源语义见 [控制 API](../reference/host-control-api.md)。
- [managed.py](../../light_engine/managed.py) 与 [ManagedAudioInput](../../light_engine/analysis/managed_audio_input.py) 管理节目媒体代际、实际帧的来源状态及分析生命周期。[ParecCapture](../../light_engine/analysis/pulse_capture.py) 校验当前 PA server 与有向目标，使用已有块长请求录音片段。
- 回归覆盖节目选轨、Host 和 sender 命令、采集身份、分析生命周期、重复媒体位置，以及音频重建。常驻集成通过 [run.sh](../../tests/integration/audio-real-components/run.sh) 运行 [声画联动探针](../../tests/integration/audio-real-components/probe_av_sync.py) 与 [PA 替换探针](../../tests/integration/audio-real-components/probe_program_recovery.py)。
