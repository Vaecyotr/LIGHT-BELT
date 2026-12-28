# RK3588 统一生产架构验收

在隔离的 NanoPC-T6 上按[一键部署手册](rk3588-bootstrap.md)安装 `https://github.com/Vaecyotr/LIGHT-BELT.git` 的 `1130-1201-forFriday` 批准提交，以 `pi` 账户执行设备命令。使用两部测试手机和第三部已配对的验证手机，记录机型、APP 版本、Host 提交、镜像、控制器固件和媒体版本。现场结果均为 **NOT HARDWARE VERIFIED**。

## H1 · 镜像、声卡、显示和控制网络

从未连接显示器和音响、所有 WLED 控制盒断电、手机蓝牙未连接、`pi` 未进入图形会话的设备开始。以 SSH 登录 `pi`，按手册取得批准提交并执行以下命令。记录安装和验收的退出码、Host 提交以及 `ready=true`。

```bash
cd /home/pi/LIGHT-BELT
bash scripts/bootstrap-rk3588.sh
bash scripts/deploy/rk3588/verify-install.sh
systemctl --user show light-belt-host.service -p MainPID -p NRestarts
curl --fail http://127.0.0.1:8443/api/v1/status
```

接通扬声器和灯带，保持 HDMI 未连接。用 APP 分别点播带音轨和无音轨的视频，核对媒体进度、原声、视频取色和配套 Show 的时间标记。暂停、跳转、继续和换片后核对当前帧与灯色，确认无旧帧重放。选中视频轨时 `video_available=true`，无画面窗口时 `display.mpv_vo=false`。用同一素材在接屏开机后复核相同时间点的声音、颜色、编排及全屏画面。运行中 HDMI 热插拔不在验收范围。

在仍未接屏的情况下建立 GNOME Wayland 会话，重复无屏点播。默认软件验收应继续通过，带 `--require-wayland` 的检查应报告显示条件未满足。停止播放后接屏重新开机，等待黑幕与 IPC 验收通过，核对 Host 的 `MainPID`。

```bash
cd /home/pi/LIGHT-BELT
git status --short --branch
git branch -vv
git rev-parse HEAD
uname -a
cat /etc/os-release
bluetoothctl list
bluetoothctl show
pactl info
pactl get-default-sink
pactl --format=json list sinks
pactl list short modules
ip -br address
ss -ltnp 'sport = :8443'
bash scripts/deploy/rk3588/verify-install.sh
```

核对原生 PulseAudio、RT5616 输出、实际 `module-bluetooth-policy` 参数 `a2dp_source=false` 和蓝牙控制器。配置启用 TLS 时，使用设备证书所对应的受信地址。分别从舱内电脑和隔离验证端执行下列连通性检查，保留结果及实际接口、VLAN 或访问控制规则。舱内电脑应能访问，公网及不受信任网络的验证端应连不上控制端口。

从受控舱内电脑执行以下 PowerShell 命令。使用设备实际的 HTTP 地址或证书受信的 HTTPS 地址。先采集未插线状态，再插线并等待 PulseAudio 重新检测，执行下一段。`commit` 应与设备的 `git rev-parse HEAD` 及批准的发布提交一致。

```powershell
$HostUrl = 'http://192.168.31.236:8443' # 替换为设备实际地址和协议
function Get-Rt5616Check {
    $hostStatus = (Invoke-RestMethod "$HostUrl/api/v1/status" -ErrorAction Stop).data
    $audioStatus = (Invoke-RestMethod "$HostUrl/api/v1/audio" -ErrorAction Stop).data
    [pscustomobject]@{
        Commit = $hostStatus.commit
        Ready = $hostStatus.ready
        AudioOutputAvailable = $audioStatus.audio_output_available
    }
}
$BeforeCable = Get-Rt5616Check
```

```powershell
$AfterCable = Get-Rt5616Check
$BeforeCable, $AfterCable | Format-Table -AutoSize
```

RT5616 sink 尚未发布或已明确等待插线时，预期 `Ready=True`、`AudioOutputAvailable=False`。插线后等待 RT5616 成为实际目标输出，再核对两项均为 `True`。若迟迟未恢复，读取 `/control/state` 的 `audio_output`，查看目标 sink、端口和原因。

```powershell
$CabinAddress = '192.168.31.236' # 替换为本次设备实际地址
Test-NetConnection -ComputerName $CabinAddress -Port 8443
Invoke-RestMethod "https://${CabinAddress}:8443/api/v1/status"
```

HTTP 部署将 URL 改为 `http`。核对星空顶的实际地址、端口和设备资料，再采集一条正常触发的网络包和目视结果。默认值 `192.168.31.205:3333` 必须以现场拓扑核准。

## H2 · 双手机准入与唯一扬声器赢家

藉由[正式控制接口](../reference/host-control-api.md)完成两部手机连接，依次验证 A 先播、B 后播、手选 B、B 暂停或断开后 A 接班。随后用第三部已配对手机尝试自动回连。使用本机 HCI 记录辨别第三条链路是否一度实际建立，记录两部手机是否保持连接以及获选手机是否始终只有一台。API 的 `CONNECTION_LIMIT` 和事后断开记录分别保留。

