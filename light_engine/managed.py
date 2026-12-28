"""One Host-owned frame sender with replaceable, output-free content contexts."""

import argparse
from copy import deepcopy
from dataclasses import dataclass, replace
import json
import logging
from math import floor
from pathlib import Path
import sys
from threading import Event, RLock, Thread
import time
import traceback

from light_engine.config import Config
from light_engine.auto_atmosphere import AutoAtmosphere
from light_engine.effects import create_effect
from light_engine.effects.base import apply_common_intensity
from light_engine.engine import Engine, RenderContext
from light_engine.media.latest_work import LatestWorker
from light_engine.media.mpv_adapter import MpvIPCError, MpvState
from light_engine.media.video_presentation import VideoPresentation
from light_engine.media.media_observer import MediaObserver
from light_engine.media.video_worker import VideoWorker
from light_engine.models import AudioInputFrame, EffectContext
from light_engine.motion import CueMotionClock
from light_engine.outputs import send_all
from light_engine.show.compositor import (
    ShowRuntime, TargetResolver, black_base_frame, compose_frame,
    frame_to_contribution, make_scoped_context,
)
from light_engine.show.loader import TargetCatalog, load_show, validate_manual_effect
from light_engine.show.models import TargetSelector


PREPARE_TIMEOUT = 10.0
FRAME_HOLD_TIMEOUT = 0.5
MEDIA_PROGRESS_TIMEOUT = 1.0
# Artistic envelope, independent of the media clock and output watchdog.
AUTO_FADE_SECONDS = 0.7
logger = logging.getLogger(__name__)


class FrameFeedTimeout(TimeoutError):
    """No current frame or producer activity within the output watchdog budget."""


def audio_target(command):
    """Bind media-coupled sources to the playback and seek generations."""
    if command.get("auto_release") is not None:
        return {"kind": "none"}
    if command["mode"] == "mic":
        return {"kind": "wled", "source_id": command.get("mic_sender")}
    target = command["target"]
    if target.get("kind") in {"file", "program_pcm"}:
        return dict(target, timeline=(command["video_generation"], command["seek_generation"]))
    return target


def _without_media(runtime, reason):
    phase = runtime.get("video_phase")
    return dict(runtime, frame_media_position_s=runtime.get("media_position_s"),
                media_phase="unavailable", media_position_s=None, media_observed_at=None,
                media_advanced_at=None, media_reason=reason,
                video_phase="stale" if phase == "fresh" else phase)


def _current_audio(source, command, media_loss):
    target = {key: value for key, value in audio_target(command).items() if key != "pa_cookie"}
    if media_loss is None and source.get("target") == target:
        return source
    return {"mode": command["mode"], "target": target, "effective": None,
            "phase": "waiting" if media_loss else "preparing",
            "quality": "unavailable" if media_loss else "warming", "reason": media_loss}


def content_key(command, role=None):
    """Identity of rendered content, independent of routing and source refreshes."""
    role = command["role"] if role is None else role
    epoch = command.get("output_epoch", 0)
    if role == "auto":
        release = command.get("auto_release")
        if release is not None or not command.get("auto_media"):
            return (role, epoch, release, command.get("auto_phone_device"))
        return (role, epoch, None, command["video_generation"], command["seek_generation"],
                command.get("media_pid"), command.get("media_entry_id"),
                (command.get("show") or {}).get("media_path"), command.get("media_phase", "ready"))
    if role == "show":
        show = command.get("show") or {}
        return (role, epoch, command["video_generation"], command["seek_generation"],
                show.get("show_yaml"), show.get("media_path"), command.get("media_pid"),
                command.get("media_entry_id"))
    if role == "manual":
        return (role, epoch, json.dumps(command.get("targets", []), sort_keys=True))
    return (role, epoch)


@dataclass(frozen=True)
class RenderedFrame:
    key: tuple
    role: str
    frame: object
    source: dict
    number: int
    produced_at: float


@dataclass(frozen=True)
class OutputPolicy:
    destinations: tuple | None
    revision: int
    brightness_zero: bool


