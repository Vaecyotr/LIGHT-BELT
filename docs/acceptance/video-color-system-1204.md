# LIGHT-BELT 视频颜色系统专项验收

实施基线为 `f0610c97238dcaa0d71eef9e626d6536ec63ddba`。工程源码在指定目录的 `source` 工作树。正式 409 Cue 和候选 155 Cue 的 YAML、原片、已有音轨、九路配置及创作参数均按各自基线执行。源视频和两份 YAML 的 SHA-256 分别为 `79ed7c04f7670bf80bed3d4ff827a0153d2e3d834516546a23a5a33e14aaed2c`、`add979346503e3667cbea1516234734170dcace0d245dcad299282c042e0848a`、`bff94c181ecbf1b0da73ecfa828aee3e9c5a7878aba854608a3904a66d8b6c45`。43、44 号的反向设置沿用原工作树已有的生产方向修正。

## V01–V14 裁决

| 编号 | 原始反例 | 根因 | 实际修改 | 修复后结果 | 回归证据 | 裁决 |
|---|---|---|---|---|---|---|
| V01 | BT.709 Limited 红色参考 `(254,0,0)`，旧 Reader `(232,0,1)`。原片 112 秒 RGB24 参考 MAE 3.65 | OpenCV 解码转换未正确应用流矩阵。PyAV 的直接 reformat 同样无法覆盖所有 Full 范围路径 |`VideoReader` 使用 PyAV 解码和 FFmpeg scale→BGR24，消费原始颜色矩阵与范围。锁定 PyAV 16.1.0 | 同一 BGR24 参考下 30 个原片位置逐像素一致。11 色×8/10 位×601/709×Full/Limited 最大差分别为 0 和 2 | `reader-evidence/{program-errors,swatches-errors}.csv`、`test_video_reader_color_contract.py`、锁定安装及 arm64 wheel 验证 | 已修复 |
| V02 | mpv 默认选第二轨，旧分析仍用第一轨 | 播放器和分析器未共享选中流身份 | Host 使用 libavformat，现有观察器订阅 `track-list`，传递选中 `ff-index`。切换时撤销旧工作和已显示特征 | 同一暂停位置按 2→1→2 切换，回环 RGB 梯度随实际轨道反向。迟到结果被撤销。禁用轨道和纯音频时视频分析退出，音乐、手动灯效继续 | `wire-*/{checks.json,timeline.jsonl}`、`test_media_observer.py`、`test_paused_video_color_refresh.py` | 已修复 |
| V03 | 暂停启动和跳转后已有有效特征，12 号仍保持暗色 | Managed 和 ShowRuntime 都只按时间缓存 | 缓存加入视频输入变化。在同一时刻刷新确实消费视频的贡献，复用上次音频、运动及无关 Cue 的贡献 | 暂停启动、前后跳转、换片及切轨的当前目标颜色进入 UDP。相同时间下独立 Chase 贡献保持一致 | `wire-*/metrics.json`、`test_paused_video_color_refresh.py` | 已修复 |
| V04 | VideoFeatures 用请求时间冒充 PTS，VFR 的帧数/FPS 不能推算 EOF | OpenCV 帧号和毫秒寻址混用 | 使用真实解码 PTS、媒体原点、实际最后帧时长及容器流时长。按有效宽高比及旋转显示方向取画面。Jammy 音频预卷映射至 Show 原点 | 普通 CFR/VFR、跳转和 EOF 对照通过。请求 0.21 秒选中容器 PTS 4.2 秒，媒介位置 0.2 秒。非方像素和旋转同顺序 oracle 最大差 1 | `reader-evidence/media-cases.csv`、`test_media_fusion_quality.py`、Jammy 回环 | 已修复，HDR/广色域色调映射留待专门验收 |
| V05 | 红 7 行加绿 53 行使饱和度为 `1.0000000000000002` | 分析器输出的有限统计未消除浮点舍入误差 | 仅在数学结果产生处截断有限区间，保留模型合法值检查 | 原精确输入反复分析通过，全黑、灰色、饱和色以及 NaN/Inf 和非法输入对照通过 | `color-analysis/{red.log,green.log}`、`test_video_color_accuracy.py` | 已修复 |
| V06 | 一行白光使蓝底顶部均值约 `(.966,.966,1)`，绿蓝 7:8 时绿约 .986 | 深度和空间采样各做一次亮度加权 | 深度等权均值、空间面积积分 | 白线 `(1/15,1/15,1)`，绿蓝 `(0,7/15,8/15)`。逐列红蓝与独立积分一致 | 同上及实测完整 DDP | 已修复 |
| V07 | 64 样本再插到 75，75 色带旧算法 MAE .259 | 中间压缩与加权共同损失空间信息 | 保留 160/90 边缘样本，按目标单元重叠面积重采样。超采样用单元中心线性插值 | 1/10/19/35/75/97 单元及横纵向、不整除尾部均有独立积分对照 | `test_video_color_accuracy.py`、`color-analysis/comparison.json` | 已修复 |
| V08 | 厚黑边、非对称黑边、字幕、同内容不同封装分区不一致 | 裁剪要求对称且拒绝厚边，分区与边缘坐标不同 | 四类颜色共用有效矩形。近中性、成对且有宽幅内容边界时裁剪，容许局部字幕 | 原反例与独立裁剪参考通过。全黑、单侧暗区和实际 265 秒渐暗边缘保留 | `test_video_color_accuracy.py`、`test_video_border_quality.py` | 已修复。单帧证据不足时保留全图 |
| V09 | 50/50 红蓝变化一列即跳色。225 秒暖色被近黑背景压制 | 单桶竞争跨边界分裂，固定平票规则，近黑占据面积 | 相邻桶合并支持，代表色取参与像素真实均值。有效彩色簇抑制近黑，近似平票保留上一候选 | 量化边界、近等面积扰动、硬切、黑底主体与噪声对照通过。固定旧 BGR8 输入下 225 秒代表色由近黑变为实际暖红，265 秒 G 从 .022 升至 .159 | `color-analysis/comparison.json`、`test_video_color_accuracy.py` | 已修复 |
| V10 | Ambient、Fusion 在权重 1 到 .01 时 RGB 无变化 | 原有退化权重只进入显式 ColorSource | Ambient、Fusion、Chase 在各自落色边界消费既有权重。双视频 Chase 的单次退化由显式 ColorSource 执行 | 24 帧退化曲线、各权重点、恢复、真实 UDP 和显式/旧式组合通过 | `color-consumers/degradation-udp.csv`、`double-source-{red,green}.log`、`wire-*/timeline.jsonl` | 已修复 |
| V11 | 均匀 `(120,100,90)` 时，中频从 0 到 1，旧 Fusion 边缘 RGB 差为 0 | 真正落色的边缘分支跳过中频处理 | 实际像素先按原 HSV 饱和度公式处理，再按视频权重向 fallback 过渡 | 原反例边缘最大差 .0185882353，与独立 HSV 及原分区响应吻合。灰阶、饱和色、低频、响度、高频、节拍和静音有对照 | `color-consumers/{summary.json,green.log}`、`test_video_color_consumers.py` | 已修复 |
| V12 | 相同 0.8 运动包络，暗原色会使显式换色幅度下降 | ColorSampler 以 renderer RGB 峰值作为现有颜色包络 | 保留 Fusion 唯一视频 RGB 亮度来源。移除无视频时额外的 .5 增益切换。记录显式 ColorSource 幅值合同 | 0.65 全局亮度与 1.3 gamma 经 OutputTransform 一次应用。独立对照的显式换色幅值 0.4 / 0.08 有原始证据 | `color-consumers/{summary.json,mapping-gain.log}` | 视频重复增益已闭合。通用颜色包络交接 |
| V13 | 每渲染一次固定 EMA 导致时间常数随渲染率变化。普通帧间差触发循环寻址及采样时间漂移 | 色彩 EMA 按调用计数。连续解码的寻址窗口与播放器跳转受不同事实决定。视频请求按上次迟到时间计算 | 以 30 Hz 标定 EMA 保留率，按实际时间换算。连续 Worker 在同媒体代次从当前位置补解，采样对齐 10 Hz 媒体网格 | 15/30/60 Hz 实测相同时间颜色响应一致。红/蓝硬切、黑、白闪及恢复有时间曲线。独立 30 Hz 发包继续 | `color-consumers/temporal.json`、`test_paused_video_color_refresh.py`、同条件 Reader 基准与平台回环 | 已修复。10 Hz 的采样相位仍可遗漏单个 60 fps 闪帧 |
| V14 | 同侧灯带共享边缘，旧配置表表面可控制映射 | 实际消费者使用各 strip 的 `video_zone`，同侧安装坐标未实测 | 核验生产方向、物理映射和颜色角色。保留旧配置查询接口 | 9 路 279 单元，共 13.95 米，43/44 物理反向。改动旧映射表不影响实际 RGB。四短带屏幕延伸，五长带按编排承担环境和运动 | `test_production_physical_directions.py`、`color-consumers/mapping-gain.log`、完整预览及 UDP | 已核验。各带独立安装区间仍待测绘 |

