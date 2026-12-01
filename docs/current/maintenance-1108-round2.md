# LIGHT-BELT 1108 第二轮维护与工程验收

基线为本地分支 maintenance/1108-av 的 206ee165f25900168749fa6a70b58659586eef42。测试和修改在 light-belt-maintenance-1108 工作树完成。

## F01 · 停播爆音与音频设备恢复

真实 mpv 0.34.1 和 PulseAudio 15.99.1 的独立实验通过 19 项，耗时 67.29 秒。首次待机、长暂停、正常停止、异常退出和自然结束后，软件 sink 分别在 5.008、5.051、5.016、5.003 和 4.982 秒进入 SUSPENDED。短暂停、兼容格式换片、静音和零音量的状态对照通过。长暂停保留原 AO，停止和自然结束释放它。对照的局部 idle 属性只在设备登记或模块重载时生效，另一个 sink 仍可正常挂起，管理员显式 suspend 仍可使用。

Jammy 的挂起模块会关闭底层 PCM。FriendlyElec 参考内核的 ASoC 还有独立的 5000 ms pmdown_time，RT5616 声明使用该延迟。AO 的停止、PCM 的释放、DAPM 关电和功放动作是不同的事件。保持局部或全局不挂起、延长 AO 生存期及静音 PCM 保活均会改变资源占用，不能据此确定实体爆音的成因。当前部署保留既有省电策略。实机以独立录音对齐 PA、ALSA 和 DAPM 事件，再做可逆的局部 A/B/A。若 codec 端稳定而功放端出现瞬态，应转向功放的静音或电源时序。完整方案比较、命令、判据、回退和待机功耗要求见现场文档。 [现场判定与回退](maintenance-1108-round2-physical-audio.md)

