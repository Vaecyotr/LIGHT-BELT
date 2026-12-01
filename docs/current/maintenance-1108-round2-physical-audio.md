# RT5616 停播瞬态的现场判定与回退

现场需要确认停止约五秒后的异常声音来自哪个状态转换。软件实验已证明 PulseAudio 的空闲挂起能够按设备控制，真实扬声器的瞬态成因和消除效果仍为 **NOT HARDWARE VERIFIED**。现有材料缺少目标机正在运行的 BSP、设备树、RT5616 输出路径和外接功放型号。默认部署沿用原省电策略。

PulseAudio 15.99.1 的 idle 模块默认在五秒后施加 idle suspend，ALSA sink 随后关闭 PCM。FriendlyElec 参考内核还有独立的 ASoC 延迟关电，默认 pmdown_time 为 5000 ms，RT5616 component 使用该延迟。PA 的等待和 PCM 关闭后的 DAPM 等待可能先后发生。设备的实际内核和参数决定现场时间，五秒现象本身不足以选定根因。 [PA 15.99.1 idle 模块](https://github.com/pulseaudio/pulseaudio/blob/v15.99.1/src/modules/module-suspend-on-idle.c) · [PA ALSA sink](https://github.com/pulseaudio/pulseaudio/blob/v15.99.1/src/modules/alsa/alsa-sink.c) · [FriendlyElec ASoC](https://github.com/friendlyarm/kernel-rockchip/blob/30d3e1c2470a7282f37b96fdd4354314dda69aa3/sound/soc/soc-core.c)

参考 RT5616 驱动包含耳机静音、depop、电荷泵和耳机放大器上下电顺序。参考板设备树把 HPOL/HPOR 接到耳机插孔，并声明插孔检测。外接功放的待机、静音及输入电平取决于实际型号和接线。修改前应对照目标板号、内核及有效设备树。 [RT5616 驱动](https://github.com/friendlyarm/kernel-rockchip/blob/30d3e1c2470a7282f37b96fdd4354314dda69aa3/sound/soc/codecs/rt5616.c) · [板级参考](https://github.com/friendlyarm/kernel-rockchip/blob/30d3e1c2470a7282f37b96fdd4354314dda69aa3/arch/arm64/boot/dts/rockchip/rk3588-nanopi6-rev08.dts)

## 候选措施的适用条件

| 措施 | 支持该措施所需的决定性证据 | 代价和限制 |
| --- | --- | --- |
| 保留 idle 策略，修正其他触发层 | 目标 PA/PCM 状态稳定时仍有瞬态，或瞬态绑定独立功放动作 | 保留正常省电和管理行为，修复范围由实测确定。 |
| 仅抑制目标 RT5616 的 idle suspend | A/B/A 中目标禁 idle 后瞬态消失，恢复原策略后重新出现 | 保持目标 PCM 与 codec 待机工作，需测功耗、温升和外部音频独占兼容。 |
| 全局调整 PA idle | 多个实际输出均需要同一策略 | 影响全部 sink/source 的省电与资源释放，单个 RT5616 现象无法支持此范围。 |
| 改 mpv AO 生命周期 | 瞬态明确绑定 AO 重开，已有 gapless 行为不能满足实际格式切换 | PA 对长期 corked 的 AO 仍会挂起，无声视频、PA 退出和系统休眠另有生命周期。 |
| 改 ALSA/RT5616 PM 或驱动顺序 | PCM/DAPM 电源时刻与瞬态稳定关联，板级顺序修正经测量有效 | 必须验证录音、系统挂起、恢复和各实际 BSP，不能以延迟常数替代板级依据。 |
| 持续静音 PCM | 有证据证明持续 running PCM 是合法、可接受的设备工作条件 | 后台播放长期占资源，功耗与外部应用独占受影响，PA 退出仍需恢复。 |
| 功放静音时序或硬件消爆音 | codec 端稳定而功放输出出现瞬态，或数据手册明确要求电源/静音顺序 | 需确认型号、控制接口和测量节点，不能假定存在可用 GPIO。 |

mpv 0.34.1 的默认 gapless-audio=weak 可在兼容格式切换时复用 AO。暂停保留并 cork 播放流，停止、切到无音轨视频及进程退出可释放 AO。audio-stream-silence 会改变暂停及 seek 的输出行为，且无音轨时仍关闭 AO。 [mpv 0.34.1 选项](https://github.com/mpv-player/mpv/blob/v0.34.1/DOCS/man/options.rst) · [AO 管理](https://github.com/mpv-player/mpv/blob/v0.34.1/player/audio.c)

## 软件状态实验

独立 Jammy 实验使用真实 PA 15.99.1、mpv 0.34.1、libasound2 1.2.6.1 和三个 null sinks。创建前携带 module-suspend-on-idle.timeout=-1 的目标保持 IDLE，其他目标仍约五秒后 SUSPENDED。运行中晚改属性后播放停止仍按原登记值挂起，重新加载 idle 模块才读取该属性。显式管理员 suspend 仍然可用。mute 和 volume=0 的正常流保持 RUNNING。短暂停不挂起，长暂停保留同一 AO，恢复后继续使用该流。正常停止、自然结束及异常退出释放 AO 后发生正常 idle 挂起。

最终探针退出 0，19 项通过，67.29 秒。首次待机实测 5.008 秒，晚改属性后 5.036 秒，长暂停 5.051 秒，停止 5.016 秒，异常退出 5.003 秒，自然结束 4.982 秒。时间由状态轮询测得，采样周期为 50 ms。重新加载模块前后的局部属性对照及显式管理员 suspend 用作策略负对照。

该负值属性只在设备登记和模块加载时读取。部署一个属性更新命令还需要处理设备创建、profile 变化及 PA 重启。现有 oneshot default-sink 服务的一次成功也不能证明后续 PA 对象仍有效。此行为使单次更新属性加永久保持成功状态的方案缺少完整生效条件。

独立重建实验还确认了另一个恢复边界。mpv 播放 AV 文件时，PA 重启后视频时钟继续前进，原配置的 AO 和选中音轨会消失。PA 返回后同一播放保持无声，再次开播能够重新取得正确音轨和 PCM。初次开播没有任何 sink、随后 sink 出现时也如此。实验将这项观测与完整播放恢复分开记录，避免以推进的时钟证明声音已恢复。

在另一受控实验中加入 mpv 的 audio-fallback-to-null，PA 丢失后保留选中轨和媒体时钟，AO 临时为 null。PA 或 sink 返回后通过 ao-reload 在同一次播放中重新取得 pulse AO 和有效 PCM。该机制支持视频与分析继续工作，但恢复触发、输出设备身份、用户静音及原有蓝牙优先级仍由 Host 的播放合同决定。原始 AO 丢失的 baseline 探针继续保留，用于区分组件行为和 Host 恢复策略。实测 PCM RMS 约 2895，来自软件 null sink。 [mpv AO 重载](https://github.com/mpv-player/mpv/blob/v0.34.1/player/audio.c)

从维护工作树运行以下命令。探针自行进入私有 mount/network/PID namespace，退出时回收 PA、mpv 和临时媒体。日志在维护工作树 tmp/maintenance-1108-round2/f01/，通过 LIGHT_BELT_PROBE_PYTHON 可指定兼容的 Linux Python。

~~~powershell
$repo = '/mnt/a/BaiduNetdiskDownload/LIGHT-BELT/.agent-worktrees/light-belt-maintenance-1108'
wsl.exe -d LightBelt-Audio-Jammy-20261129 -u root -- bash "$repo/tests/integration/maintenance-1108/run-idle-probe.sh" "$repo" 2>&1 | Tee-Object -FilePath tmp/maintenance-1108-round2/f01/idle-final.log
~~~

## 现场第一组只读采集

以部署用户 pi 在正常会话运行，先记录实际版本与声卡。以下输出可能包含设备标识，归档前按现场要求处理。

~~~bash
cd /home/pi/LIGHT-BELT
uname -a
cat /proc/device-tree/model
cat /proc/asound/cards
aplay -l
dpkg-query -W pulseaudio pulseaudio-utils libasound2 alsa-ucm-conf mpv
pactl info
pactl list short modules
pactl --format=json list cards
pactl --format=json list sinks
pactl --format=json list sink-inputs
find /sys/devices -name pmdown_time -type f -print -exec cat {} \; 2>/dev/null
~~~

从上述实际身份选定 RT5616 的 cardN、pcmMp 和完整 sink 名。每 100 ms 记录该 PCM 的 status，在另一终端记录 PA 事件。观察程序只读取状态。

~~~bash
pcm_status=/proc/asound/cardN/pcmMp/sub0/status
while true; do
    date --iso-8601=ns
    cat "$pcm_status"
    sleep 0.1
done
~~~

~~~bash
pactl subscribe | while IFS= read -r event; do
    printf '%s %s\n' "$(date --iso-8601=ns)" "$event"
    pactl list short sinks
done
~~~

通过原 APP/Host API 播放已知素材，在一次稳定设置下完成停止、自然结束、短暂停、超过五秒暂停、再播放。停止后至少观察十五秒。使用独立录音设备或合规电气测量同时记录扬声器瞬态。RT5616 本身的录音或 monitor 流可能改变空闲和 DAPM，需确认观察方式没有阻止被测事件。支持 ASoC tracing 的目标可增加实际存在的 DAPM 事件记录，并保留启用前状态。

| 观测 | 技术决策 |
| --- | --- |
| 声音在 PA sink 挂起前出现 | 检查 AO 收尾、素材边界、功放独立动作及其他触发，idle timeout 缺少因果证据。 |
| sink 挂起和 PCM 关闭后，经过实际 pmdown_time 才出现 | 优先对照 DAPM 关电、RT5616 depop 与功放输入瞬态。 |
| PA 挂起瞬间出现，局部禁止后消失 | 继续执行局部 A/B/A 与功耗及恢复验收。 |
| codec 输出平稳，功放输出存在瞬态 | 核对功放 standby/mute、接地、输入偏置与电源顺序。 |
| PA 和 PCM 未变化仍有声音 | 查下游电气、功放信号检测及独立系统变化。 |

## 现场局部 A/B/A 和回滚

只有第一组稳定复现后，才在无其他播放的维护窗口临时改变局部 idle 属性。记录原模块 ID、完整参数、目标 sink 属性及用户音量/静音。Jammy pactl 没有 set-sink-properties 命令，可在用户 PA 会话用 pacmd update-sink-proplist。重新加载 idle 模块会解除当前由它施加的 idle suspend，随后按当前各设备属性重新登记。

~~~bash
sink='完整的已核实RT5616-sink名'
pacmd update-sink-proplist "$sink" module-suspend-on-idle.timeout=-1
pactl list short modules
# 使用已记录的唯一 idle 模块 ID 和原参数，仅在这一维护窗口执行。
pactl unload-module 已记录的模块ID
pactl load-module module-suspend-on-idle 原参数
~~~

重复原触发过程，独立确认目标 sink 保持 IDLE、PCM 未关闭及瞬态变化。随后恢复原 PA 运行配置。临时属性会随 PA 对象销毁而失效，重启用户 PA、恢复既有 default-sink 服务并重启 Host 可回到部署配置，再做同条件复现。重启本身也属于需要记录声音的操作。

~~~bash
systemctl --user restart pulseaudio.service
systemctl --user restart light-belt-audio-default-sink.service
systemctl --user restart light-belt-host.service
pactl list short modules
pactl --format=json list sinks
~~~

若局部禁 idle 后仍有爆音，应撤销此候选并继续跟踪已观测的 DAPM 或功放事件。若 A/B/A 支持局部策略，还需测待机功耗和温升，并覆盖首次从未播放、长待机、Host/PA 重启、RT5616 延迟出现、设备重建、外部应用、原蓝牙优先级及系统挂起恢复。只有这些生效和资源条件成立后，才将局部策略纳入默认部署。
