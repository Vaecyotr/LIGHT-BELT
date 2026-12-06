import pytest





def test_zero_brightness_is_black_on_ddp_without_releasing_the_role(monkeypatch):
    import json
    from pathlib import Path
    from queue import Queue
    from threading import Thread

    from light_engine.config import Config
    from light_engine.analysis.audio_provider import AudioProvider
    from light_engine.engine import Engine
    from light_engine.managed import serve
    from light_engine.outputs import NullOutput
    from light_engine.models import AudioFeatures, AudioInputFrame

    commands, reports = Queue(), Queue()
    frames = []
    output = NullOutput()
    output.send_frame = frames.append

    def init_outputs(engine):
        engine._outputs = {"memory": output}
        output.open()

    monkeypatch.setattr(Engine, "init_outputs", init_outputs)
    monkeypatch.setattr(AudioProvider, "poll", lambda _self, at, **_options: AudioInputFrame(
        features=AudioFeatures(at, loudness=0.8, silence=False),
    ))
    profile = Config(Path("config/profiles/rk3588-host-service.yaml").resolve())
    thread = Thread(target=serve, args=(profile, iter(commands.get, None), reports.put))
    thread.start()
    spec = dict(
        role="music", role_on_video_end="none", show=None, targets=[],
        video_generation=1, seek_generation=0, target={"kind": "none"},
        mode="auto", mpv_socket="unused",
    )

    def lit(frame):
        return any(
            any(channel for channel in pixel)
            for node in frame.digital_frames for output in node.outputs for pixel in output.pixels
        )

    try:
        commands.put(json.dumps(dict(spec, n=1, brightness_zero=True)))
        dark = reports.get(timeout=5)
        assert dark["effective_role"] == "music"
        assert not lit(next(frame for frame in frames if frame.sequence == dark["frame_seq"]))
        assert not next(frame for frame in frames if frame.sequence == dark["frame_seq"]).metadata.get("SAFE_STATE")
        commands.put(json.dumps(dict(spec, n=2)))
        bright = reports.get(timeout=5)
        assert bright["effective_role"] == "music"
        assert lit(next(frame for frame in frames if frame.sequence == bright["frame_seq"]))
    finally:
        commands.put(None)
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert [frame.sequence for frame in frames] == list(range(1, len(frames) + 1))


def test_prepare_does_not_read_media_or_warm_video(monkeypatch):
    from pathlib import Path
    from light_engine.config import Config
    from light_engine.engine import RenderContext
    from light_engine.managed import Content
    monkeypatch.setattr(RenderContext, "load_video",
                        lambda *a, **kw: pytest.fail("definition preparation opened optional video"))
    monkeypatch.setattr(RenderContext, "_get_video_features",
                        lambda *a, **kw: pytest.fail("preparation decoded optional video"))
    config = Config(Path("config/profiles/rk3588-host-service.yaml").resolve())
    spec = {"role": "show", "target": {"kind": "none"}, "mpv_socket": "unused",
            "show": {"show_yaml": str(Path("assets/energy-wakeup/energy-wakeup.yaml").resolve()),
                     "media_path": "input.mp4"}}
    definition = Content.prepare(config, spec, RenderContext(config)._layout)
    assert definition.duration == 305


@pytest.mark.parametrize("failed", [1, 2, 3])
def test_unreachable_ddp_node_does_not_block_other_nodes_or_later_frames(failed):
    import errno
    from light_engine.mapping.physical import DigitalNodeFrame, PhysicalFrame
    from light_engine.outputs.ddp_output import DdpOutput

    class Socket:
        def sendto(self, packet, address):
            if address[0] == f"node-{failed}":
                raise OSError(errno.EHOSTUNREACH, "unreachable")
            return len(packet)

    output = DdpOutput(mode="production", socket=Socket())
    output.open()
    nodes = [
        DigitalNodeFrame(i, f"node-{i}", 4048, pixels=[(1.0, 0.0, 0.0)])
        for i in (1, 2, 3)
    ]
    try:
        for sequence in (10, 11):
            output.send_frame(PhysicalFrame(sequence, 1.0, digital_frames=nodes))
            assert output.health().healthy
            assert {
                i: (r["sequence"], r["submitted"])
                for i, r in output.last_node_submission.items()
            } == {i: (sequence, i != failed) for i in (1, 2, 3)}
    finally:
        output.close()


