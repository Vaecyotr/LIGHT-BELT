# LIGHT-BELT 原始 8～54 项需求与交付跟踪

本表保留《微压氧舱光声电联动及体征数据云控系统实施方案功能明细》第 8～54 项的名称和原文。
第 1～7 项场景与第 55～62 项体征、云端功能不在本表范围内。
下列链接定位软件能力和测试入口。整机交付仍需按[现场验收指南](docs/current/rk3588-unified-acceptance.md)取得实际证据。

## 交付边界

- 仅 **9、13、14、53** 要求终端用户操作。其他项目通过管理员配置、节目编排、后台服务或自动行为交付。第 15 项仍须提供系统预设色板，第 51、52 项仍须本地显示与联动。
- 网页 Kiosk 已退役。外部 APP 的实际操作与反馈需使用交付版本验证。[Host 控制](docs/reference/host-control-api.md)保留蓝牙管理、扬声器仲裁、音频分析来源切换和灯光意图。[APP V1](docs/reference/host-api-v1.md) 在受控局域网允许匿名业务 REST，WebSocket 使用一次性 ticket。保留旧客户端的配对与刷新兼容，TLS 以部署配置为准。
- 逐场景确认正式媒体、音轨、使用权和播放模式。跳转后按目标时间重新跟随，不保证重建从头播放的全部状态或过去的实时输入。
- 起播误差、运行偏差和跨节点刷新差分别量测。质量判据须结合批准的片源、标注拍点、采样窗口、测点及设备条件。不能用一帧时长代替已批准的同步要求。
- 现有用户确认只覆盖 [strip_31 单带内部时钟节目](config/acceptance/single-strip-live-showcase-v1/README.md) 的 60 秒演示。其余实机结果 **NOT HARDWARE VERIFIED**。

## 47 项逐条交付

### 8. 自定义视频添加

- **原始需求** 可以从预置内容之外添加自定义视频作为舱内播放内容。
- **交付与待验** 管理员向 assets/ 投放节目目录，Host 可发现仅含媒体的节目。核验交付素材的解码、时长和重新查询结果。
- **代码与测试证据** [实现](host_services/shows_loader.py) · [验证用例](tests/test_host_shows_loader.py)。

### 9. 场景一键启动

- **原始需求** 用户选择场景后，可通过一次操作启动对应的视频、音频和灯光编排。
- **交付与待验** Host 提供节目启动入口。用正式 APP 验证一次选择后的实际起播、协同灯光和失败提示。
- **代码与测试证据** [实现](host_services/engine_adapter.py) · [验证用例](tests/test_host_playback_contracts.py)。

### 10. 声画灯同步播放

- **原始需求** 以统一场景时间轴同步驱动视频、音频和灯光，保持同一段落同时开始和推进。
- **交付与待验** mpv 媒体时间驱动 Show。分别测初播、暂停恢复及跳转后的声画灯偏差。
- **代码与测试证据** [实现](light_engine/clock.py) · [验证用例](tests/test_host_playback_contracts.py)。

### 11. 场景程序存储

- **原始需求** 在本地保存预置场景的时间轴、播放内容和控制参数，供后续直接调用。
- **交付与待验** 本地 Show 与媒体可按目录及清单关联。核验重启后重载和场景写入失败时原有数据保持。
- **代码与测试证据** [实现](light_engine/show/loader.py) · [验证用例](tests/test_host_shows_loader.py)。

### 12. 场景自动运行

- **原始需求** 按已保存的场景编排自动执行播放、切换和收尾，无需持续人工操作。
- **交付与待验** Show 推进段落和淡变，Host 处理自然结束。验证完整节目自动收尾及故障时的安全输出。
- **代码与测试证据** [实现](host_services/engine_adapter.py) · [验证用例](tests/test_host_playback_contracts.py)。

### 13. 手动音量调节

