"""Regression oracles on the managed runtime's real DDP boundary."""

import itertools
import json
import os
from pathlib import Path
from queue import Queue
import socket
from threading import Event, Thread
import time
from types import SimpleNamespace

import pytest
import yaml

from light_engine import managed
from light_engine.config import Config
from light_engine.media.mpv_adapter import MpvIPCError, MpvState


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def run_managed(tmp_path, monkeypatch, request):
    show = tmp_path / "runtime.yaml"
    show.write_text(
        """schema_version: 2
show:
  id: realtime_regression
  duration: 120
  cues:
    - id: dot
      start: 0
      end: 120
      target: {type: digital_strip, id: strip_12}
      effect: {mode: fixed, id: single_dot, speed: 75}
      color: {mode: solid, color: [1, 0, 0]}
""",
        encoding="utf-8",
    )
    profile = Config(ROOT / "config/profiles/rk3588-host-service.yaml").to_dict()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(0.025)
        profile["outputs"]["ddp"]["port"] = receiver.getsockname()[1]
        for node in profile["layout"]["digital_nodes"]:
            node["port"] = receiver.getsockname()[1]
        path = tmp_path / "profile.yaml"
        path.write_text(yaml.safe_dump(profile), encoding="utf-8")
        config = Config(path)
        events = []

        def record(kind, **data):
            events.append({
                "event": kind, "at": time.perf_counter(),
                "monotonic": time.monotonic(), **data,
            })

        class Runtime:
            start = time.monotonic()
            mode = "playing"
            offset = 1.0
            render_delay = 0.0
            prepare_delay = 0.0
            spec = {
                "role": "show", "role_on_video_end": "none", "mode": "auto",
                "video_generation": 1, "seek_generation": 0, "mpv_socket": "test",
                "target": {"kind": "none"},
                "show": {"show_yaml": str(show), "media_path": "test.flac"},
            }

            def send(self, **spec):
                number = next(numbers)
                record("command", n=number, **spec)
                commands.put(json.dumps(dict(self.spec, **spec, n=number)))

            def collect(self, duration):
                deadline = time.monotonic() + duration
                payloads = []
                while time.monotonic() < deadline:
                    try:
                        packet = receiver.recv(2048)
                        record("udp", packet=packet.hex())
                        payloads.append(packet[10:])
                    except TimeoutError:
                        pass
                return payloads

        runtime = Runtime()
        commands, numbers = Queue(), itertools.count(1)
        reports, faults, renders = [], [], []
        runtime.reports = reports
        runtime.renders = renders
        runtime.faults = faults
        runtime.events = events
        commands.put(json.dumps({"ddp_destinations": {"4": "127.0.0.1"}}))

        def read_state(_adapter):
            now = time.monotonic()
            if runtime.mode == "offline":
                record("media_error", phase=runtime.mode)
                raise MpvIPCError("controlled IPC disconnect")
            playing = runtime.mode == "playing"
            position = runtime.offset + (now - runtime.start if playing else 0.0)
            record("media", observed_at=now, position=position, phase=runtime.mode)
            return MpvState(position, runtime.mode == "paused", False, now)

        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(0.05)
        observer_stop = Event()
        peers = []

        def connected_peer(peer):
            sending = __import__("threading").Lock()

            def write(value):
                with sending:
                    peer.sendall(json.dumps(value).encode() + b"\n")

            def notify():
                while not observer_stop.wait(0.02):
                    try:
                        state = read_state(None)
                        for prop, value in (("pause", state.paused), ("idle-active", state.ended),
                                            ("eof-reached", state.ended), ("seeking", False),
                                            ("playback-time", state.position)):
                            write({"event": "property-change", "name": prop, "data": value})
                    except (OSError, MpvIPCError):
                        with __import__("contextlib").suppress(OSError):
                            peer.shutdown(socket.SHUT_RDWR)
                        return

            Thread(target=notify, daemon=True).start()
            try:
                with peer, peer.makefile("rb") as source:
                    for line in source:
                        query = json.loads(line)
                        parts = query["command"]
                        if parts[0] == "observe_property":
                            response = {}
                            if parts[2] == "track-list":
                                write({"event": "property-change", "name": "track-list", "data": [
                                    {"type": "video", "selected": True, "id": 1, "ff-index": 0},
                                ]})
                        else:
                            state = read_state(None)
                            values = {"playlist": [{"id": 1, "playing": True}], "pause": state.paused,
                                      "idle-active": state.ended, "eof-reached": state.ended,
                                      "seeking": False, "playback-time": state.position}
                            time.sleep(getattr(runtime, "ipc_delay", 0))
                            response = {"data": values[parts[1]]}
                        write(dict(response, request_id=query["request_id"], error="success"))
            except (OSError, MpvIPCError):
                return

        def accept_observers():
            while not observer_stop.is_set():
                try:
                    peer, _ = listener.accept()
                except TimeoutError:
                    continue
                peers.append(peer)
                Thread(target=connected_peer, args=(peer,), daemon=True).start()

        acceptor = Thread(target=accept_observers, daemon=True)
        acceptor.start()
        monkeypatch.setattr(managed.MediaObserver, "_open_owned_socket",
                            staticmethod(lambda _: socket.create_connection(listener.getsockname(), timeout=.5)))
        prepare = managed.Content.prepare

        def slow_prepare(_cls, cfg, spec, layout, cancelled):
            record("prepare_start", n=spec["n"])
            if cancelled.wait(runtime.prepare_delay):
                raise RuntimeError("content preparation cancelled")
            result = prepare(cfg, spec, layout, cancelled)
            record("prepare_complete", n=spec["n"])
            return result

        monkeypatch.setattr(managed.Content, "prepare", classmethod(slow_prepare))
        render = managed.Content.render

        def loaded_render(content, audio, spec):
            started = time.monotonic()
            generation = [spec["video_generation"], spec["seek_generation"]]
            record("render_start", n=spec["n"], generation=generation,
                   injected_delay_s=runtime.render_delay)
            time.sleep(runtime.render_delay)
            try:
                return render(content, audio, spec)
            finally:
                renders.append((started, time.monotonic()))
                record("render_complete", n=spec["n"], generation=generation)

        monkeypatch.setattr(managed.Content, "render", loaded_render)
        publish = managed.FrameSlot.publish
        authorize = managed.FrameSlot.authorize

        def trace_publish(slot, cfg, role, frame, source, now):
            accepted = publish(slot, cfg, role, frame, source, now)
            record("publication", n=cfg["n"], accepted=accepted, position=frame.timestamp)
            return accepted

        def trace_authorize(slot, item, policy, now):
            accepted = authorize(slot, item, policy, now)
            record("authorization", n=item.number, accepted=accepted, position=item.frame.timestamp)
            return accepted

        monkeypatch.setattr(managed.FrameSlot, "publish", trace_publish)
        monkeypatch.setattr(managed.FrameSlot, "authorize", trace_authorize)

        send_all = managed.send_all

        def trace_send(outputs, physical):
            send_all(outputs, physical)
            record("send", sequence=physical.sequence, position=physical.timestamp)

        monkeypatch.setattr(managed, "send_all", trace_send)

        def report(value):
            reports.append(value)
            record("report", value=value)

        def serve():
            try:
                managed.serve(config, iter(commands.get, None), report)
            except RuntimeError as exc:
                faults.append(str(exc))

        worker = Thread(target=serve, daemon=True)
        worker.start()
        try:
            yield runtime
        finally:
            commands.put(None)
            worker.join(5)
            if evidence_dir := os.environ.get("LIGHT_BELT_RUNTIME_EVIDENCE"):
                evidence = Path(evidence_dir)
                evidence.mkdir(parents=True, exist_ok=True)
                (evidence / f"{request.node.name}.json").write_text(
                    json.dumps(sorted(events, key=lambda event: event["at"])), encoding="utf-8"
                )
            observer_stop.set()
            acceptor.join(1)
            listener.close()
            assert not worker.is_alive()


