# LIGHT-BELT 1108 有声视频与灯带维护

维护分支为 `maintenance/1108-av`，基线为 GitHub `refs/heads/1108` 的 `178cd5bd9261acb36f4925601d5aea4f34d609fa`。工作树位于 `.agent-worktrees/light-belt-maintenance-1108`。原有 APP V1 接口、节目 YAML、亮度与灯效算法、DDP 协议和蓝牙策略沿用 1108。

## 缺陷与修复

| 缺陷 | 证据与修复 |
| --- | --- |
| 生产镜像缺少 FFmpeg CLI | `shows_loader.py` 调用 `ffprobe` 获得时长，真实播放预检对零时长返回 `CONTENT_NOT_READY`。Jammy 的 mpv 依赖 FFmpeg 运行库。`setup-system.sh` 显式安装含 `ffmpeg` 和 `ffprobe` 的软件包，`verify-install.sh` 检查两个命令。 |
| 正常文件可在加载完成前超时 | Host 开播持有会话锁，旧观察线程也会为无关事件请求该锁。独立测试重现旧 `end-file` 和 `tracks-changed` 挡住当前 `file-loaded` 的情况。加载信号现在由观察线程直接处理，当前代际的终止仍由会话锁保护。 |
| 内嵌声音与灯光音源不一致 | 原 1108 将内嵌音轨视频仅作为 `--video` 传给子进程，生产音频分析随后使用 WLED Audio Sync V2。维护分支在 mpv 加载并选轨后读取实际音轨和 `ff-index`，通过 FFmpeg 解码同一音轨，同时沿用 OpenCV 视频分析以及 mpv 媒体时钟。 |
| 暂停定位后的首帧缺音频特征 | 本地音频分析在暂停定位后的新位置计算一次。继续暂停时保留该位置的特征，恢复后随媒体时钟采样。外部直播音频保持原处理路径。 |

mpv 负责显示和播放，PulseAudio 接收 `LIGHT-BELT-LocalMedia` 播放流。1108 按现有部署脚本选择 RT5616 默认输出，实体扬声器由该板的 ALSA card/profile/port 驱动。FFmpeg 在灯光子进程中独立解码音轨，mpv 的音量、静音和蓝牙优先级只作用于播放输出。本地分析仍通过同一媒体时钟推进。

节目自带外轨时，`audio-add ... select` 成功后核对 mpv 的选中轨和文件。其余有声视频使用 mpv 选中的容器轨。两种文件音轨都优先于实时麦克风。无音轨视频保留 WLED Audio Sync V2 麦克风路径。音频时间窗、视频帧和 Show 共用 mpv 播放时间。文件分析提供 RMS、频段、频谱、主频和起音信号，再由现有 Show 和效果决定如何渲染。FFmpeg 将音轨偏移对齐到媒体零点，PCM 通过临时文件映射供定位读取。