@pytest.mark.parametrize("failed", [1, 2, 3])
def test_partial_send_stops_normal_frame_and_attempts_every_safe_node(failed):
    from light_engine.mapping.physical import DigitalNodeFrame, PhysicalFrame
    from light_engine.outputs.ddp_output import DdpOutput
    from light_engine.outputs import OutputMode

    class Socket:
        def sendto(self, packet, address):
            if address[0] == f"node-{failed}":
                raise OSError("unreachable")
            return len(packet)

    output = DdpOutput(mode=OutputMode.PRODUCTION, socket=Socket())
    output.open()
    nodes = [
        DigitalNodeFrame(i, f"node-{i}", 4048, pixels=[(1.0, 0.0, 0.0)])
        for i in (1, 2, 3)
    ]
    try:
        with pytest.raises(OSError, match="unreachable"):
            output.send_frame(PhysicalFrame(10, 1.0, digital_frames=nodes))
        assert set(output.last_node_submission) == set(range(1, failed + 1))
        black = [
            DigitalNodeFrame(i, f"node-{i}", 4048, pixels=[(0.0, 0.0, 0.0)])
            for i in (1, 2, 3)
        ]
        output.send_frame(
            PhysicalFrame(11, 1.0, digital_frames=black, metadata={"SAFE_STATE": True})
        )
        assert {
            i: r["submitted"] for i, r in output.last_node_safe_submission.items()
        } == {i: i != failed for i in (1, 2, 3)}
    finally:
        output.close()












def test_failed_output_send_never_reports_candidate_as_applied(monkeypatch):
    import json
    from pathlib import Path
    from queue import Empty, Queue
    from threading import Thread
    import time

    from light_engine.config import Config
    from light_engine.engine import Engine
    from light_engine.managed import serve
    from light_engine.outputs import NullOutput

    commands, reports = Queue(), Queue()
    output = NullOutput()
    attempted = []

    def send_all(_outputs, frame):
        attempted.append(frame)
        raise OSError("injected DDP send failure")

    monkeypatch.setattr("light_engine.managed.send_all", send_all)
    monkeypatch.setattr(
        Engine,
        "init_outputs",
        lambda engine: (setattr(engine, "_outputs", {"memory": output}), output.open()),
    )

    def run():
        serve(
            Config(Path("config/profiles/rk3588-host-service.yaml").resolve()),
            iter(commands.get, None),
            reports.put,
        )

    errors = []

    def guarded_run():
        try:
            run()
        except Exception as exc:
            errors.append(exc)

    thread = Thread(target=guarded_run, daemon=True)
    thread.start()
    commands.put(
        json.dumps(
            {
                "n": 1,
                "role": "music",
                "role_on_video_end": "none",
                "video_generation": 1,
                "seek_generation": 0,
                "mode": "auto",
                "target": {"kind": "none"},
                "mpv_socket": "unused-output-failure-test",
            }
        )
    )
    try:
        deadline = time.monotonic() + 10
        events = []
        while time.monotonic() < deadline:
            try:
                event = reports.get(timeout=min(0.1, deadline - time.monotonic()))
            except Empty:
                if not thread.is_alive():
                    break
                continue
            events.append(event)
            if event.get("role_phase") == "fault":
                break
        assert events and events[-1].get("role_phase") == "fault", (events, errors)
        assert not any(event.get("role_phase") == "applied" for event in events)
        assert "injected DDP send failure" in events[-1].get("reason", "")
    finally:
        commands.put(None)
        thread.join(10)
    assert not thread.is_alive()
    assert errors and "injected DDP send failure" in str(errors[0])
    assert attempted






