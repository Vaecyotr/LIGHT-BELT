# E1-A 灯效基础机制验收

工作树 `1130-1201-forFriday`，对照基线 `97ab545edd51ad5550e3d02b4a6c53b38ab40a70`。适用生产配置为九路 DDP、279 个控制单元、10 Hz 视频分析和 30 Hz 灯光输出。原版与候选节目各保留原 YAML 和原媒体，`strip_43`、`strip_44` 的反向由生产物理映射处理。

下表列出实施契约和复验入口。软件证据在工作树的 `tmp/e1-a-evidence/`，平台和现场裁决见文末。

| 编号 | 旧实现反例 | 修复后的行为 | 独立验收结果 | 生产路径证据 | 裁决 |
| --- | --- | --- | --- | --- | --- |
| A01 | 相同振幅的 6 kHz 和 8.5 kHz 纯音被宽频段平均稀释至 0 | FFT 窗和既有频段保留，按频带覆盖份额积分幅值平方，补偿 Hann ENBW，频段有效性取实际覆盖 | 24 组纯音的目标响应最大误差 `3.49e-7`，通过 SciPy 独立功率密度及边界对照 | 实际节目 PCM、E0 WAV 和 30 项候选测试 | 软件通过 |
| A02 | 缺失频段被当作有效零，影响色板、增益和恢复基线 | 只在有效频段上插值或取均值。整组缺失时使用创作回退或中性调制 | 无效输入回退、有效零采首色，频段恢复未产生虚假冲击 | `test_e1_spectrum_consumers.py` 的 Show→OutputTransform→DDP 负载 | 软件通过 |
| A03 | 固定文件位置反复产生新序号，渲染器缺少真实观测身份 | Provider 交付同一次采集的不可变快照。文件使用媒体位置，PCM 和 WLED 使用各自的单调时间证据 | 18 秒实际 WAV 取得 720 个独立窗口，重复位置复用身份和采集时刻 | `test_e1_audio_observations.py`、真实 WAV、Linux 定向 PCM 和 Windows WLED 回环 | 软件通过 |
| A04 | 两个到达的峰值被折成一项，随后可能重放暂停期间的旧观测 | 最新连续特征和独立有序窗口批次同时交付，按过期、暂停和内容生命周期处理 | 同批两个独立事件分别交付，多个效果都能处理，持续段 1,128 项身份均无重复 | 实际 WLED 解码、CLI 短暂停、Managed 和 UDP 回环 | 软件通过 |
| A05 | CLI 单点 180 帧只有一个位置，手动调速重建实例，真实 seek 补跑过久热场历史 | Show 使用媒体时间，独立实例使用 `CueMotionClock`。手动热更新保留同目标同效果的状态 | 180 帧中 Single Dot、Flowing Bands、Theater Phase、Ripple 分别产生 72、24、3、116 个不同逻辑 RGB 帧。一小时 seek 只模拟两步，速度归零保留热场 | `independent_180_probe.py` 的生产 ManualEffects 和 `test_e1_independent_effects.py` 的 Managed/CLI | 软件通过 |
| A06 | 通用最低 RGB 染亮独立效果的暗格以及失去音源后的输出 | 删除通用最低 RGB，保留效果定义的底光 | 暗格、亮度零和 WLED 过期后的对应 DDP 字节为零。基线空载仍残留最高 2 个 RGB8 等级 | OutputTransform、生产映射、Windows DDP 接收器 | 软件通过 |
| A07 | 相邻事件被布尔边沿吞掉，迟到事件出生积分错误，固定 16 项容量提前淘汰 | 阈值与独立事件按窗合并，出生对应实际观测时间和运动积分，有限路径和年龄负责回收 | 20 单元/秒的波峰从 19 移到 39，实测衰减比 0.513417119。密集事件保留后全部回收 | `test_e1_effect_history.py`、`ripple_probe.py`、完整 Show 差分 | 软件通过 |
| A08 | 红、黄、蓝、绿依次入历史后被当前绿统一覆盖 | 在插入时采样 RGB，后续实时颜色只影响新样本 | 真实 Show 逐格保留绿、蓝、黄、红，暂停更新后历史字节一致 | ShowRuntime、Managed 暂停场景及 DDP | 软件通过 |
| A09 | 第 20 步的蓝色补到未知较早格，`.15s` 到达的新颜色写入 `.1s` 槽 | 作者时间线按到期时间求值，实时旧值仅在可证明 held 时使用，未知槽与实测黑分开保存 | 未知、合法 held、过期、换源、反向和 10/19/35/75 单元验证通过 | `test_e1_history_observation_timing.py`、真实 ShowRuntime 和视频 presentation | 软件通过 |
| A10 | 重复媒体时刻刷新颜色可能推进历史或重放事件 | 同位置允许实时视频颜色刷新，已存在的运动位置、光波和历史状态保持 | 活动光波、历史 RGB、普通位置在暂停前后一致，恢复后继续推进，旧暂停事件未重放 | 混合 Show 的实际 DDP 字节，真实 mpv 暂停、跳转、换轨和延迟恢复 | 软件通过 |

