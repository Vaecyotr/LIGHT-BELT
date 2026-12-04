"""Encode stored real-engine RGB evidence, or make synchronized A/C comparisons.

This does not rerender effects. It reads render_program's frames.npz and exact
feature trace, overlays the original source picture, and muxes its soundtrack.
"""

from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path
from types import SimpleNamespace
import subprocess
from tempfile import TemporaryDirectory

import numpy as np

from scripts.acceptance.render_program import _encoder, strip_panel


def encode(source, output, start=None, end=None, label=None):
    source, output = Path(source), Path(output)
    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    start = manifest["start"] if start is None else start
    end = manifest["end_exclusive"] if end is None else end
    if not manifest["start"] <= start < end <= manifest["end_exclusive"]:
        raise ValueError("Preview interval is not contained in stored evidence")
    if any(abs(value * 30 - round(value * 30)) > 1e-7 for value in (start, end)):
        raise ValueError("Preview boundaries must lie on the 30Hz sample grid")
    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    data = np.load(source / "frames.npz", allow_pickle=False)
    times, offsets, ids = data["timestamps"], data["strip_offsets"], data["strip_ids"]
    pixels = data["ddp_rgb8"]
    selected = np.flatnonzero((times >= start - 1e-8) & (times < end - 1e-8))
    if len(selected) != round((end - start) * 30):
        raise ValueError("Stored frame grid does not cover preview interval")
    process = _encoder(manifest["video"], manifest["audio"], output, start, end-start)
    written = 0
    try:
        with gzip.open(source / "features.jsonl.gz", "rt", encoding="utf-8") as trace:
            for index, line in enumerate(trace):
                if index < selected[0]:
                    continue
                if index > selected[-1]:
                    break
                features = json.loads(line)
                if abs(features["timestamp"] - times[index]) > 1e-8:
                    raise ValueError("Features and RGB timestamps disagree")
                strips = {str(sid): pixels[index, offsets[i]:offsets[i+1]] for i, sid in enumerate(ids)}
                audio = SimpleNamespace(**features["audio"]) if features["audio"] else None
                video = SimpleNamespace(**features["video"]) if features["video"] else None
                process.stdin.write(strip_panel(strips, times[index], label or manifest["label"],
                                               audio, video).tobytes())
                written += 1
                if written % 300 == 0:
                    print(f"{label or manifest['label']} preview: {written}/{len(selected)} frames", flush=True)
    finally:
        process.stdin.close()
        code = process.wait()
        if code:
            raise RuntimeError(f"Preview FFmpeg failed: {code}")
    if written != len(selected):
        raise ValueError("Incomplete feature trace")
    data.close()
    if (output.resolve() == (source / "preview.mp4").resolve()
            and start == manifest["start"] and end == manifest["end_exclusive"]):
        manifest["preview_status"] = "complete"
        (source / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return written


def compare(left, right, output, start, end):
    """Encode both archives under one sample grid; retain the left soundtrack."""
    manifests = [json.loads((Path(folder) / "manifest.json").read_text(encoding="utf-8"))
                 for folder in (left, right)]
    for key in ("video_sha256", "audio_sha256", "fps", "strip_ids", "strip_offsets",
                "effective_config", "sampling", "audio_analysis", "pcm_capture_model", "random_seed"):
        if manifests[0].get(key) != manifests[1].get(key):
            raise ValueError(f"Comparison requires identical {key}")
    with TemporaryDirectory(prefix="light-belt-compare-") as directory:
        left_file, right_file = Path(directory) / "left.mp4", Path(directory) / "right.mp4"
        left_count = encode(left, left_file, start, end)
        right_count = encode(right, right_file, start, end)
        if left_count != right_count:
            raise ValueError("Comparison frame counts differ")
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
            "-threads", "2", "-i", str(left_file), "-threads", "2", "-i", str(right_file),
            "-filter_complex_threads", "1", "-filter_complex", "[0:v][1:v]hstack=inputs=2[out]",
            "-map", "[out]", "-map", "0:a:0", "-c:v", "libx264", "-threads", "2",
            "-preset", "fast", "-crf", "16", "-pix_fmt", "yuv420p", "-c:a", "copy",
            "-movflags", "+faststart", str(output),
        ], check=True)
    return left_count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--compare", type=Path, help="Second raw archive; output side-by-side")
    parser.add_argument("--start", type=float)
    parser.add_argument("--end", type=float)
    parser.add_argument("--label")
    args = parser.parse_args()
    if args.compare:
        if args.start is None or args.end is None:
            parser.error("Comparison requires --start and --end")
        count = compare(args.source, args.compare, args.output, args.start, args.end)
    else:
        count = encode(args.source, args.output, args.start, args.end, args.label)
    print(json.dumps({"output": str(args.output), "frames": count, "fps": 30}))


if __name__ == "__main__":
    main()
