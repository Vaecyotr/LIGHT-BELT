"""Core engine: unified timeline, feature fusion, effect management, output routing."""

from __future__ import annotations

import logging
import math
import time
from collections import deque
from dataclasses import replace
from typing import Callable, Optional

import numpy as np

from light_engine.analysis import (
    AudioAnalyzer,
    MusicControlAnalyzer,
    VideoAnalyzer,
    WledAudioSyncV2Source,
)
from light_engine.clock import Clock, ClockError, MediaEnded, MpvIPCClock, OfflineRenderClock
from light_engine.config import Config
from light_engine.effects.base import BaseEffect, create_effect, list_effects
from light_engine.mapping import Layout, ZoneDef, PhysicalMapping
from light_engine.media import AudioReader, VideoReader
from light_engine.models import (
    AudioFeatures,
    AudioInputFrame,
    AudioObservation,
    EffectContext,
    MusicControlState,
    PixelFrame,
    VideoFeatures,
)
from light_engine.motion import CueMotionClock
from light_engine.outputs import (
    LightOutput,
    create_outputs,
    open_all,
    send_all,
    close_all,
    health_summary,
)
from light_engine.outputs.transform import OutputTransform
from light_engine.data.generators import SyntheticDataSource
from light_engine.show.compositor import ShowRuntime, black_base_frame

logger = logging.getLogger(__name__)

_SEQUENCE_MODULUS = 1 << 32


class RenderContext:
    """Media reader, analysis, and effect state for one rendered role."""

    def __init__(self, config: Config, layout: Layout | None = None):
        self._config = config
        self._layout = layout if layout is not None else Layout.from_config(config)
        self._output_fps = config.get("system.output_fps", 30.0)
        self._video_fps = config.get("system.video_analysis_fps", 10.0)
        self._video_analyzer: Optional[VideoAnalyzer] = None
        self._video_reader: Optional[VideoReader] = None
        self._effect: Optional[BaseEffect] = None
        self._effect_name = ""
        self._show_runtime: Optional[ShowRuntime] = None
        self._latest_video: Optional[VideoFeatures] = None
        self._timestamp = 0.0
        self._diagnostics: dict = {"mode": "", "last_error": None}

        # Strip and zone definitions for effects
        self._strip_defs = [
            {
                "id": s.id,
                "pixel_count": s.pixel_count,
                "video_zone": s.video_zone,
                "direction": s.direction,
            }
            for s in self._layout.strips
        ]
        self._zone_defs = [
            {
                "id": z.id,
                "video_zone": z.video_zone,
                "direction": z.direction,
            }
            for z in self._layout.zones
        ]

    def load_video(self, path: str) -> None:
        """Load a video file for analysis."""
        reader = VideoReader(path)
        try:
            reader.open()
        except Exception as exc:
            reader.close()
            self._diagnostics["last_error"] = f"Video input failed: {exc}"
            raise
        if self._video_reader is not None:
            self._video_reader.close()
        self._video_reader = reader
        self._video_analyzer = VideoAnalyzer(self._config)

    def set_effect(self, name: str) -> BaseEffect:
        """Set the active lighting effect."""
        self._effect = create_effect(name)
        self._effect_name = name
        self._show_runtime = None
        self._diagnostics["mode"] = name
        logger.info("Effect set to: %s", name)
        return self._effect

    def set_show_runtime(self, runtime: ShowRuntime) -> None:
        """Use an explicit show runtime instead of the single-effect path."""
        self._show_runtime = runtime
        self._effect = None
        self._effect_name = runtime.show.id
        self._diagnostics["mode"] = runtime.show.id

    def _reset_content_timeline(self, *, reset_video: bool = True) -> None:
        if reset_video and self._video_analyzer is not None and hasattr(self._video_analyzer, "reset"):
            self._video_analyzer.reset()
        if self._effect is not None:
            self._effect.reset()
        if self._show_runtime is not None:
            self._show_runtime.reset()
        self._latest_video = None

    def _get_video_features(
        self, position: float | None = None, *, continuous: bool = False,
    ) -> Optional[VideoFeatures]:
        """Get latest video features from the current media reader."""
        position = self._timestamp if position is None else position
        if self._video_reader is not None:
            if self._video_analyzer is None:
                raise RuntimeError("Video reader is active without a video analyzer")
            frame = self._video_reader.read_frame(position, continuous=continuous)
            if frame is None:
                if position >= self._video_reader.duration:
                    return None
                raise RuntimeError(
                    f"Video frame decoding failed at {position:.3f}s"
                )
            return self._video_analyzer.analyze(frame, self._video_reader.frame_position)
        return None


