"""Independent regressions for audio event lifetime and captured Show colors."""

from pathlib import Path
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from light_engine.config import Config
from light_engine.effects.onset_ripple import OnsetRippleEffect
from light_engine.managed import Content
from light_engine.mapping import Layout, PhysicalMapping
from light_engine.media.mpv_adapter import MpvState
from light_engine.media.video_worker import VideoSample
from light_engine.models import AudioFeatures, AudioInputFrame, AudioObservation, EffectContext, VideoFeatures
from light_engine.motion import CueMotionClock
from light_engine.outputs.ddp_output import DdpOutput
from light_engine.outputs.transform import OutputTransform
from light_engine.show.compositor import ShowRuntime, black_base_frame
from light_engine.show.loader import TargetCatalog, validate_show_data


def test_ripple_consumes_independent_events_and_does_not_rearm_on_epoch_level():
    effect = OnsetRippleEffect(seed=0)
    strips = ({"id": "line", "pixel_count": 75},)
    events = [(1, 1, "a"), (1, 1, "a"), (1, 2, "b"), (2, 1, None), (2, 2, None), (2, 3, "c")]
    born = []
    for index, (epoch, seq, event_id) in enumerate(events):
        at = index / 30
        # The rendered amplitude is constant and cannot by itself explain any birth.
        audio = AudioFeatures(at, rms=0.9, onset=0.9, peak=event_id is not None, silence=False)
        observation = AudioObservation(audio, source_kind="file", source_epoch=epoch, sample_seq=seq,
                                       media_time_s=0.0 if index == 1 else at,
                                       beat_event=event_id is not None, event_id=event_id)
        batch = (observation,) if event_id else ()
        effect.process(EffectContext(at, 1 / 30, audio_features=audio,
                                     audio_input=AudioInputFrame(observation, audio, events=batch),
                                     mode_parameters={"cue_local_time": at, "strip_defs": strips}))
        born.append(len(effect._waves))
    assert born == [1, 1, 2, 2, 2, 3]


def test_late_event_uses_motion_at_observation_even_across_a_speed_change():
    clock = CueMotionClock()
    effect = OnsetRippleEffect(seed=0)
    audio = AudioFeatures(0.1, rms=1.0, peak=True, silence=False)
    event = AudioObservation(audio, source_kind="file", source_epoch=1, sample_seq=1,
                             media_time_s=0.1, beat_event=True, event_id="late")
    params = {"strip_defs": ({"id": "line", "pixel_count": 75},), "wave_speed_pps": 20,
              "wave_width_px": 1.5}
    effect.process(EffectContext(0, 0, motion=clock.advance(0, 1), mode_parameters=params))
    effect.process(EffectContext(.15, .15, motion=clock.advance(.15, 1),
                                 mode_parameters=dict(params, cue_local_time=.15)))
    frame = effect.process(EffectContext(.2, .05, motion=clock.advance(.2, 2),
                                         mode_parameters=dict(params, cue_local_time=.2),
                                         audio_input=AudioInputFrame(event, audio, events=(event,))))
    wave, = effect._waves
    assert wave.born_motion == pytest.approx(.1)
    assert (clock.current.motion_time - wave.born_motion) * 20 == pytest.approx(3.0)
    assert max(range(75), key=frame.strips[0].pixels.__getitem__) in {2, 3}


def test_dense_wrap_waves_survive_the_old_sixteen_limit_and_expire_in_silence():
    effect = OnsetRippleEffect(seed=0)
    clock = CueMotionClock()
    targets = tuple({"id": str(size), "pixel_count": size} for size in (10, 19, 35, 75))
    for index in range(21):
        at = index / 10
        audio = AudioFeatures(at, rms=.9, peak=True, silence=False)
        event = AudioObservation(audio, source_kind="file", source_epoch=1, sample_seq=index + 1,
                                 media_time_s=at, beat_event=True, event_id=f"burst-{index}")
        frame = effect.process(EffectContext(at, .1, motion=clock.advance(at, 0.0),
            mode_parameters={"cue_local_time": at, "strip_defs": targets, "wrap": True},
            audio_input=AudioInputFrame(event, audio, events=(event,))))
    assert len(effect._waves) == 21
    assert all(any(frame.pixels[0]) for frame in frame.strips)
    for at, remaining in [(2.1, 21), (14.1, 0)]:
        effect.process(EffectContext(at, .1, motion=clock.advance(at, 0.0),
            mode_parameters={"cue_local_time": at, "strip_defs": targets, "wrap": True},
            audio_input=AudioInputFrame()))
        assert len(effect._waves) == remaining


