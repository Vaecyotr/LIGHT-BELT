# RK3588 一键部署

适用目标为 NanoPC-T6 / RK3588、Ubuntu 22.04、aarch64、用户 `pi`，仓库位于 `/home/pi/LIGHT-BELT`。可通过 SSH 在裸板执行安装。显示器、音响、WLED 控制盒、手机和 GNOME 登录可在软件部署完成后逐一接入。

## 目标

默认部署执行以下独立步骤。

- SSH / Avahi / `iw` / mpv / 基础工具
- 固定 `uv 0.9.5` 和可下载的 CPython `3.11.14`，已有有效 Python 3.11 环境继续复用
- 独立关闭 APT 自动更新及更新、升级、Apport 提示，安全禁用 `jammy-proposed`
- 只安装缺少的系统依赖，使用 `--no-upgrade`，不执行系统 upgrade/dist-upgrade
- mDNS 动态生成 `config/runtime/wled-ddp-mdns.yaml`
- 安装 Host 用户服务和 user linger，GNOME 登录时自动导入实际 Wayland 会话
- 保留 BlueZ A2DP 发现、原生 PulseAudio、声卡和 RT5616 默认输出；Host 管理配对及可听路由
- `pi` 的 GNOME Wayland 会话具备实际连接且已配置的输出后，Host 启动 mpv 全屏待机窗口
- 自动验收 Host API、当前发布身份、协议设施、资源所有权和系统服务

## 前置条件

1. 厂家镜像应优先固化正确 RK3588 BSP、Wi-Fi/Bluetooth 驱动、SSH、Avahi、`iw` 和销售地区 regulatory domain。
2. 统一版本源码位于 `/home/pi/LIGHT-BELT`。
3. 软件包源与 Python 下载源可访问，`pi` 可使用 sudo。正式显示使用 GNOME Wayland，图形登录沿用设备现有策略。
4. 不要用 `sudo` 启动整个 bootstrap；脚本会在必要步骤自行请求 sudo。

## 使用

```bash
cd /home/pi/LIGHT-BELT && bash scripts/bootstrap-rk3588.sh
```

默认不修改桌面背景、全局通知、锁屏、休眠或 GDM 自动登录。需要原有 Kiosk 设置时显式执行 `bash scripts/bootstrap-rk3588.sh --configure-kiosk`。独立更新策略在两种模式下都先于包安装执行。

部署保留已有 TLS 证书、环境文件和用户数据。退役的 JWT、配对码及网页登记凭据不再读取或生成。

### 设备进入统一部署的三种路径

统一版本发布分支为 `1130-1201-forFriday`，远端仓库为 `https://github.com/Vaecyotr/LIGHT-BELT.git`。从现场批准的发布记录取得完整提交号，按以下步骤核对后再安装或更新。

#### 首次取代码前与断电后的维护检查

镜像须自带 Git 和可用的 CA 信任。仓库内的 `preflight.sh` 要求 checkout 已存在，只核对平台、账号、目录、工具及音频栈。以下检查供交付和维护人员逐项执行，日常离线开舱无需等待公网或 NTP。

在维护窗口正常关机、断电并断开外网，冷启动后先记录以下读数，与可信 UTC 比较。已有部署还要在接回维护网络前验证本地播放和灯光。恢复网络后重复记录，区分断电丢时与联网后校正。

```bash
date -u --iso-8601=seconds
timedatectl status
for rtc in /sys/class/rtc/rtc*; do
  [ -d "$rtc" ] || continue
  printf '%s\n' "$rtc"
  cat "$rtc/name" "$rtc/date" "$rtc/time"
done
systemctl is-active systemd-timesyncd.service chrony.service
```

按镜像已有方案查看 `timedatectl timesync-status`、`chronyc tracking` 或厂商同步日志。服务启动不证明已对准。若 UTC 正确而本地显示有差异，核对时区和 RTC 解释方式，不自动改时区。断电后退时要查 RTC 供电、读时设备与镜像配置。联网时按现场策略用已有可信时源校准，隔离网可用内网时源，复读 UTC 后再取代码。不要并装对时服务或关闭证书验证。

```bash
git --version
getent ahosts github.com
git ls-remote --exit-code https://github.com/Vaecyotr/LIGHT-BELT.git refs/heads/1130-1201-forFriday
```

