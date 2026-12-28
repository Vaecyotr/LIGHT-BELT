"""Parent side of the single-sender Engine control channel."""

import io
import json
import logging
import os
from selectors import DefaultSelector, EVENT_WRITE
import sys
import subprocess
import threading
import time

_log = logging.getLogger(__name__)
PREPARATION_TIMEOUT = 10


class EnginePreparationError(RuntimeError):
    """A managed Engine preparation fault already recorded in its status."""


def _drain_stderr(proc: subprocess.Popen, label: str) -> None:
    """Read proc.stderr line-by-line in a daemon thread and log each line as a warning."""
    def _reader():
        try:
            for raw in proc.stderr:
                _log.warning("[%s] %s", label, raw.decode(errors="replace").rstrip())
        finally:
            if hasattr(proc.stderr, "close"):
                proc.stderr.close()
    threading.Thread(target=_reader, daemon=True, name=f"stderr-{label}").start()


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


class ManagedAdapter:
    def __init__(self, profile_path: str, mpv_socket_path: str,
                 python_executable: str = sys.executable) -> None:
        self._profile = profile_path
        self._mpv_socket = mpv_socket_path
        self._python = python_executable
        self._aux_poll_thread: threading.Thread | None = None
        self._aux_stop_event: threading.Event | None = None
        self._aux_error: str | None = None
        self.sender = None
        self.changed = threading.Condition()
        self.number = 0
        self._output_epoch = 0
        self._writer = None
        self._retiring = None
        self._pending_write = False
        self._stopping = False
        self._application_floor = 0
        self._auto_floor = 0
        self._operation_status = None
        self.last_applied = None
        self.last_recovery = 0.0
        self._startup_deadline = 0.0
        self.seek_generation = 0
        self._seek_transition = None
        self.command = None
        self.status = {"role_phase": "idle", "effective_role": "none"}
        self._ddp_destinations = None
        self._software_fault = None

    def set_ddp_destinations(self, destinations):
        """Publish physical routes without replacing the active content command."""
        destinations = {str(node): host for node, host in destinations.items()}
        with self.changed:
            if self._stopping or self._ddp_destinations == destinations:
                return
            self._ddp_destinations = destinations
            self.status = self._current_routes(self.status)
            if self.sender is not None and self.sender.poll() is None and self.command is not None:
                self._schedule_write()

    @property
    def ddp_destinations(self):
        return self._ddp_destinations

    @property
    def software_fault(self):
        return self._software_fault

    def _current_routes(self, status):
        if self._ddp_destinations is None:
            return status
        result = dict(status)
        for field in ("node_submissions", "node_safe_submissions"):
            if field in result:
                result[field] = {
                    node: attempt for node, attempt in result[field].items()
                    if self._ddp_destinations.get(str(node)) == attempt.get("host")
                }
        runtime = result.get("runtime")
        if (runtime and "ddp_submitted_at" in runtime
                and not any(item["submitted"] for item in result.get("node_submissions", {}).values())):
            result["runtime"] = dict(runtime, ddp_submitted_at=None)
        return result

    def validate_software(self) -> None:
        from light_engine.config import Config
        from light_engine.mapping import Layout, PhysicalMapping
        from light_engine.outputs import OutputMode, create_outputs

        config = Config.get_instance(self._profile)
        PhysicalMapping(Layout.from_config(config))
        outputs = create_outputs(config)
        if set(outputs) != {"ddp"} or outputs["ddp"].mode is not OutputMode.PRODUCTION:
            raise ValueError("Host requires one production DDP output")
        output = outputs["ddp"]
        try:
            output.open()
        finally:
            output.close()

    def configure(self, spec, *, wait=False):
        """Publish a complete desired command. Only the pipe worker may block writing it."""
        with self.changed:
            if self._stopping:
                raise RuntimeError("managed lighting adapter is closed")
            if spec != self.command:
                self.number += 1
                fields = ("role", "operation_id", "video_generation", "seek_generation", "media_phase",
                          "media_pid", "media_entry_id", "auto_media", "auto_paused", "auto_release")
                previous = self.command or {}
                # The writer coalesces desired commands. A release may refer to
                # a newer revision than the last one delivered to the sender.
                if spec.get("auto_release") is None and any(
                    previous.get(field) != spec.get(field) for field in (
                        "role", "auto_media", "auto_phone_device", "auto_release",
                        "video_generation", "seek_generation", "media_pid", "media_entry_id",
                    )
                ):
                    self._auto_floor = self.number
                if any(previous.get(field) != spec.get(field) for field in fields):
                    self._application_floor = self.number
                    self._operation_status = None
                if spec["role"] == "none":
                    self._output_epoch += 1
                self.command = spec
                self.status = {
                    "n": self.number, "role_phase": "preparing",
                    "effective_role": self.status["effective_role"],
                }
                if spec["role"] == "none" and self.sender is None and self._writer is None:
                    self.status = {"n": self.number, "role_phase": "idle", "effective_role": "none"}
                else:
                    self._schedule_write()
                self.changed.notify_all()
            request = self.number, spec.get("operation_id"), spec["role"]
        if wait:
            self.wait_applied(request)
        return request

    def wait_applied(self, request, timeout=PREPARATION_TIMEOUT):
        number, operation, role = request

        def current():
            if self.command is None or self.command["role"] != role:
                return False
            if operation is not None:
                return (self.command.get("operation_id") == operation
                        and number >= self._application_floor)
            return self.number == number

        def result():
            if operation is not None and self._operation_status is not None:
                return self._operation_status
            return self.status

        def ready():
            if not current():
                return True
            if role == "none":
                return self.sender is None and not self._pending_write
            status = result()
            return (status.get("n", -1) >= number
                    and status["role_phase"] in ("applied", "fault", "idle"))

        with self.changed:
            if not self.changed.wait_for(ready, timeout):
                if current():
                    self.status = {"n": self.number, "role_phase": "fault",
                                   "effective_role": "none", "reason": "lighting content did not become ready"}
                raise EnginePreparationError("lighting content did not become ready")
            if not current():
                return False
            status = result()
            if status["role_phase"] == "fault":
                raise EnginePreparationError(status.get("reason", "lighting failed"))
            if role != "none" and status["role_phase"] != "applied":
                raise EnginePreparationError("lighting stopped before it became ready")
            return True

    def refresh_audio(self, select_target):
        """Refresh the selected source without changing the media operation."""
        with self.changed:
            spec = self.command
            if spec is not None and spec["role"] != "none":
                self.configure(dict(spec, target=select_target(spec)))

    def _schedule_write(self):
        self._pending_write = True
        if self._writer is None:
            self._writer = threading.Thread(target=self._send, name="managed-control", daemon=True)
            self._writer.start()
        self.changed.notify_all()

    def _spawn(self):
        process = subprocess.Popen(
            [self._python, "-m", "light_engine.managed", "--config", self._profile],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        with self.changed:
            self.sender = process
            self._startup_deadline = time.monotonic() + PREPARATION_TIMEOUT
        _drain_stderr(process, "managed-engine")
        threading.Thread(target=self._read, args=(process,), name="managed-status", daemon=True).start()
        return process

    def _send(self):
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self._pending_write or self._stopping)
                if not self._pending_write:
                    return
                self._pending_write = False
                spec, number, process = self.command, self.number, self.sender
                if spec is None:
                    continue
            if process is not None and process.poll() is not None:
                self._forget_sender(process)
                process = None
            try:
                if process is None and spec["role"] != "none":
                    process = self._spawn()
                with self.changed:
                    # An off received during process startup fences the first command.
                    spec, number = self.command, self.number
                    self._pending_write = False
                    payload = dict(spec, n=number, mpv_socket=self._mpv_socket,
                                   output_epoch=self._output_epoch)
                    if spec.get("auto_release") is not None:
                        payload["auto_release_floor"] = self._auto_floor
                    if self._ddp_destinations is not None:
                        payload["ddp_destinations"] = self._ddp_destinations
                    if spec["role"] == "none":
                        self._retiring = process
                if process is not None:
                    self._write(process, payload)
                    if spec["role"] == "none":
                        self._reap_sender(process)
                else:
                    with self.changed:
                        if self.number == number:
                            self.status = {"n": number, "role_phase": "idle", "effective_role": "none"}
                        self.changed.notify_all()
            except (OSError, RuntimeError, ValueError) as exc:
                release_fault = None
                with self.changed:
                    self._software_fault = str(exc)
                    if process is not self._retiring or self.number == number:
                        self.status = {"n": self.number, "role_phase": "fault",
                                       "effective_role": "none", "reason": str(exc)}
                        if (self.command or {}).get("auto_release") is not None:
                            release_fault = self.number
                    self.changed.notify_all()
                if process is not None:
                    try:
                        _kill_proc(process, "managed sender")
                    except RuntimeError:
                        _log.exception("Could not reap failed managed sender")
                    else:
                        self._forget_sender(process)
                if release_fault is not None:
                    self._notify_auto_release(release_fault)

    @staticmethod
    def _write(process, payload):
        data = (json.dumps(payload, allow_nan=False) + "\n").encode()
        raw = getattr(process.stdin, "raw", None)
        if os.name != "posix" or not isinstance(raw, io.FileIO):
            process.stdin.write(data)
            process.stdin.flush()
            return
        fd = raw.fileno()
        os.set_blocking(fd, False)
        pending = memoryview(data)
        deadline = time.monotonic() + 3
        with DefaultSelector() as writable:
            writable.register(fd, EVENT_WRITE)
            while pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not writable.select(remaining):
                    raise TimeoutError("managed sender stopped reading controls")
                try:
                    pending = pending[os.write(fd, pending):]
                except BlockingIOError:
                    continue

    def _read(self, process):
        try:
            for line in process.stdout:
                msg = json.loads(line)
                with self.changed:
                    if process is not self.sender:
                        continue
                    self._startup_deadline = 0.0
                    operation = (self.command or {}).get("operation_id")
                    phase = msg.get("role_phase")
                    if (operation is not None and msg.get("operation_id") == operation
                            and self._application_floor <= msg.get("n", -1) <= self.number
                            and phase in ("applied", "fault")
                            and (phase == "fault" or msg.get("effective_role") == self.command["role"])):
                        if self._operation_status is None:
                            self._operation_status = msg
                            self.changed.notify_all()
                    if msg.get("n") != self.number:
                        continue
                    if (phase == "idle" and self._retiring is process
                            and self.status.get("n") == self.number and self.status["role_phase"] == "fault"):
                        continue
                    msg = self._current_routes(msg)
                    self.status = msg
                    if msg.get("software_fault"):
                        self._software_fault = msg.get("reason", "managed sender fault")
                    elif msg["role_phase"] == "applied":
                        self._software_fault = None
                        self.last_applied = {key: msg[key] for key in
                                             ("n", "operation_id", "frame_seq", "submitted_ms", "effective_role")
                                             if key in msg}
                    self.changed.notify_all()
                    release = (self.command or {}).get("auto_release")
                    release_finished = release is not None and (phase == "fault" or (
                        phase == "applied" and msg.get("auto_release_completed") == release
                    ))
                if release_finished:
                    self._notify_auto_release(msg["n"])
                if msg.get("node_submissions"):
                    from .engine_adapter import _record_ddp_submissions

                    _record_ddp_submissions(msg)
        finally:
            if hasattr(process.stdout, "close"):
                process.stdout.close()
            release_fault = None
            with self.changed:
                if (process is self.sender and process is not self._retiring
                        and self.status.get("role_phase") not in ("idle", "fault")
                        and (self.command is None or self.command["role"] != "none")):
                    self._software_fault = "lighting sender closed"
                    self.status = {"n": self.number, "role_phase": "fault",
                                   "effective_role": "none", "reason": self._software_fault}
                    if (self.command or {}).get("auto_release") is not None:
                        release_fault = self.number
                    self.changed.notify_all()
            if release_fault is not None:
                self._notify_auto_release(release_fault)

    def _notify_auto_release(self, number):
        from .engine_adapter import _reconcile_auto_release

        _reconcile_auto_release(self, number)

    def _forget_sender(self, process):
        if process.stdin:
            try:
                process.stdin.close()
            except OSError:
                _log.debug("Managed sender pipe was already closed", exc_info=True)
        with self.changed:
            if self.sender is process:
                self.sender = None
            if self._retiring is process:
                self._retiring = None
            self.changed.notify_all()

    def _reap_sender(self, process):
        try:
            # 冷启动时关灯命令已进管道，但子进程要完成导入才能读取，沿用剩余启动预算。
            exit_code = process.wait(timeout=max(3, self._startup_deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            _kill_proc(process, "managed sender")
            exit_code = process.poll()
        with self.changed:
            if self.command["role"] == "none" and self.status["role_phase"] != "fault":
                if exit_code == 0 and self.status["role_phase"] != "idle":
                    self.status = {"n": self.number, "role_phase": "idle", "effective_role": "none"}
                elif exit_code != 0:
                    reason = f"managed sender stopped before a clean shutdown ({exit_code})"
                    self._software_fault = reason
                    self.status = {"n": self.number, "role_phase": "fault",
                                   "effective_role": "none", "reason": reason}
        self._forget_sender(process)

    def on_playback_start(self, show, start_ms):
        if show.get("aux_triggers"):
            self._start_aux_poll(show["aux_triggers"], start_ms or 0)

    def on_playback_stop(self):
        owned_trigger = self._aux_poll_thread is not None
        self._stop_aux_poll()
        if not owned_trigger:
            return
        from . import starry_sky

        self._aux_error = None
        try:
            starry_sky.ensure_off()
        except OSError as exc:
            self._aux_error = str(exc)
            _log.warning("Starry sky stop submission failed: %s", exc)
        return self._aux_error

    def on_playback_seek_prepare(self):
        self._stop_aux_poll()

    def begin_seek(self, video_generation):
        with self.changed:
            self.seek_generation += 1
            self._seek_transition = (video_generation, self.seek_generation, time.monotonic() + 0.5)

    def seek_hold_until(self, video_generation):
        with self.changed:
            if self._seek_transition is not None:
                media, seek, deadline = self._seek_transition
                if (media, seek) == (video_generation, self.seek_generation):
                    return deadline
        return None

    def resume_aux(self, show):
        if show and show.get("aux_triggers"):
            self._start_aux_poll(show["aux_triggers"], None)
        return show is not None

    def _start_aux_poll(self, triggers, start_ms):
        self._stop_aux_poll()
        actions = sorted(
            ((item["at_ms"], item["action"] == "on") for item in triggers
             if item.get("target") == "starry_sky" and item.get("action") in {"on", "off"}),
            key=lambda entry: entry[0],
        )
        if not actions:
            return
        stop = self._aux_stop_event = threading.Event()
        self._aux_poll_thread = threading.Thread(
            target=self._aux_poll_loop, args=(actions, start_ms, stop),
            daemon=True, name="aux-triggers-poll",
        )
        self._aux_poll_thread.start()

    def _stop_aux_poll(self):
        if self._aux_stop_event is not None:
            self._aux_stop_event.set()
            self._aux_poll_thread.join()
            self._aux_poll_thread = self._aux_stop_event = None

    def _aux_poll_loop(self, actions, start_ms, stop):
        from . import engine_adapter as host, starry_sky

        desired = None
        position_ms = start_ms
        while not stop.is_set():
            mpv = host._mpv
            if mpv is not None:
                response = mpv._send(["get_property", "time-pos"])
                if response.get("error") == "success" and isinstance(response.get("data"), (float, int)):
                    position_ms = response["data"] * 1000
            if position_ms is None:
                stop.wait(1)
                continue
            wanted = starry_sky.action_at_position(actions, position_ms)
            if wanted != desired and not stop.is_set():
                desired = wanted
                try:
                    starry_sky.ensure_on() if wanted else starry_sky.ensure_off()
                except OSError as exc:
                    self._aux_error = str(exc)
                    _log.warning("Starry sky trigger submission failed at %.0f ms: %s", position_ms, exc)
                else:
                    self._aux_error = None
            stop.wait(1)

    def recover_sender(self):
        with self.changed:
            if not (not self._stopping and self.command and self.command["role"] != "none"
                    and (self.sender is None or self.sender.poll() is not None)
                    and self.status["role_phase"] == "fault"
                    and time.monotonic() - self.last_recovery >= 5):
                return
            self.last_recovery = time.monotonic()
            self.command = None
        from . import engine_adapter as host

        host._reconcile_lighting()

    def shutdown(self):
        with self.changed:
            if not self._stopping:
                self.configure({"role": "none"})
                self._stopping = True
                self.changed.notify_all()
            request = self.number, None, "none"
            writer = self._writer
        try:
            self.wait_applied(request)
        finally:
            if writer is not None:
                writer.join(timeout=2)
            self.on_playback_stop()