def test_playing_start_submits_non_black_to_udp(run_managed):
    runtime = run_managed
    runtime.render_delay = 0.020
    runtime.send()
    payloads = runtime.collect(0.85)
    assert any(any(payload) for payload in payloads)
    assert any(report.get("role_phase") == "applied" for report in runtime.reports)


def test_first_show_frame_does_not_wait_for_optional_video_open(run_managed, monkeypatch):
    from light_engine import engine
    from light_engine.media import video_worker

    entered, release = Event(), Event()

    class Reader:
        duration = 120
        total_frames = 240

        def __init__(self, _path, *, stream_index=None):
            pass

        def open(self):
            entered.set()
            assert release.wait(4)

        def read_frame(self, at, *, continuous=False):
            self.frame_pts = self.frame_position = at
            return None

        def close(self):
            pass

    monkeypatch.setattr(engine, "VideoReader", Reader)
    monkeypatch.setattr(video_worker, "VideoReader", Reader)
    runtime = run_managed
    runtime.send(show=dict(runtime.spec["show"], media_path="optional.mp4"))
    try:
        assert entered.wait(2)
        assert any(any(packet) for packet in runtime.collect(0.6))
        assert any(report["role_phase"] == "applied" for report in runtime.reports)
        assert not release.is_set()
    finally:
        release.set()


