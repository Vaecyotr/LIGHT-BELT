#!/usr/bin/env bash
set -euo pipefail

export PULSE_SERVER=unix:/tmp/light-belt-test-pulse.sock
export PYTHONPATH="/work${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONDONTWRITEBYTECODE=1
dbus-run-session -- timeout 25s python3 /work/tests/integration/audio-real-components/probe_bluez_agent.py
mkdir -p /run/dbus
dbus-daemon --system --fork
pulseaudio --system --daemonize=no --exit-idle-time=-1 -n --log-target=stderr \
  --load="module-native-protocol-unix socket=/tmp/light-belt-test-pulse.sock auth-anonymous=1" &
pulse_pid=$!
trap 'kill "$pulse_pid" 2>/dev/null || true' EXIT
for _ in $(seq 1 50); do
  pactl info >/dev/null 2>&1 && break
  kill -0 "$pulse_pid"
  sleep 0.1
done
pactl info >/dev/null
export LIGHT_BELT_TEST_SINK_MODULE
LIGHT_BELT_TEST_SINK_MODULE=$(pactl load-module module-null-sink sink_name=rt5616)
pactl load-module module-null-sink sink_name=decoy sink_properties=device.description=Decoy-Test
pactl set-default-sink decoy
mpv --version | sed -n '1p'
pulseaudio --version
weston --version
python3 /work/tests/integration/audio-real-components/probe_playback.py
python3 /work/tests/integration/audio-real-components/probe.py
python3 /work/tests/integration/audio-real-components/probe_rt5616.py