- **原始需求** 允许用户独立调节当前播放音频的音量大小。
- **交付与待验** Host 可设置本地播放音量和静音。验证客户端操作、实际响度与播放器重建后的恢复，手机和系统总音量另行确认。
- **代码与测试证据** [实现](host_services/engine_adapter.py) · [验证用例](tests/test_host_playback_contracts.py)。

### 14. 氛围灯带亮度调节

- **原始需求** 允许用户对氛围灯带亮度进行 0%-100% 无级调节。
- **交付与待验** Host 提供亮度比例控制。待验 APP 的无级调节、零值、中间值和满量程的实际输出，以及关灯状态下调节不得复亮。
- **代码与测试证据** [亮度入口](host_services/routers/brightness.py) · [关灯和回读](tests/test_host_wled_brightness.py)。

### 15. RGB 颜色选择

- **原始需求** 从系统预设色板中选择并切换 WS2811 灯带颜色，最终颜色以现场校准效果为准。
- **交付与待验** 节目支持 RGB 和自定义色板。仍需交付命名预设、管理员选用方法并现场校色。
- **代码与测试证据** [实现](light_engine/show/color_source.py) · [验证用例](tests/test_phase39_color_source.py)。

### 16. 灯光动态律动频率调节

- **原始需求** 单独调节动态灯效的律动快慢。
- **交付与待验** 通过 Show 的速度倍率和效果专属参数设置快慢，按同一段落对照运动速率。
- **代码与测试证据** [实现](light_engine/show/compositor.py) · [验证用例](tests/test_show_common_effect_controls.py)。

### 17. 灯效强度调节

- **原始需求** 设置灯效变化幅度或音频响应强度。
- **交付与待验** Cue 强度和音频调制改变响应幅度。核验最终亮度仅经 OutputTransform 校正一次。
- **代码与测试证据** [实现](light_engine/outputs/transform.py) · [验证用例](tests/test_output_transform.py)。

### 18. 灯效方向调节

- **原始需求** 设置灯效正向、反向、从中间往两边，从两边往中间运行。
- **交付与待验** Show 可变换方向和空间原点。按实物验证正向、反向、中心向外和两端向内，避免重复反转物理映射。
- **代码与测试证据** [实现](light_engine/show/compositor.py) · [验证用例](tests/test_show_common_effect_controls.py)。

### 19. 灯效周期调节

- **原始需求** 设置呼吸、漂色或阶跃变化完成一次循环所需的时间。
- **交付与待验** 通过效果周期参数设置呼吸、漂色和阶跃的循环时间，按节目时间轴核对。
- **代码与测试证据** [实现](light_engine/effects/breath.py) · [验证用例](tests/test_effects.py)。

### 20. 星光密度调节

- **原始需求** 设置随机星光在单位时间内出现的疏密程度。
- **交付与待验** twinkle 的 density 按控制组数与时间产生星点。核对疏密与淡出，区分独立星空顶动作。
- **代码与测试证据** [实现](light_engine/effects/twinkle.py) · [验证用例](tests/test_effects.py)。

### 21. 尾迹长度调节

- **原始需求** 设置流星或移动亮点后方尾迹的空间长度。
- **交付与待验** comet 的 tail_length 控制尾迹范围。在不同长度灯带上核对边界。
- **代码与测试证据** [实现](light_engine/effects/comet.py) · [验证用例](tests/test_effects.py)。

### 22. 尾迹衰减调节

- **原始需求** 设置移动尾迹逐帧变暗和消失的速度。
- **交付与待验** comet 单发射器的传统 wrap 分支按推进帧乘 decay。值为 1 不保证消失，帧率也会影响衰减时间。多发射器的空间衰减另验。
- **代码与测试证据** [实现](light_engine/effects/comet.py) · [验证用例](tests/test_effects.py)。

### 23. 灯效目标区域选择

- **原始需求** 选择整舱、指定区域或指定连续路径作为灯效作用范围。
- **交付与待验** 通过目标集合和虚拟路径配置范围。核对成员、方向、接缝及未选区域。
- **代码与测试证据** [实现](light_engine/show/compositor.py) · [验证用例](tests/test_target_resolution.py)。