def test_file_open_cannot_block_show_manual_and_off_at_the_actual_wire(run_managed, monkeypatch, tmp_path):
    from light_engine.media import AudioReader

    entered, release = Event(), Event()
    clip = tmp_path / "file.wav"
    clip.touch()

    def blocked_open(self):
        entered.set()
        assert release.wait(4)
        raise RuntimeError("optional file disappeared")

    monkeypatch.setattr(AudioReader, "open", blocked_open)
    runtime = run_managed
    runtime.send(target={"kind": "file", "path": str(clip)})
    try:
        assert entered.wait(2)
        assert any(any(packet) for packet in runtime.collect(0.3))
        runtime.send(role="manual", target={"kind": "none"},
                     targets=[{"target_id": "strip_12", "color": [0, 0, 1]}])
        manual = runtime.collect(0.4)
        assert any(packet[2] and not any(packet[:2]) for packet in manual)
        runtime.send(role="none")
        after_off = runtime.collect(0.4)
        assert after_off and not any(after_off[-1])
        assert any(report["role_phase"] == "idle" and report["n"] == 3 for report in runtime.reports)
        assert not release.is_set()
    finally:
        release.set()


@pytest.mark.parametrize("mode", ["playing", "paused"])
def test_initial_serial_property_latency_is_not_a_show_failure(run_managed, mode):
    runtime = run_managed
    runtime.mode = mode
    runtime.ipc_delay = 0.024
    runtime.send()
    packets = runtime.collect(0.9)
    assert any(any(packet) for packet in packets)
    assert any(r.get("role_phase") == "applied" for r in runtime.reports)
    assert not any(r.get("role_phase") == "fault" for r in runtime.reports)


def test_media_observation_advances_while_render_is_delayed(run_managed):
    runtime = run_managed
    runtime.send()
    assert any(any(packet) for packet in runtime.collect(0.3))
    runtime.render_delay = 0.25
    start = time.monotonic()
    runtime.collect(0.35)
    media = [e for e in runtime.events if e["event"] == "media" and e["monotonic"] >= start]
    assert len(media) >= 8
    assert len({e["position"] for e in media}) >= 5
    assert not runtime.faults


def test_render_calculation_is_inside_target_period(run_managed):
    runtime = run_managed
    runtime.mode = "paused"
    runtime.render_delay = 0.020
    runtime.send()
    assert any(any(payload) for payload in runtime.collect(0.25))
    runtime.mode = "playing"
    render_start = len(runtime.renders)
    packets = runtime.collect(1.20)
    assert len(packets) >= 28
    assert len(runtime.renders) - render_start >= 28
    changes = sum(first != second for first, second in zip(packets, packets[1:]))
    assert changes >= 26


