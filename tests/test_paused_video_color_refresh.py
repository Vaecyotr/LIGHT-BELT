from concurrent.futures import Future
from types import SimpleNamespace

from light_engine.config import Config
from light_engine.managed import Content
from light_engine.mapping import Layout
from light_engine.media.mpv_adapter import MpvState
from light_engine.media.video_worker import VideoSample
from light_engine.models import AudioInputFrame, VideoFeatures


def test_paused_render_refreshes_current_track_without_ticking_independent_cues(tmp_path):
    definition = tmp_path / "paused.yaml"
    definition.write_text("""schema_version: 2
show:
  id: paused
  duration: 4
  cues:
    - id: video
      start: 0
      end: 4
      target: {type: digital_strip, id: strip_12}
      effect: {mode: fixed, id: static, params: {color: [1, 1, 1]}}
      color_source: {type: video_average, fallback: [0, 0, 0]}
    - id: motion
      start: 0
      end: 4
      target: {type: digital_strip, id: strip_22}
      effect: {mode: fixed, id: chase}
""", encoding="utf-8")
    command = dict(role="show", target={"kind": "none"}, seek_generation=0, video_generation=1,
                   show={"show_yaml": str(definition), "media_path": "clip.mp4"})
    track = 1
    pending = []

    def submit(path, identity, position, **kwargs):
        job = Future()
        pending.append((job, position, kwargs))
        return job

    worker = SimpleNamespace(submit_frame=submit, retire=lambda _: None)
    observation = SimpleNamespace(snapshot=lambda: SimpleNamespace(
        timeline=(1, 0), state=MpvState(0, True, False, 1), video_stream_index=track))
    cfg = Config("config/profiles/rk3588-host-service.yaml")
    layout = Layout.from_config(cfg)
    content = Content(cfg, command, layout, definition=Content.prepare(cfg, command, layout),
                      video_worker=worker, media_observer=observation)
    audio = SimpleNamespace(poll=lambda _, **_options: AudioInputFrame())

    def pixels(frame, strip):
        return next(item.pixels for item in frame.strips if item.strip_id == strip)

    def complete(index, color):
        job, position, _ = pending[index]
        job.set_result(VideoSample(position, VideoFeatures(position, color, color), False, 1))

    first = content.render(audio, command)
    runtime = content.renderer._show_runtime
    complete(0, (1, 0, 0))
    red = content.render(audio, command)
    assert pixels(red, "strip_12")[0] == (1, 0, 0)
    assert pending[0][2]["stream_index"] == 1
    assert content.renderer._show_runtime is runtime
    assert red.timestamp == first.timestamp == 0
    assert pixels(red, "strip_22") == pixels(first, "strip_22")

    track = 0
    fallback = content.render(audio, command)
    assert pixels(fallback, "strip_12")[0] == (0, 0, 0)
    track = 1
    content.render(audio, command)
    complete(1, (0, 1, 0))
    assert pixels(content.render(audio, command), "strip_12")[0] == (0, 0, 0)
    complete(2, (0, 0, 1))
    blue = content.render(audio, command)
    assert pixels(blue, "strip_12")[0] == (0, 0, 1)
    assert pixels(blue, "strip_22") == pixels(first, "strip_22")

    track = None
    no_video = content.render(audio, command)
    assert pixels(no_video, "strip_12")[0] == (0, 0, 0)
    assert pixels(no_video, "strip_22") == pixels(first, "strip_22")
    assert len(pending) == 3


def test_video_requests_use_the_ten_hz_media_grid_without_cadence_drift(tmp_path):
    program = tmp_path / "cadence.yaml"
    program.write_text("""schema_version: 2
show:
  id: cadence
  duration: 3
  cues:
    - id: steady
      start: 0
      end: 3
      target: {type: digital_strip, id: strip_12}
      effect: {mode: fixed, id: static}
""", encoding="utf-8")
    command = dict(role="show", target={"kind": "none"}, video_generation=1, seek_generation=0,
                   show={"show_yaml": str(program), "media_path": "fixture.mp4"})
    profile = Config("config/profiles/rk3588-host-service.yaml")
    layout = Layout.from_config(profile)
    requests = []
    position = 0.0

    def submit(path, identity, position, **kwargs):
        requests.append(position)
        result = Future()
        result.set_result(VideoSample(position, None, False, position))
        return result

    observer = SimpleNamespace(snapshot=lambda: SimpleNamespace(
        timeline=(1, 0), state=MpvState(position, False, False, position), video_stream_index=0))
    content = Content(profile, command, layout, definition=Content.prepare(profile, command, layout),
                      video_worker=SimpleNamespace(submit_frame=submit, retire=lambda _: None),
                      media_observer=observer)
    for tick in range(60):
        # mpv IPC reports media positions rounded to six decimals.
        position = round(tick / 30, 6)
        content.render(SimpleNamespace(poll=lambda _, **_options: AudioInputFrame()), command)
    assert requests == [index / 10 for index in range(20)]