## 音频观测和运动时钟

ManagedAudioInput 拥有输入设备与分析状态。真实 PCM 窗按输入样本步进并保存采集时间估计。WLED V2 的 peak 表示发送包携带的脉冲，接收器保存包的本地接收顺序和接收时间。文件的相同媒体位置复用同一个观测。观测时间独立于对旧效果提供的渲染时刻特征投影。多个灯效读取同一帧上的同一批事件，每个实例按源 epoch 和样本序号处理一次。

Provider 接收每个设备实际交付的窗口，保持一个最新连续观测及一个有界待消费批次。批次容量容纳一次生产 WLED 排空预算及配置的有效窗口内的正常 PCM hop。超过有效期的事件从批次删除，过载有计数。暂停不交付事件，新媒体或独立内容实例只接纳其生命周期内仍有效的观测。源 epoch 变化重置比较基线，已有波仍按自身生命周期衰减。

手动模式每条目标按实际效果实例持有时钟。速度指令生效时，先以原速度积分指令之前的区间，之后使用新速度。节目 cue 使用媒体时间，并保留各自的运动积分。实时热场遇到无法补齐的区间从当前有效步段开始。离线完整回放仍从已知起点模拟。

## 证据复验

`tmp/e1-a-evidence/recorded_input_probe.py` 用 E0 原始 18 秒 WAV 通过生产文件音频 owner 取得 720 个不同观测，输出逐观测 JSONL 和 16 频段 NPZ。保留了 25 个不同的已接受事件身份。该事件数是当前运算合同的输出，之后的创作可以结合独立观测、强度与时钟选择自己的阈值。

`tmp/e1-a-evidence/ripple_probe.py` 保存波峰位移、指数衰减、九路密集波成本和 RGB 时空图。`show-differential/` 包含两份节目及同一媒体的输入、初始源码、修改版源码、固定及实际 PCM 的渲染轨迹、9150×279 三层数据、逐 cue 差分与计时脚本。

`tmp/e1-a-evidence/live-runtime/` 保存 Windows 上真实 mpv、生产 Managed 和九路 UDP 回环的控制/帧/收包日志。Jammy 组件运行保存真实 mpv、PulseAudio、定向 `parec` 和生产 DDP 回环；手机身份控制使用测试输入，实际路由、录音和包由系统组件产生。

## 完整节目差分

两组实验均保留从 0 到 304.9667 秒的 9,150 个采样、279 单元及三层 RGB。固定重放的音频、音乐和视频共享字段逐样本一致。重新分析实际 PCM 时，视频特征仍逐样本一致，9,112 个音频特征采样发生变化，包含修正的频段和逐窗瞬态。19 个采样的 MusicControl 共享字段有差异。

| 节目 | Cue 数 | 固定 AV 的 RGB8 变化帧 | 实际 PCM 的 RGB8 变化帧 | 发生贡献变化的 Cue |
| --- | ---: | ---: | ---: | --- |
| 原版 | 409 | 479 | 479 | `pdf_fish_cabin_onset_ripple` |
| 候选 | 155 | 714 | 718 | `fish-ceiling-onsets`、`fish-right-onsets`、`right-aurora-music-teal`、`right-aurora-music-violet` |

五项变化都来自 `onset_ripple`。固定实验隔离出事件消费、出生时间和路径回收的差异。实际输入重放还改变了涟漪使用的有效频带及少量连续瞬态值，相应 cue 的既有亮度调制继续有效。其它 cue 的贡献保持一致；两份节目均无 `history_stream`，历史行为由独立 Show 反例覆盖。

最终工作树从每份已记录的 AV 输入重放，四组输出的全部逻辑 RGB、映射 RGB `float32` 和 DDP RGB8 与相应捕获逐点相等。实际 PCM 重放的渲染 P50/P95/P99 为原版 7.11/13.94/19.97 ms、候选 7.18/11.69/16.25 ms。包含输出变换、映射和量化的离线链路分别有 19 与 22 个采样超过 33.33 ms。该录制期间 Windows 同时运行验证任务，在线节奏取独立回环记录。

## 运行与资源