解析失败先查 DNS 与网络。解析成功但查询失败时按原始错误检查代理、TLS 信任、仓库权限和分支。另查实际 APT 与 Python 下载源。维护前保留旧提交和恢复资料，资料放在生产工作树外。

新设备直接克隆并安装：

```bash
(
  set -e
  UnifiedBranch=1130-1201-forFriday
  read -r -p '输入已批准的 1130-1201-forFriday 完整提交号: ' ApprovedCommit
  [[ "$ApprovedCommit" =~ ^[0-9a-f]{40}$ ]]
  cd /home/pi
  git clone --origin light-belt-release --branch "$UnifiedBranch" --single-branch https://github.com/Vaecyotr/LIGHT-BELT.git LIGHT-BELT
  cd /home/pi/LIGHT-BELT
  test "$(git remote get-url light-belt-release)" = "https://github.com/Vaecyotr/LIGHT-BELT.git"
  test "$(git branch --show-current)" = "$UnifiedBranch"
  test "$(git rev-parse HEAD)" = "$ApprovedCommit" || { echo '发布提交不匹配，停止安装' >&2; exit 1; }
  git rev-parse HEAD
  bash scripts/bootstrap-rk3588.sh
)
```

旧系统（包括仍跟踪 `1108` 或 `1126` 的系统）保留原有 `origin`，通过 `light-belt-release` 获取 `1130-1201-forFriday`。脚本核对已有别名的 URL，并将旧分支和提交传给 bootstrap 用于失败回滚。

```bash
(
  set -e
  UnifiedBranch=1130-1201-forFriday
  ReleaseUrl=https://github.com/Vaecyotr/LIGHT-BELT.git
  read -r -p '输入已批准的 1130-1201-forFriday 完整提交号: ' ApprovedCommit
  [[ "$ApprovedCommit" =~ ^[0-9a-f]{40}$ ]]
  cd /home/pi/LIGHT-BELT
  git status --short --branch
  test -z "$(git status --porcelain)" || { echo '工作树有更改，停止安装' >&2; exit 1; }
  if systemctl is-active --quiet lb-update.service; then
    echo '更新器正在运行，停止安装' >&2
    exit 1
  fi
  PreviousBranch=$(git branch --show-current)
  PreviousCommit=$(git rev-parse HEAD)
  if git remote get-url light-belt-release >/dev/null 2>&1; then
    test "$(git remote get-url light-belt-release)" = "$ReleaseUrl" || { echo 'light-belt-release URL 不匹配，停止' >&2; exit 1; }
  else
    git remote add light-belt-release "$ReleaseUrl"
  fi
  ReleaseRef="refs/heads/$UnifiedBranch:refs/remotes/light-belt-release/$UnifiedBranch"
  if ! git config --get-all remote.light-belt-release.fetch | grep -Fxq -- "+$ReleaseRef"; then
    git remote set-branches --add light-belt-release "$UnifiedBranch"
  fi
  git fetch light-belt-release "$ReleaseRef"
  test "$(git rev-parse "light-belt-release/$UnifiedBranch")" = "$ApprovedCommit" || { echo '发布提交不匹配，停止安装' >&2; exit 1; }
  if git show-ref --verify --quiet "refs/heads/$UnifiedBranch"; then
    git switch "$UnifiedBranch"
    git merge --ff-only "light-belt-release/$UnifiedBranch"
    git branch --set-upstream-to="light-belt-release/$UnifiedBranch"
  else
    git switch --track -c "$UnifiedBranch" "light-belt-release/$UnifiedBranch"
  fi
  test "$(git remote get-url light-belt-release)" = "$ReleaseUrl"
  test "$(git rev-parse HEAD)" = "$ApprovedCommit"
  git rev-parse HEAD
  LIGHT_BELT_PREVIOUS_BRANCH="$PreviousBranch" LIGHT_BELT_PREVIOUS_COMMIT="$PreviousCommit" \
    bash scripts/bootstrap-rk3588.sh
)
```

已运行包含 `software_health_version=1` 的 Host，确认工作树干净、upstream 正确且系统依赖齐全后使用事务更新器。首次升级到显式声明 FFmpeg 系统包的版本时，先在 `pi` 环境执行 `ffprobe -version`、`ffmpeg -version` 和 `parec --version`。执行失败时按上面的 Git 获取与新版 bootstrap 路径迁移，并传入旧提交供失败回滚。事务更新器同步 Python 锁依赖，APT 系统包由 bootstrap 管理。