## 播放器、分析和颜色合同

- `playback-time` 与当前 playlist entry 组成受现有媒体代次控制的 Show 时钟。正式入口使用 libavformat，因此 `ff-index` 可直接匹配 PyAV Stream.index。mpv 的 `vid` 仅用于播放器选轨控制。未知映射只影响视频颜色。
- `VideoSample.position` 是获知当前画面的请求位置，参与既有保持和退化。 `frame_pts` 是源容器 PTS。 `VideoFeatures.timestamp` 是所选画面 PTS 减去容器媒体原点。VFR 画面可以合法保持跨多个采样区间，请求时间代表这一采样的有效观察。
- 0.4 秒保持期与随后 0.2 秒线性退化由 VideoPresentation 管理。各消费者只做一次视频到 fallback 的插值。黑场是有效颜色，缺失特征走 fallback。出生事件继续使用其原有颜色合同。
- 边缘为显示画面坐标中的编码域 RGB 序列，无加权及任意样本上限。分区色、代表色、平均色、亮度、饱和度和变化继续存在。音频原始特征、16 频段、状态、事件身份及独立运动保留。

## 完整节目差分

每一组保存 `9150×279×3` 逻辑 RGB、物理映射 RGB、DDP RGB8 以及对应视频、音频和 MusicControlState 记录，覆盖 `[0,305)`。终止包由实时回环另行记录。