class FrameSlot:
    """One-way complete-frame publication and one output authorization owner."""

    def __init__(self):
        self.lock = RLock()
        self.command = {}
        self.latest = None
        self.last_authorized = None
        self.seek_preview = None
        self.seek_timeline = None
        self.seek_deadline = None
        self.producer_tick = None
        self.media_lost_at = None
        self.media_loss_reason = None
        self.destinations = None
        self.destination_revision = 0
        self.ended_timeline = None
        self.release_frame = None
        self.resume_frame = None

    def _effective_command(self):
        command = self.command
        timeline = (command.get("video_generation"), command.get("seek_generation"))
        if command.get("role") == "show" and timeline == self.ended_timeline:
            return dict(command, role=command["role_on_video_end"])
        return command

    def command_snapshot(self):
        with self.lock:
            return self._effective_command()

    def request(self, command):
        with self.lock:
            if command["n"] <= self.command.get("n", 0):
                return False
            previous = self._effective_command()
            old_key = content_key(previous) if previous else None
            new_key = content_key(command)
            if new_key != old_key:
                self.release_frame = None
                self.resume_frame = None
                prior = self.last_authorized
                if (command["role"] == "auto"
                        and prior is not None and prior.role == "auto" and prior.key == old_key
                        and self.latest is not None and self._allowed(prior, time.monotonic())
                        and prior.key[1] == new_key[1] and not previous.get("brightness_zero")):
                    release = command.get("auto_release")
                    if (release is not None and previous.get("auto_release") is None
                            and command.get("auto_release_floor", release) <= previous["n"] <= release):
                        self.release_frame = prior.frame
                    elif (previous.get("auto_release") is not None and release is None
                          and not command.get("auto_media") and command.get("auto_phone_device")
                          and command["auto_phone_device"] == previous.get("auto_phone_device")):
                        self.resume_frame = prior.frame
            elif (command["role"] == "auto" and self.latest is not None
                  and previous.get("target") == command.get("target")
                  and previous.get("mode") == command.get("mode")):
                # Reasserting the same state cannot insert a safe-black frame
                # between two samples of an ongoing fade.
                self.latest = replace(self.latest, number=command["n"])
                if (not previous.get("brightness_zero") and self.last_authorized is not None
                        and self._allowed(self.last_authorized, time.monotonic())):
                    self.last_authorized = replace(self.last_authorized, number=command["n"])
            if previous and previous.get("output_epoch", 0) != command.get("output_epoch", 0):
                self.seek_preview = self.seek_deadline = self.seek_timeline = None
                self.last_authorized = None
            timeline = (command.get("video_generation"), command.get("seek_generation"))
            seek = (command.get("role") == "show"
                    and command.get("media_phase") in ("seeking", "ready", None)
                    and command.get("seek_hold_until") is not None)
            if seek and timeline != self.seek_timeline:
                prior = self.last_authorized
                same_program = (prior is not None and prior.role == "show"
                                and prior.key[1] == command.get("output_epoch", 0)
                                and prior.key[2] == command.get("video_generation")
                                and prior.key[4:] == new_key[4:])
                self.seek_preview = prior if same_program else None
                self.seek_timeline = timeline
                self.seek_deadline = command["seek_hold_until"] if same_program else None
            if (command.get("role") != "show"
                    or command.get("media_phase") == "loading"
                    or self.seek_timeline != timeline):
                self.seek_preview = self.seek_deadline = self.seek_timeline = None
            if command.get("role") not in ("show", "auto") or command.get("media_phase") == "loading":
                self.last_authorized = None
            if old_key != new_key or (command["role"] == "show"
                                     and command.get("media_phase") in ("loading", "seeking")):
                self.latest = None
                self.media_lost_at = None
                self.media_loss_reason = None
            self.command = command
            if command["role"] == "auto" and old_key != new_key:
                self.last_authorized = None
                if self.release_frame is not None or self.resume_frame is not None:
                    self.latest = replace(prior, key=new_key, number=command["n"], source={})
            return True

    def set_destinations(self, destinations):
        with self.lock:
            routes = tuple(sorted(destinations.items()))
            if routes != self.destinations:
                self.destinations = routes
                self.destination_revision += 1

    def output_policy(self):
        with self.lock:
            return OutputPolicy(self.destinations, self.destination_revision,
                                bool(self.command.get("brightness_zero")))

    def tick(self, now):
        with self.lock:
            self.producer_tick = now

    def publish(self, command, role, frame, source, now):
        # PixelFrame and diagnostics are mutable renderer products. The copy
        # transfers a complete snapshot that neither producer nor output mutates.
        item = RenderedFrame(content_key(command, role), role, deepcopy(frame),
                             deepcopy(source), command["n"], now)
        with self.lock:
            current = self._effective_command()
            if (not current or content_key(current) != item.key
                    or (role == "auto" and current["n"] != command["n"])
                    or (role == "show" and current.get("media_phase", "ready") != "ready")):
                return False
            self.latest = replace(item, number=current["n"])
            self.seek_preview = self.seek_deadline = None
            self.media_lost_at = None
            self.media_loss_reason = None
            return True

    def media_unavailable(self, command, now, reason):
        with self.lock:
            current = self._effective_command()
            if self._same_request(current, command):
                if self.media_lost_at is None:
                    self.media_lost_at = now
                self.media_loss_reason = reason
                return self._allowed(self.latest, now) or self._allowed(self.seek_preview, now)
            return False

    def clear(self, command):
        with self.lock:
            current = self._effective_command()
            if self._same_request(current, command):
                self.latest = self.seek_preview = self.seek_deadline = None

    @staticmethod
    def _same_request(current, command):
        return (current and content_key(current) == content_key(command)
                and (command["role"] != "auto" or current["n"] == command["n"]))

    def finish_show(self, command):
        with self.lock:
            if command["n"] == self.command.get("n"):
                self.ended_timeline = (command["video_generation"], command["seek_generation"])
                self.latest = self.seek_preview = self.seek_deadline = None

    def _allowed(self, item, now):
        current = self._effective_command()
        if not current or current["role"] == "none" or item is None:
            return False
        if (item is self.seek_preview and self.seek_deadline is not None
                and now <= self.seek_deadline and current["role"] == "show"
                and item.key[1] == current.get("output_epoch", 0)
                and item.key[2] == current.get("video_generation")
                and item.key[4:] == content_key(current)[4:]):
            return True
        return ((current["role"] != "auto" or item.number == current["n"])
                and (current["role"] != "show" or current.get("media_phase", "ready") == "ready")
                and item.key == content_key(current)
                and (self.media_lost_at is None
                     or now - self.media_lost_at <= FRAME_HOLD_TIMEOUT))

    def sample(self, now):
        with self.lock:
            if self.producer_tick is not None and now - self.producer_tick > FRAME_HOLD_TIMEOUT:
                raise FrameFeedTimeout("lighting producer exceeded the frame hold deadline")
            if self._allowed(self.latest, now):
                return self.latest
            if self._allowed(self.seek_preview, now):
                return self.seek_preview
            return None

    def authorize(self, item, policy, now):
        with self.lock:
            if not self._allowed(item, now):
                return False
            if self.command.get("brightness_zero") and not policy.brightness_zero:
                return False
            if not self.routes_allowed(policy):
                return False
            self.last_authorized = item
            return True

    def routes_allowed(self, policy):
        with self.lock:
            if self.destinations is None or policy.destinations is None:
                return self.destinations == policy.destinations
            current_routes = dict(self.destinations)
            return all(current_routes.get(node) == host for node, host in policy.destinations)

    def report_state(self, item, now):
        with self.lock:
            current = self._effective_command()
            if (not current or item.number != current["n"] or item.key != content_key(current)
                    or not self._allowed(item, now)):
                return None
            return current, self.media_loss_reason