```bash
sudo btmon -w /tmp/light-belt-h2.btsnoop
```

在另一终端于每个切换点采集：

```bash
pactl --format=json list sink-inputs
pactl --format=json list source-outputs
pactl list short modules
journalctl --user -u light-belt-host.service -b --no-pager -n 100
```

应有一条 Host 验证的获选手机可听路由。使用实机听感、路由读回及 HCI 证据核对出声、准入和曲目切换。采集包含设备标识时，分享前脱敏。

在无屏幕和无 mpv 时重复手机播放及双手机接班。分别重启 BlueZ 和 `pi` 的 PulseAudio 服务，等待历史配对记录重连。核对 Host PID、默认 Agent、路由归属和两部手机的连接状态。

## H3 · 定向 PCM 与节目音频恢复

让节目播放含已知音轨的片段。用两部手机播放可区别的音频，例如 A 播语音、B 播节奏信号，按 H2 切换获选手机。切换前后保存 `pactl --format=json list sink-inputs`、`pactl --format=json list source-outputs`、`/control/state` 及 `/api/v1/playback/state`。`analysis` 的数字源应与获选手机或节目对应。比对源索引时同时记录归属和目标 sink，复用同一索引时重新核验。

分别让 B 暂停、断开和重新接入，验证视频位置连续，节目原声按当前 `user_muted` 恢复。获选手机播放期间在正式接口修改用户静音，然后断开手机，重复验证恢复行为。让数字源失效，确认状态报告数字故障，再明确选择麦克风并复测灯光分析。

```powershell
Invoke-Control PUT '/control/analysis' @{ mode = 'auto' }
Invoke-Control POST '/api/v1/audio/set' @{ muted = $true }
Get-ControlState | ConvertTo-Json -Depth 12
Invoke-Control POST '/api/v1/audio/set' @{ muted = $false }
Invoke-Control PUT '/control/analysis' @{ mode = 'mic' }
Get-ControlState | ConvertTo-Json -Depth 12
Invoke-Control PUT '/control/analysis' @{ mode = 'auto' }
```

`Invoke-Control` 和 `Get-ControlState` 从[控制接口指南](../reference/host-control-api.md)加载。采集过程避免创建额外 PulseAudio loopback。

### 节目输出、PCM 和实声

在目标设备上分别记录 **软件路由、定向 PCM、物理出声**。先以已知有声素材播放节目，取消用户静音并设置适中音量，断开或暂停手机。以 `pi` 在节目播放期间执行。

```bash
bash scripts/deploy/rk3588/verify-install.sh --require-program-audio
curl -fsS http://127.0.0.1:8443/control/state
pactl --format=json list sinks
pactl --format=json list sink-inputs
pactl --format=json list source-outputs
pactl list short modules
```

软件判定使用 `program_audio` 的选轨、mpv `current-ao=pulse`、实际暂停状态、当前观测年龄、mpv PID 和真实 sink-input，以及流级与 sink 的静音和音量。用当前流索引和 sink 的 monitor 名称采集已知有声片段。每次重建流后重新读取索引和代际。

```bash
# 替换为当前已核对的 monitor 名和节目 sink-input 索引
timeout 4s parec --raw --format=s16le --rate=48000 --channels=2 \
  --device="$monitor_name" --monitor-stream="$program_input" |
  ffmpeg -nostdin -hide_banner -f s16le -ar 48000 -ac 2 -i pipe:0 \
    -af volumedetect -f null -
```

保存 `volumedetect` 输出。用已知持续有声段验证 PCM，避免在自然静音段取样。切换到手机时重新选择获选手机的实测流，采用可区分的信号确认双方没有串音。在实际扬声器旁听或用外部录音记录对应时段，确认冷启动、切换和恢复时的真实出声。验收日志同时记录播放位置、mpv PID、PulseAudio 版本、BlueZ 版本、活动端口和两个手机的型号。