class Engine(RenderContext):
    """Main lighting engine orchestrating analysis, effects, and output."""

    def __init__(
        self,
        config: Optional[Config] = None,
        clock: Optional[Clock] = None,
        *,
        sequence_seed: Optional[int] = None,
        live_audio_source: Optional[WledAudioSyncV2Source] = None,
    ):
        if config is None:
            config = Config.get_instance()
        super().__init__(config)

        # Rates
        self._audio_fps = config.get("system.audio_update_fps", 60.0)

        # Layout
        self._physical_mapping = PhysicalMapping(self._layout)

        # Analyzers (lazy init)
        self._audio_analyzer: Optional[AudioAnalyzer] = None
        self._music_control_analyzer = MusicControlAnalyzer()

        audio_source_config = config.get("system.audio.source", {})
        self._live_audio_source: Optional[WledAudioSyncV2Source] = live_audio_source
        if self._live_audio_source is None and audio_source_config.get("kind") == "wled_audio_sync_v2":
            self._live_audio_source = WledAudioSyncV2Source(
                multicast_group=audio_source_config["multicast_group"],
                port=audio_source_config["port"],
                interface=audio_source_config["interface_ipv4"],
                stale_after=audio_source_config["stale_after_ms"] / 1000.0,
                drain_budget=64,
            )
        self._live_audio_was_stale = True

        # Media readers
        self._audio_reader: Optional[AudioReader] = None
        self._media_closed = False

        # Data source
        self._data_source: Optional[SyntheticDataSource] = None

        # Outputs
        self._outputs: dict[str, LightOutput] = {}
        transform_config = config.get("outputs.transform", {})
        self._output_transform = OutputTransform(
            global_brightness=config.get("system.smoothing.max_brightness", 0.85),
            gamma=config.get("system.smoothing.gamma", 1.0),
            power_limit=transform_config.get("power_limit", 5.0),
            per_zone_warm_bias=transform_config.get("per_zone_warm_bias", {}),
            per_zone_cool_bias=transform_config.get("per_zone_cool_bias", {}),
        )
        self._clock: Clock = clock or OfflineRenderClock(fps=self._output_fps)

        # State
        self._running = False
        self._last_clock_time: float = self._clock.now()
        self._frame_count: int = 0
        if sequence_seed is None:
            sequence_seed = 0
        if not isinstance(sequence_seed, int) or not 0 <= sequence_seed < _SEQUENCE_MODULUS:
            raise ValueError("sequence_seed must be a uint32")
        self._sequence_seed: int = sequence_seed
        self._sequence: int = sequence_seed
        self._fps_stats: deque[float] = deque(maxlen=3600)
        self._processing_time = 0.0
        self._run_start_wall: float = 0.0
        self._run_end_wall: float = 0.0

        # Latest features
        self._latest_audio: Optional[AudioFeatures] = None
        self._latest_audio_input: AudioInputFrame | None = None
        self._audio_epoch = 0
        self._audio_sample = 0
        self._latest_music_control_state: Optional[MusicControlState] = None

        # Diagnostic state
        self._diagnostics: dict = {
            "running": False,
            "mode": "",
            "fps": 0.0,
            "media_position": 0.0,
            "video_available": False,
            "audio_available": False,
            "output_health": {},
            "last_error": None,
        }

    # ---- Setup methods ----

    def use_synthetic(self, seed: int = 42) -> None:
        """Use synthetic/generative data for demo/testing."""
        self._data_source = SyntheticDataSource(seed=seed)

    def load_audio(self, path: str) -> None:
        """Load an audio file for analysis."""
        reader = AudioReader(path).open()
        if self._audio_reader is not None:
            self._audio_reader.close()
        self._audio_reader = reader
        self._audio_analyzer = AudioAnalyzer(self._config)

    def reset(self) -> None:
        """Explicitly reset stateful runtime components before replaying from start."""
        self._handle_timeline_reset()
        self._timestamp = 0.0
        self._last_clock_time = self._clock.now()

    def init_outputs(self) -> None:
        """Initialize output backends from config."""
        self._outputs = create_outputs(self._config)
        open_all(self._outputs)

    def _begin_run_session(self) -> None:
        """Reset Engine-owned state and reopen outputs for one Host session."""
        if isinstance(self._clock, OfflineRenderClock):
            self._clock.reset()
        if self._media_closed:
            if self._video_reader is not None:
                self._video_reader.open()
            if self._audio_reader is not None:
                self._audio_reader.open()
            self._media_closed = False
        self._handle_timeline_reset()
        self._timestamp = self._clock.now()
        self._last_clock_time = self._timestamp
        self._sequence = self._sequence_seed
        self._frame_count = 0
        self._fps_stats.clear()
        self._processing_time = 0.0
        self._run_start_wall = 0.0
        self._run_end_wall = 0.0
        self._diagnostics["last_error"] = None

        if self._audio_reader is None and self._live_audio_source is not None:
            try:
                self._live_audio_source.open()
            except Exception as exc:
                self._diagnostics["last_error"] = (
                    f"WLED Audio Sync V2 source initialization failed: {exc}"
                )
                raise RuntimeError(self._diagnostics["last_error"]) from exc

        if not self._outputs:
            self.init_outputs()
            return
        closed_outputs = {
            name: output
            for name, output in self._outputs.items()
            if not output.is_open()
        }
        if closed_outputs:
            open_all(closed_outputs)

    # ---- Main loop ----

    def run(
        self,
        duration: Optional[float] = None,
        max_frames: Optional[int] = None,
        on_ready: Optional[Callable[[], None]] = None,
    ) -> None:
        """Run the main lighting loop.

        Args:
            duration: Maximum run duration in seconds.
            max_frames: Maximum number of output frames.
            on_ready: Called after session resources open, before rendering.
        """
        if self._effect is None and self._show_runtime is None:
            self.set_effect(self._config.get("effects.active", "demo"))

        self._running = True
        self._diagnostics["running"] = True
        self._diagnostics["video_available"] = self._video_reader is not None
        self._diagnostics["audio_available"] = (
            self._audio_reader is not None or self._live_audio_source is not None
        )

        frame_period = 1.0 / self._output_fps
        video_period = 1.0 / self._video_fps if self._video_fps > 0 else 0.1
        audio_period = 1.0 / self._audio_fps if self._audio_fps > 0 else 0.016
        explicit_duration_owns_synthetic_end = (
            duration is not None
            and isinstance(self._data_source, SyntheticDataSource)
            and self._video_reader is None
            and self._audio_reader is None
        )

        next_video_time = 0.0
        next_audio_time = 0.0
        last_frame: PixelFrame | None = None
        motion_clock = CueMotionClock()
        effect_started = self._clock.now()
        audio_was_paused = False
        try:
            self._begin_run_session()
            if on_ready is not None:
                on_ready()
            self._run_start_wall = time.perf_counter()
            previous_tick_wall = self._run_start_wall
            while self._running:
                frame_start = time.perf_counter()
                dt = self._clock.tick()
                tick_wall = time.perf_counter()
                elapsed_wall = tick_wall - previous_tick_wall
                previous_tick_wall = tick_wall
                self._timestamp = self._clock.now()
                clock_delta = self._timestamp - self._last_clock_time
                if dt <= 0.0:
                    dt = max(0.0, clock_delta)
                media_rewind = isinstance(self._clock, MpvIPCClock) and clock_delta < 0
                if clock_delta < -frame_period and not media_rewind:
                    raise RuntimeError(
                        "engine clock moved backward; call reset/replay before rendering earlier show time"
                    )
                # mpv also advances while decoding or output takes longer than a tick.
                forward_jump = dt > frame_period * 2
                if isinstance(self._clock, MpvIPCClock):
                    forward_jump = clock_delta > elapsed_wall + frame_period * 2
                seek_detected = media_rewind or forward_jump or (
                    self._clock.paused and clock_delta != 0
                )
                paused = self._clock.paused or dt < frame_period * 0.1
                if self._clock.ended:
                    break

                if seek_detected:
                    self._handle_timeline_reset()
                    motion_clock.reset()
                    effect_started = self._timestamp
                    last_frame = None
                    next_video_time = self._timestamp
                    next_audio_time = self._timestamp
                self._last_clock_time = self._timestamp

                # Check stop conditions
                if duration is not None and self._timestamp >= duration:
                    break
                if max_frames is not None and self._frame_count >= max_frames:
                    break

                # Determine if each attached media source has finished.
                # A source is "finished" when timestamp >= its duration.
                # With no source attached, we rely on explicit duration / max_frames.
                video_finished = (
                    self._timestamp >= self._video_reader.duration
                    if self._video_reader is not None
                    else True  # no video → not a limiting factor
                )
                audio_finished = (
                    self._timestamp >= self._audio_reader.duration
                    if self._audio_reader is not None
                    else True
                )
                data_finished = (
                    False
                    if explicit_duration_owns_synthetic_end
                    else (
                        self._timestamp >= self._data_source.duration()
                        if self._data_source is not None
                        else True
                    )
                )

                has_any_media = (
                    self._video_reader is not None
                    or self._audio_reader is not None
                    or self._data_source is not None
                )

                if has_any_media and video_finished and audio_finished and data_finished:
                    break

                # Video analysis
                if self._video_reader is not None and video_finished:
                    # A completed video no longer supplies color features while
                    # other attached media continues playing.
                    self._latest_video = None
                elif (
                    (not paused or self._latest_video is None)
                    and self._timestamp + 1e-9 >= next_video_time
                ):
                    self._latest_video = self._get_video_features()
                    next_video_time = (math.floor((self._timestamp + 1e-9) / video_period) + 1) * video_period

                # Audio analysis
                file_at_rest = self._audio_reader is not None and last_frame is None
                live_socket = self._audio_reader is None and isinstance(self._live_audio_source, WledAudioSyncV2Source)
                if live_socket and (paused or audio_was_paused):
                    frame_audio = self._read_live_audio_input(accept_events=False)
                    self._latest_audio = frame_audio.features
                    self._latest_music_control_state = frame_audio.music
                    self._latest_audio_input = frame_audio if frame_audio.observation is not None else None
                elif self._audio_reader is not None and audio_finished:
                    self._latest_audio = None
                    self._latest_audio_input = None
                    self._latest_music_control_state = None
                elif (not paused or file_at_rest) and self._timestamp + 1e-9 >= next_audio_time:
                    frame_audio = self._read_audio_input()
                    self._latest_audio = frame_audio.features
                    self._latest_music_control_state = frame_audio.music
                    self._latest_audio_input = frame_audio if frame_audio.observation is not None else None
                    next_audio_time = (math.floor((self._timestamp + 1e-9) / audio_period) + 1) * audio_period
                elif self._latest_audio_input is not None and self._latest_audio_input.observation.quality == "fresh":
                    held = replace(self._latest_audio_input.observation, quality="held", beat_event=False,
                                   event_id=None, event_strength=None)
                    self._latest_audio_input = replace(self._latest_audio_input, observation=held,
                                                       events=(), windows=())
                audio_was_paused = paused

                # Build context and run effect
                self._advance_sequence()
                context_dt = frame_period if seek_detected or dt <= 0 else dt
                ctx = EffectContext(
                    timestamp=self._timestamp,
                    delta_time=context_dt,
                    sequence=self._sequence,
                    video_features=self._latest_video,
                    audio_features=self._latest_audio,
                    music_control_state=self._latest_music_control_state,
                    audio_input=self._latest_audio_input,
                    realtime=not isinstance(self._clock, OfflineRenderClock),
                    mode_parameters={
                        "strip_defs": self._strip_defs,
                        "zone_defs": self._zone_defs,
                    },
                )
                if paused and last_frame is not None and self._timestamp == last_frame.timestamp:
                    frame = replace(last_frame, sequence=self._sequence)
                elif self._show_runtime is None:
                    if self._effect is None:
                        raise RuntimeError("single-effect engine path has no active effect")
                    local_time = max(0.0, self._timestamp - effect_started)
                    ctx = replace(ctx, motion=motion_clock.advance(local_time, ctx.speed),
                                  mode_parameters=dict(ctx.mode_parameters, cue_local_time=local_time))
                    frame = self._effect.process(ctx)
                else:
                    base = black_base_frame(
                        timestamp=self._timestamp,
                        sequence=self._sequence,
                        analog_zones=self._layout.zones,
                        digital_strips=self._layout.strips,
                    )
                    frame = self._show_runtime.render(ctx, base)
                last_frame = frame
                frame = self._output_transform.apply_to_frame(frame)
                physical_frame = self._physical_mapping.map(frame)

                # Send to outputs
                send_all(self._outputs, physical_frame)

                # Update diagnostics
                self._frame_count += 1
                elapsed = time.perf_counter() - frame_start
                self._fps_stats.append(elapsed)
                self._processing_time += elapsed
                self._diagnostics["fps"] = 1.0 / max(0.0001, elapsed)
                self._diagnostics["media_position"] = self._timestamp

                # Frame rate control
                sleep_time = frame_period - elapsed
                if sleep_time > 0:
                    time.sleep(sleep_time)

        except KeyboardInterrupt:
            logger.info("Engine interrupted by user")
        except MediaEnded:
            logger.info("Media clock reached end of media")
        except ClockError as e:
            logger.exception("Engine clock error")
            self._diagnostics["last_error"] = str(e)
            raise
        except Exception as e:
            logger.exception("Engine error")
            self._diagnostics["last_error"] = str(e)
            raise
        finally:
            self._shutdown()

    def _handle_timeline_reset(self) -> None:
        """Reset stateful analysis/effect components after a media seek."""
        self._reset_content_timeline()
        if self._audio_analyzer is not None and hasattr(self._audio_analyzer, "reset"):
            self._audio_analyzer.reset()
        if self._live_audio_source is not None:
            self._live_audio_source.reset()
            self._live_audio_was_stale = True
        self._music_control_analyzer.reset()
        self._latest_audio = None
        self._latest_audio_input = None
        self._audio_epoch += 1
        self._audio_sample = 0
        self._latest_music_control_state = None

    def _advance_sequence(self) -> int:
        """Advance the Engine-owned logical sequence with protocol uint32 wrap."""
        self._sequence = (self._sequence + 1) % _SEQUENCE_MODULUS
        return self._sequence

    def _get_video_features(self) -> Optional[VideoFeatures]:
        if self._video_reader is not None:
            return super()._get_video_features()
        if self._data_source is not None:
            return self._data_source.get_video_features(self._timestamp)
        return None

    def _get_audio_features(self) -> Optional[AudioFeatures]:
        """Get latest audio features from reader or synthetic source."""
        if self._audio_reader is not None:
            if self._audio_analyzer is not None:
                window = self._config.get("system.audio.window_size", 0.05)
                start = max(0.0, self._timestamp - window / 2)
                samples = self._audio_reader.get_window_at(start, window)
                if samples is not None and len(samples) > 0:
                    return self._audio_analyzer.analyze(
                        samples, self._timestamp, self._audio_reader.sample_rate
                    )
            return None
        if self._live_audio_source is not None:
            features = self._live_audio_source.poll(self._timestamp)
            live_stale = self._live_audio_source.stale
            if live_stale and not self._live_audio_was_stale:
                self._music_control_analyzer.reset()
            self._live_audio_was_stale = live_stale
            return features
        if self._data_source:
            return self._data_source.get_audio_features(self._timestamp)
        return None

    def _read_audio_input(self) -> AudioInputFrame:
        if self._audio_reader is None and isinstance(self._live_audio_source, WledAudioSyncV2Source):
            return self._read_live_audio_input()
        features = self._get_audio_features()
        music = self._get_music_control_state(features)
        if features is None or (self._audio_reader is None and self._data_source is None):
            return AudioInputFrame(features=features, music=music)
        now_ns = time.monotonic_ns()
        self._audio_sample += 1
        peaked = bool(features.peak and not features.silence)
        observation = AudioObservation(
            features, source_kind="file" if self._audio_reader else "synthetic",
            source_id=getattr(self._audio_reader, "_path", None),
            source_epoch=self._audio_epoch, sample_seq=self._audio_sample,
            analysis_time_s=features.timestamp, media_time_s=self._timestamp, received_ns=now_ns,
            beat_event=peaked, event_id=f"{self._audio_epoch}:{self._audio_sample}" if peaked else None,
        )
        return AudioInputFrame(observation, features, music, (observation,) if peaked else (), now_ns,
                               windows=(observation,))

    def _read_live_audio_input(self, *, accept_events=True) -> AudioInputFrame:
        source = self._live_audio_source
        read = source.read()
        now_ns = time.monotonic_ns()
        if read.latest is None:
            prior = self._latest_audio_input
            if source.stale:
                if not self._live_audio_was_stale:
                    self._music_control_analyzer.reset()
                    self._audio_epoch += 1
                self._live_audio_was_stale = True
                return AudioInputFrame()
            if prior is None or prior.observation is None:
                return AudioInputFrame()
            features = replace(prior.features, timestamp=self._timestamp, peak=False, beat=False,
                               onset=0.0, spectral_flux=0.0)
            observation = replace(prior.observation, quality="held", beat_event=False, event_id=None)
            return replace(prior, observation=observation, features=features, events=(), windows=(),
                           polled_ns=now_ns, events_eligible=accept_events)

        self._live_audio_was_stale = False
        windows = []
        events = []
        for window in read.windows:
            peak = bool(accept_events and window.features.peak and not window.features.silence)
            observation = AudioObservation(
                window.features, source_kind="wled", source_epoch=self._audio_epoch,
                sample_seq=window.sample_seq, clock_domain="monotonic",
                analysis_time_s=window.features.timestamp, received_ns=window.received_ns,
                beat_event=peak, event_id=f"{self._audio_epoch}:{window.sample_seq}" if peak else None,
            )
            windows.append(observation)
            if peak:
                events.append(observation)
        flux = read.max_flux if accept_events else 0.0
        features = replace(read.latest.features, timestamp=self._timestamp, peak=bool(events), beat=bool(events),
                           onset=flux, spectral_flux=flux)
        expiry = read.latest.received_ns + round(source.stale_after * 1e9)
        return AudioInputFrame(windows[-1], features, self._get_music_control_state(features), tuple(events),
                               now_ns, events_eligible=accept_events, event_max_age_s=source.stale_after,
                               valid_until_ns=expiry, windows=tuple(windows) if accept_events else ())

    def _get_music_control_state(
        self, audio_features: Optional[AudioFeatures]
    ) -> Optional[MusicControlState]:
        """Derive bounded music-control state from the latest audio features."""
        if audio_features is None:
            return None
        return self._music_control_analyzer.update(audio_features)

    def _shutdown(self) -> None:
        """Clean shutdown of all resources."""
        self._running = False
        self._run_end_wall = time.perf_counter()
        try:
            if self._config.get("outputs.exit_safe_state", True):
                self._advance_sequence()
                safe_frame = OutputTransform.generate_safe_frame(
                    timestamp=self._timestamp,
                    sequence=self._sequence,
                    zone_ids=[zone["id"] for zone in self._zone_defs],
                    strips=self._strip_defs,
                )
                physical_safe_frame = self._physical_mapping.map(safe_frame)
                send_all(self._outputs, physical_safe_frame)
        except Exception as e:
            logger.exception("Failed to send shutdown safe frame")
            self._diagnostics["last_error"] = str(e)
        close_all(self._outputs)
        if self._video_reader:
            self._video_reader.close()
        if self._audio_reader:
            self._audio_reader.close()
        self._media_closed = True
        if self._live_audio_source is not None:
            self._live_audio_source.close()
        self._diagnostics["running"] = False

    # ---- Info ----

    def diagnostics(self) -> dict:
        """Return current diagnostic state."""
        self._diagnostics["output_health"] = health_summary(self._outputs)
        if self._audio_reader is not None:
            self._diagnostics["audio_source"] = {"kind": "file"}
        elif self._live_audio_source is not None:
            self._diagnostics["audio_source"] = self._live_audio_source.diagnostics()
        else:
            self._diagnostics["audio_source"] = {"kind": "synthetic" if self._data_source else "disabled"}
        return self._diagnostics

    def get_fps_stats(self) -> dict:
        """Return FPS statistics.

        effective_fps: actual output frames / wall-clock duration (includes sleep).
        processing_capacity: raw compute speed based on per-frame processing time.
        Percentiles describe the most recent 3600 output frames.
        """
        wall_time = max(0.001, self._run_end_wall - self._run_start_wall)
        effective_fps = self._frame_count / wall_time

        result: dict = {
            "effective_fps": effective_fps,
            "processing_capacity": 0.0,
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "p99_ms": 0.0,
            "wall_time_s": wall_time,
            "frame_count": self._frame_count,
        }
        if self._fps_stats:
            times_ms = np.array(self._fps_stats) * 1000
            result["processing_capacity"] = 1.0 / max(0.0001, self._processing_time / self._frame_count)
            result["p50_ms"] = float(np.percentile(times_ms, 50))
            result["p95_ms"] = float(np.percentile(times_ms, 95))
            result["p99_ms"] = float(np.percentile(times_ms, 99))
        return result

    @property
    def frame_count(self) -> int:
        return self._frame_count

    @property
    def timestamp(self) -> float:
        return self._timestamp