class ManualEffects:
    """Own active manual renderers and motion for each configured target."""

    def __init__(self, layout):
        self.resolver = TargetResolver.from_layout(layout)
        self.controls = None
        self.jobs = {}

    @staticmethod
    def _same_path(previous, current):
        defaults = {
            "chase": {"direction": "forward"},
            "comet": {"count": 1, "trajectory": "wrap", "phase_spacing": None},
            "flowing_bands": {"direction": "forward"},
            "history_stream": {"direction": "forward"},
            "single_dot": {"direction": "forward"},
        }.get(current.id, {})
        return all(previous.params.get(key, default) == current.params.get(key, default)
                   for key, default in defaults.items())

    def render(self, ctx, base, targets):
        if targets != self.controls:
            jobs = {}
            occurrences = {}
            for entry in targets:
                target_id = entry["target_id"]
                occurrence = occurrences.get(target_id, 0)
                occurrences[target_id] = occurrence + 1
                key = target_id, occurrence
                spec, color = validate_manual_effect(entry)
                prior = self.jobs.get(key)
                if (prior is not None and prior[0].name == spec.id
                        and self._same_path(prior[4], spec)):
                    effect, resolved, started, clock, old_spec, _ = prior
                    clock.advance(ctx.timestamp - started, min(10.0, old_spec.speed))
                else:
                    effect = create_effect(spec.id)
                    resolved = self.resolver.resolve(TargetSelector(kind="digital_strip", id=target_id))
                    started, clock = ctx.timestamp, CueMotionClock()
                jobs[key] = effect, resolved, started, clock, spec, color
            self.jobs = jobs
            self.controls = deepcopy(targets)

        contributions = []
        for index, (effect, target, started, clock, spec, color) in enumerate(self.jobs.values()):
            scoped = make_scoped_context(ctx, target, declaration_index=index)
            local = ctx.timestamp - started
            speed = min(10.0, spec.speed)
            cue_id = f"manual_{index}"
            params = dict(scoped.mode_parameters)
            params.update(spec.params)
            params.update(cue_local_time=local, cue_id=cue_id, color=color)
            scoped = replace(scoped, speed=speed, intensity=min(10.0, spec.intensity),
                             motion=clock.advance(local, speed), mode_parameters=params)
            frame = effect.process(scoped)
            contributions.append(frame_to_contribution(frame, resolved=target, cue_id=cue_id,
                                                       priority=0, declaration_index=index, blend="replace"))
        return compose_frame(base, contributions)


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
    def __init__(self, config, command, layout, *, definition=None, video_worker=None, media_observer=None):
        self.renderer = RenderContext(config, layout)
        self.role = command["role"]
        self.start = time.perf_counter()
        self.audio_started_ns = time.monotonic_ns()
        self.last_time = None
        self.frame = None
        self.duration = None
        self.media_observer = media_observer
        self.video_worker = video_worker
        self.video_path = None
        self.video_key = content_key(command)
        self.video_period = 1 / self.renderer._video_fps if self.renderer._video_fps > 0 else 0.1
        self.video = VideoPresentation(self.video_period)
        self.video_job = None
        self.video_requested_tick = None
        self.video_epoch = 0
        self.video_stream_index = None
        self.video_error = None
        self.video_retry_at = None
        self.frozen = False
        self.repeated = False
        self.frame_audio = None
        self.paused = False
        self.media = None
        self.media_phase = "independent"
        self.last_advanced_at = None
        self.playing_since = None
        self.last_rendered_at = None
        self.show = None
        self.manual_effects = None
        self.music_clock = CueMotionClock() if self.role == "music" else None
        if self.role == "auto":
            self.atmosphere = AutoAtmosphere(layout)
            self.live_phone = None
            self.auto_target = TargetResolver.from_layout(layout).resolve(TargetSelector(kind="all"))
            self.resume_base = None
            self.fade_base = None
            self.gain = 1.0 if command.get("auto_media") or command.get("auto_release") is not None else 0.0
            self.release_done = False
            self.connection = None
            if command.get("auto_media"):
                self.video_path = command["show"]["media_path"]
        elif self.role == "show":
            if definition is None:
                raise ValueError("Show rendering requires a prepared definition")
            self.show = definition
            self.duration = definition.duration
            path = command["show"].get("media_path")
            if path and Path(path).suffix.lower() in (".mp4", ".mkv", ".mov"):
                self.video_path = path
        elif self.role == "manual":
            self.manual_effects = ManualEffects(layout)
        elif self.role != "music":
            raise ValueError("unknown content role")

    def close(self):
        if self.video_worker is not None and self.video_path is not None:
            self.video_worker.retire((self.video_key, self.video_epoch))

    def _discard_video(self):
        self.close()
        self.video_epoch += 1
        self.video_job = self.video_requested_tick = self.video_error = None
        self.video_retry_at = None
        self.video.reset()
        self.renderer._latest_video = None

    def _refresh_video(self, position, stream_index):
        if self.video_path is None or self.video_worker is None:
            return
        if stream_index != self.video_stream_index:
            self._discard_video()
            self.video_stream_index = stream_index
        if stream_index is None:
            return
        sample = None
        if self.video_job is not None and self.video_job.done():
            result = self.video_job
            self.video_job = None
            if not result.cancelled():
                try:
                    sample = result.result()
                except Exception as exc:
                    self.video_error = str(exc)
                    if self.role == "auto" and self.media is not None and self.media.paused:
                        # A paused clock never reaches the next media tick.
                        # Retry the failed read at the configured sampling cadence.
                        self.video_retry_at = time.monotonic() + self.video_period
                else:
                    self.video_error = None
        self.video.update(position, sample, error=self.video_error)
        self.renderer._latest_video = self.video.features
        # Keep the media-time sampling grid even when render observations
        # straddle a boundary or mpv rounds playback-time to microseconds.
        # Missed intervals are skipped while the one in-flight read completes.
        tick = floor((position + 1e-6) / self.video_period)
        if not self.video.ended and self.video_job is None and (
            self.video_requested_tick is None or tick > self.video_requested_tick
            or (self.video_retry_at is not None and time.monotonic() >= self.video_retry_at)
        ):
            result = self.video_worker.submit_frame(
                self.video_path, (self.video_key, self.video_epoch), position, stream_index=stream_index,
            )
            if result is not None:
                self.video_retry_at = None
                self.video_requested_tick = tick
                self.video_job = result

    @classmethod
    def prepare(cls, config, command, layout, cancelled=None):
        """Read the Show definition without touching runtime resources."""
        definition = load_show(Path(command["show"]["show_yaml"]), TargetCatalog.from_layout(layout))
        if cancelled is not None and cancelled.is_set():
            raise RuntimeError("content preparation cancelled")
        return definition

    def _observe_media_clock(self, media):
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
        rewound = self.video.position is not None and media.position < self.video.position
        jumped = (
            previous is not None and (
                media.position < previous.position
                or media.position - previous.position > observed_at - previous.observed_at + 0.25
            )
        )
        if rewound or jumped:
            self.renderer._reset_content_timeline(reset_video=False)
            self._discard_video()
            self.last_time = self.frame = None

    def runtime_status(self):
        return {
            "media_phase": self.media_phase,
            "media_position_s": self.media.position if self.media is not None else None,
            "media_observed_at": self.media.observed_at if self.media is not None else None,
            "media_advanced_at": self.last_advanced_at,
            "rendered_at": self.last_rendered_at,
            "video_phase": self.video.phase if self.video_path is not None else "not_required",
            "video_position_s": self.video.position,
            "video_frame_position_s": self.video.features.timestamp if self.video.features is not None else None,
            "video_stream_index": self.video_stream_index,
            "video_age_s": self.video.age_s,
            "video_sampled_at": self.video.sampled_at,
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
        observation = self.media_observer.snapshot() if self.media_observer is not None else None
        timeline = (command.get("video_generation"), command.get("seek_generation"))
        media = observation.state if observation is not None and observation.timeline == timeline else None
        if self.role == "auto":
            return self._render_auto(audio, command, observation, media)
        clock = (command.get("show") or {}).get("_show_clock")
        if self.role == "show" and clock:
            # Host 和引擎共享系统单调时钟，发送进程重启也不会让节目从头开始。
            offset_ms, started = clock
            now = time.monotonic()
            elapsed = 0.0 if started is None else now - started
            media = MpvState(offset_ms / 1000 + elapsed, started is None, False, now)
        if self.role == "show" and media is None:
            raise MpvIPCError(observation.reason if observation and observation.reason
                              else "current media observation is unavailable")
        video_changed = False
        if self.role == "show":
            if media.ended or media.position >= self.duration:
                return None
            self._observe_media_clock(media)
            self.paused = media.paused
            t = media.position
            if self.video_worker is not None:
                previous_video, previous_weight = self.video.features, self.video.weight
                self._refresh_video(t, getattr(observation, "video_stream_index", None))
                video_changed = self.video.features is not previous_video or self.video.weight != previous_weight
        else:
            t = time.perf_counter() - self.start
        self.frozen = False
        self.repeated = False
        if (
            self.role == "show"
            and self.frame is not None
            and self.last_time == t
        ):
            self.repeated = True
            self.frozen = self.paused
        audio_position = media.position if media else t
        if media is None and command["target"].get("kind") == "file":
            audio_position = None
        audio_frame = audio.poll(audio_position, accept_events=not self.paused,
                                 render=not self.repeated, content_started_ns=self.audio_started_ns)
        if self.repeated:
            if not video_changed:
                return self._frame_with_observation()
        e = self.renderer
        if self.show is not None:
            e.set_show_runtime(ShowRuntime.from_layout(self.show, e._layout))
            self.show = None
        elif e._effect is None and self.role == "music":
            e.set_effect("audio_pulse")
        dt = 1 / e._output_fps if self.last_time is None else max(0, t - self.last_time)
        if self.last_time is not None and t < self.last_time:
            e._reset_content_timeline(reset_video=False)
            dt = 1/e._output_fps
        self.last_time = t
        e._timestamp = t
        ctx = EffectContext(
            timestamp=t,
            delta_time=min(0.25, dt),
            sequence=0,
            video_features=e._latest_video,
            video_color_weight=self.video.weight if self.video_path is not None else 1.0,
            video_input=self.video.color_input,
            audio_input=audio_frame,
            realtime=True,
            mode_parameters={"strip_defs": e._strip_defs, "zone_defs": e._zone_defs},
        )
        if e._show_runtime or self.manual_effects is not None:
            base = black_base_frame(
                timestamp=ctx.timestamp,
                sequence=0,
                analog_zones=e._layout.zones,
                digital_strips=e._layout.strips,
            )
            if self.manual_effects is not None:
                self.frame = self.manual_effects.render(ctx, base, command["targets"])
            else:
                self.frame = e._show_runtime.render(ctx, base, refresh_video=self.repeated)
        else:
            ctx = replace(ctx, motion=self.music_clock.advance(t, ctx.speed),
                          mode_parameters=dict(ctx.mode_parameters, cue_local_time=t))
            self.frame = e._effect.process(ctx)
        self.last_rendered_at = time.monotonic()
        return self._frame_with_observation()

    def _render_auto(self, audio, command, observation, media):
        now = time.perf_counter() - self.start
        dt = 0.0 if self.last_time is None else max(0.0, now - self.last_time)
        self.last_time = now
        self.last_rendered_at = time.monotonic()
        releasing = command.get("auto_release") is not None
        ready = command.get("auto_media") and command.get("media_phase", "ready") == "ready"
        if not ready or releasing:
            media = None
        if media is not None and not media.ended:
            if self.connection != observation.connection_generation:
                self._discard_video()
                self.connection = observation.connection_generation
            self._observe_media_clock(media)
            self._refresh_video(media.position, observation.video_stream_index)
        else:
            if self.connection is not None:
                self._discard_video()
                self.connection = None
            self.media = None
            self.media_phase = "independent"
            if command.get("auto_media"):
                self.media_phase = "unavailable" if ready else command.get("media_phase", "loading")
        paused = bool(command.get("auto_paused") or (media and media.paused))
        position = self.media.position if self.media else None
        kind = audio_target(command)["kind"]
        eligible = not releasing
        if kind == "file":
            eligible = position is not None and not paused
        elif kind == "program_pcm":
            # The Host supplies the verified selected stream. A missing IPC
            # sample alone does not revoke its monotonic capture clock.
            eligible = (ready and command.get("program_playing", False) and not paused
                        and not (media and media.ended)
                        and getattr(observation, "quality", None) != "seeking")
        batch = audio.poll(position, accept_events=eligible, content_started_ns=self.audio_started_ns)
        active = eligible and batch.features is not None
        self.auto_has_content = active or self.video.features is not None
        self.live_phone = command["target"] if active and kind == "phone_pcm" else None
        if not eligible:
            batch = AudioInputFrame(polled_ns=batch.polled_ns, events_eligible=False)

        # A pause of an audio-only programme has no picture to hold. Keep a
        # snapshot for its envelope, never re-read samples on a retired timeline.
        audio_pause = position is not None and paused and self.video_stream_index is None
        fading = releasing or (not active and (
            audio_pause or (self.fade_base is not None and self.video.features is None)
        ))
        if fading:
            if self.fade_base is None:
                self.fade_base = self.frame
                self.resume_base = None
                self.gain = 1.0
            self.gain = max(0.0, self.gain - dt / AUTO_FADE_SECONDS) if self.fade_base else 0.0
            self.release_done = releasing and self.gain == 0
            if self.fade_base is not None:
                self.auto_has_content = self.gain > 0
                self.frame = apply_common_intensity(self.fade_base, self.gain)
                return self.frame
        elif active or self.video.features is not None:
            if self.fade_base is not None:
                # Resume from the actual partially faded picture even while
                # the new source's energy history is still starting up.
                self.resume_base = self.frame
                self.gain = 0.0
            self.fade_base = None
            self.gain = min(1.0, self.gain + dt / AUTO_FADE_SECONDS)
        elif ready and position is None:
            raise MpvIPCError(getattr(observation, "reason", None) or "current media observation is unavailable")

        ctx = EffectContext(
            timestamp=now, delta_time=dt, sequence=0, audio_input=batch, realtime=True,
            video_features=self.video.features, video_color_weight=self.video.weight,
            video_input=self.video.color_input,
            mode_parameters={"media_position": position},
        )
        result = self.atmosphere.render(ctx, video_paused=paused, audio_active=active)
        if self.resume_base is not None and self.gain < 1:
            base = replace(self.resume_base, timestamp=result.timestamp, sequence=result.sequence)
            result = compose_frame(base, [frame_to_contribution(
                result, resolved=self.auto_target, cue_id="auto-resume", priority=0,
                declaration_index=0, blend="replace", weight=self.gain,
            )])
        else:
            self.resume_base = None
            result = apply_common_intensity(result, self.gain)
        self.frame = replace(result, timestamp=position if position is not None else now)
        return self.frame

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


class ReportWriter:
    """A slow diagnostic reader cannot stall the hardware output loop."""

    def __init__(self, write):
        from collections import OrderedDict
        from threading import Condition
        self.changed = Condition()
        self.pending = OrderedDict()
        self.closed = False
        self.write = write
        self.thread = Thread(target=self._run, name="managed-report", daemon=True)
        self.thread.start()

    def publish(self, value):
        key = (value.get("operation_id", value.get("n")), value.get("role_phase"))
        with self.changed:
            self.pending[key] = value
            self.pending.move_to_end(key)
            while len(self.pending) > 32:
                self.pending.popitem(last=False)
            self.changed.notify()

    def _run(self):
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.pending or self.closed)
                if not self.pending:
                    return
                _, value = self.pending.popitem(last=False)
            try:
                self.write(value)
            except (BrokenPipeError, OSError):
                return

    def close(self):
        with self.changed:
            self.closed = True
            self.changed.notify_all()
        self.thread.join(timeout=0.25)


