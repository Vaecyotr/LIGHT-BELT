"""One managed entry point for file, PulseAudio PCM, and WLED audio inputs."""

from __future__ import annotations

import time
import ipaddress
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from typing import Callable

import numpy as np

from light_engine.analysis.audio import AudioAnalyzer
from light_engine.analysis.audio_delivery import (
    AudioBatch, AudioTransition, event_window, file_hold_seconds, observation_at, pcm_timing, project_audio, project_transients,
)
from light_engine.analysis.music_control import MusicControlAnalyzer
from light_engine.analysis.pulse_capture import ParecCapture
from light_engine.analysis.source_selector import AudioSourceSelector
from light_engine.analysis.wled_audio_sync import WledAudioSyncV2Source, WledAudioWindow
from light_engine.config import Config
from light_engine.media import AudioReader
from light_engine.models import AudioFeatures, AudioInputFrame, AudioObservation, MusicControlState


_PCM_CAPABILITIES = ("loudness", "pcm_rms", "bass_mid_treble", "spectrum16",
                     "dominant_frequency", "beat_event")
_WLED_CAPABILITIES = ("loudness", "raw_level", "spectrum16", "dominant_frequency", "beat_event")


class ManagedAudioInput:
    """Own the selected input resource and analyze its observed windows.

    ``target`` accepts ``{"kind": "file", "path": ...}``, PulseAudio
    targets (``phone_pcm``, ``program_pcm``, or ``monitor``) with ``device``
    and a required ``monitor_stream`` index, WLED targets with a required
    ``source_id`` (IPv4 sender), or ``{"kind": "none"}``.
    """

    def __init__(
        self,
        config: Config | None = None,
        *,
        clock_ns: Callable[[], int] = time.monotonic_ns,
        capture_factory: Callable[..., ParecCapture] = ParecCapture,
        wled_factory: Callable[..., WledAudioSyncV2Source] = WledAudioSyncV2Source,
        standalone_receiver: WledAudioSyncV2Source | None = None,
    ) -> None:
        self._config = config or Config.get_instance()
        self._clock_ns = clock_ns
        self._capture_factory = capture_factory
        self._wled_factory = wled_factory
        self._standalone_receiver = standalone_receiver
        stale_ms = self._config.get("system.audio.source.stale_after_ms", 250)
        self._stale_ns = round(stale_ms * 1e6)
        self._window_size, self._hop_size = pcm_timing(self._config)
        self._media_hold_s = file_hold_seconds(self._config, self._window_size)
        self._selector = AudioSourceSelector()
        self._music = MusicControlAnalyzer(timing_resolution=1 / max(
            1.0, self._config.get("system.output_fps", 30.0)))
        self._audio_analyzer: AudioAnalyzer | None = None
        self._reader: AudioReader | None = None
        self._capture: ParecCapture | None = None
        self._retiring_capture: ParecCapture | None = None
        self._capture_cleanup: Future | None = None
        self._capture_cleanup_executor: ThreadPoolExecutor | None = None
        self._wled: WledAudioSyncV2Source | None = None
        self._kind = "none"
        self._source_id: str | None = None
        self._epoch = 0
        self._seq = 0
        self._last_quality = "unavailable"
        self._last_music_state: MusicControlState | None = None
        self._target: dict = {"kind": "none"}
        self._mode = "none"
        self._configured_key: tuple[str, dict] | None = None
        self._fault: str | None = None
        self._retry_after_ns = 0
        self._retry_delay_ns = 250_000_000
        self._reset_pcm_windowing()
        self._last_observation: AudioObservation | None = None
        self._sync_transition = None
        self._last_file_media_time: float | None = None

    def configure(self, mode: str, target: dict | None) -> int:
        """Replace the selected source and return its new source epoch."""
        target = dict(target or {"kind": "none"})
        mode = "auto" if mode == "device" else mode
        if self._configured_key == (mode, target):
            return self._epoch
        if self._sync_transition is not None:
            self._sync_transition.source_changed(self._last_quality in {"fresh", "held"})
        self._close_source()
        self._music.reset()
        self._last_music_state = None
        if self._audio_analyzer is not None:
            self._audio_analyzer.reset()
        self._target = target
        self._mode = mode
        self._kind = self._target.get("kind", "none")
        self._source_id = self._target.get("source_id")
        if self._source_id is None:
            self._source_id = self._target.get("path") if self._kind == "file" else self._target.get("device")
        self._seq = 0
        self._can_emit = False
        self._reset_pcm_windowing()
        self._last_observation = None
        self._last_file_media_time = None
        self._fault = None
        self._configured_key = (mode, target)
        try:
            self._epoch = self._selector.select(
                "program_pcm" if self._kind == "monitor" else self._kind,
                self._source_id,
            )
        except Exception as exc:
            self._record_fault(exc)
            return self._epoch
        self._last_quality = "warming"
        self._start_source()
        return self._epoch

    def _start_source(self) -> None:
        try:
            if self._mode not in {"auto", "device", "mic", "none"}:
                raise ValueError("mode must be auto, device, mic, or none")
            if (self._mode == "mic") != (self._kind == "wled"):
                raise ValueError("microphone selection requires the configured WLED source")
            if self._kind == "file":
                path = self._target.get("path")
                if not path:
                    raise ValueError("file target requires path")
                self._reader = AudioReader(str(path)).open()
                self._audio_analyzer = AudioAnalyzer(
                    self._config
                )
            elif self._kind in {"phone_pcm", "program_pcm", "monitor"}:
                if self._capture_factory is ParecCapture:
                    required = {
                        "pa_generation", "flow_generation", "pa_sink",
                        "pa_sink_index", "pa_monitor_source", "pa_owner_module",
                    }
                    if self._kind == "program_pcm":
                        required.discard("pa_owner_module")
                        required.add("pa_owner_pid")
                    missing = sorted(required.difference(self._target))
                    if missing:
                        raise ValueError(
                            "verified PulseAudio PCM target is missing "
                            + ", ".join(missing)
                        )
                if self._capture_cleanup is not None:
                    if not self._capture_cleanup.done():
                        self._last_quality = "warming"
                        return
                    if self._capture_cleanup.result() is False:
                        self._capture_cleanup = self._capture_cleanup_executor.submit(self._retiring_capture.close)
                        self._last_quality = "warming"
                        return
                    self._capture_cleanup = self._retiring_capture = None
                device = self._target.get("device") or self._target.get("monitor")
                if not device:
                    raise ValueError("PCM target requires device")
                monitor_stream = self._target.get("monitor_stream")
                if not isinstance(monitor_stream, int) or monitor_stream < 0:
                    raise ValueError(
                        "monitor PCM target requires a valid monitor_stream index"
                    )
                self._capture = self._capture_factory(
                    device=str(device),
                    monitor_stream=monitor_stream,
                    sample_rate=int(self._target.get("sample_rate", 48_000)),
                    channels=int(self._target.get("channels", 2)),
                    block_ms=int(self._target.get("block_ms", 20)),
                    **(
                        {"target_proof": self._target}
                        if "pa_sink_index" in self._target
                        else {}
                    ),
                ).start()
                self._audio_analyzer = AudioAnalyzer(
                    self._config
                )
            elif self._kind == "wled" and self._standalone_receiver is not None:
                self._wled = self._standalone_receiver
                self._wled.open()
                self._stale_ns = round(self._wled.stale_after * 1e9)
            elif self._kind == "wled":
                sender = self._target.get("source_id")
                try:
                    ipaddress.IPv4Address(sender)
                except (ipaddress.AddressValueError, TypeError):
                    raise ValueError(
                        "WLED target requires a valid IPv4 source_id"
                    ) from None
                cfg = self._config.get("system.audio.source", {})
                self._wled = self._wled_factory(
                    multicast_group=cfg.get("multicast_group", "239.0.0.1"),
                    port=cfg.get("port", 11988),
                    interface=cfg.get("interface_ipv4", "0.0.0.0"),
                    stale_after=cfg.get("stale_after_ms", 250) / 1000.0,
                    expected_sender=sender,
                    clock=lambda: self._clock_ns() / 1e9,
                ).open()
            elif self._kind not in {"none", "synthetic"}:
                raise ValueError(f"unsupported audio target kind: {self._kind!r}")
            self._fault = None
            self._retry_delay_ns = 250_000_000
        except Exception as exc:
            self._close_source()
            self._record_fault(exc)

    def _record_fault(self, exc: Exception) -> None:
        self._music.reset()
        self._can_emit = False
        self._last_observation = None
        self._reset_pcm_windowing()
        try:
            self._epoch = self._selector.select(
                "program_pcm" if self._kind == "monitor" else self._kind,
                self._source_id,
            )
        except ValueError:
            self._epoch = self._selector.select("none")
        self._fault = f"{type(exc).__name__}: {exc}"
        self._last_quality = "fault"
        self._retry_after_ns = self._clock_ns() + self._retry_delay_ns
        self._retry_delay_ns = min(self._retry_delay_ns * 2, 8_000_000_000)

    @property
    def duration(self) -> float | None:
        return self._reader.duration if self._reader is not None else None

    def reset_timeline(self) -> None:
        """Begin a new content generation without reopening the decoder."""
        self._epoch = self._selector.select(self._kind, self._source_id)
        self._seq = 0
        self._last_observation = None
        self._last_quality = self._selector.observation.quality
        self._last_file_media_time = None
        self._last_music_state = None
        self._can_emit = False
        self._reset_pcm_windowing()
        self._music.reset()
        if self._audio_analyzer is not None:
            self._audio_analyzer.reset()
        if self._wled is not None:
            self._wled.close()
            self._wled.open()

    def read(self, media_time_s, *, acquire=True, accept_events=True, synthetic=None) -> AudioInputFrame:
        """Read synchronously for the CLI and offline renders."""
        batch = (self.sample(media_time_s, synthetic=synthetic) if acquire else
                 AudioBatch(self._last_observation, self._last_music_state))
        if not accept_events:
            batch = replace(batch, windows=())
        now_ns = self._clock_ns()
        if self._sync_transition is None:
            self._sync_transition = AudioTransition()
        return project_audio(batch, now_ns, media_time_s, self._stale_ns, self._media_hold_s,
                             fresh=bool(batch.windows), eligible=accept_events, transition=self._sync_transition)

    def sample(self, media_time_s, *, synthetic=None) -> AudioBatch:
        """Acquire raw observations for the existing asynchronous publisher."""
        if (self._fault is None and self._kind in {"phone_pcm", "program_pcm", "monitor"}
                and self._capture is None and self._capture_cleanup is not None):
            if not self._capture_cleanup.done():
                return AudioBatch()
            self._start_source()
        if self._fault is not None and self._clock_ns() >= self._retry_after_ns:
            self._fault = None
            self._last_file_media_time = None
            self._last_music_state = None
            try:
                self._epoch = self._selector.select(
                    "program_pcm" if self._kind == "monitor" else self._kind, self._source_id
                )
            except ValueError as exc:
                self._record_fault(exc)
                return AudioBatch()
            self._start_source()
        if self._fault is not None:
            return AudioBatch()

        windows = ()
        try:
            if self._kind == "file" and self._reader is not None and media_time_s is not None:
                window = self._read_file(media_time_s)
                if window is not None:
                    windows = (window,)
            elif self._capture is not None:
                windows = self._read_pcm()
            elif self._wled is not None:
                windows = self._read_wled()
            elif self._kind == "synthetic" and synthetic is not None:
                self._seq += 1
                windows = (self._accept_pcm_window(AudioObservation(
                    synthetic, source_kind="synthetic", source_epoch=self._epoch,
                    sample_seq=self._seq, analysis_time_s=media_time_s, media_time_s=media_time_s,
                )),)
        except Exception as exc:
            self._close_source()
            self._record_fault(exc)
            return AudioBatch()

        windows = tuple(window for window in windows if self._selector.publish(window))
        selected = observation_at(self._selector.observation, self._clock_ns(), media_time_s,
                                  self._stale_ns, self._media_hold_s)
        if not windows and selected.quality == "fresh":
            selected = replace(selected, quality="held")
        self._last_observation = selected
        previous_quality = self._last_quality
        self._last_quality = selected.quality
        if selected.quality == "stale" and previous_quality != "stale" and self._capture is None:
            self._can_emit = False
            self._last_music_state = None
            self._last_file_media_time = None
            self._music.reset()
            if self._audio_analyzer is not None:
                self._audio_analyzer.reset()
        return AudioBatch(selected, self._last_music_state, windows)

    def _read_file(self, position: float):
        if position == self._last_file_media_time:
            return None
        window = self._window_size
        start = max(0.0, position - window / 2)
        samples = self._reader.get_window_at(start, window)
        if samples is None and start >= self._reader.duration:
            samples = np.zeros(round(window * self._reader.sample_rate), dtype=np.float32)
        if samples is None or not len(samples):
            return None
        features = self._audio_analyzer.analyze(samples, position, self._reader.sample_rate)
        self._last_file_media_time = position
        self._seq += 1
        observation = AudioObservation(
            features=features, source_kind="file", source_id=self._source_id,
            source_epoch=self._epoch, sample_seq=self._seq, clock_domain="media",
            analysis_time_s=position, media_time_s=position, received_ns=self._clock_ns(),
            capabilities=_PCM_CAPABILITIES,
        )
        return self._accept_pcm_window(observation)

    def _reset_pcm_windowing(self):
        self._pcm_timestamp = None
        self._pcm_received_ns = None
        self._pcm_pending_skip = 0
        self._pcm_buffer = np.empty((0, 2), dtype=np.float32)

    def _read_pcm(self):
        chunk = self._capture.read_latest()
        capture_status = self._capture.status()
        phase = capture_status.get("phase")
        if chunk is None:
            if (phase in {"invalid", "fault"} or
                    (not capture_status["running"] and phase not in {"validating", "starting"})):
                raise RuntimeError(capture_status.get("error") or "parec exited")
            return ()

        source_kind = "program_pcm" if self._kind == "monitor" else self._kind
        rate = self._capture.sample_rate
        duration_ns = round(len(chunk.samples) * 1e9 / rate)
        receipt_gap = (self._pcm_received_ns is not None
                       and chunk.received_ns - duration_ns - self._pcm_received_ns >= self._stale_ns)
        if chunk.discontinuity or receipt_gap:
            self._epoch = self._selector.select(source_kind, self._source_id)
            self._seq = 0
            self._reset_pcm_windowing()
            self._audio_analyzer.reset()
            self._music.reset()
            self._last_music_state = None
            self._can_emit = False
        self._pcm_received_ns = chunk.received_ns
        # With a sparse hop, the first window is ready before all skipped
        # samples arrive. Consume the remaining skip across whichever chunks carry it.
        skip = min(self._pcm_pending_skip, len(chunk.samples))
        self._pcm_pending_skip -= skip
        self._pcm_buffer = np.concatenate((self._pcm_buffer, chunk.samples[skip:]), axis=0)
        win = max(1, round(self._window_size * rate))
        hop = max(1, round(self._hop_size * rate))
        windows = []
        while len(self._pcm_buffer) >= win:
            # Estimate the center of the actual captured window from the chunk
            # boundary. Retain hop spacing between contiguous windows.
            center = chunk.received_ns / 1e9 - (len(self._pcm_buffer) - win / 2) / rate
            timestamp = (center if self._pcm_timestamp is None else
                         min(self._pcm_timestamp + hop / rate, chunk.received_ns / 1e9))
            self._pcm_timestamp = timestamp
            features = self._audio_analyzer.analyze_stereo(self._pcm_buffer[:win], timestamp, rate)
            self._seq += 1
            observation = AudioObservation(
                features=features, source_kind=source_kind, source_id=self._source_id,
                source_epoch=self._epoch, sample_seq=self._seq, clock_domain="monotonic",
                analysis_time_s=timestamp, captured_ns=max(0, round(timestamp * 1e9)),
                received_ns=chunk.received_ns, discontinuity=chunk.discontinuity or receipt_gap,
                capabilities=_PCM_CAPABILITIES,
            )
            windows.append(self._accept_pcm_window(observation))
            self._pcm_pending_skip = max(0, hop - len(self._pcm_buffer))
            self._pcm_buffer = self._pcm_buffer[hop:]
        return tuple(windows)

    def _accept_pcm_window(self, observation: AudioObservation):
        features = observation.features
        allowed = self._can_emit and not features.silence
        previous_event = self._music.last_event_time
        self._last_music_state = self._music.update(features, allow_beat=allowed)
        music_event = allowed and self._music.last_event_time != previous_event
        self._can_emit = True
        if features.silence or not (features.peak or music_event):
            return observation
        strength = max(features.onset, 1.0 if features.peak else self._last_music_state.beat_strength)
        return event_window(observation, strength)

    def _wled_observation(self, window: WledAudioWindow) -> AudioObservation:
        return AudioObservation(
            features=window.features, source_kind="wled", source_id=self._source_id,
            source_epoch=self._epoch, sample_seq=window.sample_seq,
            clock_domain="monotonic", analysis_time_s=window.features.timestamp,
            received_ns=window.received_ns, capabilities=_WLED_CAPABILITIES,
        )

    def _read_wled(self):
        windows = tuple(self._wled_observation(window) for window in self._wled.read())
        if not windows:
            return ()
        projected = project_transients(windows[-1].features, windows)
        self._last_music_state = self._music.update(
            projected, allow_beat=self._can_emit and not projected.silence)
        self._can_emit = True
        return tuple(event_window(window) if window.features.peak and not window.features.silence
                     else window for window in windows)

    def status(self) -> dict[str, object]:
        selected = self._selector.observation
        result = {"source_kind": selected.source_kind, "source_id": selected.source_id,
                  "source_epoch": selected.source_epoch}
        obs = self._last_observation
        music = self._last_music_state
        tempo_valid = bool(music and music.tempo_confidence >= 0.18 and music.tempo_bpm > 0
                           and self._last_quality in {"fresh", "held"})
        result.update(
            {
                "age_ms": obs.age_ms if obs else None,
                "clock_domain": obs.clock_domain if obs else None,
                "analysis_time_s": obs.analysis_time_s if obs else None,
                "beat_confidence": None,
                "tempo_bpm": music.tempo_bpm if tempo_valid else None,
                "beat_phase": music.beat_phase if tempo_valid else None,
                "tempo_confidence": music.tempo_confidence if tempo_valid else 0.0,
                "mode": self._mode,
                "target": {key: value for key, value in self._target.items() if key != "pa_cookie"},
                "quality": self._last_quality,
                "silent": (
                    self._last_observation.features.silence
                    if self._last_observation
                    and self._last_quality in {"held", "fresh"}
                    else None
                ),
                "band_layout": "wled_v2_native_unknown"
                if self._kind == "wled"
                else "pcm_wled16_ref",
                "level_scale": "wled_wire" if self._kind == "wled" else "dbfs_display",
                "phase": {"fresh":"applied","held":"applied","warming":"preparing",
                          "stale":"fault","fault":"fault"}.get(self._last_quality,"waiting"),
                "effective": self._kind
                if self._last_quality in {"fresh", "held"}
                else None,
                "reason": self._fault,
                "sample_seq": self._last_observation.sample_seq
                if self._last_observation
                else None,
                "event_id": self._last_observation.event_id
                if self._last_observation and self._last_quality == "fresh"
                else None,
                "capabilities": list(self._last_observation.capabilities)
                if self._last_observation
                else [],
            }
        )
        if self._capture is not None:
            result["capture"] = self._capture.status()
        if self._wled is not None:
            result["receiver"] = self._wled.diagnostics()
        return result

    def close(self) -> bool:
        self._close_source()
        closed = True
        if self._capture_cleanup_executor is not None:
            self._capture_cleanup_executor.shutdown(wait=True)
            self._capture_cleanup_executor = None
        if self._capture_cleanup is not None:
            closed = self._capture_cleanup.result() is not False
        self._capture_cleanup = self._retiring_capture = None
        self._selector.select("none")
        self._kind = "none"
        self._source_id = None
        self._configured_key = None
        self._fault = None
        return closed

    def _close_source(self) -> None:
        if self._reader is not None:
            self._reader.close()
            self._reader = None
        if self._capture is not None:
            capture, self._capture = self._capture, None
            if self._capture_cleanup is None or self._capture_cleanup.done():
                if self._capture_cleanup_executor is None:
                    self._capture_cleanup_executor = ThreadPoolExecutor(
                        max_workers=1, thread_name_prefix="audio-capture-cleanup"
                    )
                self._retiring_capture = capture
                self._capture_cleanup = self._capture_cleanup_executor.submit(
                    capture.close
                )
            else:
                raise RuntimeError("audio capture cleanup already in progress")
        if self._wled is not None:
            self._wled.close()
            self._wled = None
