# LIGHT-BELT

## 舱内设备与布局

[部署环境](docs/current/rk3588-bootstrap.md)为 NanoPC-T6（RK3588），Ubuntu 22.04 aarch64，用户 pi。Host 用 mpv 播放，GNOME Wayland 负责画面，PulseAudio 负责音频。九路 ESP32 运行 WLED，经 DDP 接收 RGB24，驱动 WS2811。自研固件另见 [firmware](firmware/README.md)。

[舱体编号](docs/current/SHOW_AUTHORING_TEAMMATE_MANUAL.md)对应下表。数字是 strip_ 后缀，括号内为可寻址控制组，共 279 组。

| 位置 | 编号（组数） |
| --- | --- |
| 屏幕上、下、左、右 | 11、21、31、41（各 10） |
| 天花板边缘、地墙交界 | 12、22（各 75） |
| 左侧圆窗／舱门周边 | 32（19） |
| 右墙波浪灯带 | 43、44（各 35） |

以[生产模板](config/profiles/rk3588-host-service.yaml)为准。43、44 仅在输出映射反向一次。视频采样区不能用来推断接线起点。Host 从 assets/ 找节目，config/shows/ 是独立 CLI 样例。

## PowerShell

在主目录先看 git status -sb。开发和同步使用 origin/1130-1201-forFriday。提交、推送和设备操作须有明确授权。

```powershell
Get-Content -LiteralPath 'tests/README.md' -Encoding utf8
rg -n 'playback_play|_ensure_mpv' host_services tests -g '*.py'
.\.python\Scripts\python.exe -X utf8 -m pytest -q tests/test_host_playback_contracts.py
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
```

路径有空格用 & '完整路径' 调用。正则用单引号，多路径用空格分开，通配符交给 rg -g。多行 Python 用单引号 here-string（@' 独占行尾，'@ 顶格结束）管给 .\.python\Scripts\python.exe -X utf8 -。避免 Bash 的 <<、花括号展开和反斜杠续行。保留文件编码、换行和用户改动，不重建共享 Python 环境。

## 本机 Ubuntu 联调

在主目录用 `wsl.exe -d LightBelt-Audio-Jammy-20261129` 进入现有 Ubuntu 22.04 WSL2，可复用 mpv、PulseAudio、Weston 和 FFmpeg。先用 `wsl.exe --list --verbose` 核对注册状态。该环境不能代替 RK3588 实机验收。

注册目录为 `A:\BaiduNetdiskDownload\LIGHT-BELT\.agent-worktrees\light-belt-cleanup-1108\tmp\audio-jammy-wsl`。其中的 `ext4.vhdx` 是在用的虚拟磁盘。清理 tmp 或旧工作树时保留该目录及其父路径，不直接移动或删除磁盘。

## 代码规范

以 `import this` 为准。显式、简单、扁平、易读，给常用操作一条清楚的路径。难以解释时先简化。遇到歧义查证，错误应可见。注释解释约束和原因，删掉逐行复述、执行记录和过期计划。

- 从用户操作追到实际输出。质疑每个前提，先尝试删除。禁止过度防御和无限兼容。为已发布 APP、存量数据、设备协议保留有证据的兼容。
- 故障只影响真正依赖它的功能。诊断未知不能冒充离线，单路故障不能停掉全舱。保留关灯、资源身份和旧帧隔离。区分本机提交、设备收到和实际显光。
- 用行为验证正常、失败、恢复及不受影响的功能。禁止 Mock 和欺骗性测试。用真实输入和可观察的结果验证行为，不锁死源码措辞。软件验证不能代替实机观察。
- 优先直接使用标准库和成熟依赖，文件解析优先用已有解析器。禁止捕获导入异常绕过依赖或重复实现。
- 快速失败，让错误在发生处暴露。只在能处理故障或隔离独立功能的边界捕获，不静默失败，不加无依据的备用路径。
- Python 文件不添加 docstring 或 shebang。注释使用中文，技术术语保留英文。

## 工程与资源管理

- 同一仓库最多两个额外 Git worktree，用完及时清理。任务结束时关闭本次启动的浏览器、测试服务和后台进程。
- Git 提交按独立目的拆分，便于审查和撤销。只记录可长期复用的规则。
- 独立工作才派 subagent，默认一名 GPT-6.2 Sol / low，禁止再派。每次明确附上 Engineering Discipline 要点、真实场景、读写范围与验收依据。要求质疑假设、追到消费者、隔离失败、优先删除、给出证据。每处只设一个写入者，关键行为由另一人只读复核。

## HERO 原则

只报告真实、相关且有实际影响的问题。按实际使用范围控制复杂度，优先投入能改善结果的工作。没有具体需求就不加哈希、校验和、指纹、功能开关、迁移框架或兼容层。不为罕见编码、符号链接竞态等范围外情况增加处理。