### 24. 多区域同步输出

- **原始需求** 多个灯光区域使用同一时间基准同步刷新，保证同一场景下协调一致。
- **交付与待验** 同一逻辑帧共享序列和媒体时间。先测两节点再扩至全部节点，记录实际刷新差与丢帧。
- **代码与测试证据** [实现](light_engine/engine/__init__.py) · [验证用例](tests/test_physical_mapping.py)。

### 25. 连续路径控制

- **原始需求** 可让灯效沿跨越多条灯带的连续逻辑路径平滑移动。
- **交付与待验** 虚拟路径支持跨带、反向和间隙。以单点运动核验实物拼接顺序。
- **代码与测试证据** [实现](light_engine/show/compositor.py) · [验证用例](tests/test_virtual_paths.py)。

### 26. 全域柔光输出

- **原始需求** 通过统一的亮度和色彩控制形成均匀柔和的舱内光环境，减少局部强光和暗区。
- **交付与待验** 已有统一色彩、亮度及分区控制。固定测点核验照度、均匀度、局部亮斑、暗区与低亮闪烁。
- **代码与测试证据** [实现](light_engine/outputs/transform.py) · [验证用例](tests/test_output_transform.py)。

### 27. 单色常亮

- **原始需求** 让目标区域持续显示指定的固定颜色和亮度。
- **交付与待验** static 输出指定颜色。核对选区稳定性和未选区域。
- **代码与测试证据** [实现](light_engine/effects/static.py) · [验证用例](tests/test_effects.py)。

### 28. 呼吸灯

- **原始需求** 让目标区域按设定周期在最低与最高亮度之间平滑明暗变化。
- **交付与待验** breath 按周期变化，核对两端亮度与低亮表现。
- **代码与测试证据** [实现](light_engine/effects/breath.py) · [验证用例](tests/test_effects.py)。

### 29. 彩色流动波

- **原始需求** 让连续彩色波纹沿灯带方向流动，并可调整流速和空间宽度。
- **交付与待验** color_wave 支持速度、归一化宽度、色相与波形，实测流速和空间宽度。
- **代码与测试证据** [实现](light_engine/effects/color_wave.py) · [验证用例](tests/test_effects.py)。

### 30. 追逐灯

- **原始需求** 让一个或多个亮块沿灯带移动，可设置宽度、间隔、方向和尾迹。
- **交付与待验** chase 支持亮块宽度、间隙、方向和尾迹，核验多亮块效果。
- **代码与测试证据** [实现](light_engine/effects/chase.py) · [验证用例](tests/test_effects.py)。

### 31. 流星拖尾

- **原始需求** 让高亮流星头沿灯带移动，并在后方形成逐渐衰减的彩色尾迹。
- **交付与待验** comet 产生亮头与渐暗尾迹，验证运动轨迹与空间衰减。
- **代码与测试证据** [实现](light_engine/effects/comet.py) · [验证用例](tests/test_effects.py)。

### 32. 全频音量脉冲

- **原始需求** 根据音频整体能量实时改变灯光亮度，形成随音量起伏的脉冲。
- **交付与待验** audio_pulse 使用整体音频能量。用固定输入测响应与延迟。audio_pulse 和 bass_pulse 的 attack/release 元数据标注为秒，但 AttackReleaseEnvelope 按系数乘时间步计算，值越大响应越快，直至饱和。修正单位时须核对既有节目。
- **代码与测试证据** [实现](light_engine/effects/audio_pulse.py) · [验证用例](tests/test_effects.py)。

### 33. 低频鼓点脉冲

- **原始需求** 根据低频和鼓点能量快速提升灯光亮度，突出音乐冲击节奏。
- **交付与待验** bass_pulse 响应低频能量。对照持续低频与鼓击，测抬升和释放。同第 32 项，包络系数的单位仍需核对。
- **代码与测试证据** [实现](light_engine/effects/bass_pulse.py) · [验证用例](tests/test_effects.py)。