另外复现了软件层的独立故障。PulseAudio 重启或在初播时无 sink，旧 mpv 配置会丢失 AO 和选中音轨。新 sink 出现后同一节目仍无声，重新开播才有 PCM。在配有节目分析的本地视频中，mpv 以 PulseAudio 作为输出；无法打开它时保留音轨解码和媒体时钟，临时处于无实际音频输出状态。Host 仅在有已选节目音轨且 mpv 实际报告 null AO 时查询正常 PulseAudio 默认设备，使用 mpv 原生 ao-reload 恢复输出。请求带当前会话代际检查，无后台播放流，不固定声卡名，也不改变默认设备、用户音量或蓝牙优先级。独立组件对照测得恢复后的 PCM RMS 约 2895，仍用原节目和选轨。 [mpv 0.34.1 AO 选项](https://github.com/mpv-player/mpv/blob/v0.34.1/DOCS/man/options.rst) · [mpv AO 重建实现](https://github.com/mpv-player/mpv/blob/v0.34.1/player/audio.c)

**NOT HARDWARE VERIFIED**。物理爆音成因、消除效果、RT5616 的实际 BSP 和功放状态、扬声器听感、温升与功耗均待目标机测量。

## F02 · 解码资源、定位与清理

206ee16 在 READY 前从零解码整条音轨并写入匿名临时文件。单声道 44100 Hz float32 每秒 176400 字节，305 秒约 53.8 MB，1800 秒约 317.5 MB，开播、反向定位和恢复 YAML 都重新支付该成本。十秒 READY 门槛由 d4d9fd9 引入，当时主要用于等待媒体初始化、输出和节目配置。上一轮的合成素材并非现场资产。当前工作树仅包含 YAML，energy-wakeup 的 Show 为 305 秒，实际媒体的文件大小、容器、编码、轨道及目标机临时目录的挂载方式须现场采集。

保留旧 Host 与灯光子进程两个资源所有者。灯光子进程从 mpv 已确认的位置开始输入侧 seek，持续读取一个有背压的 FFmpeg PCM 管道，前置准备只需要当前分析窗；顺序运行复用当前进程。Host 的 seek 继续重建渲染器，以重置 Show 状态、滤波和视频定位；新渲染器从目标位置解码。当前每次定位可重新打开解码器，但与整个节目时长成比例的预解码和临时文件写入已移除。当前 PCM 窗、管道队列和 stderr 保留有限数据，源文件仍由 mpv 与 FFmpeg 各自读。READY 前读首窗，断流、解码进程失败或退出码异常会报错，正常 EOF 按已选轨静音处理。取消时关闭并回收解码进程。Host 服务由 systemd 管理，服务异常退出的子进程清理由服务 cgroup 和进程自身管道退出共同覆盖。不要将独立运行、强制 SIGKILL 和 systemd 生命周期混为同一证据。

按次复用整轨结果仍需第一次完整解码及维护会话身份、缓存失效和容量。逐窗新建 FFmpeg 进程会把启动代价放进实时周期。随时钟连续读的管道只保留当前播放所需 PCM，没有跨节目缓存。FFmpeg 使用输入定位与统一时间轴，保留音轨原始偏移，时间戳断层按重采样补偿，音频 EOF 后的视频分析仍有有效时钟。相同路径节目在播放中被替换时，重建依据设备、inode、大小和修改时间拒绝新旧文件混用，新一次开播重新接收现有文件版本。该检查是本地普通文件身份校验。

Jammy 的同素材读窗对照中，305 秒 AAC/MP4 的旧版整轨准备为 3.256 秒、PCM 53.8 MB，1800 秒 AAC/MP4 为 5.539 秒、PCM 317.5 MB。新路径无整轨 PCM 文件，首个有声窗分别在 0.360 和 0.135 秒可用，顺序重叠窗约 0.1 ms，样本内观察到的 Python 缓冲峰值分别为 32768 和 24576 字节。远距读取含进程换段与回收，测得约 0.35–1.44 秒。该对照包含当前系统负载，局部读窗时间不等同于 Host 的开播或定位延迟。44.1 kHz AAC 的合成 MKV 在 1.227 秒开始，0.6 秒和 4.4 秒时间间断测得零 RMS，1.8、3.2、5.4 秒约为 0.088。另一个 8 kHz AAC/MP4 在 600.4 和 1500.4 秒正确提供 44.1 kHz 的分析窗口。首个实现用输出采样率计算 aresample 的非零 first_pts，在输入为 8 kHz 时错误裁掉了远距窗。以输入侧 seek 的相对零点补偿解决了该问题。

停播软件生命周期还发现一项旧缺陷，灯光停止失败时 Host 会提前返回，跳过 mpv 停止。现在两个停止动作各自执行，原错误状态仍可重试。seek 同时要求 mpv 的位置到达且 seeking 为 false，避免把尚在定位中的旧位置当作完成。 [FFmpeg 时间戳与定位](https://ffmpeg.org/ffmpeg.html) · [补偿参数](https://ffmpeg.org/ffmpeg-resampler.html)

## F04 和 F05 · 选轨身份与解复用范围

通过 mpv 的实际 track-list 读取选中轨和 ff-index。存在明确外轨时先使用 audio-add select，再核对外轨路径。音量、静音和失去实际输出属于播放输出，文件分析继续读取选中的节目音轨。无轨视频使用生产 WLED Audio Sync V2，有限长度的已选轨结束后产生静音特征。启动或分析准备失败显式返回错误，后续停止和重新开播仍可用。

1108 的正式 APP/Host 接口和 Kiosk 绑定没有运行中选择音轨功能。直接写 mpv IPC aid 是诊断对照，不是公开节目操作。探针只改变播放器选轨时，扬声器 PCM 变为约 880 Hz，灯光分析保持此前绑定，下一次合法开播恢复默认轨。另一组负对照保持 mpv 选中索引 2 和 440 Hz 的有效 PCM，只改 FFmpeg 分析选轨。静音位置的 DDP 绿色通道由 7 变为 92，证明探针能独立识别分析侧错轨。

mpv 0.34.1 默认优先尝试原生 Matroska demuxer，手册明确指出这种情况下 ff-index 不能保证与 FFmpeg 一致。外轨 audio-add 自己使用 audio-demuxer，主文件 demuxer 对它无约束。生产改为只对参与文件音轨分析的视频按文件设置 demuxer 与 audio-demuxer。通过真实 IPC 验证了实际选中轨与外轨索引，并观察到换片到普通 WAV 后恢复默认选项。命名参数避免 mpv 后续版本增加 loadfile 位置参数时把选项解析到错误字段。纯音乐与无需灯光分析的媒体继续用原播放器默认解复用。 [mpv 0.34.1 选轨与 loadfile](https://github.com/mpv-player/mpv/blob/v0.34.1/DOCS/man/input.rst) · [外轨解复用实现](https://github.com/mpv-player/mpv/blob/v0.34.1/player/loadfile.c)

## F06 · 旧版灯效与分析成本

对照远端原始 1108 178cd5b 的分析器，120 个 50 ms 音频窗覆盖 80、120、440、1300、3000 和 8000 Hz、间歇静音及复合控制状态。RMS、三频段、谱通量、起音、节拍、静音与 MusicControlAnalyzer 派生状态最大实测差为 0。确定性 ShowRuntime 的 video_audio_fusion 在 440 和 1300 Hz 的 RGB 对照一致。生产 energy-wakeup 使用的本地音频调制量是 audio.rms。

新增的原始电平、16 段频谱、主频和主频幅度由已有 Show 参数调制或色彩输入读取。高级消费者在真实 PCM 下产生可区分的配色。440 Hz 的频谱配色由 (1, 0, 0) 变为 (0.9174, 0, 0.0826)。文件分析器和 WLED 有各自的频带映射，现有共享模型定义频带数量及高低分组。现场 Show 使用同一组频谱阈值跨来源复用时，应验证频带和调色阈值。保留上一轮分析字段，无新增灯效模式。Windows x86 上 2000 个窗的分析由 1.66–1.70 秒增加到 2.16–2.19 秒，约 1.1 ms 每窗。**NOT HARDWARE VERIFIED**，需在 RK3588 上复测合成和实际 Show 的帧间隔、分析延迟及 CPU 占用。 [WLED 频带映射](https://github.com/wled/WLED/blob/v16.0.1/usermods/audioreactive/audio_reactive.cpp)

## 软件验收记录

| 验证 | 结果 |
| --- | --- |
| Windows 修改前专项 | 退出 0。114 项通过，35.56 秒。 |
| Windows 两组失败对照 | 解码器窗口/失败处理 2 项预期失败，6.56 秒。停播独立性、seek 完成、单文件参数和文件替换 4 项预期失败，6.84 秒。 |
| Windows 受影响专项复跑 | 退出 0。108 项通过、1 项第三方弃用告警，14.90 秒。 |
| Windows 最终完整套件 | 退出 0。1782 项通过、1 项因目录 symlink 不可用跳过、1 项 Starlette 弃用告警，949.96 秒。重启后以维护工作树作为测试临时目录复跑。日志 full-final.log，清单 full-final-inventory.json。 |
| Jammy 原有 AV 兼容性探针 | 退出 0。24/24，94.37 秒。原 Host API、mpv 窗口截图、选轨、定向 PCM、节目切换、WLED 麦克风输入、九路 DDP 和重启均通过。 |
| Jammy 第二轮联合探针 | 退出 0，131.58 秒。同一 Host 的分析错轨、播放器单独换轨、剪辑末尾、暂停定位、音量静音保留、连续 seek、临时解码故障与同路径替换均观察到预期行为。1800 秒样本从非零位置开播 3.872 秒，四次定位为 4.325、4.262、4.190、4.111 秒。已退出的旧 renderer 和 FFmpeg 由 /proc 复核。 |
| Jammy PulseAudio 恢复 | 停止 PulseAudio daemon 后实际 mpv AO 为 null，媒体时间仍推进，DDP 绿色通道为 92。重建 PulseAudio 后在同一节目位置恢复同进程 PCM，测得 RMS 361.9、440.3 Hz，原 renderer 和原 FFmpeg 继续运行。 |
| Jammy F01 软件挂起对照 | 退出 0。19 项，67.29 秒。局部策略及旧版失去选轨的负对照均覆盖。 |

首次重启后的第二轮探针曾在第二次开播收到 ENGINE_UNAVAILABLE，日志显示灯光子进程未在既有期限内报 READY，根因未复现。保留 jammy-round2-first-after-restart.log。单次恢复采样还曾包含 PulseAudio 新 sink 的启动缓冲，独立最终探针在解除 cork 和媒体时间推进后取样。开播和定位测量来自 x86 Jammy，RK3588 持续性能和实际素材仍待现场复验。

## 复跑、部署与回滚

在维护工作树用项目自带解释器执行。回归日志、环境信息和受控实验位于该工作树的 tmp/maintenance-1108-round2。

~~~powershell
$evidence = (Resolve-Path -LiteralPath 'tmp/maintenance-1108-round2').Path
$env:TEMP = $env:TMP = $evidence
$env:LIGHT_BELT_BASH = 'A:/Git/Git/bin/bash.exe'
$env:PYTHONPYCACHEPREFIX = "$evidence/pycache"
.\.python\Scripts\python.exe -m pytest -q --suite full -ra --tb=short --basetemp=tmp/maintenance-1108-round2/full
& .\tests\integration\maintenance-1108\run-jammy.ps1 -Round2
& .\tests\integration\maintenance-1108\run-jammy.ps1 -LogDirectory 'tmp\maintenance-1108-round2'
~~~

目标机复验时以部署用户采集真实媒体及文件系统信息。用现场实际节目文件替换下方路径，并同一操作序列记录播放及定位请求耗时、mpv 时间位置、渲染帧率、FFmpeg 进程数和服务内存。对连续定位和重播记录动作前后数量，观察退出后是否回到初始水平。

~~~bash
ffprobe -v error -show_format -show_streams -of json /path/to/actual-programme.mp4
findmnt -T /tmp
df -hT /tmp
systemctl --user show light-belt-host.service -p MainPID -p TasksCurrent -p MemoryCurrent
ps -eo pid,ppid,etimes,rss,args | grep -E '[f]fmpeg|[l]ight_engine|[m]pv'
~~~

已有 206ee16 部署沿用其 FFmpeg、mpv 和原生 PulseAudio 依赖。导入和回退以一次干净的部署 checkout 为前提。部署时记录原 HEAD 及实装软件版本，灯带长度、Profile 和 WLED 参数沿用现有设置。

维护工作树可制作仅含第二轮差异的 Git bundle，由现场按批准的本地交付途径传入。

~~~bash
git bundle create light-belt-1108-round2.bundle maintenance/1108-av ^206ee165f25900168749fa6a70b58659586eef42
~~~

在目标机以 pi 执行。只有基线和检查点一致时才更新。

~~~bash
cd /home/pi/LIGHT-BELT
git status --short
git rev-parse HEAD
git bundle verify /tmp/light-belt-1108-round2.bundle
git fetch /tmp/light-belt-1108-round2.bundle refs/heads/maintenance/1108-av
git log -1 --oneline FETCH_HEAD
git merge --ff-only FETCH_HEAD
systemctl --user restart light-belt-host.service
bash scripts/deploy/rk3588/verify-install.sh --require-wayland
~~~

回滚可在部署 checkout 对本轮单一维护提交执行 git revert 后重启 Host，也可以用现场现有的版本回退流程恢复 206ee16。核对 Host 鉴权、音量与静音、原节目切换及现场声音。软件挂起实验在隔离环境完成，实体现场 A/B/A 的独立回滚见现场文档。