def test_repeated_movie_frame_does_not_claim_a_new_audio_epoch_was_rendered(tmp_path, monkeypatch):
    from pathlib import Path

    from light_engine.config import Config
    from light_engine.managed import Content
    from light_engine.mapping import Layout
    from light_engine.media.mpv_adapter import MpvState
    from light_engine.models import AudioFeatures, AudioInputFrame

    show = tmp_path / "source.yaml"
    show.write_text("""schema_version: 2
show:
  id: source
  duration: 2
  cues:
    - id: track
      start: 0
      end: 2
      target: {type: digital_strip, id: strip_32}
      effect: {mode: fixed, id: static}
      color_source:
        type: dominant_frequency_palette
        frequency_min_hz: 300
        frequency_max_hz: 1800
        palette: [[0, 0, 1], [1, 0, 0]]
        fallback: [0, 1, 0]
""", encoding="utf-8")
    profile = Config(Path("config/profiles/rk3588-host-service.yaml").resolve())
    command = {"role": "show", "mpv_socket": "unused", "target": {"kind": "phone_pcm"},
               "video_generation": 1, "seek_generation": 0,
               "show": {"show_yaml": str(show), "media_path": "soundtrack.flac"}}
    paused = False
    position = 1.0
    frequency = 300
    from types import SimpleNamespace
    def current_media():
        return SimpleNamespace(timeline=(1, 0), state=MpvState(position, paused, False,
                                                                    __import__("time").monotonic()))

    class Audio:
        def poll(self, position, **_options):
            return AudioInputFrame(features=AudioFeatures(timestamp=position, dominant_frequency=frequency))

    def pixel(frame):
        return next(strip.pixels[0] for strip in frame.strips if strip.strip_id == "strip_32")

    layout = Layout.from_config(profile)
    content = Content(profile, command, layout, definition=Content.prepare(profile, command, layout))
    content.media_observer = SimpleNamespace(snapshot=current_media)
    try:
        assert pixel(content.render(Audio(), command))[2] > 0.5
        first = {"phase": "applied", "effective": "phone_pcm", "source_epoch": 1}
        assert content.audio_status(first) == first
        frequency = 1800
        second = dict(first, source_epoch=2)
        assert pixel(content.render(Audio(), command))[2] > 0.5
        assert content.audio_status(second)["effective"] is None
        position = 1.1
        updated = pixel(content.render(Audio(), command))
        assert updated[0] > 0.5
        assert content.audio_status(second) == second
        paused, frequency = True, 300
        assert pixel(content.render(Audio(), command)) == updated
        assert content.audio_status(second)["effective"] is None
    finally:
        content.close()


@pytest.mark.parametrize("position", [304.9, 305.0, 305.3, 305.620998])
def test_energy_wakeup_tail_ready_and_eof_transfer_to_music(
    monkeypatch, position
):
    import json
    from pathlib import Path
    from queue import Queue
    from threading import Thread
    import time

    from light_engine.config import Config
    from light_engine.engine import Engine, RenderContext
    from light_engine.media.mpv_adapter import MpvIPCAdapter, MpvState
    from light_engine.outputs import NullOutput
    from light_engine.managed import serve

    commands, reports = Queue(), Queue()
    frames, errors = [], []
    output = NullOutput()
    output.send_frame = frames.append

    def open_memory(engine):
        engine._outputs = {"memory": output}
        output.open()

    monkeypatch.setattr(Engine, "init_outputs", open_memory)
    monkeypatch.setattr(RenderContext, "load_video", lambda self, path: None)
    media_position = [position]
    from types import SimpleNamespace
    from light_engine import managed
    class Observer:
        def configure(self, spec):
            self.spec = spec
        def snapshot(self):
            return SimpleNamespace(timeline=(self.spec["video_generation"], self.spec["seek_generation"]),
                                   state=MpvState(media_position[0], True,
                                                  media_position[0] >= 305.620998, time.monotonic()))
        def close(self):
            return True
    monkeypatch.setattr(managed, "MediaObserver", Observer)
    project = Path(__file__).resolve().parents[1]
    profile = Config((project / "config/profiles/rk3588-host-service.yaml").resolve())
    show = project / "assets/energy-wakeup/energy-wakeup.yaml"

    def run():
        try:
            serve(profile, iter(commands.get, None), reports.put)
        except Exception as exc:
            errors.append(exc)

    thread = Thread(target=run, daemon=True)
    thread.start()
    commands.put(
        json.dumps(
            {
                "n": 1,
                "role": "show",
                "role_on_video_end": "music",
                "video_generation": 7,
                "seek_generation": 0,
                "mode": "auto",
                "target": {"kind": "none"},
                "mpv_socket": "offline-test",
                "show": {
                    "show_yaml": str(show),
                    "media_path": "energy-wakeup.mp4",
                },
            }
        )
    )
    try:
        deadline = time.monotonic() + 20
        events = []
        while time.monotonic() < deadline:
            event = reports.get(timeout=max(0.1, deadline - time.monotonic()))
            events.append(event)
            if event.get("effective_role") == "show":
                media_position[0] = 305.0
            if event.get("effective_role") == "music":
                break
        assert events[-1].get("effective_role") == "music", events
        if position < 305.0:
            assert any(event.get("effective_role") == "show" for event in events)
        assert not next(frame for frame in frames if frame.sequence == events[-1]["frame_seq"]).metadata.get("SAFE_STATE")
        assert frames[-1].metadata.get("SAFE_STATE") is not True
    finally:
        commands.put(
            json.dumps(
                {
                    "n": 2,
                    "role": "none",
                    "role_on_video_end": "none",
                    "video_generation": 7,
                    "seek_generation": 0,
                    "mode": "auto",
                    "target": {"kind": "none"},
                }
            )
        )
        commands.put(None)
        thread.join(20)
    assert not thread.is_alive()
    assert not errors
    assert frames[-1].metadata["SAFE_STATE"]
    assert [frame.sequence for frame in frames] == list(range(1, len(frames) + 1))