### 34. 低中高频分区

- **原始需求** 将低频、中频和高频能量分别映射到指定灯光区域。
- **交付与待验** spectrum 支持分区映射。用纯音和混频分别验证 PCM 频带与 WLED 分箱。
- **代码与测试证据** [实现](light_engine/effects/spectrum.py) · [验证用例](tests/test_effects.py)。

### 35. 视频环境色

- **原始需求** 提取视频对应区域的主色并平滑输出到相应灯光区域。
- **交付与待验** video_ambient 支持区域颜色与边缘取样。需确认区域主色判据，区域均值和全画面主色均不能单独证明本项。
- **代码与测试证据** [实现](light_engine/effects/video_ambient.py) · [验证用例](tests/test_video_mapping.py)。

### 36. 音视频融合

- **原始需求** 使用视频决定基础色彩，并用音频能量、低频和高频细节调制灯光动态。
- **交付与待验** video_audio_fusion 组合画面与音频特征。核验获选音轨、各频段影响及同步。
- **代码与测试证据** [实现](light_engine/effects/video_audio_fusion.py) · [验证用例](tests/test_host_video_input.py)。

### 37. 平静漂色

- **原始需求** 以低饱和度和低亮度缓慢漂移色相，形成平稳柔和的环境光。
- **交付与待验** calm 支持低饱和度漂色，待实地核验柔和度和校色结果。
- **代码与测试证据** [实现](light_engine/effects/calm.py) · [验证用例](tests/test_effects.py)。

### 38. 逐步填充

- **原始需求** 从指定起点逐段点亮灯带，并保持已点亮区域直至完成填充。
- **交付与待验** color_wipe 支持逐段填充。核对起点、方向、完成保持及重置。
- **代码与测试证据** [实现](light_engine/effects/color_wipe.py) · [验证用例](tests/test_effects.py)。

### 39. 随机星光

- **原始需求** 在灯带有效位置随机生成星点，并按设定时间逐渐淡出。
- **交付与待验** twinkle 支持随机星点及 fade_time。验证出生位置、淡出及重新启动。
- **代码与测试证据** [实现](light_engine/effects/twinkle.py) · [验证用例](tests/test_effects.py)。

### 40. 自动轮播

- **原始需求** 按设定间隔自动循环播放选定的一组灯效。
- **交付与待验** demo 支持效果组和轮换间隔，验证选定组合及周期变更。
- **代码与测试证据** [实现](light_engine/effects/demo.py) · [验证用例](tests/test_effects.py)。

### 41. 两级阶跃脉冲

- **原始需求** 在两种精确颜色或亮度状态之间按周期直接切换。
- **交付与待验** step_pulse 在两级状态间切换。核验颜色、周期与占空比。
- **代码与测试证据** [实现](light_engine/effects/step_pulse.py) · [验证用例](tests/test_effects.py)。

### 42. 单点流动

- **原始需求** 让单个无尾迹亮点沿灯带逐点移动，可设置正向、反向或往返。
- **交付与待验** single_dot 支持正反及往返运动。核验有效点数、方向和接缝。
- **代码与测试证据** [实现](light_engine/effects/single_dot.py) · [验证用例](tests/test_effects.py)。

### 43. 剧院相位跑动

- **原始需求** 按三相间隔点亮灯带位置并推进相位，形成剧院式跑动效果。
- **交付与待验** theater_phase 按相位推进，核验三相间距及节奏。
- **代码与测试证据** [实现](light_engine/effects/theater_phase.py) · [验证用例](tests/test_effects.py)。

### 44. 画面色调识别

- **原始需求** 自动识别当前视频画面的整体主色调和明暗趋势。
- **交付与待验** 分析器提供整体主色和逐帧亮度。仍需用渐明、渐暗序列核对趋势判据，不预设新增字段。
- **代码与测试证据** [实现](light_engine/analysis/video.py) · [验证用例](tests/test_analysis.py)。

