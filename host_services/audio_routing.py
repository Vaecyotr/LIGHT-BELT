"""PulseAudio route operations used by the Bluetooth audio coordinator."""

from __future__ import annotations

import asyncio
import json
import os
import itertools
import logging
import re
import shlex
from typing import Any

from .bluetooth import (
    AudioInfrastructureUnavailable, AudioObservationUnavailable, AudioPolicyConflict, BackendUnavailable,
)


def pulse_volume_positive(item: dict[str, Any]) -> bool:
    volume = item.get("volume")
    return isinstance(volume, dict) and any(
        isinstance(channel, dict) and type(channel.get("value")) is int and channel["value"] > 0
        for channel in volume.values()
    )


class PulseAudioRouter:
    """Create and verify one owned Bluetooth loopback on the selected sink."""

    def __init__(
        self, *, runner=None, subscriber=None,
        route_property: str = "light_belt.route_owner"
    ) -> None:
        self._runner = runner or self._run
        self._subscriber = subscriber
        self.route_property = route_property
        self._module_id: str | None = None
        self._route: dict[str, Any] | None = None
        self._watch_task: asyncio.Task | None = None
        self._watch_process = None
        self._watch_callback = None
        self._generation = 0
        self._route_graph_revision = 0
        self._output_revision = 0
        self._stream_change_revision = 0
        self._flow_generations: dict[tuple[str, int], int] = {}
        self._flow_generation_counter = itertools.count(1)

    @property
    def generation(self) -> int:
        """Return the observed PulseAudio server incarnation."""
        return self._generation

    @property
    def output_revision(self) -> tuple[int, int] | None:
        if self._watch_process is None or self._watch_process.returncode is not None:
            return None
        return self.generation, self._output_revision

    def flow_generation(self, kind: str, index: int) -> int:
        """Return the observed lifecycle generation of one PA stream index."""
        return self._flow_generations.get((kind, index), 0)

    def _observe_event(self, event: str) -> bool:
        match = re.search(
            r"Event '(new|remove|change)' on (sink-input|source-output|source|sink|server|module|card) #(\d+)",
            event,
        )
        if match:
            action, kind, index = match.groups()
            self._output_revision += 1
            if action in {"new", "remove"} and kind in {"sink", "sink-input", "source-output", "source", "module"}:
                self._route_graph_revision += 1
            if action == "change" and kind in {"sink-input", "source-output"}:
                self._stream_change_revision += 1
            if kind not in {"sink", "sink-input", "source-output", "source", "card"}:
                return True
            key = (kind, int(index))
            if action == "new":
                self._flow_generations[key] = next(self._flow_generation_counter)
            elif action == "remove":
                self._flow_generations.pop(key, None)
            return True
        return False

    async def _invalidate_observation(self) -> None:
        self._generation += 1
        self._flow_generations.clear()
        if self._watch_callback is not None:
            try:
                result = self._watch_callback()
                if hasattr(result, "__await__"):
                    await result
            except Exception:
                logging.getLogger(__name__).exception(
                    "PulseAudio target reconciliation failed after observer loss"
                )

    async def start_monitor(self, callback) -> None:
        self._watch_callback = callback
        if self._watch_task is None or self._watch_task.done():
            self._watch_task = asyncio.create_task(self._monitor_loop())

    async def stop_monitor(self) -> None:
        task, self._watch_task = self._watch_task, None
        process, self._watch_process = self._watch_process, None
        if task is not None or process is not None:
            self._generation += 1
            self._flow_generations.clear()
        if process is not None and process.returncode is None:
            process.terminate()
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if process is not None and process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), timeout=1)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()

    async def _monitor_loop(self) -> None:
        delay = 0.2
        while self._watch_callback is not None:
            try:
                if self._subscriber is not None:
                    stream = self._subscriber()
                    if hasattr(stream, "__await__"):
                        stream = await stream
                    async for event in stream:
                        delay = 0.2
                        if not self._observe_event(str(event)):
                            continue
                        result = self._watch_callback()
                        if hasattr(result, "__await__"):
                            await result
                    await self._invalidate_observation()
                else:
                    process = await asyncio.create_subprocess_exec(
                        "pactl", "subscribe", stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL,
                        env={**os.environ, "LC_ALL": "C", "LANG": "C"},
                    )
                    self._watch_process = process
                    if process.stdout is None:
                        raise BackendUnavailable("pactl subscribe has no stdout")
                    while True:
                        line = await process.stdout.readline()
                        if not line:
                            break
                        delay = 0.2
                        # Each pactl query opens a client. Reacting to its
                        # client events would schedule another query.
                        if not self._observe_event(line.decode(errors="replace")):
                            continue
                        result = self._watch_callback()
                        if hasattr(result, "__await__"):
                            await result
                    await process.wait()
                    self._watch_process = None
                    # A subscription ending can mean PA restarted; reconcile.
                    await self._invalidate_observation()
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return
            except Exception:
                await self._invalidate_observation()
                await asyncio.sleep(delay)
                delay = min(2.0, delay * 2)
            finally:
                process, self._watch_process = self._watch_process, None
                if process is not None and process.returncode is None:
                    process.terminate()
                    try:
                        await asyncio.wait_for(process.wait(), 1)
                    except asyncio.TimeoutError:
                        process.kill()
                        await process.wait()

    async def _run(self, *args: str) -> str:
        process = await asyncio.create_subprocess_exec(
            "pactl",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "LC_ALL": "C"},
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), 5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise
        if process.returncode:
            message = (
                stderr.decode(errors="replace").strip()
                or stdout.decode(errors="replace").strip()
            )
            error = AudioObservationUnavailable if "list" in args or "get-default-sink" in args else BackendUnavailable
            raise error(message or f"pactl {' '.join(args)} failed")
        return stdout.decode(errors="replace")

    async def open(self, source: str, sink: str, *, device_id: str) -> dict[str, Any]:
        if self._module_id is not None:
            await self.close()
        await self.assert_no_phone_route(target_sink=sink)
        args = [
            "load-module",
            "module-loopback",
            f"source={source}",
            f"sink={sink}",
            "source_dont_move=true",
            "sink_dont_move=true",
            f"sink_input_properties={self.route_property}={device_id}",
        ]
        module_id = (await self._runner(*args)).strip()
        if not module_id.isdigit():
            raise BackendUnavailable("pactl did not return a loopback module index")
        self._module_id = module_id
        property_value = f"{self.route_property}={device_id}"
        route = {
            "module_id": module_id,
            "source": source,
            "sink": sink,
            "device": device_id,
            "property": property_value,
            "verified": False,
        }
        self._route = route
        try:
            modules = await self._runner("list", "short", "modules")
            if not self._module_matches(modules, route):
                raise BackendUnavailable(
                    "loopback module readback did not match requested route"
                )
            route["verified"] = True
            self._route = route
            return dict(route)
        except Exception:
            await self.close()
            raise

    async def close(self) -> None:
        module_id = self._module_id
        if module_id is None:
            return
        modules = await self._runner("list", "short", "modules")
        if self._route and self._module_matches(modules, self._route):
            await self._runner("unload-module", module_id)
            modules = await self._runner("list", "short", "modules")
            if self._module_matches(modules, self._route):
                raise BackendUnavailable("owned loopback module remains after unload")
        self._module_id = None
        self._route = None

    async def route_details(self, module_id: str) -> dict[str, Any]:
        route = self._route
        modules = await self._runner("list", "short", "modules")
        if (
            route is None
            or route.get("module_id") != module_id
            or not self._module_matches(modules, route)
        ):
            self._module_id = None
            self._route = None
            raise BackendUnavailable("owned Bluetooth route disappeared or changed")
        sinks = json.loads(await self._runner("--format=json", "list", "sinks"))
        inputs = json.loads(await self._runner("--format=json", "list", "sink-inputs"))
        sink = next((s for s in sinks if s["name"] == route["sink"]), None)
        matches = [s for s in inputs if str(s.get("owner_module")) == module_id]
        if (
            not sink
            or len(matches) != 1
            or str(matches[0]["sink"]) != str(sink["index"])
        ):
            raise BackendUnavailable(
                "owned loopback has no unique stream on the selected sink"
            )
        return {
            "sink_input_index": int(matches[0]["index"]),
            "sink_index": int(sink["index"]),
            "monitor_source": sink["monitor_source"],
            "corked": matches[0].get("corked"),
            "muted": matches[0].get("mute"),
            "volume_positive": pulse_volume_positive(matches[0]),
            "channel_volumes": [v.get("value") for v in (matches[0].get("volume") or {}).values()],
        }

    async def loopback_capture(self, route: dict[str, Any]) -> dict[str, Any] | None:
        sources = json.loads(await self._runner("--format=json", "list", "sources"))
        source = next((row for row in sources if row["name"] == route["source"]), None)
        if source is None:
            return None
        outputs = json.loads(await self._runner("--format=json", "list", "source-outputs"))
        captures = [row for row in outputs if str(row.get("owner_module")) == route["module_id"]]
        if len(captures) != 1 or str(captures[0].get("source")) != str(source["index"]):
            return None
        return captures[0]

    async def recover_owned(
        self, valid_sources: set[str], valid_sinks: set[str]
    ) -> dict[str, Any] | None:
        """Adopt one verifiable orphaned Host route and remove duplicates."""
        modules = await self._runner("list", "short", "modules")
        owned = []
        for line in modules.splitlines():
            fields = line.split("\t", 2)
            if len(fields) != 3 or fields[1] != "module-loopback":
                continue
            args = dict(
                word.split("=", 1) for word in shlex.split(fields[2]) if "=" in word
            )
            owner = args.get("sink_input_properties", "")
            if not owner.startswith(f"{self.route_property}="):
                continue
            device_id = owner.split("=", 1)[1]
            owned.append(
                {
                    "module_id": fields[0],
                    "source": args.get("source"),
                    "sink": args.get("sink"),
                    "device": device_id,
                    "property": owner,
                    "verified": False,
                }
            )
        valid = [
            route
            for route in owned
            if route["source"] in valid_sources
            and route["sink"] in valid_sinks
            and args_are_stable(modules, route)
        ]
        # Multiple owned modules are ambiguous. Remove them all and report no
        # recovered route so the caller can keep program audio gated.
        if len(valid) != 1 or len(owned) != 1:
            for route in owned:
                await self._runner("unload-module", route["module_id"])
            remaining = await self._runner("list", "short", "modules")
            if any(
                f"{self.route_property}=" in line for line in remaining.splitlines()
            ):
                raise AudioPolicyConflict(
                    "unable to clear ambiguous orphaned Bluetooth routes"
                )
            return None
        route = valid[0]
        route["verified"] = True
        self._module_id = route["module_id"]
        self._route = route
        try:
            details = await self.route_details(route["module_id"])
        except BackendUnavailable:
            await self.close()
            return None
        route.update(details)
        route["monitor_source"] = f"{route['sink']}.monitor"
        return dict(route)

    async def assert_no_phone_route(
        self, *, ignore_owned: bool = False, target_sink: str | None = None
    ) -> None:
        """Check the capture-to-playback graph for competing Bluetooth output."""
        for _ in range(2):
            revision = (self.generation, self._route_graph_revision)
            stream_revision = self._stream_change_revision
            target_name = target_sink or (await self._runner("get-default-sink")).strip()
            sinks = json.loads(await self._runner("--format=json", "list", "sinks"))
            sources = json.loads(await self._runner("--format=json", "list", "sources"))
            modules = await self._runner("list", "short", "modules")
            # A capture can move without a new stream or module.
            source_outputs = json.loads(await self._runner("--format=json", "list", "source-outputs"))
            inputs = json.loads(await self._runner("--format=json", "list", "sink-inputs"))
            if stream_revision != self._stream_change_revision:
                # Volume changes and endpoint moves arrive as the same PA event.
                new_outputs = json.loads(await self._runner("--format=json", "list", "source-outputs"))
                new_inputs = json.loads(await self._runner("--format=json", "list", "sink-inputs"))
                if (self._stream_endpoints(source_outputs, "source") != self._stream_endpoints(new_outputs, "source")
                        or self._stream_endpoints(inputs, "sink") != self._stream_endpoints(new_inputs, "sink")):
                    continue
            if (self.generation, self._route_graph_revision) == revision:
                break
        else:
            raise AudioInfrastructureUnavailable("PulseAudio route graph changed during inspection")
        if any(not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)
               for rows in (sinks, sources, source_outputs, inputs)):
            raise BackendUnavailable("PulseAudio returned a malformed route graph")
        if any(type(row.get("index")) is not int for row in (*sinks, *sources)):
            raise BackendUnavailable("PulseAudio returned a malformed sink or source index")
        sink_indices = {row["index"] for row in sinks}
        if any(type(row.get("sink")) is not int or row["sink"] not in sink_indices for row in inputs):
            raise BackendUnavailable("PulseAudio playback stream has no classifiable output sink")

        module_names = {fields[0]: fields[1] for line in modules.splitlines()
                        if len(fields := line.split("\t", 2)) >= 2}
        target = next((row for row in sinks if row.get("name") == target_name), None)
        if target is None:
            raise BackendUnavailable("PulseAudio target output is absent from the sink graph")
        source_by_index = {str(row["index"]): row for row in sources}
        sink_by_monitor = {row["monitor_source"]: row["index"] for row in sinks if row.get("monitor_source")}
        owned = self._route if ignore_owned and self._route and self._module_matches(modules, self._route) else None
        pending_sinks = [target["index"]]
        inspected_sinks = set()
        while pending_sinks:
            sink_index = pending_sinks.pop()
            if sink_index in inspected_sinks:
                continue
            inspected_sinks.add(sink_index)
            for stream in inputs:
                if stream["sink"] != sink_index:
                    continue
                owner = str(stream.get("owner_module", ""))
                if owned and owner == owned["module_id"]:
                    continue
                props = stream.get("properties", {})
                module = module_names.get(owner)
                loopback = module == "module-loopback" or stream.get("driver") == "module-loopback.c"
                if props.get(self.route_property):
                    raise AudioPolicyConflict("an owned Bluetooth playback stream still exists")
                # Jammy pactl serializes present client IDs as decimal strings.
                client = str(stream.get("client", ""))
                valid_client = client.isascii() and client.isdecimal() and int(client) < 2**32 - 1
                if owner in module_names and not valid_client:
                    # Filters and combine sinks can forward playback without a capture stream.
                    pending_sinks.extend(row["index"] for row in sinks if str(row.get("owner_module")) == owner)
                captures = [
                    row for row in source_outputs if (
                        owner in module_names and str(row.get("owner_module", "")) == owner
                        and (loopback or (not valid_client and row.get("client") is None))
                        or valid_client and str(row.get("client", "")) == client
                    )
                ]
                if loopback and not captures:
                    raise AudioPolicyConflict("a playback loopback has no classifiable capture")
                for capture in captures:
                    source = source_by_index.get(str(capture.get("source")))
                    if not source:
                        raise AudioPolicyConflict("a playback stream's capture source is unknown")
                    source_props = source.get("properties", {})
                    source_name = str(source.get("name", ""))
                    if (source_name.lower().startswith("bluez_source.")
                            or source_props.get("device.api") in {"bluez", "bluez5"}
                            or source_props.get("device.bus") == "bluetooth"):
                        raise AudioPolicyConflict("a Bluetooth capture is connected to a playback stream")
                    upstream_sink = sink_by_monitor.get(source_name)
                    if upstream_sink is not None:
                        pending_sinks.append(upstream_sink)
                    elif source_name.endswith(".monitor"):
                        raise AudioPolicyConflict("a playback stream uses an unknown sink monitor")

    @staticmethod
    def _stream_endpoints(rows, endpoint):
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise BackendUnavailable("PulseAudio returned malformed stream endpoints")
        return [(row.get("index"), row.get(endpoint), row.get("owner_module"), row.get("client")) for row in rows]

    async def assert_exclusive_policy(self, *, require_clear: bool = False) -> None:
        if require_clear:
            await self.assert_no_phone_route()
            return
        modules = await self._runner("list", "short", "modules")
        policies = 0
        for line in modules.splitlines():
            fields = line.split("\t", 2)
            if len(fields) < 3:
                continue
            module, args = fields[1], fields[2]
            if module == "module-bluetooth-policy":
                policies += 1
                options = dict(
                    word.split("=", 1) for word in shlex.split(args) if "=" in word
                )
                if options.get("a2dp_source", "true").lower() not in {
                    "false",
                    "0",
                    "no",
                }:
                    raise AudioPolicyConflict(
                        "native Bluetooth policy may create competing A2DP loopbacks"
                    )
        if policies != 1:
            raise AudioPolicyConflict(
                "expected one native Bluetooth policy with automatic routing disabled"
            )

    @staticmethod
    def _module_matches(text: str, route: dict[str, Any]) -> bool:
        for line in text.splitlines():
            fields = line.split("\t", 2)
            if (
                len(fields) != 3
                or fields[0] != route["module_id"]
                or fields[1] != "module-loopback"
            ):
                continue
            args = dict(
                word.split("=", 1) for word in shlex.split(fields[2]) if "=" in word
            )
            return (
                args.get("source") == route["source"]
                and args.get("sink") == route["sink"]
                and args.get("source_dont_move") == "true"
                and args.get("sink_dont_move") == "true"
                and args.get("sink_input_properties") == f"{route['property']}"
            )
        return False


def args_are_stable(text: str, route: dict[str, Any]) -> bool:
    for line in text.splitlines():
        fields = line.split("\t", 2)
        if len(fields) == 3 and fields[0] == route["module_id"]:
            args = dict(
                word.split("=", 1) for word in shlex.split(fields[2]) if "=" in word
            )
            return (
                args.get("source_dont_move") == "true"
                and args.get("sink_dont_move") == "true"
            )
    return False