Windows 组件回环 20 项字节检查全部通过。相同基线在 WLED 过期后仍显示最高 2 个 RGB8 等级，修复后对应九路熄灭。真正的短暂停、轨道替换、音视频不同步与恢复、独立手动、mic→auto、亮度零及恢复、关灯均有控制与 UDP 记录。Jammy 组件保留了 8,069 个实际 DDP 包及 11 份独立 PCM；测试涵盖切换外部及嵌入轨、两个受控手机身份、释放后恢复节目声、强制终止并恢复录音进程、自然静音以及声画融合。

120 秒持续段每路收到 3,600 或 3,601 包。收包间隔 P50/P95/P99 为 34.386/45.754/49.080 ms，最长 61.767 ms。渲染为 1.295/1.835/3.671 ms，Provider 为 0.225/0.317/0.442 ms。1,128 项可识别事件身份均只出现一次。常亮测试输入在稳定段保持相同负载，视频正常播放段另外观察到 1.1 秒内 11 次内容更新。稳定窗口 RSS 均值从 152.69 MB 到 154.79 MB，包含记录与收包开销；关灯后未出现迟到亮帧，Managed 工作线程最终退出。

九路 10 Hz 密集波在 `wrap`、速度 0 下，1.5 秒、8 秒和最大 60 秒衰减配置的 effect wall P99 分别为 1.13、1.32、31.64 ms。最大衰减配置的 4,801 条有效波完整保留，停止输入并超过有效年龄后回收至 0。该压力组合的最长单次 effect 调用为 46.08 ms，给目标机 30 Hz 调度留下待测边界。离线 timing 和实时 UDP 收包各自保留全量采样。

## 最终测试记录

Windows 使用仓库解释器、隔离的 PyAV 16.1.0、Git Bash 和普通用户环境。每项测试使用 `--basetemp` 指向相应的证据子目录。

| 命令 | 退出码 | 结果 | 耗时 |
| --- | ---: | --- | ---: |
| `.\.python\Scripts\python.exe -m pytest -q --suite fast` | 0 | 389 passed | 3.99 s |
| `.\.python\Scripts\python.exe -m pytest -q` | 0 | 1,935 passed、2 skipped | 184.24 s |
| `.\.python\Scripts\python.exe -m pytest -q --suite full` | 0 | 2,238 passed、2 skipped | 596.56 s |

历史单灯带快照保留原文件。四个涟漪 cue 的向量累加只产生浮点末位差异，历史数值比较使用 `2e-14` 绝对容差并保留离散量精确比较；同一版本的两次渲染仍逐字节一致。两项历史回归和比较器测试共 5 项通过。FastAPI 测试依赖的 Starlette/httpx 弃用提示仍记录在日志中。

## 下一阶段接口

`spectrum_bands` 可以读取同一次有效频谱及每段有效性。`bass_meteor` 和 `treble_starfield` 可以按源 epoch、真实序号及独立时间观察变化。`timbre_flow` 可以在固定时间槽保存有效颜色和增益，并区分过去的空槽。四种效果的创作参数仍在 E0 设计记录中。

位置采色仍需要后续验证包络与颜色强度怎样分离、真实目标灯带身份怎样传至采样器、虚拟路径成员怎样保留各自视频分区、出生点怎样传给事件采样器，以及作者、目标和物理方向坐标的对应。实时颜色刷新由当前 compositor 路径处理，后续 renderer 内部采色涉及同一状态推进约束。

## 平台范围

实际灯具、手机蓝牙射频、NanoPC-T6 上的尾延迟及光学效果为 **NOT HARDWARE VERIFIED**。在已获准的 NanoPC 测试会话中，使用实际生产 Profile。先运行组件复验，再选择一轮正常节目、暂停跳转、手机→原声和关灯序列并同步采集。

```bash
docker build -t light-belt-audio-integration tests/integration/audio-real-components
docker run --rm --network none --mount "type=bind,source=$PWD,target=/work,readonly" \
  -e LIGHT_BELT_COMPONENT_ONLY=av light-belt-audio-integration
read -r -p '输入生产 DDP 出口网卡名：' e1_capture_interface
e1_capture_started=$(date --iso-8601=seconds)
timeout 120s tcpdump -i "$e1_capture_interface" -w e1-a-nanopc-ddp.pcap 'udp dst port 4048'
journalctl --user -u light-belt-host.service --since "$e1_capture_started"
```

按九个实际 DDP 目的地核对样本更新率和收包间隔的 P50/P95/P99、丢帧、暂停变化、关灯后的零负载，以及实体灯带的方向和内容。Windows 和 Jammy 日志可作为同源对照。
