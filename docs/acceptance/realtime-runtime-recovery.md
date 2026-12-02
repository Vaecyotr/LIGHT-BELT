# LIGHT-BELT 实时运行专项

**软件专项 PASS WITH CONDITIONS。** 判定覆盖 R06–R09、生产者被视频定位阻塞的附加故障、1201 内容兼容以及 Windows 软件回归。连续播放首帧、交接、冻结诊断和恢复、真实阻塞保护均已有下游证据。WSL2 长播中仍有视频特征暂时超龄。部署性能容量和允许的外部声光延迟需要目标设备实测，独立模型审核使用随附源码和原始记录。

**生产发布 FAIL · NOT HARDWARE VERIFIED。** 当前交付的是本地修复和软件验收材料。NanoPC-T6-LTS 上的安装、启动、实际音视频终点和九条灯带的联动证据仍缺失，现场放行条件未满足。

## 基线与范围

- 1201 基线 `af824de7ceeaa1994a17db047ae1111498cbd3ea` 包含阶段 00–05 的检查点和阶段 05 的 HTTP/DDP 解耦修复。
- 阶段检查点为 `93b33cc`、`ce7d36a`、`251007d`、`655e604`、`b9d02ff`、`53a515a`、`cac8648`。阶段 05 的 `ce623be` 解除 HTTP 管理可达性对 DDP 的门控。1201 保留部署健康、PA 声卡与路由保护、蓝牙会话和容量策略、Wayland／mpv 生命周期、选轨和 PCM 音频分析、DDP 目的地址动态更新及 279 像素生产模板。各阶段的硬件证据范围沿用[阶段 00](stage-00-runtime-baseline.md)、[阶段 01](stage-01-audio-output-policy.md)、[阶段 02](stage-02-bluetooth-admission-and-recovery.md)、[阶段 03](stage-03-player-display-and-stop.md)、[阶段 04](stage-04-program-audio-and-av-sync.md)及[阶段 05](stage-05-wled-discovery-management-and-ddp.md)。
- 修复范围为媒体控制、观测、准备、渲染、帧交接及相应运行事实。原始节目、音视频算法、物理映射、物理方向、像素和传输协议以 1201 为参考。

## 生产路径与失效原因

正常入口为部署用户的 `light-belt-host.service`。Host 从 `assets/` 发现节目及媒体，`data/shows_manifest.json` 可覆盖选择。Kiosk 和业务 REST 的媒体控制在 Host 串行会话锁中变更视频和 seek 代次。加载成功及 seek 稳定由 mpv 观测确认。Host 向 managed 子进程发送递增命令号，子进程把同代次的 mpv 位置、选定音源和视频特征交给渲染，完成逻辑帧后交给独占 sender。sender 应用输出亮度和 gamma，执行物理映射，再按当前路由发送 DDP。发布顺序以一个完整逻辑帧为单位。socket 提交和 WLED 显光之间仍有独立的接收、实时模式和物理刷新边界。

| 项目 | 1201 软件因果链 | 决定 |
| --- | --- | --- |
| R01 | 0831 独立效果入口可缺少 cue 局部时间。1201 的人工效果走 Show cue，已有运动探针在实际 managed sender 和 DDP 收包边界判定轨迹。 | 保留 Show cue 路径。|
| R02 | mpv 对外位置存在离散采样节奏。采样内容相同仍可能发生多次正常 UDP 提交。 | 保留真实位置作权威。评估时间推进和真实内容变化，保留静态场景。|
| R03 | 0831 阻塞式 IPC 在发送容器内会拖慢 UDP。1201 已有独立 sender。 | 保留隔离。候选取时在解码准备线程，持续播放取时具有超时上界。|
| R04 | 1121 新增边缘特征和采样方式，能改变边缘色的空间输出。 | 保留 1201 分析和效果合同。跨版本用同一视频输入和可辩明的特征方案复核。|
| R05 | 像素尺度、取整、亮度和多 cue 覆盖实际影响旧节目。 | 锁定原稿及当前拓扑。按实际场景说明离散变化和色差，不在此次替换艺术参数。|
| R06 | 每次生产后等待完整帧周期，把计算时间叠加到周期。 | 使用单调时钟的绝对生产截止时间。|
| R07 | 重复媒体位置可更新传输活性，并掩盖连续无时间推进。 | 分开观测时间、推进、计算、提交及 socket 成功的证据。|
| R08 | 准备快照被渲染复用，sender 又把观测、等待和计算都和一个周期比较。正常启动可能每轮拒绝。 | 在预热后采样，对候选各阶段的年龄分别判定，超期后重新采样。|
| R09 | 合法持有和新媒体准备沿用普通旧帧寿命，约 0.5 秒后过早触发保护。 | 绑定具体媒体操作的有界持有，在持有期继续独立观察生产线程。|
| 视频分析阻塞 | 原始节目加定向 PCM 的长期软件回放反复触发生产看门狗。调用栈显示 OpenCV 的媒体定位能同步阻塞整个生产循环。 | 保留真实渲染阻塞保护，把视频定位、解码和分析移出实时生产循环。|