def serve(config, commands, report):
    from light_engine.analysis.audio_provider import AudioProvider

    writer = Engine(config)
    slot = FrameSlot()
    stop = Event()
    failures = []
    terminal = {}
    period = 1 / writer._output_fps
    video_worker = VideoWorker(config)
    definition_worker = LatestWorker("managed-show-definition")
    audio = AudioProvider(config)
    media_observer = MediaObserver()
    zero_transform = replace(writer._output_transform, global_brightness=0.0)
    node_ids = {str(node.node_id) for node in writer._layout.digital_nodes}

    def message(cfg, **values):
        result = dict(n=cfg.get("n"), **values)
        if "operation_id" in cfg:
            result["operation_id"] = cfg["operation_id"]
        return result

    def receive():
        try:
            for raw in commands:
                if len(raw) > 262144:
                    raise ValueError("managed command exceeds limit")
                value = json.loads(raw)
                routes = value.get("ddp_destinations")
                if routes is not None and (
                    not isinstance(routes, dict) or not routes.keys() <= node_ids
                    or any(not isinstance(host, str) or not host for host in routes.values())
                ):
                    raise ValueError("invalid managed DDP destinations")
                # One short lock applies control and its route snapshot together.
                with slot.lock:
                    if "n" in value and slot.request(value):
                        media_observer.configure(value)
                    if routes is not None:
                        slot.set_destinations({int(node): host for node, host in routes.items()})
        except Exception as exc:
            failures.append(str(exc))
        finally:
            stop.set()

    def produce():
        active = None
        active_key = None
        pending = None
        pending_key = None
        cancelled = None
        prepare_start = None
        failed = None
        media_error = None
        scheduled = time.perf_counter()
        try:
            while not stop.is_set():
                now = time.perf_counter()
                if now > scheduled:
                    scheduled += floor((now - scheduled) / period) * period
                if stop.wait(max(0, scheduled - now)):
                    break
                scheduled += period
                cfg = slot.command_snapshot()
                if not cfg:
                    continue
                if slot.producer_tick is None:
                    slot.tick(time.monotonic())
                key = content_key(cfg)
                operation = cfg["n"] if cfg["role"] == "auto" else cfg.get("operation_id", cfg["n"])
                if cfg["role"] == "none":
                    terminal.update(message(cfg, role_phase="idle", effective_role="none",
                                            reason="content finished"))
                    stop.set()
                    break
                continuing_phone = None
                if active is not None and key != active_key:
                    if key[0] == active_key[0] == "manual" and key[1] == active_key[1]:
                        # Publication still validates the complete new command.
                        # Retain the producer's compatible per-target renderers.
                        active_key = key
                    else:
                        if (key[0] == active_key[0] == "auto" and key[1] == active_key[1]
                                and active.live_phone is not None and active.live_phone == audio_target(cfg)):
                            continuing_phone = active
                        active.close()
                        active = active_key = None
                if pending is not None and pending_key != key:
                    cancelled.set()
                    pending.cancel()
                    pending = None
                if pending is not None and pending.done():
                    try:
                        definition = pending.result()
                        active = Content(config, cfg, writer._layout, definition=definition,
                                         video_worker=video_worker, media_observer=media_observer)
                        active_key = key
                    except Exception as exc:
                        failed = (key, operation)
                        slot.clear(cfg)
                        report(message(cfg, role_phase="fault", effective_role="none", reason=str(exc)))
                    pending = None
                phase = cfg.get("media_phase", "ready") if cfg["role"] == "show" else "ready"
                if phase != "ready":
                    audio.configure("none", {"kind": "none"})
                    slot.tick(time.monotonic())
                    continue
                if active is None and failed != (key, operation):
                    if cfg["role"] != "show":
                        # An obsolete media Future never owns independent-role admission.
                        active = Content(config, cfg, writer._layout, media_observer=media_observer,
                                         video_worker=video_worker)
                        if cfg["role"] == "auto":
                            if continuing_phone is not None:
                                active.atmosphere.continue_motion_from(continuing_phone.atmosphere)
                                active.audio_started_ns = continuing_phone.audio_started_ns
                                active.gain = continuing_phone.gain
                            with slot.lock:
                                if content_key(slot.command) == key:
                                    active.fade_base = slot.release_frame or slot.resume_frame
                                    if slot.resume_frame is not None:
                                        active.frame = slot.resume_frame
                                        active.gain = 1.0
                        active_key = key
                    elif pending is None:
                        pending_key = key
                        cancelled = Event()
                        prepare_start = time.monotonic()
                        pending = definition_worker.submit(Content.prepare, config, cfg, writer._layout, cancelled)
                if pending is not None and pending_key == key and not cancelled.is_set():
                    if time.monotonic() - prepare_start > PREPARE_TIMEOUT:
                        cancelled.set()
                        pending.cancel()
                        pending = None
                        failed = (key, operation)
                        slot.clear(cfg)
                        report(message(cfg, role_phase="fault", effective_role="none",
                                       reason="content preparation timed out"))
                if active is not None and active_key == key:
                    timeline = (cfg["video_generation"], cfg["seek_generation"])
                    audio.configure(cfg["mode"], audio_target(cfg))
                    try:
                        frame = active.render(audio, cfg)
                        if frame is not None:
                            validate_candidate(frame, writer._layout)
                    except MpvIPCError as exc:
                        holding = slot.media_unavailable(cfg, time.monotonic(), str(exc))
                        phase = "holding" if holding else "preparing" if active.frame is None else "fault"
                        if not holding and media_error != (cfg["n"], phase, str(exc)):
                            report(message(cfg, role_phase=phase,
                                           effective_role="none", reason=str(exc),
                                           runtime=_without_media(active.runtime_status(), str(exc))))
                        media_error = cfg["n"], phase, str(exc)
                    except Exception as exc:
                        slot.clear(cfg)
                        failed = (key, operation)
                        active.close()
                        active = active_key = None
                        report(message(cfg, role_phase="fault", effective_role="none", reason=str(exc)))
                    else:
                        media_error = None
                        if frame is None:
                            slot.finish_show(cfg)
                            active.close()
                            active = active_key = None
                        else:
                            source = dict(active.audio_status(audio.status()), runtime=dict(
                                active.runtime_status(), video_generation=timeline[0],
                                seek_generation=timeline[1]))
                            if active.role == "auto":
                                source["auto_has_content"] = active.auto_has_content
                            if active.role == "auto" and active.release_done:
                                source["auto_release_completed"] = cfg["auto_release"]
                            slot.publish(cfg, active.role, frame, source, time.monotonic())
                slot.tick(time.monotonic())
        except Exception as exc:
            failures.append(str(exc))
            stop.set()
        finally:
            if active is not None:
                active.close()
            if pending is not None:
                cancelled.set()
                pending.cancel()

    Thread(target=receive, name="managed-commands", daemon=True).start()
    worker = Thread(target=produce, name="managed-producer", daemon=True)
    worker.start()
    last_report = None
    last_report_at = 0.0
    last_rendered = None
    last_committed_at = None
    sequence = None
    ddp = None
    applied_routes = -1
    software_fault = True
    watchdog_stack = None
    scheduled = time.perf_counter()

    def apply_routes(policy):
        nonlocal applied_routes
        if policy.revision != applied_routes:
            if policy.destinations is not None:
                if ddp is None:
                    raise RuntimeError("managed sender has no DDP transport")
                ddp.set_destinations(dict(policy.destinations))
            applied_routes = policy.revision

    def safe_frame(policy):
        frame = writer._output_transform.generate_safe_frame(
            timestamp=writer._timestamp, sequence=writer._advance_sequence(),
            zone_ids=[zone["id"] for zone in writer._zone_defs], strips=writer._strip_defs)
        physical = writer._physical_mapping.map(frame)
        if slot.routes_allowed(policy):
            send_all(writer._outputs, physical)

    try:
        writer.init_outputs()
        ddp = writer._outputs.get("ddp")
        software_fault = False
        while not stop.is_set():
            now = time.monotonic()
            cfg = slot.command_snapshot()
            if cfg.get("role") == "none":
                terminal.update(message(cfg, role_phase="idle", effective_role="none",
                                        reason="content finished"))
                break
            policy = slot.output_policy()
            apply_routes(policy)
            item = slot.sample(now)
            if item is None:
                if cfg:
                    safe_frame(policy)
            else:
                transform = zero_transform if policy.brightness_zero else writer._output_transform
                physical = writer._physical_mapping.map(transform.apply_to_frame(item.frame))
                if not stop.is_set() and slot.authorize(item, policy, time.monotonic()):
                    sequence = writer._advance_sequence()
                    writer._timestamp = item.frame.timestamp
                    try:
                        send_all(writer._outputs, replace(physical, sequence=sequence))
                    except Exception:
                        software_fault = True
                        raise
                    submitted = time.monotonic()
                    routes = slot.output_policy().destinations
                    current_routes = dict(routes) if routes is not None else None
                    submissions = {node: value for node, value in
                                   getattr(ddp, "last_node_submission", {}).items()
                                   if value["sequence"] == sequence and (current_routes is None
                                       or current_routes.get(node) == value["host"])}
                    state = slot.report_state(item, submitted)
                    if state is not None:
                        current, media_loss = state
                        source = deepcopy(item.source)
                        runtime = source.pop("runtime", {})
                        completed = source.pop("auto_release_completed", None)
                        rendered = (item.key, runtime.get("rendered_at"))
                        if rendered != last_rendered:
                            last_rendered, last_committed_at = rendered, submitted
                        if media_loss is not None:
                            runtime = _without_media(runtime, media_loss)
                        # 无有效输入时只提交黑帧并保留采集，来源恢复后照常接续。
                        effective = item.role if source.pop("auto_has_content", True) else "none"
                        source = _current_audio(source, current, media_loss)
                        identity = (current.get("n"), effective, source.get("phase"), source.get("quality"),
                                    source.get("effective"), source.get("silent"), source.get("reason"),
                                    runtime.get("media_phase"), runtime.get("video_phase"), applied_routes, completed)
                        if identity != last_report or now-last_report_at >= 1:
                            network_at = submitted if any(value["submitted"] for value in submissions.values()) else None
                            report(message(current, role_phase="applied", effective_role=effective, audio=source,
                                           **({"auto_release_completed": completed} if completed is not None else {}),
                                           runtime=dict(runtime, committed_at=last_committed_at,
                                                        ddp_submitted_at=network_at),
                                           frame_seq=sequence, submitted_ms=int(time.time()*1000),
                                           route_revision=policy.revision, node_submissions=submissions))
                            last_report, last_report_at = identity, now
            scheduled += period
            remaining = scheduled - time.perf_counter()
            if remaining < 0:
                scheduled += floor(-remaining / period) * period
            stop.wait(max(0, remaining))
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
                apply_routes(slot.output_policy())
        except (OSError, RuntimeError):
            pass
        writer._shutdown()
        # Terminal facts follow writer release, before waiting for input resources.
        current = slot.command_snapshot()
        if failures:
            report(message(current, role_phase="fault", effective_role="none", reason=failures[0],
                           software_fault=software_fault or not current,
                           submitted_ms=int(time.time()*1000),
                           node_safe_submissions=getattr(ddp, "last_node_safe_submission", {})))
        elif terminal:
            report(dict(terminal))
        if not media_observer.close():
            logger.warning("Media observer has not finished after output shutdown")
        worker.join(timeout=2)
        if not definition_worker.close():
            logger.warning("Show definition worker is still active after output shutdown")
        if not video_worker.close():
            logger.warning("Video decoder is still active after the sender shutdown wait")
        if not audio.close():
            logger.warning("Audio resources are still active after output shutdown")
    if watchdog_stack:
        logger.error("Lighting producer at output watchdog timeout:\\n%s", watchdog_stack)
    if failures:
        raise RuntimeError(failures[0])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    config = Config.get_instance(parser.parse_args().config)
    reporter = ReportWriter(lambda value: print(json.dumps(value, allow_nan=False), flush=True))
    try:
        serve(config, sys.stdin, reporter.publish)
    finally:
        reporter.close()