| 操作 | 软件与现场判据 |
| --- | --- |
| 上电，未登录图形桌面，随后登录 | Host 服务随 user linger 启动。图形会话就绪后播放冷启动第一段有声视频和独立音乐，确认出声与灯光联动。退出 SSH 后重复播放与切换。 |
| 手机空闲连接，随后开播、暂停、停止、锁屏、换应用、断开及重连 | 空闲时节目有声。开播时视频位置继续推进。断流或暂停后节目按当前偏好恢复。状态滞后时持续记录 transport、player 和 sink-input，验证有界释放。 |
| 两部手机同时播放并手动交接 | 只听到获选手机，定向 PCM 相符。获选手机暂停后，仍在传输的另一手机可以接班。 |
| 抢占期间换节目、调音量、设置用户静音 | 新节目继续受临时抑制。释放后读取最新音量，用户静音保持，显式取消用户静音后恢复。 |
| 台架注入蓝牙开路失败 | 保留 pactl 枚举和读回，仅使一次蓝牙 loopback 创建失败。保存命令失败、实际模块与输入列表、节目恢复证据。无法确认竞争路由时继续抑制，清除故障后恢复。 |
| 重启 PulseAudio、重启 BlueZ，分别测试有和无手机路由 | 视频继续时记录 mpv PID 和时钟。确认重建正确输入及 PCM、用户偏好仍生效。通过台架停止 mpv 验证中断报告，重建后播放并验证新 PID 的路由和偏好。 |
| HDMI/DP 提前出现、改默认输出、插拔 RT5616 端口、RT5616 延迟出现 | 确认目标出现前其他功能独立运行，短暂失联后收敛到配置目标。分别监听其他输出和 RT5616，记录拔插切换窗口，检查是否发生错误输出。 |
| 多音轨、失效外部音轨、合法无声视频 | 查看已选音轨和 track 错误、PCM 与实声。明确外轨匹配时按节目定义播放，歧义或失效时检查内嵌回退。合法无声视频继续运行视频和灯光。 |
| 损坏偏好、跨版本升级、连续多轮抢占 | 确认恢复标记和显式取消静音；通过 H1 和部署核验检查 unit、版本和唯一音路。多轮检查模块、sink-input、source-output 及 parec 进程数量，无残留或累积静音。 |

现场证据标记为 **NOT HARDWARE VERIFIED**，直到分别记录实际音频输出、PCM 和物理出声。

## H4 · 局域网直接联调与正式 APP

先在没有 APP 的条件下使用电脑和正式接口指南，完成新手机搜索、入站或主动配对、挑战确认、连接、双手机播放权选择、实际音乐和灯光联动、断开、忘记。另留一部部署前已配对的手机，验证跨版本重连。

分别用 Android 和 iPhone 仅在手机端忽略本舱，保留 Host 配对记录。另一部手机保持播放。记录 bluetoothd 版本、[General] JustWorksRepairing=confirm、窗口状态和脱敏的 Agent 事件。关窗时重配应被拒绝，正常添加后在手机选择本舱即可重配，其他连接、配对和发声权不变。核对新手机正常播放时的唯一发声源、定向 PCM 与灯光，若必须手工删除旧记录则不通过。复现过期、拒绝、取消和关闭窗口后重放原挑战的结果。

再换正式 APP，分别记录冷启动、恢复使用、节目开播、WS 掉线重连、配对和控制。日志保留脱敏请求路径、HTTP 状态及随后发生的 APP 行为。若旧 APP 仍依赖 Pair 或 Refresh 并因此停止业务流程，保留可复现轨迹和客户端版本。

## H5 · DDP 接班、显光与辅助设备

```bash
cd /home/pi/LIGHT-BELT
grep -E 'host:|enabled:' config/runtime/wled-ddp-mdns.yaml
pgrep -af 'light_engine[.]managed'
sudo tcpdump -ni any -s0 -w /tmp/light-belt-h5.pcap 'udp port 4048 or udp port 3333'
```

按节目→手机音乐→手动效果、Seek、换片、节目灯效先于媒体结束、显式关灯、无接班 EOF 的顺序执行，按节点检查实际报文、帧序和切换间隔。并用摄像或光学观测确认无旧色闪现和非预期黑间隔。关灯后分别调亮度、调用 V1 开播、重发旧恢复版本和重启，检查拒绝结果与实际熄灯。用 WLED `GET /json/si` 记录相应节点 `state.on` 和 `info.live`，把本机提交时间、设备读回和物理显光分开记录。对星空顶执行手动开关和含辅助触发的节目 Seek，比对实际地址和每次数据报，记录有无设备反馈。

让全部 WLED 控制盒持续离线，开播后等待超过早期发现周期，再逐个上电。更换一个节点地址并重连，抓包核对该节点开始接收当前帧、旧地址停止收包、其他节点序列和媒体位置继续前进。分别在显式关灯与零亮度时重复接入，并目视核对。星空顶协议仅提交 UDP toggle，掉电恢复后的物理状态由现场确认。

## H6 · 上电、掉电、黑幕、全片和长稳

在无 SSH 帮助的情况下重复上电，先核对 API 在图形登录前可用，再登录 `pi` 查看黑幕和 mpv 全屏。重复一次正常重启和一次隔离台架掉电。每次启动运行：

```bash
cd /home/pi/LIGHT-BELT
cat /proc/sys/kernel/random/boot_id
bash scripts/deploy/rk3588/verify-install.sh --require-wayland
systemctl --user status light-belt-host.service --no-pager
journalctl --user -u light-belt-host.service -b --no-pager -n 200
```

播放全片到 EOF，分别覆盖有接班和无接班，检查最后帧、音频、进程和灯带的回落。记录约定的长稳窗口及 CPU、内存、进程重启、PCM 中断、DDP 丢帧和黑幕状态。以实际测得的结果填写现场报告。

在待机、播放和暂停时分别拔插显示器，记录 Host 和 mpv PID、播放位置及 IPC 状态。若播放器随输出丢失而退出，确认 Host 报告节目中断，恢复显示后回到待机。交替断开外设后重复软件更新，并保存更新及回滚日志。长稳结束时查看 Host 线程、文件描述符、子进程和 IPC 路径数量。