```bash
(
  set -e
  cd /home/pi/LIGHT-BELT
  git status --short --branch
  test -z "$(git status --porcelain)" || { echo '工作树有更改，停止更新' >&2; exit 1; }
  # 如需显式选择已配置的发布远端，取消下一行的注释。
  # export LIGHT_BELT_UPDATE_BRANCH=light-belt-release/1130-1201-forFriday
  if [[ -n "${LIGHT_BELT_UPDATE_BRANCH:-}" ]]; then
    test "$LIGHT_BELT_UPDATE_BRANCH" = light-belt-release/1130-1201-forFriday
    ReleaseRemote=light-belt-release
  else
    CurrentBranch=$(git branch --show-current)
    ReleaseRemote=$(git config --get "branch.$CurrentBranch.remote")
    test "$(git config --get "branch.$CurrentBranch.merge")" = refs/heads/1130-1201-forFriday
  fi
  test "$(git remote get-url "$ReleaseRemote")" = "https://github.com/Vaecyotr/LIGHT-BELT.git"
  read -r -p '输入已批准的 1130-1201-forFriday 完整提交号: ' ApprovedCommit
  [[ "$ApprovedCommit" =~ ^[0-9a-f]{40}$ ]]
  RemoteCommit=$(git ls-remote --exit-code "$ReleaseRemote" refs/heads/1130-1201-forFriday | cut -f1)
  test "$RemoteCommit" = "$ApprovedCommit" || { echo '发布提交不匹配，停止更新' >&2; exit 1; }
  # 有变更时，在当前终端取得本次授权，避免冷启动后凭据缓存失效。
  if [[ "$(git rev-parse HEAD)" != "$ApprovedCommit" ]]; then
    sudo -v
    sudo -n true
  fi
  LIGHT_BELT_APPROVED_COMMIT="$ApprovedCommit" bash scripts/maintenance/update.sh
  test "$(git rev-parse HEAD)" = "$ApprovedCommit" || { echo '未更新到批准提交，检查更新日志' >&2; exit 1; }
)
```

人工指定批准提交时，获取失败会在停服前退出 1。未指定批准提交的后台检查遇到获取失败仍返回 0，日志中的 `Fetch unavailable; unchanged` 表示无法确认远端。只有成功获取并核对相同提交才记录 `Already current`。维护授权过期时重新在同一终端取得授权，无需永久免密。

更新后或失败恢复后，在仓库执行 `git rev-parse HEAD`、`systemctl --user status light-belt-host.service` 和 `bash scripts/deploy/rk3588/verify-install.sh`，对照 `~/lb-update.log` 核实运行提交与批准版本或回退版本一致，再复播原节目、确认扬声器与灯光。回滚失败时保留日志指定的恢复目录，先核实可恢复的代码、依赖和配置，再安排受控修复。

仍跟踪旧分支的设备先按上面的旧系统迁移步骤切换到 Friday。更新器默认使用当前分支配置的 upstream。手动更新命令在获取代码后、停止服务前再次核对批准提交。显式指定时，命令会核对 `light-belt-release/1130-1201-forFriday` 的仓库 URL 和批准提交。三条路径保留设备数据、证书及有效本地配置。

**首次迁移软件健康合同。** `/api/v1/status` 缺少 `software_health_version=1` 的设备，按上面的 Git 获取与新版 bootstrap 路径迁移，并传入旧提交供失败回滚。

成功结尾：

```text
LIGHT-BELT RK3588 DEPLOYMENT: PASS
LIGHT-BELT RK3588 BOOTSTRAP: PASS
```

## 设计边界

### Python 安装前检查

平台检查和 `setup-python.sh --check` 在系统策略或软件安装前运行。固定组合来自 uv 0.9.5 的下载索引，其中包含 Linux aarch64 GNU 的 CPython 3.11.14。已有相同 uv 会实际列出并核对构建，缺少或不同版本的 uv 在正式安装时收敛到固定版本。已有 `.venv` 必须属于 Python 3.11，禁止自动重建或降级它。声明与 `uv.lock` 不一致时停止。

