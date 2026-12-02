"""Summarize stage timings and independent UDP delivery from saved acceptance traces."""

import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
import json
import math
from pathlib import Path


def percentiles(values):
    ordered = sorted(values)
    return {
        f"p{percentile}": round(ordered[max(0, math.ceil(len(ordered) * percentile / 100) - 1)], 3)
        for percentile in (50, 95, 99, 100)
    } if ordered else {}


def cadence(records, payload):
    if len(records) < 2:
        return {"count": len(records)}
    stamps = [record["at"] for record in records]
    elapsed = stamps[-1] - stamps[0]
    if elapsed <= 0:
        return {"count": len(records)}
    changes = [right["at"] for left, right in zip(records, records[1:])
               if left[payload] != right[payload]]
    identical_since = stamps[0]
    repeat_s = 0.0
    for changed_at in [*changes, stamps[-1]]:
        repeat_s = max(repeat_s, changed_at - identical_since)
        identical_since = changed_at
    return {
        "count": len(records), "hz": round((len(records) - 1) / elapsed, 3),
        "interval_ms": percentiles([(b - a) * 1000 for a, b in zip(stamps, stamps[1:])]),
        "changes": len(changes), "changes_hz": round(len(changes) / elapsed, 3),
        "longest_same_payload_ms": round(repeat_s * 1000, 2),
    }


def trial(path):
    events = json.loads(path.read_text(encoding="utf-8"))
    by_kind = defaultdict(list)
    for event in events:
        by_kind[event["event"]].append(event)
    packets = [dict(item, rgb=item["packet"][20:]) for item in by_kind["udp"]]
    commands = by_kind["command"]
    playing = [event["at"] for event in by_kind["media"] if event["phase"] == "playing"]
    starts, ends = by_kind["render_start"], by_kind["render_complete"]
    render_ms = [(end["at"] - start["at"]) * 1000 for start, end in zip(starts, ends)]
    rejected = [event for event in by_kind["claim"] if not event["accepted"]]
    rejected_ages = [(event.get("monotonic", event["at"]) - event["media"]) * 1000
                     for event in rejected if event.get("media") is not None]
    commits = {(event["n"], event["published_at"]) for event in by_kind["commit"]
               if event["accepted"]}
    first = next((packet for packet in packets if any(bytes.fromhex(packet["rgb"]))), None)
    stable = {}
    if len(playing) > 1 and playing[-1] > playing[0]:
        start, end = playing[0], playing[-1]
        window = end - start
        stable = cadence([packet for packet in packets if start <= packet["at"] <= end], "rgb")
        stable.update(
            produced_hz=round(sum(start <= item["at"] <= end for item in ends) / window, 3),
            sent_hz=round(sum(start <= item["at"] <= end for item in by_kind["send"]) / window, 3),
            committed_hz=round(len({
                (item["n"], item["published_at"]) for item in by_kind["commit"]
                if item["accepted"] and start <= item["at"] <= end
            }) / window, 3),
        )
    return {
        "file": path.name, "produced": len(ends), "submitted_slots": len(commits),
        "send_calls": len(by_kind["send"]), "wire": cadence(packets, "rgb"), "playing": stable,
        "first_nonblack_ms": (round((first["at"] - commands[0]["at"]) * 1000, 3)
                              if first and commands else None),
        "render_duration_ms": percentiles(render_ms),
        "over_budget_at_30fps": sum(elapsed > 1000 / 30 for elapsed in render_ms),
        "candidate_rejections": len(rejected),
        "rejected_media_observation_age_ms": percentiles(rejected_ages),
        "reports": dict(Counter(item["value"].get("role_phase", "unknown")
                                for item in by_kind["report"])),
        "media_phases": sorted({item["value"].get("runtime", {}).get("media_phase")
                                for item in by_kind["report"]} - {None}),
    }