| 节目 | 固定旧音视频特征，DDP MAE | 重新解码分析，DDP MAE | 视频作用范围外最大差 | 独立 Cue 贡献一致 |
|---|---:|---:|---:|---:|
| 正式 | 0.07550 | 0.31991 | 0 | 130,917 |
| 候选 | 0.05841 | 0.24120 | 0 | 55,727 |

全部音频及 MusicControlState 行一致。4 份完整预览含实际视频与物理映射 RGB，每个控制单元用 12 像素表示 5 厘米。无损 PNG 对照覆盖 112、120、165、175、225、265、300 秒。详见证据包 `programs/REPORT.md`。

最终四线程 Reader 重跑正式节目，9,150 行视频、音频、MusicControlState、合成记录及全部 RGB 数组与先前修复版逐值一致。两份 `frames.npz` SHA-256 均为 `e3efe744302c14958a9811e6ce51f6f833dc1a8bf1ebb27e0cd9da090627d86e`。候选完整输出使用相同的 9,150 行新 AV 特征，两份节目均未配置会触发专项中双视频 Chase 兼容修正的 Cue。此前生成的候选输出及预览继续有效。证据为 `programs/delivery-proof.json`。

## 实时软件验收

Windows 真实 mpv v0.42.0-dev 与 Jammy x86_64 实际 mpv 0.34.1 均完成 21 个场景。Windows 和 Jammy 分别接收 2,670 和 3,265 个 DDP 包。双轨测试中，暂停位置的 12 号灯带选轨梯度从 −110.75 变为 +110.75 再回到 −110.75 RGB8 级。测试保存 mpv 轨道表、真实所选 PTS、解码端点、特征完成及九路包负载。

正式 305 秒节目也由 Jammy 的实际 Host 路由入口启动。mpv、Wayland、虚拟 PulseAudio 及九路 UDP 接收全程运行，用时 321.91 秒，退出码 0，收到播放器独立自然 EOF 并观察到 Host 停止。单路路由断开观察窗为 3.81 秒，该路收到 0 包，其余八路各 114 包。恢复后九路各收到 8,641 包。程序音频在 1,055 条 Host 观测中以 `program_pcm` 生效。证据见 `host-full/{samples,player,wire}.jsonl` 和 `host-full/summary.json`。

| 原片连续 112–117 秒 | Windows | Ubuntu 22.04 x86_64 |
|---|---:|---:|
| 完成视频分析次数 | 48 | 49 |
| Managed 渲染次数 | 150 | 150 |
| 解码 P50/P95 ms | 39.82 / 76.00 | 44.96 / 55.11 |
| 分析 P50/P95 ms | 6.35 / 27.33 | 4.94 / 19.24 |
| 渲染 P50/P95 ms | 15.01 / 24.20 | 11.69 / 16.04 |
| 发送 P50/P95 ms | 2.21 / 20.95 | 7.70 / 13.56 |
| 12 号 UDP 间隔 P50/P95 ms | 31.00 / 63.00 | 33.22 / 38.41 |
| 视频请求年龄 P50/P95 ms | 100 / 200 | 100 / 133 |
| 全场景 Python 峰值驻留 MiB | 239 | 257 |