### 45. 画面区域颜色提取

- **原始需求** 分别提取视频不同区域的代表颜色，用于对应灯光分区。
- **交付与待验** 视频区域和边缘颜色可映射到逻辑灯带。核对屏幕对应区域、取向与实物。
- **代码与测试证据** [实现](light_engine/analysis/video.py) · [验证用例](tests/test_analysis.py)。

### 46. 音量能量识别

- **原始需求** 实时计算音频整体能量，为灯光亮度联动提供输入。
- **交付与待验** PCM 可计算相对 RMS，WLED 提供分析特征。采样时核实来源、增益、延迟与失源恢复，不将相对能量当作实测声压。
- **代码与测试证据** [实现](light_engine/analysis/audio.py) · [验证用例](tests/test_wled_audio_sync.py)。

### 47. 音乐节拍识别

- **原始需求** 识别音乐中的节拍触发点，为灯光瞬时变化提供输入。
- **交付与待验** 有节拍事件和受控样例。用标注音乐评估命中、误触、延迟和失源恢复。
- **代码与测试证据** [实现](light_engine/analysis/audio.py) · [验证用例](tests/test_analysis.py)。

### 48. 音频频段识别

- **原始需求** 分别分析低频、中频和高频能量，为频段联动提供输入。
- **交付与待验** 按固定输入和频段定义分别核对 PCM 与 WLED 来源，不能假设两者标度一致。
- **代码与测试证据** [实现](light_engine/analysis/audio.py) · [验证用例](tests/test_analysis.py)。

### 49. 视频联动调光

- **原始需求** 根据画面色彩和亮度实时调整对应灯光区域。
- **交付与待验** Show 的视频效果与色源可用画面驱动灯光。核对区域、实际亮度和响应，无专门编排的自动组合另属研发方向。
- **代码与测试证据** [实现](light_engine/effects/video_ambient.py) · [验证用例](tests/test_host_video_input.py)。

### 50. 音频联动调光

- **原始需求** 根据音量、节拍和频段能量实时调整灯光亮度、速度或强度。
- **交付与待验** 效果和 Show 音频调制可改变亮度、速度与强度。按同一真实输入追踪到映射像素。
- **代码与测试证据** [实现](light_engine/show/compositor.py) · [验证用例](tests/test_show_engine_audio_modulation.py)。

### 51. 舱内环境传感数据接入

- **原始需求** 接入本地舱内环境传感器给本地显示和联动逻辑
- **交付与待验** **未交付。** 待厂商确认传感器型号、报文、单位、周期和故障值。需逐点验证采集、新鲜度、重连、本地显示及联动。

### 52. 舱内控制接口接入

- **原始需求** 接入本地舱内控制给本地显示和联动逻辑
- **交付与待验** **未交付。** 待确认厂商协议、读写授权、命令确认、回读及互锁。需验证本地显示、手动优先、故障处置及批准的联动规则。

### 53. 手机联动声光电系统

- **原始需求** 用户手机可以连接到中控，通过舱内音响系统进行音乐播放和联动灯带。
- **交付与待验** Host 管理蓝牙连接、获选手机和扬声器路由。用同一首音乐分别核验实际发声、获选手机 PCM 或麦克风来源、灯光响应和切换延迟。
- **代码与测试证据** [蓝牙后端](host_services/bluez_backend.py) · [路由验证](tests/test_audio_routing.py)。

### 54. 远程OTA升级

- **原始需求** 支持中控系统远程升级维护。
- **交付与待验** 管理员可通过 Git/SSH 维护主机，自动更新默认关闭。待目标机验证真实快进更新、版本身份及故障回滚。固件升级、媒体分发和远程管理界面需另行批准。
- **代码与测试证据** [实现](scripts/maintenance/update.sh) · [验证用例](tests/test_host_update_health.py)。