报告输入包括两份解压核对的候选包和跨版本调查。旧数值中的九组跨版回放、22 种效果的早期单跑、真实 PCM／视频工作与部分历史调度观察缺少原始证据。本专项保留这些结论的历史身份。旧实时运行日志采用组件适配器和真实 UDP。本专项重新从完整 1201 的 `managed.serve` 和 Host 入口取证。候选灯效补丁留作研究材料。像素修复候选 ZIP 的 SHA-256 为 `ca12fdbdcdc6ef782e8b80ed216ba7ce60345d412143f2241ffa9c6f60c15f01`，视觉候选 ZIP 为 `6c085568b98dce9d0af1b37e845ae3aa6a8b9227fc3beca117da367e55031f7b`。

## 生命周期和时间决策

采用基于单调时钟的生产截止时间。计算包含在周期内，错过周期时跳过已经失去的机会。单独的发送线程继续独占输出，沿用完整帧交接和最新帧语义。逐次等待完整周期会把计算耗时叠加到每个周期。单次耗时补偿可以消除这一问题，但其起点随每次唤醒偏差漂移。

mpv 提供实际报告的媒体位置，Host 的代次绑定媒体及 seek。准备线程结束解码预热后取得候选采样，第一次渲染只消费该采样一次。候选有效性分别检查媒体采样到生成的年龄、生成到发送的年龄和命令号。允许一个正常周期，以及一个生产者唤醒或瞬时超预算时隙。生成到发送另外容纳一个等待槽和一个映射槽。在 30 FPS 时，两段的上限各为 66.67 ms，属于内部陈旧数据防护，实物同步容差等待现场测得。被拒绝的候选回到准备线程取得新的观测，旧角色在能独立运行时继续生产。赋予所有候选同一较长总时间会让陈旧采样进入实际提交，持续插值会把 mpv 报告的停滞误塑成正常推进。 [mpv 0.34.1 属性](https://raw.githubusercontent.com/mpv-player/mpv/v0.34.1/DOCS/man/input.rst) · [mpv 0.34.1 播放位置来源](https://raw.githubusercontent.com/mpv-player/mpv/v0.34.1/player/playloop.c) · [Python 3.11 时间接口](https://docs.python.org/3.11/library/time.html) · [Linux 单调截止时间](https://man7.org/linux/man-pages/man2/clock_nanosleep.2.html)

显式媒体切换持有旧的已提交画面。等待媒体变更和加载候选分别受各自的截止时间约束。刷新音源和亮度不能延长原操作的持有期限。只有活动的生产线程能维持这种持有。旧节目已失效且准备失败时转黑，合法的其他活动角色仍可继续。新的有效请求可以重新取得出帧控制权。停止由原有 sender 独占及末尾安全黑帧处理。

同一播放位置的重复观测不会更新成功计算的时间。播放、暂停和时间不推进分别报告，发送和提交也分别记时。黑场、静态灯效与暂停允许相同 RGB。只有位置长期相同这一观测时，报告时钟停滞风险并保持最后可证实的画面。稀疏媒体时间戳可能合法停留，单凭这一证据不能断言播放器已经故障。IPC 失效时撤销媒体同步画面并重读，有新鲜的有效观测后恢复。

候选在准备线程预热视频，运行时整个 sender 共享一个视频工作线程，最多一个正在执行和一个等待的采样请求。渲染直接消费本内容、同时间代的最近视频特征，跳转后的迟到结果作废。特征年龄超过两个配置采样周期后使用节目已有的无视频输入路径，诊断区分新鲜、陈旧和不可用。时钟、独立灯效、音频分析和输出持续可用，解码恢复时接纳新样本。保持配置中的分析目标频率及算法。限制 FFmpeg 工作线程可降低资源竞争，但仍允许定位阻塞调用者。加大实时保护窗口会允许真正过期的色彩留得更久。 [OpenCV FFmpeg 后端实现](https://raw.githubusercontent.com/opencv/opencv/4.11.0/modules/videoio/src/cap_ffmpeg_impl.hpp) · [OpenCV 4.11 VideoCapture 属性](https://docs.opencv.org/4.11.0/d4/d15/group__videoio__flags__base.html)

对原媒体选择 16 个分布式位置并各读两次。在 WSL2/OpenCV 4.11.0 默认 16 线程时，随机定位及解码中位 303.16 ms、最大 540.14 ms。2 线程实测中位 887.14 ms、最大 1,567.33 ms，4 线程中位 582.82 ms、最大 1,321.75 ms。三组 BGR 帧哈希全部相同。这说明线程降额在该环境会恶化定位耗时，且同步调用本身可能超过实时预算。故障注入在生产 UDP 入口复现了隔离前停发，隔离后保持亮灯和变化，并报告特征失效及恢复。

视频隔离后的第一轮完整节目退出 0，但长期滞后出现时，沿用的 12 帧随机访问窗口会导致连续重定位。对本地原片的 60 FPS 流，在五个位置跳过 0.30／0.65 秒继续读取，测得 44–237 ms，重新定位为 320–901 ms。1.25／1.90 秒的结果更不稳定，部分位置继续读取反而更慢。比对的 20 组 BGR 帧均一致。只在同渲染时间代内允许按实际 PTS 向前连续读取，到 0.75 秒左右切回既有定位方式。真实跳转仍按新时间代处理，向后定位及不规则 PTS 保留原有正确性判据。结束时先完成 DDP 安全退出，再给已执行的解码任务有界时间释放原生资源。软实时保护时限保持原值。

生产者失去活动超过 0.5 秒时停止 sender 并走既有退出保护。持有旧画面的最长预算随等待阶段和准备阶段分别确定，沿用原来约 10 秒的 Host 等待量级。当未暂停位置超过 1 秒没有变化时发布 `stalled` 观测。暂停或位置再次推进会复归。正常 30 Hz 参考中约 1 秒已有数十次有效播放机会。报告中的 `applied` 表示当前灯光请求已经送到 sender 提交点。同步观测取 `lighting.runtime`，包括媒体位置、相邻观察进展、上次内容计算、新帧提交和最近成功 DDP socket 提交。稳定状态报告最多约每秒刷新一次，停滞、恢复、代次或路由等关键状态可立即变化。网络目标的有效送达仍需独立收包。 [WLED DDP 文档](https://kno.wled.ge/interfaces/ddp/) · [WLED v0.14.4 DDP 解析](https://github.com/wled/WLED/blob/v0.14.4/wled00/e131.cpp) · [WLED v0.14.4 实时状态](https://github.com/wled/WLED/blob/v0.14.4/wled00/udp.cpp)

调整的机制包括生产截止时间、候选的观察及交接期限、随请求和媒体代次生效的有界旧帧持有，以及视频分析工作线程。移除了每次生产后完整周期的额外等待、由 sender 单周期混判三段延迟的规则、实时循环上的同步视频定位和过时的亮度测试夹具。保留完整逻辑帧的单 sender 输出、Host 命令代次与控制权仲裁、实际失败的保护黑帧、独立 WLED 路由及既有节目内容和分析算法。

## 独立复核入口

- `tests/test_managed_runtime_regressions.py` 通过真实 UDP 测 R06–R09。设置 `LIGHT_BELT_RUNTIME_EVIDENCE` 到独立目录可以保存采样、帧生产、候选、提交、发送与收包原始记录。相同合成输入隔离调度机制。窗宽、合格帧数及内容检查以该夹具的 30 Hz、20 ms 注入及可预测移动点为准。
- `tests/integration/replay_realtime_frames.py --managed` 对保存采样时刻和 200／107／279 三种布局逐帧比较实际 `Content` 输出。去掉 `--managed` 后可直接在历史归档中使用同一 Show API。样本包含音频、视频颜色与可用版本的空间边缘特征，检查 22 种注册效果和 44 的单次物理反向。
- `tests/integration/audio-real-components/probe_av_sync.py` 在 Ubuntu 22.04 使用真实 mpv、Weston、PulseAudio、生产 sender 和独立 DDP 接收。选定音轨、外部轨回退、跳转、暂停、自然静音和采集恢复均有下游证据。
- `tests/integration/audio-real-components/probe_realtime_show.py` 播放原始 305 秒节目，核验九路 DDP 和每个实际 RGB24 长度，记录进程资源和 Host 状态。指定 `--fault-node 4` 时需要私有网络命名空间，回环内核会拒绝预先配置的地址，配置目的地在试验全过程保持不变。
- `tests/integration/summarize_realtime_evidence.py` 从测试 JSON 和真实节目 JSONL 计算各层频率、内容变化、重发间隔分布及故障窗口。待独立审计者复跑时，重点挑战候选年龄预算能否覆盖实际计算相位、同代次刷新会否延长持有、迟到工作能否覆盖最新权威，以及冻结判断有无误伤静态或稀疏时间戳。

## 可复核的软件结果

本地 Windows 以 30 Hz 生产配置，在真实 UDP 目的地回环中重复三次，两组均注入 20 ms 渲染工作量。R06 的生产频率从 16.00–16.53 Hz 恢复到 29.97–30.24 Hz，同窗口有效提交从 16.00–16.53 Hz 提升到 24.14–25.20 Hz，实际变化从 16.04–16.81 Hz 提升到 24.28–25.19 Hz。sender 提交在两组分别为 25.44–26.44 Hz 与 24.14–26.73 Hz。后者受 Windows 调度、映射及独立线程相位影响，生产率和网口收包率需要分别报告。

连续播放启动的 1201 三轮分别拒绝 33、34、34 个候选，0.85 秒观察窗内都没有非黑输出。修复后三轮都收到非黑 DDP，首次用时分别为 111.85、113.46、115.14 ms。冻结试验保持既有画面输出，运行状态明确转为 `stalled` 并在继续推进后复归。合法持有覆盖超过 0.5 秒的等待及 0.75 秒的新代次准备。专项另覆盖 IPC 失联后同命令恢复、真实生产线程阻塞触发黑帧、准备超时、同代次参数刷新、迟到 seek 淘汰和过载解除。

对比完整 1201 与修复工作树，200、107、279 三种布局各回放 1,525 帧节目及 22 种效果的 1,320 帧。固定媒体时点和合成输入下，逻辑浮点、物理 DDP 字节及每节点载荷全部逐帧一致。44 从正向切为反向的一次性对照只反转该节点像素，其他八路字节相同。0831 初始／最终、1121、1201 各还原了 763 帧每布局的历史同输入基线。每种布局中，0831 两提交相同，0831 最终到 1121 有 521 个节目样本改变且独立效果差异在 `video_ambient` 和 `video_audio_fusion`，1121 与 1201 在同输入布局下相同。0831 不支持空间边缘字段，历史回放按各版本支持的输入合同供给。原稿的 Git blob 为 `848009c504e50c14c6af94d878415f7f29187cf3`，LF 规范化 SHA-256 为 `9d0243518b73b6f13b4fbe9cbaff61578bf600d9ff57899cb31fe4523dc1edf7`。

Ubuntu 22.04 x86_64／WSL2 的 AV 组件探针退出 0。组件为 mpv 0.34.1、PulseAudio 15.99.1、Weston 9.0.0 和 FFmpeg 4.4.2。分别用独立 PCM 频率估计及三节点收包验证内外轨、跳转、暂停、音源切换、静音、采集恢复和音视频融合。该环境用虚拟音频终点，无法证明 RK3588 上的出声或光学延迟。

启用 Host 看门狗的首次原始节目完整软件回放达到 305.383 秒观测位置并自然停止，退出 0。该轮启用真实媒体播放和视频分析。八条正常路径各收 8,610 包，单节点路由故障路径收 8,491 包。正常节点 1 的间隔 P50／P95／P99 为 34.27／39.63／43.28 ms，内容变化约 8.87 次／秒。单节点受到约 3.92 秒内核路由故障，其地址保持配置，恢复后重新收包。该次整段未观测到 sender 故障。主机观察、软件回环和实物体验设立各自判据。

此前回放有一轮在约 197 秒触发生产看门狗，无 Host 恢复线程的旧夹具持续到停止。定点复测从 190 秒播放到 211 秒期间没有重现。保留失败原始数据，未将途径差异当作根因。看门狗触发时先进入安全输出，并新增生产线程调用栈以定位阻塞边界。多负载重复试验和现场性能仍需要覆盖这个窗口。

最终候选启用真实定向 PCM 和视频分析，播放原片至独立 mpv 连接收到 `end-file/eof`，此连接最后一次数字位置为 305.566667 秒。Host 自然停止，同一 sender 进程正常退出，本轮总时长 320.51 秒。实际收包 76,907 个，八条正常路径各 8,557 个，故障注入节点 4 收 8,451 个。该节点的内核路由断开与恢复事件相距约 3.51 秒。测量窗内该节点停止收包，八路继续运行，九路最后收包均为全黑。

正常节点 1 在整段发送、过渡和结束期间平均收包 27.94 Hz，间隔 P50／P95／P99 为 34.40／42.43／50.81 ms。内容变化 9.15 次／秒，最长相同 38.37 秒，需按节目 cue 判读。按独立 mpv IPC 事件与 renderer 的单调时钟对齐，每 30 秒窗的媒体观测差 P95 为 16.67 ms，逻辑帧提交时的差 P50 为 33.33–83.33 ms，没有随播放时间持续累积。测量分辨率受 mpv 的 60 FPS 位置量化和 IPC 投递影响，范围截至本机软件提交。

播放期间部分视频特征超过 0.20 秒有效年龄，按节目已有路径降级并复归。完整回放无 sender 故障，软件端测得 sender 的 RSS 起始约 350 MiB、最终约 359 MiB、峰值约 378 MiB，峰值 52 个线程、11 个 fd。WSL2 样本用于软件负载与行为检查。现场仍需核实 RK3588 在实际视频解码、PA、控制命令和 Wi-Fi 并发下的视频特征及时性，以及九条灯的实际刷新和声光同步。

当前管理入口的 `single_dot` 对照也通过九节点 DDP 收包。节点 3／strip_44 在约 3.19 秒收到 80 包，32 次内容变化，移动轨迹误差最多 1 像素。静态夹具的零内容变化是期望行为。新序号重复旧移动载荷的负对照被轨迹判据检出。

亮度 API 的旧测试在 1201 完整套件和改动后的 production 套件复现相同失败。旧夹具替换了负责调度 HTTP 的 `_reconcile_lighting`，同时要求它已提交 POST。更新后的夹具从同一 HTTP API 调用经过真实的异步管理队列，等待已进入队列的工作结束，再严格核对启用设备唯一的目标和 JSON 正文、停用设备零次调用。实际非阻塞行为继续由阶段 05 的慢 HTTP、路由换址及 DDP 独立性集成检查支撑。

Windows 上还在基线和候选单独复现了 `test_bootstrap_installs_missing_package_and_uses_software_verification[verify-install.sh-1]` 的 60 秒 Git Bash 子进程超时。隔离 Ubuntu 使用相同夹具在两边均通过，各 4.57 秒。本专项的启动脚本及其安装验证合同未变。

Windows 试验使用仓库共享的 Python 3.11.9。Ubuntu 探针使用隔离的 Python 3.11.18 及虚拟音频终点，PulseAudio 日志保留系统模式、cookie 和缺少系统 D-Bus 的提示。

| 最终候选的已复核命令 | 退出码 | 结果 |
| --- | --- | --- |
| `.\.python\Scripts\python.exe -m pytest -q --suite fast --basetemp tmp/rt-accepted-fast` | 0 | 386 通过，8.81 s |
| `.\.python\Scripts\python.exe -m pytest -q --suite production --basetemp tmp/rt-accepted-production` | 0 | 1,687 通过，2 跳过，1 条 Starlette TestClient 兼容性弃用告警，214.39 s |
| `.\.python\Scripts\python.exe -m pytest -q --suite full --basetemp tmp/gatefull` | 0 | 1,990 通过，2 跳过，1 条相同告警，943.81 s。上一轮记录的 Git Bash 超时在本轮未重现 |
| Windows 影响面回归及 Phase 40 治理组合，`--basetemp tmp/rt-continuous` | 0 | 190 通过，1 条相同告警，84.31 s |
| `.\.python\Scripts\python.exe tests/integration/audio-real-components/probe_wled_motion.py` | 0 | 九路动态轨迹、静态基线和负对照通过 |
| Ubuntu 隔离脚本 `run-capture-jammy.sh av-continuous` | 0 | 真实音频、视频、Host 控制与三路 DDP 联动通过 |
| Ubuntu 隔离脚本 `run-show-accepted-jammy.sh full` | 0 | 305 秒原片、定向 PCM、九路真 UDP、独立 EOF 和受控网络恢复通过，320.51 s |
| Ubuntu 隔离脚本 `run-field-tool-jammy.sh` | 0 | 现场采集工具读取真实暂停的 mpv 和 279 像素 Profile，记录 Host 不可达并持续采样 |

影响面和治理组合使用如下实际命令。

```powershell
.\.python\Scripts\python.exe -m pytest -q tests/test_media_fusion_quality.py tests/test_managed_runtime_regressions.py tests/test_managed_renderer.py tests/test_managed_adapter.py tests/test_mpv_adapter.py tests/test_host_playback_contracts.py tests/test_host_service_api.py tests/test_phase40_software_contract_closure.py --basetemp tmp/rt-continuous
```

## NanoPC-T6-LTS 现场验收

**NOT HARDWARE VERIFIED。** 从真实 `pi` 服务用户、实际安装检出目录运行下列命令。将 Socket、Profile、素材及 Host URL 替换为当前生效位置。工具只读采集，tcpdump 需要该环境允许抓包。缺少抓包权限时照常写入控制面和进程记录，并把失败留在 `packets.log`。

| 验收边界 | 现有证据与现场判据 |
| --- | --- |
| 安装 | 软件部署夹具已有 Windows 与 Ubuntu 记录。实际板卡按仓库安装验收核对提交、依赖和服务文件。 |
| 配置 | 模板及回环确认 279 像素和九个 DDP 节点。现场采集实际运行的 Profile、节目、设备映射、固件版本与 44 的物理方向。 |
| 独立服务启动 | 私有 Ubuntu 已走 Host 和引擎运行入口。现场独立启动后检查服务身份、进程、IPC、API 和错误日志。 |
| 外设连接 | 私有环境使用虚拟显示、音频终点及 UDP 接收器。现场分别检查 HDMI、PCM／功放、WLED HTTP 与接收链路。 |
| 物理输出 | 现场独立测实际显光、声光同步、像素顺序和故障行为，对齐发送端、接收端及外部采集时钟。 |

```bash
./.venv/bin/python -m scripts.hardware.capture_realtime_acceptance \
  --output "$HOME/light-belt-realtime-field" \
  --host-url http://127.0.0.1:8443 \
  --mpv-socket "/run/user/$(id -u)/light-belt/mpv.sock" \
  --profile config/runtime/wled-ddp-mdns.yaml \
  --show assets/energy-wakeup/energy-wakeup.yaml \
  --media assets/energy-wakeup/energy-wakeup.mp4 \
  --duration 330 --wled-readback
```

1. 先核实实际配置、安装、独立服务启动、外设连接及授权范围。抓包开始后按正常 Host 入口播放完整节目，同时在接收侧和实物光学侧保留同步记录。有效 Profile 应覆盖九台设备和 279 像素，44 对应其有效物理方向和 35 组。核对两端 DDP PUSH、类型、偏移、长度、时序及 WLED 的固件和实时输出状态。
2. 在另外的捕获窗口重复暂停／恢复、连续 seek、替换、停止／重播及控制模式交接。正常持有期保留有效画面，确认更换后的首帧属于最新节目位置。静态或黑场依个别 cue 预期判断。声音、实际 HDMI、灯条方向和同步均用独立外部判据。
3. 用批准的隔离台架使单节点 UDP 路径失效，保留配置地址和其他八路。核对失败节点、八路的连续接收与恢复后的最新地址及亮度。分别观察 WLED HTTP 管理通道和 DDP；改变 WLED、IP 配置或物理接线前保留原台架状态。现场体验容差依据授权台架的复测分布审定。