两次数字包括插装及并行验证开销。读取专用线程预算为四个，采用 FFmpeg AUTO。连续时段丢失的采样格自然跳过，灯光与播放器保持独立。载入和大幅跳转仍需从源关键帧开始解码，其延迟受 GOP、解码器及主机负载影响。播放器显示、GPU 色管理、物理 DDP 接收后刷新和 RK3588 资源预算需实机确认。

同一 Windows mpv、配置、素材和 112–117 秒预热片段另做了顺序 A/B，每组各用相应的正式 Reader 配置。

| 指标 | 修复前 | 修复后 |
|---|---:|---:|
| 连续解码 P50/P95 ms | 6.83 / 13.67 | 32.95 / 43.32 |
| 分析 P50/P95 ms | 4.43 / 5.54 | 4.69 / 19.02 |
| 渲染 P50/P95 ms | 10.00 / 15.37 | 10.18 / 17.08 |
| 发送 P50/P95 ms | 6.66 / 14.38 | 1.62 / 15.11 |
| 12 号 DDP 间隔 P50/P95 ms | 31 / 62 | 31 / 63 |
| 首次随机寻址和转换 ms | 228.19 | 332.19 |
| 观测期 CPU 秒 | 9.34 | 8.92 |
| Python 峰值驻留 MiB | 375 | 235 |

准确解码链路的连续转换总耗时和首次跳转成本增加。30 次稀疏位置复测的随机寻址 P50/P95 由 216/372 ms 增至 275/779 ms。本次五秒成对样本上，分析与发送保持异步，前后均发送 150 帧，修复后将分析完成次数由 42 增至 49。四线程 Reader 连续解码的 Windows 实测 P95 仍处于 100 ms 的分析周期内。达到同一工作点的 RK3588 延迟和吞吐是实机验收项。原始记录为 `paired-runtime-{before,after}/{checks.json,timeline.jsonl,metrics.json}` 和 `reader-delivery/acceptance.json`。

## 部署身份与后续接口

PyAV 16.1.0 作为项目锁定依赖安装。Ubuntu 22.04 aarch64、CPython 3.11 使用 manylinux 2.28 aarch64 wheel，内含 FFmpeg 库。mpv 0.34.1 的 `track-list/N/ff-index` 和 libavformat 映射由版本文档与 Jammy 同版本运行记录共同核对。RK3588 原生运行资源、显示色管理、WLED 光学颜色和安装端点仍为 **NOT HARDWARE VERIFIED**。

后续灯效研发继承现有 VideoFeatures、MusicControlState、事件身份和独立运动。待独立研究的接口缺口包括 RGB 幅值与运动包络分离、目标身份与位置采样、虚拟路径 `center` 缺省、随机采样位置与真实事件位置、`history_stream` 的出生颜色、origin 变换的取色语义、自适应和显式 ColorSource 组合。实际舱体位置需要测绘结果。

