"""Real engine adapter — subprocess-based light_engine integration.

This adapter is activated when ENGINE_ADAPTER=real.  It manages two kinds of
subprocesses:

  - Playback subprocess: `python -m light_engine --config <profile> run
      --show <show_yaml> --clock mpv --mpv-socket <socket> --ready-stdout`
      (media inputs add --video and/or --audio as appropriate). A readiness
      marker confirms media, show and output initialization.
  - Manual subprocess: same binary but `--clock internal`, re-created each time
      lights_set / effects_set is called (replaces previous manual process).

Starry-sky UDP control (aux_triggers) is handled here during playback polling.

The caller (engine_adapter.py) keeps all API-visible state.  This class only
manages subprocesses and hardware side-effects; it does not own _state.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import yaml

_log = logging.getLogger(__name__)

_VIDEO_SUFFIXES = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"}
_AUDIO_SUFFIXES = {".mp3", ".wav", ".flac", ".ogg", ".aac"}


def is_video_media(path: str) -> bool:
    return Path(path).suffix.lower() in _VIDEO_SUFFIXES


def media_identity(path: str) -> tuple[int, int, int, int]:
    info = Path(path).stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _drain_stderr(proc: subprocess.Popen, label: str) -> None:
    """Read proc.stderr line-by-line in a daemon thread and log each line as a warning."""
    def _reader():
        for raw in proc.stderr:
            _log.warning("[%s] %s", label, raw.decode(errors="replace").rstrip())
    threading.Thread(target=_reader, daemon=True, name=f"stderr-{label}").start()


def _await_engine_ready(proc: subprocess.Popen, timeout: float = 10.0) -> bool:
    ready_or_eof = threading.Event()
    state = {"ready": False}

    def read_stdout() -> None:
        try:
            for raw in proc.stdout:
                line = raw.decode(errors="replace").rstrip()
                if line == "LIGHT_BELT_ENGINE_READY":
                    state["ready"] = True
                    ready_or_eof.set()
                else:
                    _log.info("[playback-engine] %s", line)
        finally:
            ready_or_eof.set()

    threading.Thread(target=read_stdout, daemon=True, name="stdout-playback-engine").start()
    return ready_or_eof.wait(timeout) and state["ready"]


def _kill_proc(proc: subprocess.Popen | None, name: str = "engine") -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _log.warning("%s did not terminate; sending SIGKILL", name)
            proc.kill()
            proc.wait(timeout=3)
    except Exception as exc:
        raise RuntimeError(f"Unable to stop {name}: {exc}") from exc


class RealEngineAdapter:
    """Manages light_engine subprocesses for production mode."""

    def __init__(
        self,
        profile_path: str,
        mpv_socket_path: str,
        python_executable: str = sys.executable,
        strip_ids: frozenset[str] | set[str] | None = None,
    ) -> None:
        self._profile = profile_path
        self._mpv_socket = mpv_socket_path
        self._python = python_executable
        self._strip_ids: frozenset[str] = frozenset(strip_ids) if strip_ids else frozenset()

        self._playback_proc: subprocess.Popen | None = None
        self._manual_proc: subprocess.Popen | None = None
        self._aux_poll_thread: threading.Thread | None = None
        self._aux_stop_event = threading.Event()
        self._active_show: dict | None = None
        self._playback_started_at: float | None = None

        # Temp file for manual show YAML (cleaned up on replace/stop).
        self._manual_yaml_tmp: str | None = None

    # ── playback ──────────────────────────────────────────────────────────────

    def _playback_command(self, show: dict, show_yaml: str) -> list[str]:
        # An already-open mpv asset and a newly opened decoder must refer to
        # the same file version until a new playback request accepts new content.
        for path, identity in show.get("_media_identity", {}).items():
            try:
                current = media_identity(path)
            except OSError as exc:
                raise RuntimeError(f"playback media changed or disappeared: {path}") from exc
            if current != identity:
                raise RuntimeError(f"playback media changed: {path}")
        cmd = [
            self._python, "-m", "light_engine",
            "--config", self._profile,
            "run",
            "--show", show_yaml,
            "--clock", "mpv",
            "--mpv-socket", self._mpv_socket,
            "--ready-stdout",
        ]
        media_path = show.get("media_path")
        audio_path = show.get("audio_path")
        selected_audio = show.get("_video_audio_input")
        if selected_audio is not None:
            path, stream_index = selected_audio
            cmd += ["--audio", path, "--audio-stream-index", str(stream_index)]
        elif audio_path:
            cmd += ["--audio", audio_path]
        elif media_path and Path(media_path).suffix.lower() in _AUDIO_SUFFIXES:
            cmd += ["--audio", media_path]
        if media_path and is_video_media(media_path):
            cmd += ["--video", media_path]
        return cmd

    def on_playback_start(self, show: dict, start_ms: float | None) -> None:
        """Launch engine subprocess for show playback."""
        self._stop_manual()
        _kill_proc(self._playback_proc, "playback engine")
        self._active_show = show

        show_yaml = show.get("show_yaml")

        if not show_yaml:
            _log.warning("real adapter: show %r has no show_yaml; engine not started", show.get("show_id"))
            return

        cmd = self._playback_command(show, show_yaml)

        _log.info("real adapter: starting playback engine: %s", " ".join(cmd))
        self._playback_proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        self._playback_started_at = time.monotonic()
        _drain_stderr(self._playback_proc, "playback-engine")
        if not _await_engine_ready(self._playback_proc):
            _kill_proc(self._playback_proc, "playback engine")
            raise RuntimeError("playback engine exited or timed out before ready")
        code = self._playback_proc.poll()
        if isinstance(code, int):
            raise RuntimeError(f"playback engine exited immediately (exit code {code})")

        # Start aux_triggers polling thread.
        aux_triggers = show.get("aux_triggers") or []
        if aux_triggers:
            self._start_aux_poll(aux_triggers, start_ms or 0)

    def on_playback_stop(self) -> None:
        """Stop playback engine and aux polling."""
        self._stop_aux_poll()
        _kill_proc(self._playback_proc, "playback engine")
        self._playback_proc = None
        self._active_show = None
        self.stop_manual()

        from . import starry_sky
        starry_sky.ensure_off()

    def on_playback_resume_yaml(self) -> bool:
        """Kill manual engine and restart the show's light_engine subprocess.

        The engine uses --clock mpv so it re-syncs to mpv's current position.
        Returns False if no active show is cached.
        """
        if self._active_show is None:
            return False
        self._stop_manual()

        show_yaml = self._active_show.get("show_yaml")
        if not show_yaml:
            return True

        cmd = self._playback_command(self._active_show, show_yaml)

        _log.info("real adapter: resuming playback engine: %s", " ".join(cmd))
        _kill_proc(self._playback_proc, "playback engine")
        self._playback_proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        self._playback_started_at = time.monotonic()
        _drain_stderr(self._playback_proc, "playback-engine")
        if not _await_engine_ready(self._playback_proc):
            _kill_proc(self._playback_proc, "playback engine")
            raise RuntimeError("resumed playback engine exited or timed out before ready")
        code = self._playback_proc.poll()
        if isinstance(code, int):
            raise RuntimeError(f"resumed playback engine exited immediately (exit code {code})")

        aux_triggers = self._active_show.get("aux_triggers") or []
        if aux_triggers:
            self._start_aux_poll(aux_triggers, 0)

        return True

    def on_playback_seek_prepare(self) -> None:
        """Stop the renderer before the media clock changes discontinuously."""
        self._stop_aux_poll()
        self._stop_manual()
        _kill_proc(self._playback_proc, "playback engine")
        self._playback_proc = None

    # ── manual lights / effects ────────────────────────────────────────────────

    def has_program_soundtrack(self) -> bool:
        return self._active_show is not None and self._active_show.get("_video_audio_input") is not None

    def process_failure(self, position_ms: float | None = None) -> str | None:
        if self._manual_proc is not None:
            code = self._manual_proc.poll()
            if code is not None:
                return f"manual engine exited with code {code}"
        if self._playback_proc is not None:
            code = self._playback_proc.poll()
            if code is not None:
                show = self._active_show or {}
                duration_ms = show.get("_engine_duration_ms", show.get("duration_ms", 0))
                if show.get("media_path"):
                    early = position_ms is not None and duration_ms > 0 and position_ms < duration_ms - 1000
                else:
                    elapsed = time.monotonic() - (self._playback_started_at or time.monotonic())
                    early = not duration_ms or elapsed < duration_ms / 1000 - 1.0
                if code != 0 or early:
                    return f"playback engine exited with code {code}"
        return None

    def on_manual_command(self, target_states: list[dict]) -> None:
        """Render target_states as a temp show YAML and launch manual engine."""
        self._stop_manual()
        _kill_proc(self._playback_proc, "playback engine")
        self._playback_proc = None

        show_yaml = self._build_manual_show(target_states)
        if show_yaml is None:
            return

        cmd = [
            self._python, "-m", "light_engine",
            "--config", self._profile,
            "run",
            "--show", show_yaml,
            "--clock", "internal",
        ]
        _log.info("real adapter: starting manual engine: %s", " ".join(cmd))
        self._manual_proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        )
        _drain_stderr(self._manual_proc, "manual-engine")
        time.sleep(0.3)
        if self._manual_proc.poll() is not None:
            _log.error(
                "real adapter: manual engine exited immediately (exit code %s)",
                self._manual_proc.returncode,
            )

    def _build_manual_show(self, target_states: list[dict]) -> str | None:
        """Write a schema_version 2 show YAML for infinite static cues and return path."""
        cues = []
        for i, ts in enumerate(target_states):
            tid = ts.get("target_id", "")
            if self._strip_ids and tid not in self._strip_ids:
                _log.warning(
                    "real adapter: skipping manual cue for target %r (not in known strip IDs)",
                    tid,
                )
                continue
            effect_type = ts.get("effect_type", "static")
            color = ts.get("color", [1.0, 1.0, 1.0])
            cues.append({
                "id": f"manual_{i}",
                "start": 0.0,
                "end": 86400.0,
                "target": {"type": "digital_strip", "id": tid},
                "effect": {
                    "mode": "fixed",
                    "id": effect_type,
                    "speed": ts.get("speed", 1.0),
                    "intensity": ts.get("intensity", 1.0),
                    "params": dict(ts.get("effect_params") or {}),
                },
                "color": {"mode": "solid", "color": color},
            })

        if not cues:
            return None

        doc = {
            "schema_version": 2,
            "show": {
                "id": "manual_override",
                "duration": 86400.0,
                "defaults": {
                    "fade_in": 0.0, "fade_out": 0.0,
                    "blend": "replace", "min_effect_hold": 0.0,
                    "switch_cooldown": 0.0,
                },
                "cues": cues,
            },
        }

        tmp_fd, tmp_path = tempfile.mkstemp(suffix=".yaml", prefix="lb_manual_")
        try:
            with os.fdopen(tmp_fd, "w") as f:
                yaml.safe_dump(doc, f, allow_unicode=True)
        except Exception as exc:
            _log.warning("real adapter: failed to write manual show YAML: %s", exc)
            return None

        if self._manual_yaml_tmp and os.path.exists(self._manual_yaml_tmp):
            try:
                os.unlink(self._manual_yaml_tmp)
            except Exception:
                pass
        self._manual_yaml_tmp = tmp_path
        return tmp_path

    def stop_manual(self) -> None:
        """Public method to stop the manual engine subprocess."""
        self._stop_manual()

    def _stop_manual(self) -> None:
        _kill_proc(self._manual_proc, "manual engine")
        self._manual_proc = None
        if self._manual_yaml_tmp and os.path.exists(self._manual_yaml_tmp):
            try:
                os.unlink(self._manual_yaml_tmp)
            except Exception:
                pass
            self._manual_yaml_tmp = None

    # ── aux_triggers polling ───────────────────────────────────────────────────

    def _start_aux_poll(self, aux_triggers: list[dict], start_ms: float) -> None:
        self._stop_aux_poll()
        self._aux_stop_event.clear()
        self._aux_poll_thread = threading.Thread(
            target=self._aux_poll_loop,
            args=(aux_triggers, start_ms),
            daemon=True,
            name="aux-triggers-poll",
        )
        self._aux_poll_thread.start()

    def _stop_aux_poll(self) -> None:
        self._aux_stop_event.set()
        if self._aux_poll_thread and self._aux_poll_thread.is_alive():
            self._aux_poll_thread.join(timeout=2)
        self._aux_poll_thread = None

    def _aux_poll_loop(self, aux_triggers: list[dict], _start_ms: float) -> None:
        """Poll mpv position ~1/s and fire starry_sky on/off triggers."""
        from . import starry_sky
        from .engine_adapter import _mpv  # noqa: PLC0415 — import inside thread

        while not self._aux_stop_event.is_set():
            try:
                mpv = _mpv
                pos_ms = (mpv.get_position() * 1000) if mpv else 0.0

                for trigger in aux_triggers:
                    if trigger.get("target") != "starry_sky":
                        continue
                    at_ms = trigger.get("at_ms", 0)
                    action = trigger.get("action", "")
                    if pos_ms >= at_ms:
                        if action == "on":
                            starry_sky.ensure_on()
                        elif action == "off":
                            starry_sky.ensure_off()
                    else:
                        if action == "on":
                            starry_sky.ensure_off()
            except Exception as exc:
                _log.debug("aux_poll_loop: %s", exc)

            self._aux_stop_event.wait(timeout=1.0)

    # ── shutdown ───────────────────────────────────────────────────────────────

    def shutdown(self) -> None:
        """Clean up all subprocesses and hardware state."""
        self._stop_aux_poll()
        _kill_proc(self._playback_proc, "playback engine")
        self._playback_proc = None
        self._stop_manual()

        from . import starry_sky
        starry_sky.ensure_off()