def test_show_effects_share_events_and_continuous_peak_projection():
    layout = Layout.from_config(Config(Path("config/profiles/rk3588-host-service.yaml").resolve()))
    cues = [
        {"id": strip, "start": 0, "end": 2, "target": {"type": "digital_strip", "id": strip},
         "effect": {"mode": "fixed", "id": "onset_ripple"}}
        for strip in ("strip_12", "strip_22")
    ]
    cues.append({"id": "motion", "start": 0, "end": 2, "target": {"type": "digital_strip", "id": "strip_21"},
                 "effect": {"mode": "fixed", "id": "chase", "params": {"speed": 5, "beat_boost": 2.0}}})
    show = validate_show_data({"schema_version": 2, "show": {"id": "shared", "duration": 2, "cues": cues}},
                              TargetCatalog.from_layout(layout))
    runtime = ShowRuntime.from_layout(show, layout)
    control = ShowRuntime.from_layout(show, layout)
    peak = AudioFeatures(.09, rms=.8, peak=True, silence=False)
    events = tuple(AudioObservation(peak, source_kind="file", source_epoch=1, sample_seq=seq,
                                    media_time_s=at, beat_event=True, event_id=str(seq))
                   for seq, at in ((1, .05), (2, .09)))
    frame_audio = AudioInputFrame(events[-1], peak, events=events, windows=events)

    def render(show_runtime, at, audio_input):
        base = black_base_frame(timestamp=at, sequence=0, analog_zones=layout.zones,
                                digital_strips=layout.strips)
        return show_runtime.render(EffectContext(at, .1, audio_features=audio_input.features,
                                                 audio_input=audio_input), base)

    for instance in (runtime, control):
        render(instance, 0, AudioInputFrame())
    fr = render(runtime, .1, frame_audio)
    baseline = render(control, .1, AudioInputFrame())
    chase = lambda frame: next(strip.pixels for strip in frame.strips if strip.strip_id == "strip_21")
    assert chase(fr) != chase(baseline)
    for at in (.1, .2, .3):
        render(runtime, at, frame_audio)
        waves = [job.effect._waves for job in runtime.jobs if job.effect.name == "onset_ripple"]
        assert [[wave.event_id for wave in strip_waves] for strip_waves in waves] == [["1", "2"], ["1", "2"]]


def _history_scene(color_source):
    config = Config(Path("config/profiles/rk3588-host-service.yaml").resolve())
    layout = Layout.from_config(config)
    show = validate_show_data({"schema_version": 2, "show": {
        "id": "history", "duration": 8, "cues": [{
            "id": "history", "start": 0, "end": 8,
            "target": {"type": "digital_strip", "id": "strip_12"},
            "effect": {"mode": "fixed", "id": "history_stream", "params": {"steps_per_second": 10}},
            "color_source": color_source,
        }],
    }}, TargetCatalog.from_layout(layout))
    runtime = ShowRuntime.from_layout(show, layout)

    def render(at, color=None, refresh=False):
        video = VideoFeatures(at, average_rgb=color, dominant_rgb=color) if color is not None else None
        frame = runtime.render(EffectContext(at, 0.1, video_features=video),
                               black_base_frame(timestamp=at, sequence=0, analog_zones=layout.zones,
                                                digital_strips=layout.strips), refresh_video=refresh)
        return next(strip.pixels for strip in frame.strips if strip.strip_id == "strip_12")

    return render


_RED = (1.0, 0.0, 0.0)
_YELLOW = (1.0, 1.0, 0.0)
_BLUE = (0.0, 0.0, 1.0)
_GREEN = (0.0, 1.0, 0.0)
_BLACK = (0.0, 0.0, 0.0)


def test_real_show_preserves_previously_captured_rgb_during_playback_and_refresh():
    render = _history_scene({"type": "video_average", "fallback": [0, 0, 0]})
    for index, color in enumerate((_RED, _YELLOW, _BLUE, _GREEN)):
        output = render(index / 10, color)
    assert output[:4] == [_GREEN, _BLUE, _YELLOW, _RED]
    assert render(0.3, _RED, refresh=True) == output


def test_live_gap_is_unknown_but_the_author_timeline_is_evaluated_at_each_due_step():
    render = _history_scene({"type": "video_average", "fallback": [0, 0, 0]})
    render(0.0, _RED)
    render(0.1, _YELLOW)
    output = render(2.0, _BLUE)
    assert output[:4] == [_BLUE, _BLACK, _BLACK, _BLACK]
    assert output[19:21] == [_YELLOW, _RED]

    render = _history_scene({"type": "timeline", "interpolation": "rgb_linear", "keyframes": [
        {"time": 0, "color": [1, 0, 0]}, {"time": 2, "color": [0, 0, 1]},
    ]})
    render(0.0)
    output = render(2.0)
    assert output[0] == _BLUE
    assert output[10] == (0.5, 0.0, 0.5)
    assert output[20] == _RED