平台依据为 [mpv 0.34.1 IPC 属性](https://github.com/mpv-player/mpv/blob/v0.34.1/DOCS/man/input.rst)、[PyAV 16.1.0 发行文件](https://pypi.org/project/av/16.1.0/#files) 和 [Ubuntu Jammy mpv arm64 包](https://packages.ubuntu.com/jammy/arm64/mpv)。

## 复跑入口

在 `source` 根目录使用 Windows 仓库解释器。实际执行日志与命令输出随证据包提供。

```powershell
$env:PYTHONUTF8='1'
$env:LIGHT_BELT_BASH='A:\Git\Git\bin\bash.exe'
.\.python\Scripts\python.exe -m pytest -q --suite fast --basetemp tmp/pytest-color-fast-delivery
.\.python\Scripts\python.exe -m pytest -q --suite full --tb=short --basetemp tmp/pytest-color-delivery --inventory-json=tmp/video-color-fix/delivery-inventory.json
.\.python\Scripts\python.exe tmp/video-color-fix/reader-evidence/measure_reader.py tmp/video-color-fix/reader-delivery
.\.python\Scripts\python.exe tmp/video-color-fix/wire_probe.py --out tmp/video-color-fix/wire-rerun
.\.python\Scripts\python.exe tmp/video-color-fix/summarize_wire.py tmp/video-color-fix/wire-rerun
.\.python\Scripts\python.exe tmp/video-color-fix/programs/verify_delivery.py
git diff --check
git diff --stat
```

Jammy 已有项目 Python 3.11 环境时，使用同一 `wire_probe.py`，传入 `--mpv /usr/bin/mpv`。它使用生产 MediaObserver 的 Unix socket 通道。完整 Host 运行使用隔离测试机执行 `unshare --mount --net --fork /bin/bash tmp/video-color-fix/run-host-jammy.sh tmp/video-color-fix/host-full-rerun`。环境需支持 Weston、测试 PCM、iproute2、完整项目依赖及 /work 挂载点。脚本在私有命名空间启用回环并使用虚拟音频，DDP 局部故障也限制在该命名空间。

目标 NanoPC 已安装环境可复用同一 `wire_probe.py` 进行软件时序核验。目标侧用已授权现场验收另采集 RK3588 CPU/RSS、真实屏幕帧和灯带。Windows 使用命名管道桥接测试 mpv，其余路径与当前生产 Engine 相同。

配对性能实验使用 `wire_probe.py --benchmark` 对相同片段分别执行。基线运行将 `LB_VIDEO_PROBE_CODE_ROOT` 指向从证据包 `programs/baseline-code.zip` 解出的源码，修复版清除此变量。过程串行并记录相同的实际 UDP、耗时和资源指标。

## 执行结果与改动范围

| 实际检查 | 退出码 | 结果 | 证据 |
|---|---:|---|---|
| `pytest -q --suite fast` | 0 | 389 通过，5.18 s | `evidence/fast-delivery.log` |
| `pytest -q --suite full --tb=short` | 0 | 2,156 通过，2 跳过，817.63 s | `evidence/{full-delivery.log,delivery-inventory.json}` |
| 视频解码、分析、消费者、媒体观察、Managed、Host 输入和渲染工具专项 | 0 | 161 通过，55.67 s | `evidence/related-delivery.log` |
| 单带历史验收的等价合同复验 | 0 | 31 通过，17.03 s | `evidence/history-contract.log` |
| Windows Git Bash 维修、更新夹具，启用 UTF-8 | 0 | 45 通过，232.62 s | `evidence/updater-utf8.log` |
| `uv lock --check`、`uv sync --locked --no-dev --extra host` | 0 | 独立环境安装了锁定 PyAV 16.1.0 | `evidence/host-uv-sync-final.log` |
| 下载 CPython 3.11 aarch64 wheel 并校验 | 0 | SHA-256 `720edd4d25aa73723c1532bb0597806d7b9af5ee34fc02358782c358cfe2f879`，匹配锁文件 | `uv.lock`、PyPI 发行元数据 |
| 真实 Host 305 秒自然 EOF 及局部路由故障 | 0 | 321.91 s，九路真实包，独立声音分析 | `evidence/host-full.log`、`host-full/summary.json` |
| 两平台实际 mpv/Managed/DDP | 0 | Windows 10.94 s、Jammy 13.63 s，各 21 场景 | `wire-windows-final/`、`wire-ubuntu-final/` |
| 最终 Reader 逐通道、几何、PTS、EOF 检查 | 0 | 30 处原片、176 条色块、258 条媒体前后记录 | `reader-delivery/acceptance.json` |
| 最终完整节目回放证据复核 | 0 | 9,150 行逐字段及完整 RGB 数组严格一致 | `programs/delivery-proof.json` |
| `git diff --check` | 0 | 无差分空白错误 | `source/tracked.patch` |

完整测试的 1 条警告来自 Starlette 的 TestClient 依赖弃用提示。历史颜色基线文件保留。历史比较对明确变化的 12 条视频 Cue 和两组颜色差分改用行为断言，保留有限值、帧数、预热、像素出现及消失合同，其余贡献继续精确比较。

独立审阅复现了 Legacy Chase 与显式视频 ColorSource 同时配置时的双重衰减。真实 ShowRuntime 回归覆盖了普通落色和同时间重绘，经修正后权重 0.5 的纯蓝通道由 0.25 恢复为 0.5。补充审阅核对了最终 Reader 的续解与随机寻址、10 Hz 网格、选轨代次、Jammy 音频负预卷、历史断言及实际回环记录，未发现新增交付阻塞项。

主要修改覆盖 Host 媒体参数、`light_engine/media`、`managed.py`、`show/compositor.py`、分析与映射、Ambient/Fusion/Chase、项目依赖与锁定安装、专项回归和重放工具。相对基线的 `git diff --stat` 为 **28 个已跟踪文件，481 行新增，287 行删除**。新增 Reader、测试、报告和继承的候选交付文件均列于证据包 `source/git-status.txt`。源工作树的原有改动继续独立保留，专项以未提交检出及独立证据包交付。
