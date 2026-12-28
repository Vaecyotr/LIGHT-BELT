"""Independent role motion through Content, target rendering and DDP encoding."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from light_engine.config import Config
from light_engine import managed
from light_engine.mapping import Layout, PhysicalMapping
from light_engine.models import AudioInputFrame
from light_engine.outputs.ddp_output import DdpOutput
from light_engine.outputs.transform import OutputTransform


@pytest.fixture
def independent(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(managed, "time", SimpleNamespace(perf_counter=lambda: now[0], monotonic=lambda: now[0],
                                                         monotonic_ns=lambda: round(now[0] * 1e9)))
    config = Config(Path("config/profiles/rk3588-host-service.yaml").resolve())
    audio = SimpleNamespace(poll=lambda _at, **_options: AudioInputFrame())

    def start(command):
        content = managed.Content(config, command, Layout.from_config(config))

        def render(at, override=None):
            now[0] = at
            return content.render(audio, override or command)

        return content, render

    return start


def _strip(frame, strip_id="strip_12"):
    return next(strip.pixels for strip in frame.strips if strip.strip_id == strip_id)


def test_direct_music_effect_motion_advances_for_180_frames_without_media(independent):
    content, render = independent({"role": "music", "target": {"kind": "none"}})
    content.renderer.set_effect("single_dot")
    frames = [_strip(render(index / 30)) for index in range(180)]
    positions = [max(range(len(strip)), key=strip.__getitem__) for strip in frames]
    assert positions == [(index // 6) % len(frames[0]) for index in range(180)]


def test_inactive_digital_pixels_stay_exact_black_in_logical_rgb_and_ddp(independent):
    content, render = independent({"role": "music", "target": {"kind": "none"}})
    content.renderer.set_effect("single_dot")
    frame = render(0.0)
    assert _strip(frame)[0] != (0.0, 0.0, 0.0)
    layout = content.renderer._layout
    route = next(r for r in layout.digital_outputs if r.strip_id == "strip_12")
    count = next(strip.pixel_count for strip in layout.strips if strip.id == route.strip_id)
    assert _strip(frame)[1:] == [(0.0, 0.0, 0.0)] * (count - 1)
    mapping = PhysicalMapping(content.renderer._layout)
    physical = mapping.map(OutputTransform(global_brightness=.65, gamma=1.3).apply_to_frame(frame))
    ddp = DdpOutput(mode="memory")
    ddp.open()
    ddp.set_destinations({route.node_id: "127.0.0.1"})
    ddp.send_frame(physical)
    (packet, _), = ddp.get_sent_datagrams()
    payload = packet[10:]
    if route.direction == "reverse":
        payload = payload[-3:] + payload[:-3]
    assert payload[:3] != bytes(3)
    assert payload[3:] == bytes((count - 1) * 3)


def test_manual_speed_color_and_source_updates_keep_motion_instead_of_restarting(independent):
    entry = {"target_id": "strip_12", "effect_type": "single_dot", "speed": 1,
             "color": [1, 0, 0], "effect_params": {"speed": 10}}
    command = {"role": "manual", "target": {"kind": "none"}, "targets": [entry]}
    _, render = independent(command)

    def at(time_s, index, color, override=None):
        colors = _strip(render(time_s, override))
        assert colors[index] == color
        assert sum(pixel != (0, 0, 0) for pixel in colors) == 1

    at(0.0, 0, (1, 0, 0))
    at(0.2, 2, (1, 0, 0))
    faster = dict(command, targets=[dict(entry, speed=2, color=[0, 0, 1])],
                  target={"kind": "phone_pcm"})
    at(0.2, 2, (0, 0, 1), faster)
    at(0.3, 4, (0, 0, 1), faster)
    stopped = dict(faster, targets=[dict(faster["targets"][0], speed=0)])
    at(0.3, 4, (0, 0, 1), stopped)
    at(1.3, 4, (0, 0, 1), stopped)
    at(1.4, 4, (0, 0, 1), faster)
    at(1.5, 6, (0, 0, 1), faster)


def test_manual_local_and_common_rate_take_effect_after_the_application_time(independent):
    entry = {"target_id": "strip_12", "effect_type": "single_dot", "speed": 1,
             "color": [1, 0, 0], "effect_params": {"speed": 5}}
    command = {"role": "manual", "target": {"kind": "none"}, "targets": [entry]}
    _, render = independent(command)
    render(0)
    render(.2)
    faster = dict(command, targets=[dict(entry, speed=2, effect_params={"speed": 10})])
    for at, expected in ((.4, 2), (.4, 2), (.5, 4), (.6, 6)):
        pixels = _strip(render(at, faster))
        assert [index for index, pixel in enumerate(pixels) if any(pixel)] == [expected]


@pytest.mark.parametrize(("effect_id", "parameter", "old", "new", "settings"), [
    ("theater_phase", "speed", 1, 2, {}),
    ("flowing_bands", "steps_per_second", 1, 2, {}),
    ("comet", "speed", 5, 10, {"count": 2, "trajectory": "wrap"}),
    ("color_wave", "hue_cycle_rate", .1, .3, {}),
    ("color_wipe", "speed", 5, 10, {}),
    ("breath", "period", 4, 2, {}),
    ("calm", "period", 12, 4, {}),
    ("step_pulse", "period", 4, 2, {}),
    ("coherent_noise_field", "drift_rate", .25, 2, {}),
])
def test_manual_rate_update_keeps_the_current_output_at_application(
    independent, effect_id, parameter, old, new, settings,
):
    entry = {"target_id": "strip_12", "effect_type": effect_id, "color": [1, .4, .2],
             "effect_params": dict(settings, **{parameter: old})}
    command = {"role": "manual", "target": {"kind": "none"}, "targets": [entry]}
    _, render = independent(command)
    render(0)
    before = _strip(render(1.0))
    assert any(any(rgb) for rgb in before)
    updated = dict(command, targets=[dict(entry, effect_params=dict(settings, **{parameter: new}))])
    assert _strip(render(1.0, updated)) == before
    assert _strip(render(1.0, updated)) == before


def test_flowing_bands_relay_keeps_fixed_gaps_and_wraps_across_actual_strip_lengths(independent):
    targets = ("strip_21", "strip_32", "strip_44", "strip_12")
    entries = [{"target_id": strip, "effect_type": "flowing_bands", "color": [1, 0, 0],
                "effect_params": {"band_width_px": 3, "gap_width_px": 2, "steps_per_second": 4,
                                  "base_gain": .03, "highlight_gain": .7, "direction": "forward"}}
               for strip in targets]
    entries[1]["effect_params"]["direction"] = "reverse"
    content, render = independent({"role": "manual", "target": {"kind": "none"}, "targets": entries})
    lengths = {s.id: s.pixel_count for s in content.renderer._layout.strips if s.id in targets}
    assert lengths.keys() == set(targets)
    for step in range(1, (max(lengths.values()) + 4) // 5 + 2):
        if step == 1:
            render(0.0)
        frame = render(step / 4)
        for strip, size in lengths.items():
            band_count = (size + 4) // 5
            high = (step - 1) % band_count
            if strip == "strip_32":
                high = band_count - 1 - high
            expected = [(0.0, 0.0, 0.0) if i % 5 >= 3 else (.7 if i // 5 == high else .03, 0.0, 0.0)
                        for i in range(size)]
            assert _strip(frame, strip) == expected


def test_independent_theater_phase_drives_each_of_the_three_masks(independent):
    content, render = independent({"role": "music", "target": {"kind": "none"}})
    content.renderer.set_effect("theater_phase")
    for phase in range(3):
        output = _strip(render(.4 * phase))
        assert [i for i, pixel in enumerate(output) if any(pixel)] == list(range(phase, len(output), 3))


def test_cli_engine_independent_single_dot_advances_through_real_run_entry(monkeypatch):
    from light_engine.engine import Engine
    from light_engine.outputs import NullOutput

    config = Config(Path("config/profiles/rk3588-host-service.yaml").resolve())
    engine = Engine(config)
    engine.set_effect("single_dot")
    output = NullOutput()
    output.open()
    frames = []
    output.send_frame = frames.append
    engine._outputs = {"memory": output}
    monkeypatch.setattr("light_engine.engine.time.sleep", lambda _seconds: None)
    engine.run(max_frames=180)
    pixels = [next(o.pixels for node in frame.digital_frames for o in node.outputs if o.strip_id == "strip_12")
              for frame in frames if not frame.metadata.get("SAFE_STATE")]
    positions = [max(range(len(strip)), key=strip.__getitem__) for strip in pixels]
    assert len(positions) == 180
    route = next(r for r in engine._layout.digital_outputs if r.strip_id == "strip_12")
    expected = [((index + 1) // 6) % len(pixels[0]) for index in range(180)]
    if route.direction == "reverse":
        expected = [len(pixels[0]) - 1 - i for i in expected]
    assert positions == expected


def test_managed_heat_fire_seek_simulates_only_observed_interval(monkeypatch):
    from light_engine.effects.heat_fire import HeatFireEffect
    from light_engine.media.mpv_adapter import MpvState
    from light_engine.show.loader import TargetCatalog, validate_show_data

    config = Config(Path("config/profiles/rk3588-host-service.yaml").resolve())
    layout = Layout.from_config(config)
    definition = validate_show_data({"schema_version": 2, "show": {"id": "fire", "duration": 3900, "cues": [{
        "id": "fire", "start": 0, "end": 3900, "target": {"type": "digital_strip", "id": "strip_12"},
        "effect": {"mode": "fixed", "id": "heat_fire"},
    }]}}, TargetCatalog.from_layout(layout))
    command = {"role": "show", "target": {"kind": "none"}, "video_generation": 1, "seek_generation": 1,
               "show": {"media_path": "unused.wav", "show_yaml": "unused"}}
    observation = SimpleNamespace(snapshot=lambda: SimpleNamespace(
        timeline=(1, 1), state=MpvState(3600.0, True, False, 1)))
    original_step = HeatFireEffect._step
    ticks = []

    def counted(*args):
        ticks.append(1)
        assert len(ticks) <= 2, "seek synchronously replayed more than one 30 Hz frame"
        return original_step(*args)

    monkeypatch.setattr(HeatFireEffect, "_step", staticmethod(counted))
    content = managed.Content(config, command, layout, definition=definition, media_observer=observation)
    frame = content.render(SimpleNamespace(poll=lambda *_args, **_opts: AudioInputFrame()), command)
    assert frame.timestamp == 3600.0
    assert len(_strip(frame)) == next(s.pixel_count for s in layout.strips if s.id == "strip_12")
    assert len(ticks) == 2


def test_manual_heat_fire_retains_heat_when_speed_is_set_to_zero(independent):
    entry = {"target_id": "strip_12", "effect_type": "heat_fire", "speed": 1,
             "color": [1, 0, 0], "effect_params": {"cooling_per_second": 0, "diffusion": 0,
                                                     "spark_rate": 60, "spark_strength": 1, "spark_zone_px": 1}}
    command = {"role": "manual", "target": {"kind": "none"}, "targets": [entry]}
    _, render = independent(command)
    render(0)
    lit = _strip(render(1/30))
    assert lit[0] == (1, 0, 0)
    paused = dict(command, targets=[dict(entry, speed=0)])
    assert _strip(render(2/30, paused)) == lit
    assert _strip(render(.2, paused)) == lit
