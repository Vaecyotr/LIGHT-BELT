# LIGHT-BELT 阶段 02 · 蓝牙准入、配对与获选路由恢复

执行日期 2026-11-30（Asia/Singapore）。实施基线为分支 `1125-full-update` 的干净工作树，HEAD `ce7d36ad3f4a2ca43edfc69f931337a28e69ee8c`。阶段 00、01 已分别进入检查点 `93b33cc`、`ce7d36a`。`git ls-remote` 核实 `origin/1126` 为 `58b39e4188145a5fde3dc0081414b2cae6420374`，`origin/1125-full-update` 为 `bb535dc3ac962df01b5be434751dea8fd98e7045`。实机运行版本仍待采集。 [阶段 00](stage-00-runtime-baseline.md) · [阶段 01](stage-01-audio-output-policy.md)

## 判决

| 问题 | 判决与证据 |
| --- | --- |
| F01 · D/S1 | **修复 Host 的冷启动循环和跨代际错误准入判断。** 首次观察到三台已连接时，旧逻辑抛错、关闭后端、重新初始化，且只有先观察过符合容量的集合才会尝试退回新连接。现让后端保持运行，排除实际竞争时节目音频可恢复。在能够证明现有用户与新到达者的同一代际保留既有退回逻辑。没有先后证据的超额状态保留连接和已核实的既有路由，暂缓建立新手机路由。任一方主动断开，实际连接数降到两台以内后恢复普通仲裁。实机能否出现第三条 ACL 及无人干预时采用哪种留存规则待决定。 |
| F02 · D/S1 | **修复同一身份的路由恢复和开路故障拖累启动。** 普通开路、关闭或读回异常原来将相同失败特征永久封锁。现有观察循环按单调时钟限制为同特征每 30 秒最多一次重试。真实 PA 注入一次加载已执行但回复丢失，先确认孤儿模块移除，再在相同连接、source、sink 条件下得到唯一获选路由。启动时正常初始化的后端和已落实保护的路由故障分别报状态。 |
| 配对状态 · D/S2 | **修复入站占位泄漏和过期窗口。** 入站确认后长期没有 `Connected=true` 曾永久占一个名额。新占位带设备路径、owner 代际、建立时间和初始 `Paired`，在相关观察证明完成或失效时清除，结果不明按现有 `pair_timeout` 到期。窗口关闭从本地立即撤销准入，BlueZ owner 变更和观察到掉电时清理窗口和扫描缓存。新的入站配对即使设备有旧绑定也沿用新挑战、窗口和名额，已绑定设备的允许服务授权继续走平台认证后的原有路径。 |
| 冷启动超额连接的取舍 · C | 保留正式 API 的两个准入名额、`409 CONNECTION_LIMIT` 和唯一可听路由。无证据时自动踢谁、是否允许额外连接只等待、是否在更低层控制物理 ACL，均需三机 HCI/PA 样机证据和产品选择。建议先用当前可恢复状态采样，再根据结果决定保持现状、批准确定性退回规则，或改为多连接单赢家。 |

## 状态、容量与实际播放

| 量 | 权威观察 | 合同与边界 |
| --- | --- | --- |
| 历史配对 | BlueZ `Device1.Paired` 和该 adapter 的本地绑定。手机独立维护远端记录 | Host 无历史记录数量上限。未连接的历史设备本身不占同时准入名额。`Paired` 代表本地状态，双边密钥是否一致要经认证验证。 |
| 当前连接和名额 | BlueZ `Device1.Connected` 按设备身份计数，Host 操作用连接、出站 pending、入站 reservation 的身份并集 | 两个名额来自 `1dce61f` 引入的舱内双手机使用合同，正式 API 与 H2 沿用。它在 Host 层判定，新设备的 ACL 可能先于 D-Bus 观察建立。蓝牙 SIG 所述单个 BR/EDR piconet 活跃外围设备上限为七，无法推导 NanoPC-T6 的 ACL、profile、端点或稳定流容量。 |
| 正在传输 | 匹配本地接收 profile 的 `MediaTransport1` 实际观察。`pending` 表示已开始流式传输、尚未 Acquire，`active` 表示已 Acquire | 当前 Host `activity=transmitting` 只标记 `active`。现行候选判据还要求已连接且有 PA source，并考虑 AVRCP 明确暂停/停止。若第二条链路只出现 `pending`，须在现场核对 PA 可取得的信号及接班。 |
| 获选及出声 | Host 只有一条自有 `module-loopback`。读回模块、source、sink-input 和目标 sink 后发布 `speaker.status` 和 PCM 目标 | 空闲时为零，能验证的获选播放最多一台。`routed` 是软件读回，定向 PCM 证明该流信号，真实扬声器、自然静音及手机音量为零须独立核查。节目复声继续用阶段 01 的 PA 实际图判据。 |