def test_frozen_clock_is_visible_even_with_successful_udp(run_managed):
    runtime = run_managed
    runtime.mode = "paused"
    runtime.send()
    assert any(any(payload) for payload in runtime.collect(0.25))
    runtime.mode = "frozen"
    assert any(any(payload) for payload in runtime.collect(2.2))
    assert any(report.get("runtime", {}).get("media_phase") == "stalled"
               for report in runtime.reports)
    runtime.mode = "playing"
    assert any(any(payload) for payload in runtime.collect(0.5))
    assert runtime.reports[-1]["runtime"]["media_phase"] == "playing"


def test_seek_preview_is_static_until_new_frame_and_has_one_deadline(run_managed):
    runtime = run_managed
    runtime.mode = "paused"
    runtime.send()
    before = runtime.collect(0.3)
    assert any(any(payload) for payload in before)
    deadline = time.monotonic() + 1.1
    runtime.send(media_phase="seeking", seek_generation=1, seek_hold_until=deadline)
    preview = runtime.collect(0.3)
    assert preview and all(payload == before[-1] for payload in preview)
    runtime.offset = 1.2
    runtime.prepare_delay = 0.25
    runtime.send(seek_generation=1, seek_hold_until=deadline)
    after = runtime.collect(0.6)
    assert any(any(payload) and payload != before[-1] for payload in after)
    assert any(r.get("n") == 3 and r.get("role_phase") == "applied" for r in runtime.reports)
    assert not runtime.faults


def test_ipc_loss_blanks_and_recovers_with_the_same_command(run_managed):
    runtime = run_managed
    runtime.mode = "paused"
    runtime.send()
    assert any(any(payload) for payload in runtime.collect(0.3))
    runtime.mode = "offline"
    lost = runtime.collect(0.8)
    assert lost and not any(lost[-1])
    assert any(report.get("runtime", {}).get("media_phase") == "unavailable"
               for report in runtime.reports)
    runtime.offset = 1.2
    runtime.mode = "paused"
    recovered = runtime.collect(0.45)
    assert recovered and any(recovered[-1])
    assert runtime.reports[-1]["n"] == 1
    assert runtime.reports[-1]["role_phase"] == "applied"
    assert not runtime.faults


def test_short_media_loss_reports_observation_unavailable_while_wire_holds_picture(run_managed):
    runtime = run_managed
    runtime.mode = "paused"
    runtime.send()
    displayed = runtime.collect(0.3)[-1]
    assert any(displayed)
    runtime.mode = "offline"
    held = runtime.collect(0.31)
    assert held and all(payload == displayed for payload in held)
    status = runtime.reports[-1]
    assert status["effective_role"] == "show"
    assert status["runtime"]["media_phase"] == "unavailable"
    assert status["runtime"]["media_position_s"] is None
    assert status["runtime"]["frame_media_position_s"] is not None
    runtime.mode = "paused"
    runtime.offset = 1.25
    assert any(any(payload) for payload in runtime.collect(0.5))
    assert runtime.reports[-1]["runtime"]["media_phase"] == "paused"


def test_renewed_intent_does_not_extend_seek_preview(run_managed):
    runtime = run_managed
    runtime.mode = "paused"
    runtime.send()
    assert any(any(p) for p in runtime.collect(0.3))
    deadline = time.monotonic() + 0.55
    runtime.send(media_phase="seeking", seek_generation=1, seek_hold_until=deadline)
    assert all(any(p) for p in runtime.collect(0.3))
    runtime.send(media_phase="seeking", seek_generation=1, seek_hold_until=deadline + 10)
    expired = runtime.collect(0.55)
    assert expired and not any(expired[-1])
    runtime.offset = 1.4
    runtime.send(seek_generation=1, seek_hold_until=deadline)
    assert any(any(p) for p in runtime.collect(0.5))
    assert not runtime.faults


