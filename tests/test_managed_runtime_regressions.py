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

        monkeypatch.setattr(managed.MpvIPCAdapter, "read_state", read_state)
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
        publish, claim, commit = (managed.FrameHandoff.publish, managed.FrameHandoff.claim,
                                  managed.FrameHandoff.commit)

        def trace_publish(handoff, number, role, frame, audio, now, **kwargs):
            accepted = publish(handoff, number, role, frame, audio, now, **kwargs)
            record("publication", n=number, accepted=accepted, position=frame.timestamp)
            return accepted

        def trace_claim(handoff, item, **kwargs):
            accepted = claim(handoff, item, **kwargs)
            record("claim", n=item[3], accepted=accepted, position=item[1].timestamp,
                   published_at=item[-1], media=item[1].metadata.get("managed_media_observed_at"))
            return accepted

        def trace_commit(handoff, item):
            accepted = commit(handoff, item)
            record("commit", n=item[3], accepted=accepted, position=item[1].timestamp,
                   published_at=item[-1])
            return accepted

        monkeypatch.setattr(managed.FrameHandoff, "publish", trace_publish)
        monkeypatch.setattr(managed.FrameHandoff, "claim", trace_claim)
        monkeypatch.setattr(managed.FrameHandoff, "commit", trace_commit)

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
            assert not worker.is_alive()


def test_playing_start_submits_non_black_to_udp(run_managed):
    runtime = run_managed
    runtime.render_delay = 0.020
    runtime.send()
    payloads = runtime.collect(0.85)
    assert any(any(payload) for payload in payloads)
    assert any(report.get("role_phase") == "applied" for report in runtime.reports)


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


def test_media_hold_outlives_render_deadline_and_hands_off(run_managed):
    runtime = run_managed
    runtime.mode = "paused"
    runtime.send()
    before = runtime.collect(0.25)
    assert any(any(payload) for payload in before)
    runtime.send(await_media=True, seek_generation=1)
    held = runtime.collect(0.8)
    assert len(held) >= 15
    assert all(payload == before[-1] for payload in held)
    runtime.offset = 1.2
    runtime.prepare_delay = 0.75
    runtime.send(seek_generation=1)
    preparing = runtime.collect(0.60)
    assert len(preparing) >= 12 and all(payload == before[-1] for payload in preparing)
    after = runtime.collect(0.65)
    assert any(any(payload) and payload != before[-1] for payload in after)
    assert any(report.get("n") == 3 and report.get("role_phase") == "applied"
               for report in runtime.reports)
    assert not runtime.faults


def test_ipc_loss_blanks_and_recovers_with_the_same_command(run_managed):
    runtime = run_managed
    runtime.mode = "paused"
    runtime.send()
    assert any(any(payload) for payload in runtime.collect(0.3))
    runtime.mode = "offline"
    lost = runtime.collect(0.45)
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


def test_renewed_intent_does_not_extend_media_wait(run_managed, monkeypatch):
    runtime = run_managed
    monkeypatch.setattr(managed, "PREPARE_TIMEOUT", 0.8)
    runtime.mode = "paused"
    runtime.send()
    assert any(any(payload) for payload in runtime.collect(0.3))
    runtime.send(await_media=True, seek_generation=1)
    held = runtime.collect(0.55)
    assert held and all(any(payload) for payload in held)
    runtime.send(await_media=True, seek_generation=1, target={"kind": "none", "reason": "refresh"})
    expired = runtime.collect(0.65)
    assert expired and not any(expired[-1])
    assert any(report.get("reason") == "media transition timed out" for report in runtime.reports)
    runtime.offset = 1.4
    runtime.send(seek_generation=2)
    assert any(any(payload) for payload in runtime.collect(0.5))
    assert not runtime.faults


def test_render_block_remains_a_fault_during_preparation(run_managed, caplog):
    runtime = run_managed
    runtime.mode = "paused"
    runtime.send()
    assert any(any(payload) for payload in runtime.collect(0.3))
    runtime.send(await_media=True, seek_generation=1)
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
    runtime.send(await_media=True, seek_generation=1)
    runtime.collect(0.15)
    runtime.prepare_delay = 0.8
    runtime.offset = 1.2
    runtime.send(seek_generation=1)
    runtime.collect(0.2)
    runtime.send(await_media=True, seek_generation=2)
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
    assert waiting and all(any(payload) for payload in waiting)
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
    runtime = run_managed
    runtime.mode = "paused"
    runtime.spec["show"]["media_path"] = "test.mp4"
    blocked = Event()
    release = Event()
    reader = SimpleNamespace(duration=120, close=lambda: None)
    monkeypatch.setattr(managed.RenderContext, "load_video",
                        lambda renderer, _path: setattr(renderer, "_video_reader", reader))

    def analyze(renderer, position=None, *, continuous=False):
        at = renderer._timestamp if position is None else position
        if at > 1.05 and not release.is_set():
            blocked.set()
            assert release.wait(3)
        return SimpleNamespace(timestamp=at)

    monkeypatch.setattr(managed.RenderContext, "_get_video_features", analyze)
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


def test_video_worker_shutdown_waits_for_a_finishing_decoder_and_its_cleanup():
    worker = managed.VideoWorker()
    started = Event()
    cleaned = Event()

    def decode(position, _epoch):
        started.set()
        time.sleep(0.08)
        return position

    result = worker.submit(decode, 1.0, 0)
    result.add_done_callback(lambda _: cleaned.set())
    assert started.wait(1)
    worker.close()
    assert cleaned.is_set()
    assert result.result(timeout=1) == 1.0