固定构建依据为 [uv 0.9.5 下载元数据](https://github.com/astral-sh/uv/blob/0.9.5/crates/uv-python/download-metadata.json)。播放器的立即窗口和原生 Wayland 选项按 [mpv 0.34.1 手册](https://github.com/mpv-player/mpv/blob/v0.34.1/DOCS/man/options.rst) 核对，实际显示验收使用 [`vo-configured` 属性](https://github.com/mpv-player/mpv/blob/v0.34.1/DOCS/man/input.rst)。

### 独立系统更新策略

`setup-update-policy.sh` 管理 APT periodic 配置、APT 定时器、发行版升级和 Apport 提示，以及针对更新/崩溃通知的 autostart 覆盖。它不依赖 Kiosk 模块，不全局关闭 GNOME 通知。`--check` 只读核对文件、定时器和实际生效的 `apt-config` 值。

APT/dpkg 事务运行时会拒绝部署，不杀进程。正常的 `unattended-upgrades.service` 关机等待进程不算活动更新事务。源配置支持传统 `.list` 和 deb822 `.sources`，只移除或禁用 `jammy-proposed`，保留其他 suite、仓库选项和注释，并添加负优先级 pin。已安装的 proposed 包保留，需按设备软件清单人工核查其来源。手动 `sudo apt-get update` 和受控安装能力保留。

修改前对已有文件做一次 `.light-belt.bak` 备份，重复执行不重复创建备份。APT 源、更新策略和 BlueZ 配置采用同目录原子替换。未知源格式或配置链接会报错，避免覆盖到其他位置。

### Host 与图形会话

当前 Host 为 `systemd/user/light-belt-host.service`，user linger 让 API 随开机启动。GNOME autostart 导入真实会话环境，运行中的 Host 读取会话变化并管理自己的 mpv。mpv IPC 位于 `/run/user/<pi-uid>/light-belt/mpv.sock`，由用户服务的 `RuntimeDirectory` 管理。

旧系统 Host 和独立的 default-sink 服务会停用。安装器识别已运行的音频栈，保留配置未知或不受支持的系统并报告原因。软件包安装后建立 `pi` 的原生 PulseAudio 设施。RT5616 输出选择和读回由 Host 在运行中协调。

生产用户服务启用 `LIGHT_BELT_MANAGED_PULSE_AUDIO=1`。在 `~/.config/light-belt/host.env` 中用 `LIGHT_BELT_AUDIO_SINK` 指定现场 sink 名称。未指定时使用 RT5616 自动选择。蓝牙 loopback 与本地 mpv 使用同一枚举结果。mpv 在目标暂不可用时以空输出维持播放，Host 在看到目标和实际流后应用用户音量和静音。默认设备变化后的迁移由 Host 读回并纠正。

目标 RT5616 sink 缺失时，Host 可尝试恢复存在的声卡 profile。同一声卡连续尝试三次后转为低频重试，目标 sink 发布并可用后结束恢复。检测到该卡有录音流连接时暂缓变更 profile。节目解除临时静音前，Host 检查选定输出及送入该输出的监视器链路，排除现有蓝牙回放竞争。部署验收仍检查自动 A2DP loopback 配置与旧服务。现场观察项见[阶段 01 音频验收](../acceptance/stage-01-audio-output-policy.md)。

PulseAudio 可能恢复程序历史 mute、volume 或设备。对标识为 `LIGHT-BELT-LocalMedia` 且属于 Host mpv PID 的输入，Host 明确请求 sink 并对该流校准 PA 增益和 mute。用户节目音量由 mpv 软件音量应用。保留其它应用的流状态和整份 PulseAudio 数据库。全局 sink 静音或零音量通过状态报告，由现场操作员按实际系统音量设置处理。

从 `1108`、`1121-video-shock` 等旧版首次迁移时使用本发布的 bootstrap，记录旧发布提交与部署备份。迁移后核对运行 Host 提交、已加载的 user unit、有效 `module-bluetooth-policy` 参数和实际 loopback 清单。发现来源未知的旧 loopback 或 unit 时，按实际所有者检查并停用对应入口，再运行同一 bootstrap 和 verifier。部署失败使用 bootstrap 留下的原 unit、PulseAudio 配置和恢复文件恢复原发布。

默认部署检查核对 systemd 已加载的 Host user unit、运行提交与 `ready`。现场执行 `verify-install.sh --require-wayland` 时，另外核对会话、compositor 实际输出、物理连接、唯一的 mpv 进程及其 IPC 视频属性。播放有声节目时可运行 `verify-install.sh --require-program-audio` 核验数字路由。实际扬声器和黑幕通过 H1、H3 现场验收。

### 不固化 runtime IP

`config/runtime/wled-ddp-mdns.yaml` 由 `scripts/runtime/resolve_nodes.py` 根据现场 mDNS 生成。Host 在整个运行期间更新地址，单一 managed 发送者在帧边界采用新目的地。未解析或尚未确认的目的地暂停输出，九条逻辑灯带继续供节目和手动控制使用。

### 不自动开启后台 Git 更新

bootstrap 安装 Host、BlueZ 和原生 PulseAudio，并停用已识别的旧公共配对、自动 Agent、音频优先级和独立默认 sink 服务。

以下默认不 enable：

- `lb-update.timer`
- `lb-backup-data.timer` 和 `hdmi-setup.service` 保持原策略，不随部署开启

`lb-update.timer` 即使曾被开启也会在默认部署中停止并禁用。手动更新器沿用 bootstrap 的 Host 软件健康合同。软件验收失败触发回滚。

### Bluetooth 与音频路由

BlueZ 保留发现、配对记录和 A2DP 能力。Host 是设备配对确认、获选手机及可听路由的唯一策略所有者；部署停用可识别的旧公共模式、自动 Agent 和独立音频优先级服务。PulseAudio A2DP 自动 loopback 必须关闭，实际参数由部署预检和安装后读回确认。部署不按单一延迟值猜测路由所有权，也不会卸载未知 module-loopback。

`pactl` 和原生 PulseAudio 可由安装器安装。安装验收核对 PulseAudio 设施、A2DP 策略及路由所有权。声卡、sink、端口、控制器和手机的等待或故障状态由 `/api/v1/audio` 和 `/control/state` 报告。

### 验证状态

- **NOT HARDWARE VERIFIED：** 当前蓝牙配对、获选手机路由、音频恢复体验，以及 Host/音频用户服务的 reboot/no-SSH 生命周期，必须在当前 NanoPC-T6 重新验收。

### Wi-Fi regulatory domain

bootstrap 会：

- 安装 `iw`
- 写 `/etc/modprobe.d/regdom.conf`
- 尝试 `iw reg set CN`
- 在最终验收读取 `/sys/module/cfg80211/parameters/ieee80211_regdom`

但不会盲目修改 bootloader。若内核仍显示 `00`，应由厂家镜像/bootloader 固化 `CN` 后再验收。

## 独立照明灯带与振子

在 pi 的 `~/.config/light-belt/host.env` 中按设备设置地址。以下为文档示例，请替换为现场各自的 IP 和端口，避免与 WLED、星空灯或另一台外设共用同一目标。

```ini
LIGHT_BELT_ILLUMINATION_IP=192.0.2.10
LIGHT_BELT_ILLUMINATION_PORT=80
LIGHT_BELT_VIBRATOR_IP=192.0.2.11
LIGHT_BELT_VIBRATOR_PORT=80
```

每台需要一对配置，端口范围 1–65535。未装设备可省略对应两行。两个有效地址的 IP 和端口都相同时，两台均报配置冲突，Host 不向该地址发送请求。无需修改 WLED 配置。维护窗口内以 pi 执行 `systemctl --user restart light-belt-host.service` 使修改生效，重启会中断当前 Host 服务。逐台按 [APP 接口](peripherals-app-api.md) 先 GET 再开关，核对控制对象与现场接线。若地址填反，Host 无法识别接错的负载。

503 先检查变量，502 检查连接及[设备 HTTP 协议](peripherals-esp32-http.md)，504 检查网络与响应耗时。恢复通信后重新查询。关闭全部灯效不会关闭这些外设。

## 重复执行

apt、服务安装、Bluetooth cleanup、runtime 生成和 GNOME 设置按幂等思路设计；重复安装不会创建重复服务或路由配置。

Python 安装与更新共用固定版本 `uv 0.9.5` 的锁定同步逻辑，以 `pyproject.toml` 和 `uv.lock` 为依据，生产安装只选 Host 依赖。现有兼容 `.venv` 不自动重建或切换解释器；声明与锁不一致时失败。系统蓝牙服务仍使用系统 Python，不能混入 Host 环境。

bootstrap 在修改 Python 环境前停止运行中的 Host，并记录将要变更的音频配置和服务文件。旧设备首次迁移命令还传入上一发布提交。失败时先恢复旧代码、锁定依赖、原音频配置、服务模板和启用状态，再启动原服务。如果恢复途中报错，脚本保留恢复文件并报告受影响的步骤。单独运行 Python 安装器时仍拒绝修改活跃 Host 的环境。系统包和独立更新策略保持现有维护政策。

以上新增安装与恢复分支完成本地软件验证后，仍须在当前设备验收：**NOT HARDWARE VERIFIED**。Windows 开发环境使用 `scripts/dev/bootstrap_python.ps1`；共享 `.python` 连接只验证，不同步、不重建。

## NanoPC-T6 实机验收

以下步骤需在目标设备上执行。当前 RT5616 profile、真实 A2DP 音频、可见黑幕与冷启动均为 **NOT HARDWARE VERIFIED**。

完整现场检查见 [H1–H6 验收命令](rk3588-unified-acceptance.md)和[无 APP 蓝牙联调](../reference/host-control-api.md)。

**首次部署。** 以 `pi` 通过 SSH 在未连接外设的设备上执行 `bash scripts/bootstrap-rk3588.sh`，保存输出并运行默认 `verify-install.sh`。确认 Host 软件就绪后再接入设备，按 H1–H6 验收。

若服务报错，先用这些只读命令区分 ALSA 未枚举、PulseAudio 未发布输出 profile，以及输出 profile 已启用但 sink 未出现。只有输入能力的声卡无法靠设置默认 sink 变成可播放设备，需根据 ALSA 清单核对 BSP、声卡驱动和 UCM 配置。

```bash
cat /proc/asound/cards
command -v aplay >/dev/null && aplay -l
pactl --format=json list cards
pactl --format=json list sinks
pactl get-default-sink
journalctl --user -u light-belt-host.service -b --no-pager -n 100
```

接屏、登录并等待 Host 建立 mpv 后，执行独立图形验收。音频实测时查看 RT5616 sink、活动端口、可听路由及实际出声。

```bash
cd /home/pi/LIGHT-BELT
bash scripts/deploy/rk3588/verify-install.sh --require-wayland
cat /proc/sys/kernel/random/boot_id
uname -m
printf '%s\n' "$XDG_SESSION_TYPE" "$WAYLAND_DISPLAY"
./.venv/bin/python -V
~/.local/bin/uv --version
bash scripts/deploy/rk3588/setup-python.sh --check
bash scripts/deploy/rk3588/setup-update-policy.sh --check
systemctl list-timers --all apt-daily.timer apt-daily-upgrade.timer lb-update.timer
apt-cache policy libc6
loginctl show-user pi -p Linger
systemctl --user is-enabled light-belt-host.service
systemctl --user is-active light-belt-host.service
curl --fail http://127.0.0.1:8443/api/v1/status
./.venv/bin/python -m host_services.runtime_health --mpv-socket "/run/user/$(id -u)/light-belt/mpv.sock"
bluetoothctl show
pactl info
pactl get-default-sink
pactl list short modules
curl --fail http://127.0.0.1:8443/control/state
journalctl --user -u light-belt-host.service -b --no-pager -n 100
```

目视确认登录后是全屏黑幕。接好音频线，通过 Host 正式业务接口配对手机并授予播放权；核对 PulseAudio 当前 A2DP route 实际落在 RT5616，并听测播放。再启动本地媒体，确认 Host 只管理获选手机的可听路由。

```bash
pactl list short sources
pactl list short source-outputs
pactl list short sink-inputs
pactl list short sinks
pactl list short modules
```

**重复部署。** 记录凭据文件摘要、更新策略和当前桌面设置，重复执行默认部署后核对记录。检查 Host 仅有一份音路策略，已正确的 profile 保持有效。

可在重复部署前后各运行 `gsettings get org.gnome.desktop.session idle-delay`、
`gsettings get org.gnome.desktop.screensaver lock-enabled` 和
`gsettings get org.gnome.desktop.notifications show-banners`，核对值保持一致。
若设备使用 `/etc/gdm3/custom.conf`，可同时比对 `sudo sha256sum /etc/gdm3/custom.conf`。

```bash
cd /home/pi/LIGHT-BELT
bash scripts/bootstrap-rk3588.sh &&
bash scripts/deploy/rk3588/verify-install.sh --require-wayland
```

**重启验收。** 记录 `cat /proc/sys/kernel/random/boot_id` 的输出，再执行 `sudo reboot`。按设备现有 GDM 登录策略进入 `pi` 图形会话，在没有 SSH 会话帮助的情况下先目视确认黑幕，然后从本机终端运行 `verify-install.sh --require-wayland`，确认 boot ID 已变化、Host 与默认音频服务在当前启动中成功运行，并重新做手机播放检查。