def test_render_block_remains_a_fault_during_preparation(run_managed, caplog):
    runtime = run_managed
    runtime.mode = "paused"
    runtime.send()
    assert any(any(payload) for payload in runtime.collect(0.3))
    runtime.send(media_phase="seeking", seek_generation=1, seek_hold_until=time.monotonic()+0.5)
    runtime.collect(0.4)
    runtime.render_delay = 0.75
    runtime.offset = 1.2
    runtime.send(seek_generation=1)
    packets = runtime.collect(1.15)
    assert packets and not any(packets[-1])
    assert runtime.faults == ["lighting producer exceeded the frame hold deadline"]
    assert "loaded_render" in caplog.text
    assert not any(report.get("n") == 3 and report["role_phase"] == "applied"
                   for report in runtime.reports)


def test_overload_keeps_sending_and_returns_to_cadence(run_managed):
    runtime = run_managed
    runtime.mode = "paused"
    runtime.send()
    assert any(any(payload) for payload in runtime.collect(0.3))
    runtime.mode = "playing"
    runtime.render_delay = 0.085
    overloaded = runtime.collect(0.9)
    runtime.render_delay = 0.0
    recovered = runtime.collect(0.9)
    assert len(overloaded) >= 20 and len(recovered) >= 20
    def changes(payloads):
        return sum(first != second for first, second in zip(payloads, payloads[1:]))
    assert changes(recovered) > 1.5 * changes(overloaded)
    assert not runtime.faults


def test_new_seek_supersedes_an_inflight_preparation(run_managed):
    runtime = run_managed
    runtime.mode = "paused"
    runtime.send()
    assert any(any(payload) for payload in runtime.collect(0.3))
    runtime.send(media_phase="seeking", seek_generation=1, seek_hold_until=time.monotonic()+0.5)
    runtime.collect(0.15)
    runtime.prepare_delay = 0.8
    runtime.offset = 1.2
    runtime.send(seek_generation=1)
    runtime.collect(0.2)
    runtime.send(media_phase="seeking", seek_generation=2, seek_hold_until=time.monotonic()+0.5)
    runtime.collect(0.15)
    runtime.prepare_delay = 0
    runtime.offset = 1.4
    runtime.send(seek_generation=2)
    assert any(any(payload) for payload in runtime.collect(0.75))
    applied = [report for report in runtime.reports if report["role_phase"] == "applied"]
    assert not any(report["n"] == 3 for report in applied)
    assert applied[-1]["n"] == 5
    assert applied[-1]["runtime"]["media_position_s"] == 1.4
    assert applied[-1]["runtime"]["seek_generation"] == 2
    assert not runtime.faults


def test_failed_prepare_expires_old_media_and_next_request_recovers(run_managed, monkeypatch):
    runtime = run_managed
    monkeypatch.setattr(managed, "PREPARE_TIMEOUT", 0.75)
    runtime.mode = "paused"
    runtime.send()
    assert any(any(payload) for payload in runtime.collect(0.3))
    runtime.prepare_delay = 1.1
    runtime.offset = 1.2
    runtime.send(seek_generation=1)
    waiting = runtime.collect(0.55)
    assert waiting and not any(waiting[-1])
    invalid = runtime.collect(0.55)
    assert invalid and not any(invalid[-1])
    failure = next(report for report in runtime.reports if report["role_phase"] == "fault")
    assert failure["reason"] == "content preparation timed out"
    assert failure["effective_role"] == "none"
    runtime.offset = 1.4
    runtime.prepare_delay = 0
    runtime.send(seek_generation=2)
    assert any(any(payload) for payload in runtime.collect(0.5))
    assert not runtime.faults