[引入方案和 H2](../../AUDIO_SYSTEM_UPGRADE_PLAN.md) · [正式接口](../reference/host-control-api.md) · [Bluetooth BR/EDR Baseband §8.6](https://www.bluetooth.com/wp-content/uploads/Files/Specification/HTML/Core-54/out/en/br-edr-controller/baseband-specification.html) · [BlueZ 5.64 MediaTransport](https://github.com/bluez/bluez/blob/5.64/doc/media-api.txt)

准入集合在一次有效、未超额的连接观察后建立。BlueZ owner 代际、所选 adapter 变化、后端重建或观测到掉电均使集合失效。超额时基于旧集合判断会误踢真实用户，若等待实际连接数回落会延迟新手机获选。连接数仍报告当次真实观察，断开命令返回后由后续快照确认。`Connected` 状态和连接 API 的受理回执均不能证明单条 HCI 链路的建立顺序。

## BlueZ、GNOME 与可复用的平台机制

- Jammy 隔离 WSL 从 Ubuntu APT 仓库解包 `bluez`、`bluez-tests` `5.64-0ubuntu1.6`（amd64），二进制自报 `5.64`。部署脚本显式设置 `[Policy] AutoEnable=true`，与该 Ubuntu 随包配置相符。BlueZ 5.64 的 policy plugin 在 adapter 探测时恢复供电。链路超时会根据匹配的已登记 UUID 和 profile `auto_connect` 进入重连，系统 suspend 有另外的适用分支，主动 Disconnect 不走同一分支。上游默认序列为 7 次、`1, 2, 4, 8, 16, 32, 64` 秒，源码默认 UUID 含 A2DP Source `110a`、A2DP Sink `110b` 和两个语音网关角色。随包配置的注释示例只列出三项。手机也能自主重连。保留平台重连机制，无 Host 定时 `Connect`。 [Jammy 包](https://packages.ubuntu.com/jammy-updates/bluez) · [policy 5.64](https://github.com/bluez/bluez/blob/5.64/plugins/policy.c) · [项目部署脚本](../../scripts/deploy/rk3588/setup-bluetooth.sh)
- `Pairable` 是 adapter 全局、仅影响入站的属性。BlueZ 默认 `PairableTimeout=0`、`DiscoverableTimeout=180s`。包中的注释值不代表已覆盖默认值。Host 的 add 窗口名义时长为 60 秒，Agent 确认窗口和 BlueZ 平台绑定事务各有自己的截止条件。`Discoverable` 负责可见性，`StartDiscovery` 按 D-Bus client 共享扫描，`StopDiscovery` 只结束本 client 的份额。Host Agent 实现 `KeyboardDisplay`，正式 APP 承担确认界面。蓝牙守护进程仍拥有配对状态、密钥和身份认证。 [Adapter1](https://github.com/bluez/bluez/blob/5.64/doc/adapter-api.txt) · [Agent1](https://github.com/bluez/bluez/blob/5.64/doc/agent-api.txt) · [默认配置](https://github.com/bluez/bluez/blob/5.64/src/main.conf)
- BlueZ 支持各发起应用自己的 Agent，默认 Agent 由 `RequestDefaultAgent` 更新，后来的成功请求可排在前面。Host 的注册成功表示该次请求已被接受，有限的 D-Bus 快照无法证明之后一直占据默认位置。GNOME 蓝牙设置可开可见扫描、申请默认 Agent、发起自身配对及为用户确认的设备设置 `Trusted`，GNOME 的 rfkill 插件另管理蓝牙开关和飞行模式。生产部署停用可识别的历史服务，现场须分别在 GDM、登录和面板开启/关闭时看真实回调的目的地及 Adapter 属性。适配器选择目前取枚举首个对象，设备枚举跨 adapter，多个控制器及同地址对象需独立验收。同一 adapter 的全局属性变化和不同 adapter 的身份变化应分别采证。 [BlueZ 默认 Agent 源码](https://github.com/bluez/bluez/blob/5.64/src/agent.c) · [GNOME 蓝牙客户端](https://github.com/GNOME/gnome-bluetooth/blob/42.0/lib/bluetooth-client.c) · [GNOME 设置面板](https://github.com/GNOME/gnome-bluetooth/blob/42.0/lib/bluetooth-settings-widget.c) · [GNOME Agent](https://github.com/GNOME/gnome-bluetooth/blob/42.0/lib/bluetooth-agent.c) · [GNOME rfkill](https://github.com/GNOME/gnome-settings-daemon/blob/42.1/plugins/rfkill/gsd-rfkill-manager.c)

## 配对使用周期

| 普通操作或故障 | 平台和 Host 的判断 | 验收观察 |
| --- | --- | --- |
| 首次入站配对 | 有效 add 窗口、空闲名额、已知设备和对应用户确认。出站配对绑定操作 ID 与设备路径，窗口关闭不使独立出站确认失效 | 用数字比较或平台提供的授权回调，接受后核对 `Paired`，再观察 `Connected`、`ServicesResolved` 与 profile。用窗口外、用户拒绝、旧挑战 ID 原样回放作负对照。 |
| 长期使用、主动断开、自然断线、自动回连 | BlueZ 管理绑定和连接。Host 按 `Connected` 、transport 和 PA 对象重新仲裁，主动 disconnect 不清除绑定 | 活跃手机静音/音量零、锁屏暂停、离舱与回舱、飞行模式恢复、双手机接班，用实机和定向 PCM 核对。 |
| 主动忘记、双方删除、NanoPC 单方面删除 | `Adapter1.RemoveDevice` 移除指定设备对象和该 adapter 的本地记录。从独立的手机记录恢复需要完成正常配对，或先在手机端忘记该 NanoPC。只用选中设备的显式忘记操作 | 核对无旧路由、其他手机绑定未受影响、关闭窗口时不能新建绑定，重新配对时正常确认。 |
| 手机单方面忘记，NanoPC 有旧绑定 | 本地 `Paired=true` 不能断定远端保有同一密钥。5.64 `Device1.Pair` 对已绑定 bearer 可在触发 Agent 之前返回 `AlreadyExists`。`JustWorksRepairing` 默认 `never`，含 `confirm` 的平台候选须按手机方法、实际版本与真实 Agent 回调验证。在正常已验证的绑定下使用 Connect。明确密钥不一致时，只忘记目标手机后通过正常流程重新配对 | 记录认证结果、是否有本次 Agent 回调及 PA 后续状态。历史标识本身不应使一个已到达 Host 的合法新挑战被拒绝。不存在 Agent 回调时，核对平台分支再决定是否调整 BSP 有效配置。 |
| 确认前/后取消、重复请求、关闭窗口、重启 | 挑战由操作、设备路径、窗口代际及有效期决定。阶段 02 加入入站占位的失效机制，保持用户确认和现有名额 | 测试确认前取消、接受后手机端取消或失败、重复点击、Agent 释放、同地址再次发现与服务 owner 返回。旧挑战不可写入新操作。 |
| BlueZ/Host/PA 重启、NanoPC 断电 | 连接、transport、用户级 PA 模块和软件操作均需重新观察。BlueZ 启动后从本地存储恢复绑定，手机端旧状态仍独立 | 无 SSH 通过本地控制台采样，记录 boot ID、Host/BlueZ PID、蓝牙对象、PA cookie 及获选 PCM。正常恢复保留用户静音，孤儿路需要清除或经验证接管。 |

[Device1 Pair、CancelPairing、Connect](https://github.com/bluez/bluez/blob/5.64/doc/device-api.txt) · [5.64 Pair 已绑定判断](https://github.com/bluez/bluez/blob/5.64/src/device.c#L2785-L2824) · [Just Works 重配默认值](https://github.com/bluez/bluez/blob/5.64/src/main.conf#L89-L92)

配对占位以地址去重，并保留准确的 D-Bus 对象路径。`Connected` 出现时，名额移交给连接集合。此前未配对的设备新见 `Paired=true` 时，绑定完成可独立释放名额。此前已配对的手机再次发起认证，原来的 `Paired=true` 不足以证明本次完成。拒绝、挑战超时、显式关闭、设备删除或 owner 变化清理相应状态。确认已经返回而 BlueZ 尚无终态时，用现有 90 秒 `pair_timeout` 约束占位寿命，窗口结束时也清理。最近 16 个操作结果是诊断记录，已结束操作不占名额。源于旧回调的失败仅能释放其自身的预留实例。 [BlueZ 后端](../../host_services/bluez_backend.py) · [Agent 回归](../../tests/test_bluez_agent_contract.py)

## F02 异常与恢复

`_route_attempt_signature` 使用设备 ID、Connected、transport 状态和路径、PA source 可用性和身份、目标输出可用性、sink、index、活动端口及路由代际。状态变化可立即重新尝试。没有候选时清除失败记忆，取消手选回到自动仲裁，新选择立即以当下证据尝试。相同特征下，启动或事件触发的普通故障按 30 秒单调时钟退让。30 秒沿用阶段 01 的持续故障低频节奏，是应用重试的频率约束，实际恢复还受 2 秒扫描和组件调用延时影响。音量零、自然静音或 PA 中还未发布目标不能单独证明出声失败，继续用原获选和阶段 01 的实际图判据。 [Host 路由](../../host_services/bluetooth.py) · [PA 图](../../host_services/audio_routing.py)

| 失败 | 处理和重新尝试条件 |
| --- | --- |
| `AudioPolicyConflict` | 保留现有策略。每次先由 PA 图重新判定竞争，竞争持续时不加载新 loopback，不能确认安静时节目受保护。解除后基于新读回处理。 |
| `AudioInfrastructureUnavailable`、source/sink 未发布 | 基础设施与前置证据恢复后重新判断。显式输出口不可用时显示待恢复，避免误投另一 sink。 |
| `pactl` 非零退出、超时、模块标识或读回异常、关闭失败 | 保留错误。加载回执不明时按自有属性查模块，清理失败时保留 route error，先处理拥有权才进入下一次开路。若现场已有经验证路由则跟踪读回并维持互斥。只有能独立确认没有竞争才恢复节目门控。 |
| 快照与真实声音有差异 | `routed` 以模块、实际输出流和健康读回为条件。以唯一 PA 模块、自有 sink-input 和指定 PCM 检查实际路径，实机扬声器另取证。 |

## 验证层级和现场放行

- **受控 Host/BlueZ 契约。** Windows 仓库解释器运行回归，覆盖冷启动三连接、同代际保留旧用户、owner 更换后失效、满额回执、取消及同身份恢复。注入的设备属性和 Agent 回调代表受控输入。
- **真实 D-Bus，受控 BlueZ 对象。** 私有 `dbus-daemon` 上用 `uv.lock` 固定的 `dbus-next 0.2.3` 启动生产 Agent1。模拟 BlueZ 的 Adapter1、Device1、AgentManager1，验证窗口外旧绑定的新挑战被拒、允许的已配对服务正常返回、取消后同地址重新挑战并由用户确认。锁定库在两个预期错误回复之后仍记录 asyncio 回调 traceback，探针核验实际 D-Bus 错误返回。该探针随原有 Jammy 音频集成入口运行。 [Agent1 探针](../../tests/integration/audio-real-components/probe_bluez_agent.py) · [集成复跑入口](../../tests/integration/audio-real-components/README.md)
- **真实 Linux 音频组件。** 复用阶段 01 原生 PA `15.99.1`、mpv `0.34.1`、虚拟 sink、定向 `parec` 与节目/竞争负对照。F02 注入时真实 `pactl load-module` 创建 loopback，随后遮断返回的模块号。证明旧模块移除、冷却时没有再次加载、再次加载后只有一个获选模块和正确流，最终复跑定向 RMS `5228.40`。测试推进重试截止时刻，时间约束由 Windows 回归另测。A/B 设备身份和生产 PA 策略模块声明受控。 [复跑入口](../../tests/integration/audio-real-components/README.md)
- **真实 BlueZ 进程与虚拟 HCI 可行性。** WSL `6.6.114.1-microsoft-standard-WSL2` 的 `CONFIG_BT=m`、`CONFIG_BT_HCIBTUSB=m`，`CONFIG_BT_HCIVHCI` 未启用。隔离 mount/net/PID 命名空间，使用随包 D-Bus 策略及临时存储后，`bluetoothd` 到达 adapter 初始化，但无法打开内核管理接口，退出 1。`btvirt -l2` 无法打开 Virtual HCI，退出 1。要运行真实 BlueZ 加模拟 peer，可在独立 Linux VM 启用 Bluetooth 与 `CONFIG_BT_HCIVHCI`，使用 `btvirt`、真实内核管理接口和两个虚拟控制器。它能验证 D-Bus/Agent、绑定流程和协议状态，手机系统、射频表现和 NanoPC BSP 仍需要物理设备。WSL 也可经 USB/IP 接测试用 USB 控制器，但需驱动、固件和设备授权。 [BlueZ btvirt 5.64](https://github.com/bluez/bluez/blob/5.64/emulator/main.c) · [微软 WSL USB/IP](https://learn.microsoft.com/en-us/windows/wsl/connect-usb)

**NOT HARDWARE VERIFIED**。现场可从 NanoPC 本地终端启动。复用 [H2–H4](../current/rk3588-unified-acceptance.md) 与 [阶段 01 PCM 判据](stage-01-audio-output-policy.md)。先使用正常台架，保存同一 boot/时钟下的以下只读信息。记录、日志和 HCI 捕获在共享前脱敏，说明配对信令结论时只留必要事件和结果。

FriendlyELEC 记录了可选 M.2/USB 蓝牙控制器。先采集实际总线、驱动、固件与 HCI，而后用测得的型号核对规格。板型名称、BR/EDR 规格和 `btmgmt info` 支持位均不足以定量确认实际并发。 [NanoPC-T6 厂方说明](https://wiki.friendlyelec.com/wiki/index.php/NanoPC-T6/zh)

```bash
cat /proc/sys/kernel/random/boot_id
uname -a
dpkg-query -W bluez pulseaudio pulseaudio-module-bluetooth gnome-shell gnome-control-center gnome-settings-daemon libgnome-bluetooth-3.0-13
bluetoothctl --version
bluetoothctl list
bluetoothctl show
rfkill list bluetooth
systemctl cat bluetooth.service
busctl tree org.bluez
sudo btmgmt info
lsusb
readlink -f /sys/class/bluetooth/hci*/device/driver
pactl info
pactl list short modules
for kind in sources sinks source-outputs sink-inputs; do pactl --format=json list "$kind"; done
```

1. **三机与连接上限。** 在同一次启动依次验证 A/B 双机与 C 回连，再用批准的隔离台架复测 Host 停止时先建立设备连接、Host 崩溃复归及 BlueZ 重启。另开 `btmon` 和 `busctl monitor org.bluez`。核对连接建立/断开峰值、当前 `Connected`、各 phone transport 和唯一获选 PA 路由。新请求满额时仍返回 409。若实际三条 ACL 可同时存在，核对 Host 保持活跃、无误踢、节目和手动灯光可用，主动断开一机后恢复原仲裁。若上线合同要求物理 ACL 峰值从不超过二，先确认控制器能否实施该合同。应用事后断开代码无法提供这个保证。
2. **绑定与权限。** 用两台以上预批准测试机分别执行首次、重入、手机单方忘记、NanoPC 单方删除、双方删除、确认前后取消、成功绑定但不连接、连续取消再重入。每次核对剩余名额和下一合法挑战的生成，试答旧 challenge，记录 Agent 回调对象、BlueZ 认证结果及新绑定。用 GDM、已登录、打开/关闭 GNOME 蓝牙面板、软阻塞及解除重复代表性用例。若系统未向正式 Agent 提供可拒绝的入站确认却建了新绑定，现场放行阻断。
3. **恢复与隔离。** 同一连接播放持续已知信号，台架短暂令指定 route 创建失败，在保留原 source/sink 及其他可用接口的条件下观察后续重试。另做持久冲突及移除竞争，A/B 暂停、锁屏、断开、重连和选择交接。记录两端流读回、总 monitor、获选专用 PCM、节目专用 PCM、实际出声和手动关灯；关机/断电、BlueZ/PA 重启后再复跑。阶段 04 可消费获选流身份和阶段 01 定向 PCM 机制。现场未验时实际 A2DP 延时、并发和扬声器表现保留待测。

以下三项决策继续等待现场证据。

| 待验决策 | 决定所需证据 |
| --- | --- |
| 手机单方面忘记后如何重新配对 | 保留 NanoPC 原绑定，记录手机重新发现、认证失败或 Agent 回调、正常确认与新绑定的对应关系；以 NanoPC 端仅显式忘记目标设备后重配作对照。按手机型号和有效 BlueZ 配置记录结果。 |
| 冷启动超额后的最终仲裁 | 至少三台已绑定手机，在 Host 启动前和崩溃复归时取 HCI 和 PA 同时序证据。区分瞬时第三条 ACL、持续连接和实际可用的 PA source。基于实测决定是否接受现行等待，或批准明确的留存规则。 |
| 30 秒冷却的实际体验 | 在不同冷却时点撤除同一故障，记录故障首次出现、故障解除、下次尝试、路由读回与实际听到连续音频的时间，以及节目期间的出声。分别记录故障解除到复声的延迟和故障全程的可感知中断。虚拟 PCM 探针推进截止时刻，现场样本用于判断当前等待是否可接受。 |

## 命令与留档

Windows 通过项目 `\.python\Scripts\python.exe` 执行 pytest，解释器校验输出 `PROJECT_PYTHON_OK`。命令在工作树根目录运行。完整套件和部署专项使用 `LIGHT_BELT_BASH=A:\Git\Git\bin\bash.exe`。以下日志路径相对 `tmp/stage02-evidence/`。

| 检查 | 结果 |
| --- | --- |
| `-m pytest -q --basetemp tmp/stage02-baseline tests/test_bluez_backend.py tests/test_bluez_agent_contract.py tests/test_host_bluetooth_control.py tests/test_audio_routing.py` | 0，86 通过，1 告警，29.35 秒。 |
| `-m pytest -q --basetemp tmp/stage02-f01-red tests/test_bluez_pairing.py -k overflow` | 1，旧代码两个预期失败，1.57 秒。 |
| `-m pytest -q --basetemp tmp/stage02-f01-green2 tests/test_bluez_pairing.py tests/test_host_bluetooth_control.py` | 0，14 通过，1 告警，4.72 秒。 |
| `-m pytest -q --basetemp tmp/stage02-f02-start-red tests/test_audio_routing.py -k boot_preserves --tb=short` | 1，旧启动行为预期失败，1.22 秒。 |
| `-m pytest -q --basetemp tmp/stage02-core tests/test_audio_routing.py tests/test_bluez_pairing.py tests/test_host_bluetooth_control.py` | 0，55 通过，1 告警，5.10 秒。 |
| `-m pytest -q --basetemp tmp/stage02-power-red tests/test_bluez_agent_contract.py -k power_or_bluez --tb=short` | 1，修复前发现掉电后仍持有扫描状态，预期失败，1.28 秒。 |
| `-m pytest -q --suite full -ra --tb=short --basetemp tmp/stage02-full` | 1931 通过，1 跳过，1 告警，926.92 秒。完整套件收集早于最终窗口和 owner 复核修复，`full.log`。 |
| `-m pytest -q -ra --tb=short --basetemp tmp/stage02-final-window` 并传入下方专项文件 | 0，171 通过，1 告警，88.56 秒。覆盖最终窗口与 owner 修复，`final-window.log`。 |
| 收尾完整套件 `-m pytest -q --suite full -ra --tb=short --basetemp tmp/stage02-closeout-full` | 0，1936 通过，1 跳过，1 告警，996.82 秒。`PYTHONPYCACHEPREFIX` 为工作树 `tmp/stage02-closeout-pyc`，日志 `closeout-full.log`。 |
| Jammy `unshare --mount --net --pid --fork --mount-proc bash <repo>/tmp/stage02-evidence/audio.sh <repo>` | 0，75.19 秒，路由恢复后定向 PCM `5920.42`，`audio-final.log`。 |
| 同一 Jammy 命令末尾追加 `1` | 1，62.75 秒，恢复加载被抑制并模拟返回未实际创建的模块 ID，读回断言预期失败，`audio-negative.log`。 |
| 最终代码重跑同一 Jammy 正向命令 | 0，70.44 秒，重复验证孤儿清理、唯一获选及定向 PCM `5228.40`，`audio-final-window.log`。 |
| 收尾时在隔离 Jammy WSL 执行仓库集成 `run.sh` | 0，76.44 秒。私有 D-Bus、PA/mpv 正向和 profile 恢复均通过，F02 定向 PCM `5359.61`，`closeout-integration.log`。Docker Linux 引擎不可达，使用相同的仓库入口和 SHA-256 已核对的锁定 wheel。 |
| 收尾时在相同入口设置 `LIGHT_BELT_SUPPRESS_ROUTE_RECOVERY=1` | 1，57.52 秒。私有 D-Bus 探针先通过，已抑制的 PA 恢复加载随后被模块读回断言检出，`closeout-negative.log`。 |
| Jammy `unshare --mount --net --pid --fork --mount-proc bash <repo>/tmp/stage02-evidence/platform.sh` | 守护进程和 `btvirt -l2` 均为 1，定位到内核管理接口和虚拟 HCI，`platform.log`。 |
| `git diff --check`、`git diff --cached --quiet`、`git diff --stat` | 均为 0，索引无暂存。 |

告警是 Starlette TestClient 的 `httpx` 弃用提示。完整套件的唯一跳过项需要目录 symlink。Windows 验收使用独立 `PYTHONPYCACHEPREFIX`。持久化复跑使用 [Jammy Docker 集成入口](../../tests/integration/audio-real-components/README.md)。私有 D-Bus 探针随此入口启动，PulseAudio 正向与负对照复用同一入口。WSL 平台探测脚本及历史日志属于本机证据，平台脚本依赖临时解包目录及特定内核。Git 中的测试从源码和声明的依赖启动。

```powershell
$env:LIGHT_BELT_BASH = 'A:\Git\Git\bin\bash.exe'
$env:PYTHONPYCACHEPREFIX = "$PWD/tmp/stage02-full-pyc"
.\.python\Scripts\python.exe -m pytest -q -ra --tb=short --basetemp tmp/stage02-final-window `
  tests/test_bluez_pairing.py tests/test_bluez_agent_contract.py tests/test_bluez_backend.py `
  tests/test_host_bluetooth_control.py tests/test_audio_routing.py tests/test_audio_observation.py `
  tests/test_host_runtime_lifecycle.py tests/test_program_audio_recovery.py `
  tests/test_current_deployment_docs.py tests/test_rk3588_bluetooth_deployment.py
```

## 工作树交付

- Host 准入、路由和配对：[bluetooth.py](../../host_services/bluetooth.py)、[bluez_backend.py](../../host_services/bluez_backend.py)。
- 回归与集成：[test_bluez_pairing.py](../../tests/test_bluez_pairing.py)、[test_bluez_agent_contract.py](../../tests/test_bluez_agent_contract.py)、[test_bluez_backend.py](../../tests/test_bluez_backend.py)、[test_audio_routing.py](../../tests/test_audio_routing.py)、[PA 探针](../../tests/integration/audio-real-components/probe.py)、[Agent1 探针](../../tests/integration/audio-real-components/probe_bluez_agent.py)、[集成运行说明](../../tests/integration/audio-real-components/README.md)。通过 `.gitattributes` 保留 Linux 入口的 LF 换行，确保 Windows 检出后 Docker 可执行该入口。
- 操作语义与现场：[正式接口](../reference/host-control-api.md)和本报告。

阶段 02 以 `ce7d36a` 为父提交，在 `1125-full-update` 分支形成独立本地检查点。提交包含生产修复、回归、集成探针及交接报告。临时证据、运行日志、缓存和下载包保留在 Git 忽略目录。

阶段变更使用现有部署回滚流程切回此前批准提交。无需改动配对数据库、APP API、系统包或 PA 配置。
