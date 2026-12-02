"""One Host-owned frame sender with replaceable, output-free content contexts."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from dataclasses import replace
import json
import logging
from math import floor
from pathlib import Path
import sys
from threading import Event, Lock, Thread
import time
import traceback

from light_engine.config import Config
from light_engine.engine import Engine, RenderContext
from light_engine.media.mpv_adapter import MpvIPCAdapter, MpvIPCError, MpvState
from light_engine.media.video_worker import VideoWorker
from light_engine.models import EffectContext
from light_engine.outputs import send_all
from light_engine.show.compositor import ShowRuntime, black_base_frame
from light_engine.show.loader import TargetCatalog, load_show, validate_show_data


PREPARE_TIMEOUT = 10.0
FRAME_HOLD_TIMEOUT = 0.5
MEDIA_PROGRESS_TIMEOUT = 1.0
logger = logging.getLogger(__name__)


class FrameFeedTimeout(TimeoutError):
    """No current frame or producer activity within the output watchdog budget."""


def _audio_target_for_timeline(target, timeline):
    """Bind media-coupled sources to the playback and seek generations."""
    if target.get("kind") in {"file", "program_pcm"}:
        return dict(target, timeline=timeline)
    return target


class FrameHandoff:
    def __init__(self):
        self.lock = Lock()
        self.requested = 0
        self.latest = None
        self.committed = None
        self.discarded = None
        self.hold = None
        self.blackout = False
        self.producer_tick = None

    def request(self, number):
        with self.lock:
            self.requested = number
            if self.latest is not None and self.latest[3] != number:
                self.latest = None

    def publish(self, number, role, frame, audio, now, *, check_media=True):
        with self.lock:
            if number == self.requested and self.latest is None:
                self.latest = (role, frame, audio, number, check_media, now)
                return True
            return False

    def disposition(self, number, role):
        with self.lock:
            if self.committed is not None and (
                self.committed[3], self.committed[0]
            ) == (number, role):
                return "committed"
            if number != self.requested:
                return "superseded"
            if self.discarded == number:
                self.discarded = None
                return "discarded"
            return "pending"

    def claim(self, item, *, now=None, period=None):
        """Claim a current candidate or the committed active role for one send."""
        with self.lock:
            current = item is self.latest and item[3] == self.requested or (
                self.committed is not None
                and (item[3], item[0]) == (self.committed[3], self.committed[0])
            )
            if not current:
                return False
            if now is None:
                return True
            if not self._usable(item, now):
                return False
            if (
                item is self.latest
                and item[4]
                and period is not None
                and item[0] == "show"
            ):
                frame = item[1]
                produced_at = item[-1]
                observed_at = frame.metadata.get("managed_media_observed_at")
                return (
                    observed_at is not None
                    and frame.metadata["managed_media_position"] == frame.timestamp
                    and 0 <= produced_at - observed_at <= 2 * period
                    and now - produced_at <= 2 * period
                )
            return True

    def preserve_active(self, number, now, deadline):
        """Keep a committed frame during a bounded, live producer transition."""
        with self.lock:
            if number == self.requested:
                self.hold = (now, deadline) if deadline is not None else None

    def tick(self, number, now):
        with self.lock:
            if number == self.requested:
                self.producer_tick = now

    def invalidate(self, number):
        with self.lock:
            if number == self.requested:
                self.latest = self.committed = self.hold = None
                self.blackout = True

    def needs_black(self, number):
        with self.lock:
            return number == self.requested and self.blackout

    def _usable(self, item, now):
        if item is self.committed and self.hold is not None:
            tick, deadline = self.hold
            return now <= deadline and now - tick <= FRAME_HOLD_TIMEOUT
        return now - item[-1] <= FRAME_HOLD_TIMEOUT

    def discard(self, item):
        with self.lock:
            if self.latest is item:
                self.latest = None
                self.discarded = item[3]
                return True
            return False

    def cancel_candidate(self, number):
        with self.lock:
            if self.latest is not None and self.latest[3] == number:
                self.latest = None
                self.discarded = number

    def commit(self, item):
        """Commit only frames still current after the complete output send."""
        with self.lock:
            if item is self.latest and item[3] == self.requested:
                self.committed = item
                self.latest = None
                self.hold = None
                self.blackout = False
                return True
            if item is self.committed and item[3] == self.requested:
                return True
            return False

    def refresh_active(self, number, role, frame, audio, now, *, request_number):
        with self.lock:
            if request_number == self.requested and self.committed is not None and (
                self.committed[3], self.committed[0]
            ) == (number, role):
                self.committed = (role, frame, audio, number, False, now)

    def sample(self, now, *, committed_only=False):
        with self.lock:
            if self.producer_tick is not None and now - self.producer_tick > FRAME_HOLD_TIMEOUT:
                raise FrameFeedTimeout("lighting producer exceeded the frame hold deadline")
            if (not committed_only and self.latest is not None
                    and now - self.latest[-1] > FRAME_HOLD_TIMEOUT):
                self.discarded = self.latest[3]
                self.latest = None
            item = self.committed if committed_only else (
                self.latest if self.latest is not None else self.committed
            )
            if item is not None and not self._usable(item, now):
                if item is self.committed and self.hold is not None:
                    # A live producer owns transition expiry and invalidation.
                    return None
                raise FrameFeedTimeout("lighting content exceeded the frame hold deadline")
            return item


def effect_show(targets, layout):
    cues = []
    for i, entry in enumerate(targets):
        cues.append(
            {
                "id": f"manual_{i}",
                "start": 0,
                "end": 86400,
                "target": {"type": "digital_strip", "id": entry["target_id"]},
                "effect": {
                    "mode": "fixed",
                    "id": entry.get("effect_type", "static"),
                    "intensity": entry.get("intensity", 1),
                    "speed": entry.get("speed", 1),
                    "params": entry.get("effect_params", {}),
                },
                "color": {"mode": "solid", "color": entry.get("color", [1, 1, 1])},
            }
        )
    doc = {
        "schema_version": 2,
        "show": {
            "id": "manual",
            "duration": 86400,
            "defaults": {"fade_in": 0, "fade_out": 0, "blend": "replace"},
            "cues": cues,
        },
    }
    return validate_show_data(doc, TargetCatalog.from_layout(layout))


def validate_candidate(frame, layout):
    strips = {strip.strip_id: len(strip.pixels) for strip in frame.strips}
    zones = {zone.zone_id for zone in frame.zones}
    if (
        len(strips) != len(frame.strips)
        or strips != {strip.id: strip.pixel_count for strip in layout.strips}
        or len(zones) != len(frame.zones)
        or zones != {zone.id for zone in layout.zones}
        or not frame.all_pixels_valid()
    ):
        raise ValueError("candidate frame does not cover the complete logical layout")


class Content:
    def __init__(self, config, command, layout):
        self.renderer = RenderContext(config, layout)
        self.role = command["role"]
        self.start = time.perf_counter()
        self.last_time = None
        self.frame = None
        self.duration = None
        # Four property requests plus the idle fallback must fit the render watchdog.
        self.mpv = MpvIPCAdapter(command["mpv_socket"], timeout=FRAME_HOLD_TIMEOUT / 8)
        self.last_video = None
        self.video_worker = None
        self.video_job = None
        self.video_requested = None
        self.video_epoch = 0
        self.analyzed_video_epoch = 0
        self.video_error = None
        self.video_phase = "not_required"
        self.frozen = False
        self.repeated = False
        self.frame_audio = None
        self.paused = False
        self.media = None
        self.media_phase = "independent"
        self.last_advanced_at = None
        self.playing_since = None
        self.last_rendered_at = None
        self.candidate_media = None
        self.show = None
        e = self.renderer
        try:
            if self.role == "show":
                show = command["show"]
                self.show = load_show(Path(show["show_yaml"]), TargetCatalog.from_layout(layout))
                self.duration = self.show.duration
                if Path(show["media_path"]).suffix.lower() in (".mp4", ".mkv", ".mov"):
                    e.load_video(show["media_path"])
            elif self.role == "manual":
                self.show = effect_show(command["targets"], layout)
            elif self.role != "music":
                raise ValueError("unknown content role")
        except BaseException:
            self.close()
            raise

    def close(self):
        self.mpv.close()
        reader = self.renderer._video_reader
        if reader is not None:
            if self.video_job is not None and not self.video_job[0].cancel():
                self.video_job[0].add_done_callback(lambda _: reader.close())
            else:
                reader.close()

    def _read_media(self, command):
        if self.role == "show" or command["target"].get("kind") == "file":
            try:
                state = self.mpv.read_state()
                if state.observed_at is None:
                    state = replace(state, observed_at=time.monotonic())
            except MpvIPCError as error:
                if self.role != "show":
                    raise
                try:
                    idle = self.mpv.get_property("idle-active")
                except MpvIPCError:
                    raise error from None
                if idle:
                    return MpvState(0.0, False, True, time.monotonic())
                raise
            return state
        return None

    def _refresh_video(self, position):
        e = self.renderer
        if e._video_reader is None:
            return
        interval = 1 / e._video_fps
        if position >= e._video_reader.duration:
            e._latest_video = None
            self.video_phase = "ended"
            return
        if self.video_worker is None:
            if self.last_video is not None and position - self.last_video < interval:
                return
            e._timestamp = position
            e._latest_video = e._get_video_features()
            self.last_video = self.video_requested = position
            self.video_phase = "fresh"
            return
        if self.video_job is not None and self.video_job[0].done():
            result, requested, epoch = self.video_job
            self.video_job = None
            if epoch == self.video_epoch:
                try:
                    e._latest_video = result.result()
                except Exception as exc:
                    self.video_error = str(exc)
                else:
                    self.last_video = requested
                    self.video_error = None
        if self.last_video is None or position - self.last_video > 2 * interval:
            e._latest_video = None
            self.video_phase = "unavailable" if self.video_error else "stale"
        else:
            self.video_phase = "fresh"
        if self.video_job is None and (
            self.video_requested is None or position - self.video_requested >= interval
        ):
            result = self.video_worker.submit(self._decode_video, position, self.video_epoch)
            if result is not None:
                self.video_requested = position
                self.video_job = (result, position, self.video_epoch)

    def _decode_video(self, position, epoch):
        analyzer = self.renderer._video_analyzer
        continuous = epoch == self.analyzed_video_epoch
        if not continuous:
            if analyzer is not None and hasattr(analyzer, "reset"):
                analyzer.reset()
            self.analyzed_video_epoch = epoch
        return self.renderer._get_video_features(position, continuous=continuous)

    @classmethod
    def prepare(cls, config, command, layout, cancelled=None):
        content = cls(config, command, layout)
        try:
            if cancelled is not None and cancelled.is_set():
                raise RuntimeError("content preparation cancelled")
            if content.renderer._video_reader is not None:
                try:
                    media = content._read_media(command)
                except MpvIPCError:
                    media = None
                if media is not None and not media.ended and media.position < content.duration:
                    content.media = media
                    content._refresh_video(media.position)
        except BaseException:
            content.close()
            raise
        return content.capture_candidate_media(command, cancelled or Event())

    def capture_candidate_media(self, command, cancelled):
        """Read after decoder warm-up, away from the currently playing producer."""
        try:
            if self.role == "show":
                while not cancelled.is_set():
                    try:
                        self.candidate_media = self._read_media(command)
                        break
                    except MpvIPCError:
                        cancelled.wait(1 / self.renderer._output_fps)
            if cancelled.is_set():
                raise RuntimeError("content preparation cancelled")
            return self
        except BaseException:
            self.close()
            raise

    def _observe_show_clock(self, media):
        previous = self.media
        self.media = media
        observed_at = media.observed_at
        if previous is not None and media.position != previous.position:
            self.last_advanced_at = observed_at
        if media.paused:
            self.playing_since = None
            self.media_phase = "paused"
        else:
            if self.playing_since is None:
                self.playing_since = observed_at
            last_progress = max(self.playing_since, self.last_advanced_at or 0)
            self.media_phase = (
                "stalled" if observed_at - last_progress >= MEDIA_PROGRESS_TIMEOUT
                else "playing"
            )
        rewound = self.last_video is not None and media.position < self.last_video
        jumped = (
            previous is not None and (
                media.position < previous.position
                or media.position - previous.position > observed_at - previous.observed_at + 0.25
            )
        )
        if rewound or jumped:
            self.renderer._reset_content_timeline(reset_video=self.video_worker is None)
            self.video_epoch += 1
            self.video_requested = self.video_error = None
            self.last_video = self.last_time = self.frame = None

    def runtime_status(self):
        return {
            "media_phase": self.media_phase,
            "media_position_s": self.media.position if self.media is not None else None,
            "media_observed_at": self.media.observed_at if self.media is not None else None,
            "media_advanced_at": self.last_advanced_at,
            "rendered_at": self.last_rendered_at,
            "video_phase": self.video_phase,
            "video_position_s": self.last_video,
            "video_reason": self.video_error,
        }

    def _frame_with_observation(self):
        if self.role != "show":
            return self.frame
        return replace(
            self.frame,
            metadata=dict(
                self.frame.metadata,
                managed_media_position=self.media.position,
                managed_media_paused=self.media.paused,
                managed_media_observed_at=self.media.observed_at,
            ),
        )

    def render(self, audio, command):
        media = self.candidate_media
        self.candidate_media = None
        if media is None:
            media = self._read_media(command)
        if self.role == "show":
            if media.ended or media.position >= self.duration:
                return None
            self._observe_show_clock(media)
            self.paused = media.paused
            t = media.position
            if self.video_worker is not None:
                self._refresh_video(t)
        else:
            t = time.perf_counter() - self.start
        features, music = audio.poll(media.position if media else t)
        self.frozen = False
        self.repeated = False
        if (
            self.role == "show"
            and self.frame is not None
            and self.last_time == t
        ):
            self.repeated = True
            self.frozen = self.paused
            return self._frame_with_observation()
        if features is not None:
            features = copy(features)
            features.timestamp = t
        if music is not None:
            music = replace(music, timestamp=t)
        e = self.renderer
        if self.show is not None:
            e.set_show_runtime(ShowRuntime.from_layout(self.show, e._layout))
            self.show = None
        elif e._effect is None and self.role == "music":
            e.set_effect("audio_pulse")
        dt = 1 / e._output_fps if self.last_time is None else max(0, t - self.last_time)
        if self.last_time is not None and t < self.last_time:
            e._reset_content_timeline()
            self.last_video = None
            dt = 1/e._output_fps
        self.last_time = t
        e._timestamp = t
        if self.video_worker is None:
            self._refresh_video(t)
        ctx = EffectContext(
            timestamp=t,
            delta_time=min(0.25, dt),
            sequence=0,
            video_features=e._latest_video,
            audio_features=features,
            music_control_state=music,
            mode_parameters={"strip_defs": e._strip_defs, "zone_defs": e._zone_defs},
        )
        if e._show_runtime:
            if self.role == "manual":
                ctx = replace(ctx, timestamp=t % 86400)
                if self.frame and ctx.timestamp < self.frame.timestamp:
                    e._show_runtime.reset()
            base = black_base_frame(
                timestamp=ctx.timestamp,
                sequence=0,
                analog_zones=e._layout.zones,
                digital_strips=e._layout.strips,
            )
            self.frame = e._show_runtime.render(ctx, base)
        else:
            self.frame = e._effect.process(ctx)
            for strip in self.frame.strips:
                strip.pixels = [
                    (max(r, 0.035), max(g, 0.018), max(b, 0.009))
                    for r, g, b in strip.pixels
                ]
        self.last_rendered_at = time.monotonic()
        return self._frame_with_observation()

    def audio_status(self, status):
        if not self.repeated:
            self.frame_audio = status
        if self.frozen:
            return dict(status, phase="preparing", effective=None, reason="节目暂停，灯光定格")
        if self.repeated and status["phase"] == "applied":
            prior = self.frame_audio
            if prior and prior["source_epoch"] == status["source_epoch"] and prior["phase"] == "applied":
                return prior
            return dict(status, phase="preparing", effective=None, reason="等待节目时间推进")
        return status


def serve(config, commands, report):
    from light_engine.analysis.managed_audio_input import ManagedAudioInput

    writer = Engine(config)
    handoff = FrameHandoff()
    stop = Event()
    lock = Lock()
    command = {}
    destinations = None
    destination_revision = 0
    node_ids = {str(node.node_id) for node in writer._layout.digital_nodes}
    failures = []
    terminal_status = {}
    period = 1 / writer._output_fps
    video_worker = VideoWorker()
    zero_brightness = replace(writer._output_transform, global_brightness=0.0)

    def map_frame(frame):
        with lock:
            dark = command.get("brightness_zero", False)
        transform = zero_brightness if dark else writer._output_transform
        return writer._physical_mapping.map(transform.apply_to_frame(frame))

    def receive():
        nonlocal command, destinations, destination_revision
        try:
            for raw in commands:
                if len(raw) > 262144:
                    raise ValueError("managed command exceeds limit")
                value = json.loads(raw)
                with lock:
                    if "ddp_destinations" in value:
                        received = value["ddp_destinations"]
                        if (
                            not isinstance(received, dict)
                            or not received.keys() <= node_ids
                            or any(not isinstance(host, str) or not host
                                   for host in received.values())
                        ):
                            raise ValueError("invalid managed DDP destinations")
                        destinations = {int(node): host for node, host in received.items()}
                        destination_revision += 1
                        continue
                    if value["n"] > command.get("n", 0):
                        handoff.request(value["n"])
                        command = value
        except Exception as exc:
            failures.append(str(exc))
        finally:
            stop.set()

    def produce():
        active = pending = ready = None
        active_key = pending_key = None
        prepare_cancel = None
        offered = None
        abandoned = False
        failed_key = None
        audio = ManagedAudioInput(config)
        loader = ThreadPoolExecutor(max_workers=1)
        ended = None
        audio_key = None
        applied_number = None
        held_number = None
        paused_frame = None
        media_wait = None
        media_error = None
        scheduled = time.perf_counter()

        def preparation_failed(number, reason, can_preserve):
            message = {"n": number, "role_phase": "fault", "reason": str(reason)}
            if not can_preserve:
                handoff.invalidate(number)
                message["effective_role"] = "none"
            report(message)

        try:
            while not stop.is_set():
                now = time.perf_counter()
                if now > scheduled:
                    scheduled += floor((now - scheduled) / period) * period
                if stop.wait(max(0, scheduled - now)):
                    break
                scheduled += period
                with lock:
                    cfg = command
                if not cfg:
                    continue
                timeline = (cfg["video_generation"], cfg["seek_generation"])
                if paused_frame is not None and paused_frame[0] != timeline:
                    paused_frame = None
                if timeline == ended and cfg["role"] == "show":
                    cfg = dict(cfg, role=cfg["role_on_video_end"])
                if cfg["role"] == "none":
                    terminal_status.update(
                        n=cfg["n"],
                        role_phase="idle",
                        effective_role="none",
                        reason="content finished",
                    )
                    stop.set()
                    break
                role = cfg["role"]
                holding = cfg.get("await_media", False)
                now = time.monotonic()
                handoff.tick(cfg["n"], now)
                if holding:
                    if media_wait is None or media_wait[0] != timeline:
                        media_wait = (timeline, now + PREPARE_TIMEOUT)
                else:
                    media_wait = None
                key = (
                    role,
                    cfg["video_generation"] if role == "show" else None,
                    cfg.get("seek_generation") if role == "show" else None,
                    cfg.get("targets") if role == "manual" else None,
                )
                if offered is not None:
                    number, offered_key = offered
                    result = handoff.disposition(number, offered_key[0])
                    if result == "committed":
                        if ready:
                            if active:
                                if (
                                    active.role == "show"
                                    and active.paused
                                    and active.frame is not None
                                    and active_key[1:3] == timeline
                                ):
                                    paused_frame = (timeline, active.frame)
                                active.close()
                            active, active_key, ready = ready, offered_key, None
                            if active.role == "show":
                                paused_frame = None
                        applied_number = number
                        offered = None
                    elif result == "discarded":
                        offered = None
                        if ready is not None:
                            pending = loader.submit(
                                ready.capture_candidate_media, cfg, prepare_cancel,
                            )
                            ready = None
                    elif result == "superseded":
                        if ready is not None and offered_key == key and not holding:
                            pending = loader.submit(ready.capture_candidate_media, cfg, prepare_cancel)
                        elif ready is not None:
                            ready.close()
                        ready = offered = None
                if ready is not None and offered is None and pending_key != key:
                    ready.close()
                    ready = None
                if pending and (pending_key != key or holding) and not abandoned:
                    abandoned = True
                    prepare_cancel.set()
                if holding:
                    if now >= media_wait[1]:
                        if failed_key != (key, cfg["n"]):
                            failed_key = (key, cfg["n"])
                            preparation_failed(
                                cfg["n"], "media transition timed out",
                                active is not None and active.role != "show",
                            )
                    else:
                        if active is None or active.role == "show":
                            handoff.preserve_active(cfg["n"], now, media_wait[1])
                        if held_number != cfg["n"]:
                            report({"n": cfg["n"], "role_phase": "held"})
                            held_number = cfg["n"]
                old_timeline_valid = active_key is not None and (
                    active_key[0] != "show"
                    or active_key[1:3] == timeline
                    and ended != timeline
                )
                if pending and pending.done():
                    try:
                        ready = pending.result()
                        if key != pending_key or abandoned:
                            ready.close()
                            ready = None
                        else:
                            ready.video_worker = video_worker
                            if ready.role == "show" and paused_frame is not None:
                                _, ready.frame = paused_frame
                                ready.last_time = ready.frame.timestamp
                    except Exception as exc:
                        if key == pending_key and not abandoned:
                            if active is None:
                                raise
                            failed_key = (key, cfg["n"])
                            preparation_failed(cfg["n"], exc, old_timeline_valid)
                    pending = None
                if (
                    not holding
                    and not pending
                    and not ready
                    and key != active_key
                    and (key, cfg["n"]) != failed_key
                ):
                    pending_key = key
                    prepare_cancel = Event()
                    pending = loader.submit(
                        Content.prepare, config, cfg, writer._layout, prepare_cancel
                    )
                    abandoned = False
                    prepare_start = now
                preparing = pending is not None or ready is not None
                if preparing and not abandoned and time.monotonic() - prepare_start > PREPARE_TIMEOUT:
                    abandoned = True
                    prepare_cancel.set()
                    handoff.cancel_candidate(cfg["n"])
                    if ready:
                        ready.close()
                        ready = None
                    offered = None
                    if key == pending_key:
                        if active is None:
                            raise TimeoutError("content preparation timed out")
                        failed_key = (key, cfg["n"])
                        preparation_failed(
                            cfg["n"], "content preparation timed out", old_timeline_valid,
                        )
                if not holding and active is not None:
                    deadline = (
                        prepare_start + PREPARE_TIMEOUT
                        if not old_timeline_valid and preparing and not abandoned else None
                    )
                    handoff.preserve_active(cfg["n"], time.monotonic(), deadline)
                if holding and (active is None or active.role == "show"):
                    continue
                current = (ready if offered is None and not holding else None) or active
                if current and (current is ready or active_key == key or old_timeline_valid):
                    target = cfg["target"]
                    if cfg["mode"] == "mic":
                        target = {"kind": "wled", "source_id": cfg.get("mic_sender")}
                    else:
                        target = _audio_target_for_timeline(target, timeline)
                    source_key = (
                        cfg["mode"],
                        target,
                        cfg["seek_generation"]
                        if target.get("kind") == "file"
                        else None,
                    )
                    if source_key != audio_key:
                        audio.configure(cfg["mode"], target)
                        audio_key = source_key
                    try:
                        frame = current.render(audio, cfg)
                        if frame is not None and current is ready:
                            validate_candidate(frame, writer._layout)
                    except MpvIPCError as exc:
                        if current is active or not old_timeline_valid:
                            handoff.invalidate(cfg["n"])
                            if media_error != (cfg["n"], str(exc)):
                                media_error = (cfg["n"], str(exc))
                                report({
                                    "n": cfg["n"], "role_phase": "fault",
                                    "effective_role": "none", "reason": str(exc),
                                    "runtime": dict(current.runtime_status(), media_phase="unavailable"),
                                })
                    except Exception as exc:
                        if current is not ready or active is None:
                            raise
                        ready.close()
                        ready = None
                        failed_key = (key, cfg["n"])
                        preparation_failed(cfg["n"], exc, old_timeline_valid)
                    else:
                        media_error = None
                        if frame is None:
                            ended = timeline
                            if current is ready:
                                ready.close()
                                ready = None
                        else:
                            now = time.monotonic()
                            status = dict(
                                current.audio_status(audio.status()),
                                runtime=dict(
                                    current.runtime_status(),
                                    video_generation=timeline[0], seek_generation=timeline[1],
                                ),
                            )
                            if current is active and (
                                active_key != key or offered is not None
                            ):
                                handoff.refresh_active(
                                    applied_number, current.role, frame, status, now,
                                    request_number=cfg["n"],
                                )
                            elif handoff.publish(
                                cfg["n"], current.role, frame, status, now,
                                check_media=current is ready,
                            ):
                                offered = (cfg["n"], key)
        except Exception as exc:
            failures.append(str(exc))
            stop.set()
        finally:
            audio.close()
            if active:
                active.close()
            if ready:
                ready.close()
            if pending and not pending.cancel():
                prepare_cancel.set()
                pending.add_done_callback(
                    lambda job: job.result().close() if not job.exception() else None
                )
            loader.shutdown(wait=False, cancel_futures=True)

    Thread(target=receive, daemon=True).start()
    worker = Thread(target=produce, daemon=True)
    worker.start()
    last_report = None
    last_report_at = 0.0
    last_committed = None
    last_committed_at = None
    last_sent_at = None
    sequence = None
    ddp = None
    applied_destinations = 0
    software_fault = True
    watchdog_stack = None

    def update_destinations():
        nonlocal applied_destinations
        with lock:
            if applied_destinations != destination_revision:
                if ddp is None:
                    raise RuntimeError("managed sender has no DDP transport")
                ddp.set_destinations(destinations)
                applied_destinations = destination_revision

    try:
        writer.init_outputs()
        ddp = writer._outputs.get("ddp")
        software_fault = False
        while not stop.is_set():
            now = time.monotonic()
            update_destinations()
            item = handoff.sample(now)
            if item is None:
                with lock:
                    number = command.get("n")
                if handoff.needs_black(number):
                    frame = writer._output_transform.generate_safe_frame(
                        timestamp=writer._timestamp,
                        sequence=writer._advance_sequence(),
                        zone_ids=[zone["id"] for zone in writer._zone_defs],
                        strips=writer._strip_defs,
                    )
                    send_all(writer._outputs, writer._physical_mapping.map(frame))
                    last_report = None
            else:
                role, frame, source, n, _, _ = item
                recovering = handoff.needs_black(n)
                physical = map_frame(frame)
                if stop.is_set():
                    continue
                if not handoff.claim(item, now=time.monotonic(), period=period):
                    if not handoff.discard(item):
                        stop.wait(max(0, period - (time.monotonic() - now)))
                        continue
                    fallback = handoff.sample(time.monotonic(), committed_only=True)
                    if fallback is None:
                        stop.wait(max(0, period - (time.monotonic() - now)))
                        continue
                    item = fallback
                    role, frame, source, n, _, _ = item
                    physical = map_frame(frame)
                    if stop.is_set() or not handoff.claim(item, now=time.monotonic()):
                        stop.wait(max(0, period - (time.monotonic() - now)))
                        continue
                sequence = writer._advance_sequence()
                writer._timestamp = frame.timestamp
                physical = replace(physical, sequence=sequence)
                try:
                    send_all(writer._outputs, physical)
                except Exception:
                    software_fault = True
                    raise
                applied_current = handoff.commit(item)
                submitted_at = time.monotonic()
                submissions = {
                    node_id: result for node_id, result in
                    getattr(ddp, "last_node_submission", {}).items()
                    if result["sequence"] == sequence
                }
                if any(result["submitted"] for result in submissions.values()):
                    last_sent_at = submitted_at
                audio = dict(source)
                runtime = audio.pop("runtime", {})
                rendered = (n, role, runtime.get("rendered_at"))
                if applied_current and rendered != last_committed:
                    last_committed = rendered
                    last_committed_at = submitted_at
                identity = (
                    n,
                    role,
                    source.get("phase"),
                    source.get("quality"),
                    source.get("effective"),
                    source.get("silent"),
                    source.get("reason"),
                    runtime.get("media_phase"),
                    runtime.get("video_phase"),
                    runtime.get("video_reason"),
                    applied_destinations,
                )
                if applied_current and (
                    recovering or identity != last_report or now - last_report_at >= 1
                ):
                    report(
                        {
                            "n": n,
                            "role_phase": "applied",
                            "effective_role": role,
                            "audio": audio,
                            "runtime": dict(runtime, committed_at=last_committed_at,
                                            ddp_submitted_at=last_sent_at),
                            "frame_seq": sequence,
                            "submitted_ms": int(time.time() * 1000),
                            "node_submissions": submissions,
                        }
                    )
                    last_report = identity
                    last_report_at = now
            stop.wait(max(0, period - (time.monotonic() - now)))
    except Exception as exc:
        failures.append(str(exc))
        if isinstance(exc, FrameFeedTimeout):
            producer_frame = sys._current_frames().get(worker.ident)
            if producer_frame is not None:
                watchdog_stack = "".join(traceback.format_stack(producer_frame))
    finally:
        stop.set()
        try:
            if ddp is not None:
                update_destinations()
        except (OSError, RuntimeError):
            pass
        writer._shutdown()
        worker.join(timeout=2)
        if not video_worker.close():
            logger.warning("Video decoder is still active after the sender shutdown wait")
    if watchdog_stack:
        logger.error("Lighting producer at output watchdog timeout:\n%s", watchdog_stack)
    if failures:
        report(
            {
                "n": command.get("n"),
                "role_phase": "fault",
                "effective_role": "none",
                "reason": failures[0],
                "software_fault": software_fault or not command,
                "submitted_ms": int(time.time() * 1000),
                "node_submissions": {
                    node_id: result for node_id, result in
                    getattr(ddp, "last_node_submission", {}).items()
                    if result["sequence"] == sequence
                },
                "node_safe_submissions": getattr(ddp, "last_node_safe_submission", {}),
            }
        )
        raise RuntimeError(failures[0])
    if terminal_status:
        report(terminal_status)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    config = Config.get_instance(parser.parse_args().config)
    serve(
        config,
        sys.stdin,
        lambda value: print(json.dumps(value, allow_nan=False), flush=True),
    )