@pytest.mark.parametrize("switch_role", [False, True])
def test_video_decoder_stall_keeps_media_clock_and_independent_rendering_live(
    run_managed, monkeypatch, switch_role,
):
    from light_engine.media import video_worker

    runtime = run_managed
    runtime.mode = "paused"
    runtime.spec["show"]["media_path"] = "test.mp4"
    blocked = Event()
    release = Event()
    class Reader:
        duration = 120
        total_frames = 240

        def __init__(self, _path, *, stream_index=None):
            pass

        def open(self):
            return self

        def read_frame(self, at, *, continuous=False):
            self.frame_pts = self.frame_position = at
            if at > 1.05 and not release.is_set():
                blocked.set()
                assert release.wait(3)
            return at

        def close(self):
            pass

    monkeypatch.setattr(video_worker, "VideoReader", Reader)
    monkeypatch.setattr(video_worker, "VideoAnalyzer", lambda _: SimpleNamespace(
        analyze=lambda _frame, at: SimpleNamespace(timestamp=at)))
    try:
        runtime.send()
        assert any(any(payload) for payload in runtime.collect(0.3))
        runtime.mode = "playing"
        assert blocked.wait(1.0)
        packets = runtime.collect(0.78)
        assert len(packets) >= 16 and len(set(packets)) >= 12
        assert packets and all(any(payload) for payload in packets)
        assert not runtime.faults
        assert any(report.get("runtime", {}).get("video_phase") == "stale"
                   for report in runtime.reports)
        if switch_role:
            runtime.send(role="manual", targets=[{
                "target_id": "strip_12", "color": [0, 0, 1], "effect_type": "static",
            }])
            handoff = runtime.collect(0.5)
            assert handoff and handoff[-1][2] > 0 and handoff[-1][0] == 0
            assert runtime.reports[-1]["effective_role"] == "manual"
            assert not release.is_set()
    finally:
        release.set()
    recovered = runtime.collect(0.5)
    assert any(any(payload) for payload in recovered)
    if switch_role:
        assert all(payload[2] > 0 and payload[0] == 0 for payload in recovered)
        assert runtime.reports[-1]["effective_role"] == "manual"
    else:
        assert runtime.reports[-1]["runtime"]["video_phase"] == "fresh"


def test_video_fallback_fades_only_its_cue_and_fresh_color_recovers_on_wire(run_managed, monkeypatch, tmp_path):
    from light_engine.media import video_worker
    from light_engine.models import VideoFeatures

    blocked, release = Event(), Event()
    program = tmp_path / "video-fallback.yaml"
    program.write_text("""schema_version: 2
show:
  id: video_fallback
  duration: 120
  cues:
    - id: take_video_color
      start: 0
      end: 120
      target: {type: digital_strip, id: strip_12}
      effect: {mode: fixed, id: static}
      color_source: {type: video_average, fallback: [0, 0, 1]}
""", encoding="utf-8")

    class Reader:
        duration = 120
        total_frames = 240

        def __init__(self, _path, *, stream_index=None):
            pass

        def open(self):
            return self

        def close(self):
            pass

        def read_frame(self, at, *, continuous=False):
            self.frame_pts = self.frame_position = at
            if at > 1.6 and not release.is_set():
                blocked.set()
                assert release.wait(4)
            return (0.0, 1.0, 0.0) if release.is_set() else (1.0, 0.0, 0.0)

    monkeypatch.setattr(video_worker, "VideoReader", Reader)
    monkeypatch.setattr(video_worker, "VideoAnalyzer", lambda _: SimpleNamespace(
        analyze=lambda color, at: VideoFeatures(at, color, color)))

    runtime = run_managed
    runtime.send(show={"show_yaml": str(program), "media_path": "video.mp4"})
    try:
        first = runtime.collect(0.48)
        assert any(packet[0] and not any(packet[1:3]) for packet in first)
        assert blocked.wait(1.5)
        fading = runtime.collect(1.0)
        assert any(packet[0] and not packet[1] and packet[2] for packet in fading)
        assert fading[-1][2] and not any(fading[-1][:2])
        assert any(report.get("runtime", {}).get("video_phase") == "stale" for report in runtime.reports)
    finally:
        release.set()
    recovered = runtime.collect(0.65)
    assert any(packet[1] and not packet[0] and not packet[2] for packet in recovered)
    assert not runtime.faults