def test_managed_paused_video_refresh_keeps_motion_waves_and_history_in_final_ddp():
    config = Config(Path("config/profiles/rk3588-host-service.yaml").resolve())
    layout = Layout.from_config(config)
    cue_data = [
        ("history", "strip_12", "history_stream", {"steps_per_second": 10}),
        ("ripple", "strip_22", "onset_ripple", {"wave_speed_pps": 20}),
        ("motion", "strip_21", "single_dot", {"speed": 10}),
        ("live_color", "strip_43", "static", {"color": [1, 1, 1]}),
    ]
    cues = []
    for name, strip, effect, params in cue_data:
        cue = {"id": name, "start": 0, "end": 4, "target": {"type": "digital_strip", "id": strip},
               "effect": {"mode": "fixed", "id": effect, "params": params}}
        if name in {"history", "live_color"}:
            cue["color_source"] = {"type": "video_average", "fallback": [0, 0, 0]}
        cues.append(cue)
    definition = validate_show_data({"schema_version": 2, "show": {"id": "pause", "duration": 4,
                                                                  "cues": cues}},
                                    TargetCatalog.from_layout(layout))
    command = {"role": "show", "target": {"kind": "none"}, "seek_generation": 0, "video_generation": 1,
               "show": {"show_yaml": "unused", "media_path": "fixture.mp4"}}
    position, paused, track = 0.0, False, 1
    jobs = []

    def submit(_path, _identity, at, **_options):
        future = Future()
        jobs.append((at, future))
        return future

    def complete(color):
        at, future = jobs[-1]
        future.set_result(VideoSample(at, VideoFeatures(at, color, color), False, at))

    observer = SimpleNamespace(snapshot=lambda: SimpleNamespace(
        timeline=(1, 0), state=MpvState(position, paused, False, position), video_stream_index=track,
    ))
    content = Content(config, command, layout, definition=definition,
                      video_worker=SimpleNamespace(submit_frame=submit, retire=lambda _: None),
                      media_observer=observer)
    features = AudioFeatures(0.1, rms=0.9, peak=True, onset=0.6, silence=False)
    source_event = AudioObservation(features, source_kind="file", source_epoch=1, sample_seq=1,
                                    media_time_s=0.1, beat_event=True, event_id="a")
    delivery = AudioInputFrame()
    source = SimpleNamespace(poll=lambda _at, **_options: delivery)
    content.render(source, command)
    delivery = AudioInputFrame(source_event, features, events=(source_event,))
    for position, color in [(0.1, _RED), (0.2, _YELLOW), (0.3, _BLUE)]:
        complete(color)
        frame = content.render(source, command)

    runtime = content.renderer._show_runtime
    wave_effect = next(job.effect for job in runtime.jobs if job.cue.id == "ripple")
    waves = tuple(wave_effect._waves)
    assert len(waves) == 1 and waves[0].event_id == "a"
    assert wave_effect._last_time == 0.3

    def rgb(frame, strip):
        return next(item.pixels for item in frame.strips if item.strip_id == strip)

    stable = {sid: rgb(frame, sid) for sid in ("strip_12", "strip_21", "strip_22")}
    assert stable["strip_12"][:3] == [_BLUE, _YELLOW, _RED]

    paused = True
    complete(_GREEN)
    refreshed = content.render(source, command)
    assert rgb(refreshed, "strip_43")[0] == _GREEN
    track = 2
    content.render(source, command)
    complete(_RED)
    refreshed = content.render(source, command)
    assert rgb(refreshed, "strip_43")[0] == _RED
    assert {sid: rgb(refreshed, sid) for sid in stable} == stable
    assert tuple(wave_effect._waves) == waves and wave_effect._last_time == 0.3

    mapping = PhysicalMapping(layout)
    physical = mapping.map(OutputTransform(global_brightness=.65, gamma=1.3).apply_to_frame(refreshed))
    ddp = DdpOutput(mode="memory")
    ddp.open()
    ddp.set_destinations({7: "127.0.0.7", 4: "127.0.0.4"})
    ddp.send_frame(physical)
    payloads = {address[0]: packet[10:] for packet, address in ddp.get_sent_datagrams()}
    level = round(.65 ** 1.3 * 255)
    assert payloads["127.0.0.7"] == bytes((level, 0, 0)) * 35
    assert payloads["127.0.0.4"][:9] == bytes((0, 0, level, level, level, 0, level, 0, 0))

    paused, position = False, 0.4
    after = content.render(source, command)
    assert rgb(after, "strip_21") != stable["strip_21"]
    assert wave_effect._last_time == 0.4 and len(wave_effect._waves) == 1