def test_energy_wakeup_after_show_end_without_handoff_sends_safe_black(
    monkeypatch,
):
    import json
    from pathlib import Path
    from queue import Queue
    from threading import Thread

    from light_engine.config import Config
    from light_engine.engine import Engine, RenderContext
    from light_engine.media.mpv_adapter import MpvIPCAdapter, MpvState
    from light_engine.outputs import NullOutput
    from light_engine.managed import serve

    commands, reports = Queue(), Queue()
    frames, errors = [], []
    output = NullOutput()
    output.send_frame = frames.append

    def open_memory(engine):
        engine._outputs = {"memory": output}
        output.open()

    monkeypatch.setattr(Engine, "init_outputs", open_memory)
    monkeypatch.setattr(RenderContext, "load_video", lambda self, path: None)
    from types import SimpleNamespace
    from light_engine import managed
    class Observer:
        def configure(self, spec):
            self.spec = spec
        def snapshot(self):
            return SimpleNamespace(timeline=(self.spec["video_generation"], self.spec["seek_generation"]),
                                   state=MpvState(305.3, False, False, __import__("time").monotonic()))
        def close(self):
            return True
    monkeypatch.setattr(managed, "MediaObserver", Observer)
    project = Path(__file__).resolve().parents[1]
    profile = Config((project / "config/profiles/rk3588-host-service.yaml").resolve())
    show = project / "assets/energy-wakeup/energy-wakeup.yaml"

    def run():
        try:
            serve(profile, iter(commands.get, None), reports.put)
        except Exception as exc:
            errors.append(exc)

    thread = Thread(target=run, daemon=True)
    thread.start()
    commands.put(
        json.dumps(
            {
                "n": 1,
                "role": "show",
                "role_on_video_end": "none",
                "video_generation": 8,
                "seek_generation": 0,
                "mode": "auto",
                "target": {"kind": "none"},
                "mpv_socket": "offline-test",
                "show": {"show_yaml": str(show), "media_path": "energy-wakeup.mp4"},
            }
        )
    )
    try:
        event = reports.get(timeout=20)
        assert (event.get("role_phase"), event.get("effective_role")) == (
            "idle",
            "none",
        ), event
    finally:
        commands.put(None)
        thread.join(20)
    assert not thread.is_alive()
    assert not errors
    assert frames
    assert frames[-1].metadata["SAFE_STATE"]
    assert [frame.sequence for frame in frames] == list(range(1, len(frames) + 1))