def test_worker_shutdown_waits_for_a_finishing_decode_and_its_cleanup():
    from light_engine.media.latest_work import LatestWorker

    started = Event()
    cleaned = Event()
    worker = LatestWorker("test-video-cleanup", finalize=cleaned.set)

    def decode(position):
        started.set()
        time.sleep(0.08)
        return position

    result = worker.submit(decode, 1.0)
    assert started.wait(1)
    assert worker.close()
    assert cleaned.is_set()
    assert result.result(timeout=1) == 1.0


def test_slow_sender_does_not_stop_producer_publication(run_managed, monkeypatch):
    runtime = run_managed
    entered, release = Event(), Event()
    send = managed.send_all

    def pause_send(outputs, physical):
        if not entered.is_set():
            entered.set()
            assert release.wait(2)
        return send(outputs, physical)

    monkeypatch.setattr(managed, "send_all", pause_send)
    runtime.send()
    try:
        assert entered.wait(1)
        time.sleep(0.19)
        publications = [e for e in runtime.events if e["event"] == "publication" and e["accepted"]]
        assert len(publications) >= 3
    finally:
        release.set()
    assert any(any(p) for p in runtime.collect(0.3))
    assert not runtime.faults


def test_combined_routes_and_control_are_both_consumed(run_managed):
    runtime = run_managed
    runtime.send(role="manual", ddp_destinations={"4": "127.0.0.1"}, targets=[{
        "target_id": "strip_12", "color": [0, 0, 1],
    }])
    packets = runtime.collect(0.45)
    assert any(p[2] > 0 and p[0] == 0 for p in packets)
    assert any(r.get("n") == 1 and r.get("role_phase") == "applied" for r in runtime.reports)


def test_first_blocked_manual_render_has_watchdog_budget(run_managed):
    runtime = run_managed
    runtime.render_delay = 0.8
    runtime.send(role="manual", targets=[{"target_id": "strip_12", "color": [0, 0, 1]}])
    packets = runtime.collect(1.05)
    assert packets and all(not any(p) for p in packets)
    assert runtime.faults == ["lighting producer exceeded the frame hold deadline"]


def test_authorization_after_mapping_revokes_old_manual_frame(run_managed, monkeypatch):
    runtime = run_managed
    mapped, release = Event(), Event()
    authorize = managed.FrameSlot.authorize

    def paused_authorize(slot, item, policy, now):
        if item.role == "manual" and item.number == 1 and not mapped.is_set():
            mapped.set()
            assert release.wait(2)
        return authorize(slot, item, policy, time.monotonic())

    monkeypatch.setattr(managed.FrameSlot, "authorize", paused_authorize)
    runtime.send(role="manual", targets=[{"target_id": "strip_12", "color": [1, 0, 0]}])
    try:
        assert mapped.wait(1)
        runtime.send(role="manual", targets=[{"target_id": "strip_12", "color": [0, 0, 1]}])
        time.sleep(0.08)
    finally:
        release.set()
    packets = runtime.collect(0.4)
    assert packets and any(p[2] > 0 for p in packets)
    assert all(p[0] == 0 for p in packets)


def test_off_finishes_one_authorized_frame_then_safe_black(run_managed, monkeypatch):
    runtime = run_managed
    sending, release = Event(), Event()
    send = managed.send_all

    def paused_send(outputs, physical):
        if not physical.metadata.get("SAFE_STATE") and not sending.is_set():
            sending.set()
            assert release.wait(2)
        return send(outputs, physical)

    monkeypatch.setattr(managed, "send_all", paused_send)
    runtime.send(role="manual", targets=[{"target_id": "strip_12", "color": [0, 0, 1]}])
    try:
        assert sending.wait(1)
        runtime.send(role="none", operation_id="off-current")
        time.sleep(0.06)
    finally:
        release.set()
    packets = runtime.collect(0.35)
    assert packets and not any(packets[-1])
    assert sum(any(p) for p in packets) <= 1
    terminal = runtime.reports[-1]
    assert terminal["role_phase"] == "idle"
    assert terminal["operation_id"] == "off-current"
    assert "runtime" not in terminal and "audio" not in terminal