参考 [Ubuntu Jammy mpv 依赖](https://packages.ubuntu.com/jammy/arm64/mpv)、[mpv 0.34.1 IPC 属性和事件](https://github.com/mpv-player/mpv/blob/v0.34.1/DOCS/man/input.rst)、[FFmpeg 显式选轨](https://ffmpeg.org/ffmpeg.html#Manual-stream-selection)、[NanoPC-T6 音频设备](https://wiki.friendlyelec.com/wiki/index.php/NanoPC-T6)。

## 现场 WLED 配置

生产权威配置是 `config/profiles/rk3588-host-service.yaml`。节点 `3` 的 `strip_44` 和 `wled-strip-44.local` 可追溯到九节点部署提交 `320dd90`。按现场规则，现有 `43`、`44` 都设为 35，`41` 保持 10。九个原有目标继续使用各自现有编号和主机名。

| 节点 | 灯带编号 | 原逻辑像素 | LED Length | 完整灯带 segment 范围 |
| ---: | ---: | ---: | ---: | --- |
| 1 | 32 | 10 | 19 | `[0, 19)` |
| 2 | 41 | 10 | 10 | `[0, 10)` |
| 3 | 44 | 10 | 35 | `[0, 35)` |
| 4 | 12 | 17 | 75 | `[0, 75)` |
| 5 | 22 | 20 | 75 | `[0, 75)` |
| 6 | 31 | 10 | 10 | `[0, 10)` |
| 7 | 43 | 10 | 35 | `[0, 35)` |
| 8 | 11 | 10 | 10 | `[0, 10)` |
| 9 | 21 | 10 | 10 | `[0, 10)` |

在对应 WLED 的 LED Preferences 按 **可独立寻址的逻辑组** 填写 Length，保持现有 Start、GPIO、布线方向和色序。已使用逻辑子段或 preset 时，核对各 `start/stop` 仍落在新长度内，更新原本覆盖整条灯带的 segment 和相关 preset。启用只向主段送实时数据的设备还需核对主 segment 范围。通过每台 WLED 的 `/json/info` 和 `/json/state` 回读 `leds.count`、`seg[].start` 和 `seg[].stop`。`stop` 是终点后一个位置。九节点合计 **279** 个逻辑像素。 [WLED JSON API](https://kno.wled.ge/interfaces/json-api/)

Host 启动和节目切换通过现有 resolver 生成 `config/runtime/wled-ddp-mdns.yaml`，长度出自源 Profile。DDP 输出以每节点的 RGB 实际负载确定数据报长度。原 `energy-wakeup` 的目标和视频分区可用原资产直接验证。

## 变更清单

| 范围 | 文件与职责 |
| --- | --- |
| Host 播放 | `host_services/engine_adapter.py` 处理 mpv 加载事件和有效音轨识别。`host_services/real_engine_adapter.py` 为开播、seek 后重建和恢复 YAML 共用媒体参数。 |
| 灯光分析 | `light_engine/cli/__init__.py` 接收选轨参数。`light_engine/media/__init__.py` 解码 PCM。`light_engine/analysis/audio.py` 提供文件音轨的频谱和主频。`light_engine/engine/__init__.py` 在暂停定位的首帧取新位置的音频特征。 |
| 现场配置 | `config/profiles/rk3588-host-service.yaml` 更新五条灯带长度。`CLAUDE.md` 与现行部署、Show 指南同步到 9 条和 279 像素。 |
| 安装验收 | `scripts/deploy/rk3588/setup-system.sh` 安装 FFmpeg，`scripts/deploy/rk3588/verify-install.sh` 核对 `ffmpeg` 和 `ffprobe`。 |
| 回归 | Host 事件及选轨、子进程重建、暂停位置分析、部署依赖、DDP RGB24 像素数量与引用生产 Profile 的既有 Show 合同。Jammy 探针使用真实 Host API、mpv、Weston、PulseAudio 和 UDP 接收器。 |

## 验证记录

Windows 使用项目自带的 `.\.python\Scripts\python.exe`。测试目录与 Python 缓存位于维护工作树 `tmp/maintenance-1108-av/`。Git for Windows 的 `core.autocrlf=true` 会改变字节对照文件的本地检出。验证使用 `CLAUDE.md` 的 LF 内容，并将 `firmware/shared/udp_v3_chunk_golden.h` 的工作副本恢复为与 `HEAD` blob 相同的字节。该黄金头文件在维护差异中没有内容改动。

| 检查 | 结果 |
| --- | --- |
| 修改前 Windows 专项 `pytest -q --tb=short`，覆盖 Host 播放、mpv、部署脚本和 DDP | 退出 0，103 通过，172.56 秒。 |
| Windows 新增回归反例 | 退出 1，预期 10 失败、2 通过，25.79 秒。失败覆盖观察线程阻塞、未向渲染器传递选轨、缺包和旧 DDP 包长。暂停定位另有一个预期失败，9.49 秒。 |
| `pytest -q --tb=short tests/test_host_video_input.py tests/test_analysis.py tests/test_wled_nine_node_profiles.py tests/test_current_deployment_docs.py` | 退出 0，51 通过，15.49 秒。 |
| `pytest -q tests/test_golden_consistency.py` | 退出 0，3 通过，2.73 秒。 |
| `python -m light_engine --config config/profiles/rk3588-host-service.yaml validate-show --show assets/energy-wakeup/energy-wakeup.yaml` | 使用上述 Windows 解释器，退出 0。原 Show `phase-1-5-combined`，409 条 cue，305 秒。 |
| resolver 与运行配置解析 | 退出 0。用受控 mDNS 响应生成独立临时 Profile，`Config` 与 `Layout` 读到九个已解析的节点、4048 端口及 279 个像素。 |
| Jammy `decoder.sh` 和 `decoder-formats.sh` | 两者退出 0。libsndfile 拒绝直接读取 MP4。MP4、MKV、MOV 的延迟音轨在 0.6 秒测得零 RMS，在 1.6 秒测得 RMS 0.08835、主频 1300 Hz。错误 stream index 明确报错。305 秒 AAC 音轨在 Jammy 的实际准备耗时为 0.884 秒，临时映射约 53.8 MB。 |
| Jammy `decode-timeout.sh` | 退出 0。人为限制 FFmpeg 以媒体速率读入，子进程在 10.04 秒明确报告准备超时，渲染进程退出，FFmpeg 随输出管道关闭退出并被回收。测试只模拟 mpv 的 IPC 连接边界。 |
| Windows 完整回归 `pytest -q --suite full -ra --tb=short` | 第一轮退出 1，1776 通过、1 跳过，唯一失败为上面的黄金头文件本地换行。校验并恢复原始字节后完整复跑退出 0，1777 通过、1 跳过、1 告警，951.24 秒。跳过项依赖目录 symlink，告警来自 Starlette TestClient。 |
| Jammy `run-jammy.ps1 -Baseline` | 退出 0。通过真实 Host API 开播，基线在有效内嵌 AAC 视频上复现 HTTP 409 `MEDIA_NOT_READY`。基线探针将这个预期故障作为通过条件。 |
| Jammy `run-jammy.ps1` | 两次均退出 0，各为 24/24，耗时 84.64 秒及 81.33 秒。使用原 Host 鉴权和播放 API、mpv 0.34.1、Weston 9.0.0、PulseAudio 15.99.1、FFmpeg 4.4.2、独立回环 DDP 接收器。 |

完整回归与集成测试的复跑入口如下。原工作树的阶段开发分支仍指向 `b9d02ff57f468bf0703ebd6328d6c8bed342b6ef`，实查 GitHub 1108 仍指向上述基线。

```powershell
$env:LIGHT_BELT_BASH = 'A:/Git/Git/bin/bash.exe'
$env:PYTHONPYCACHEPREFIX = "$PWD/tmp/maintenance-1108-av/full-pyc"
.\.python\Scripts\python.exe -m pytest -q --suite full -ra --tb=short `
  --basetemp=tmp/maintenance-1108-av/full-final `
  --inventory-json=tmp/maintenance-1108-av/full-final-inventory.json
& .\tests\integration\maintenance-1108\run-jammy.ps1
```

Jammy 集成覆盖了以下可独立观测的结果。 [复跑说明](../../tests/integration/maintenance-1108/README.md)

- mpv 加载预期 MP4 并推进媒体时间。Weston 的实际窗口截图为 800×600，中心 BGR 为 `(0, 0, 254)`。mpv 选中第二条默认 AAC 轨，`ff-index=2`。
- 定向捕获 mpv sink-input 和 RT5616 命名的软件 sink，得到约 440 Hz、PCM RMS 362。外轨经 `audio-add` 选中，实测约 659 Hz、PCM RMS 362。错轨得到约 880 Hz。切到错误 sink 后，预期输出缺失，decoy sink 上读到有效 PCM。
- Host 静音和解除静音后的实测 RMS 约为 0 与 362。无音轨视频没有媒体 PCM，注入真实格式的 WLED Audio Sync V2 多播包后音频响应灯带恢复变化。
- 两段视频在节点 1 产生红色及蓝色 DDP。第 6 节点在同一节目中随音频强弱产生可区分的亮度。关闭分析联动的临时 Show 呈现静态结果，独立判据识别两种行为。
- 节点 1–9 的实收 DDP 像素依次为 `19/10/35/75/75/10/35/10/10`。临时负对照 Profile 让节点 1 输出 20，原长度断言识别差异。
- 暂停前后位置一致。继续、定位、连续节目切换、停止进入 idle、指定位置重播及 Host 重启后的再播放均通过。现有 APP V1、手动控制、场景和蓝牙策略由完整回归及源码差异复核。

日志和逐文件 pytest 执行清单保存在维护工作树 `tmp/maintenance-1108-av/`。其中文件 `full-final.log`、`jammy-current.log` 和 `jammy-baseline.log` 对应上述完整回归和集成结果。首轮通过的 Jammy 日志保存在 `jammy-first-pass.log`。

## 部署步骤

1. 记录目标机当前提交和每台 WLED 的设置。从维护工作树用 `git bundle create light-belt-1108-av.bundle maintenance/1108-av ^178cd5bd9261acb36f4925601d5aea4f34d609fa` 打包独立提交。将 bundle 交付到目标机后，在干净的 1108 部署 checkout 运行 `git bundle verify /tmp/light-belt-1108-av.bundle`，再用 `git fetch /tmp/light-belt-1108-av.bundle refs/heads/maintenance/1108-av` 导入。首次部署用 `git switch -c maintenance/1108-av FETCH_HEAD`，已有该分支时按原部署流程快进到已审核的提交。核对 `git log -1 --oneline`。WLED 改动与 Host 版本在同一维护窗口实施。
2. 在已有 1108 部署的 `/home/pi/LIGHT-BELT` 以 `pi` 执行 `sudo apt-get update` 和 `sudo apt-get install --no-upgrade ffmpeg`，然后运行 `ffprobe -version` 和 `ffmpeg -version`。新部署沿用 `bash scripts/bootstrap-rk3588.sh` 的既有路径。
3. 在 `pi` 的正常 GNOME Wayland 会话执行 `systemctl --user restart light-belt-host.service`，再运行 `bash scripts/deploy/rk3588/verify-install.sh --require-wayland`。检查 `/api/v1/status`、resolver 日志及九个实际节点地址。
4. 通过原 APP 播放一个已知内嵌音轨视频和一个已知外轨视频。核对画面、扬声器出声、拖动进度、暂停、继续、连续切换、重复播放与重启。使用 `pactl list sink-inputs` 独立确认本地播放流及 sink，再逐条核对灯带出光长度、颜色和节拍。按原有方式验证手机播放优先级。
5. 回退时切回记录的 1108 提交，恢复对应 WLED 设置并重启 Host。重新核对原播放与节点映射。

**NOT HARDWARE VERIFIED**。Jammy 的 Weston、PulseAudio 和回环 DDP 证据支持软件侧链路。NanoPC-T6 上的 RT5616、实体显示器、扬声器、WLED 实际出光及端到端同步仍需现场验证。