def original_show(directory):
    nodes = defaultdict(list)
    with (directory / "wire.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            record = json.loads(line)
            nodes[record["node"]].append(record)
    with (directory / "samples.jsonl").open(encoding="utf-8") as stream:
        states = [json.loads(line) for line in stream]
    independent = []
    oracle = directory / "player.jsonl"
    if oracle.exists():
        with oracle.open(encoding="utf-8") as stream:
            independent = [event for line in stream if (event := json.loads(line))["event"]
                           == "property-change" and type(event.get("data")) in (float, int)]
    independent_ticks = [event["at"] for event in independent]
    process = defaultdict(list)
    roles = Counter()
    video_windows = defaultdict(Counter)
    clock_report_gap = defaultdict(list)
    aligned = defaultdict(lambda: defaultdict(list))
    compared = set()
    for event in states:
        if event["event"] == "status":
            playback = event["playback"]
            lighting = event["lighting"]
            roles[lighting.get("role_phase", "unknown")] += 1
            runtime = lighting.get("runtime") or {}
            if playback["playback_state"] == "playing":
                window = 30 * (playback["position_ms"] // 30000)
                video_windows[window][runtime.get("video_phase", "unobserved")] += 1
                if runtime.get("media_phase") == "playing" and runtime.get("media_position_s") is not None:
                    # Report sampling is independent at the two boundaries.
                    clock_report_gap[window].append(
                        abs(playback["position_ms"] - 1000 * runtime["media_position_s"])
                    )
                    for key in ("media_observed_at", "committed_at"):
                        stamp = runtime.get(key)
                        if stamp is None or (key, stamp) in compared or not independent_ticks:
                            continue
                        compared.add((key, stamp))
                        index = bisect_left(independent_ticks, stamp)
                        nearest = min(
                            independent[max(0, index - 1):index + 1],
                            key=lambda sample: abs(sample["at"] - stamp),
                        )
                        if abs(nearest["at"] - stamp) <= 0.1:
                            aligned[key][window].append(
                                1000 * (nearest["data"] - runtime["media_position_s"])
                            )
        for item in event.get("processes", ()):
            if "rss_kb" in item:
                process[f'{item["name"]}:{item["pid"]}'].append(item)
    return {
        "nodes": {node: cadence(records, "rgb") for node, records in sorted(nodes.items())},
        "route_events": [event for event in states if event["event"].startswith("route_")],
        "role_reports": dict(roles),
        "video_reports_by_media_30s": dict(video_windows),
        "absolute_gap_between_host_and_sender_reports_ms": {
            start: percentiles(values) for start, values in clock_report_gap.items()
        },
        "nearest_independent_mpv_observation_delta_ms": {
            key: {window: {"count": len(values), **percentiles(values)}
                  for window, values in windows.items()}
            for key, windows in aligned.items()
        },
        "last_packet_black": {
            node: not any(bytes.fromhex(records[-1]["rgb"])) for node, records in nodes.items()
        },
        "max_media_ms": max(event["playback"]["position_ms"] for event in states
                            if event["event"] == "status"),
        "last_playback": next(event["playback"] for event in reversed(states)
                              if event["event"] == "status"),
        "resources": {
            key: {
                "initial_rss_kb": rows[0]["rss_kb"], "final_rss_kb": rows[-1]["rss_kb"],
                "max_rss_kb": max(row["rss_kb"] for row in rows),
                "max_threads": max(row["threads"] for row in rows),
                "max_fds": max(row["fds"] for row in rows),
                "cpu_ticks": ((rows[-1]["user_ticks"] + rows[-1]["system_ticks"])
                              - (rows[0]["user_ticks"] + rows[0]["system_ticks"])),
            }
            for key, rows in process.items()
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", action="append", type=Path, default=[])
    parser.add_argument("--original-show", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    summary = {str(directory): [trial(path) for path in sorted(directory.glob("test_*.json"))]
               for directory in args.trials}
    if args.original_show:
        summary["original_show"] = original_show(args.original_show)
    args.output.write_text(json.dumps(summary, indent=2), encoding="utf-8")
