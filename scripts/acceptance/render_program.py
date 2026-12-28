"""Reproducible production-Engine score render and fixed-scale 30 fps preview.

Run as ``.\\.python\\Scripts\\python.exe -m scripts.acceptance.render_program``.
Intervals always replay from zero: stateful analysis/effects are never seeked.
No hardware transport is opened. Preview RGB is the actual DDP quantization,
without display gain; the 2D schematic does not model COB optics/reflections.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import gzip
import hashlib
import json
import random
from pathlib import Path
import subprocess
import time
from unittest.mock import patch

import cv2
import numpy as np

from light_engine.cli import _configure_engine_show
from light_engine.clock import OfflineRenderClock
from light_engine.config import Config
from light_engine.engine import Engine
from light_engine.outputs import NullOutput
from light_engine.outputs.ddp_output import DdpOutput
from light_engine.show import compositor
from scripts.acceptance.offline_program_pcm import OfflineProgramPCM
from scripts.acceptance.replay_program_features import AUDIO_ANALYSIS, StoredProgramFeatures


WIDTH, HEIGHT = 1280, 720
SAMPLING = "t=n/30, replay from zero; Engine production analysis schedules and context dt"
PCM_MODEL = "48kHz stereo signed16; complete20ms blocks end<=media_time; unity gain/no drops/no PA latency"


class ZeroOriginClock(OfflineRenderClock):
    """Offline sample grid including t=0, with the normal nonzero frame dt."""

    def __init__(self, fps):
        super().__init__(fps)
        self._index = -1

    def tick(self):
        self._index += 1
        self._time = self._index / self._fps
        return self._delta

    def reset(self):
        super().reset()
        self._index = -1


def preview_scale(counts):
    cell_width = (WIDTH - 210) // max(counts)
    row_height = min(29, (HEIGHT - 425) // len(counts))
    if not cell_width or row_height < 1:
        raise ValueError("Layout exceeds preview resolution")
    return cell_width, row_height


def strip_panel(strips, timestamp, label, audio, video):
    """All units are equally wide; one unit is flat color, never interpolated."""
    canvas = np.full((HEIGHT, WIDTH, 3), 8, dtype=np.uint8)

    def text(value, x, y, scale=0.5, color=(195, 195, 195)):
        cv2.putText(canvas, value, (x, y), cv2.FONT_HERSHEY_SIMPLEX,
                    scale, color, 1, cv2.LINE_AA)

    text(f"{label} | media {timestamp:07.3f} s | 30 fps", 695, 55, 0.65)
    text("PHYSICAL OUTPUT / actual DDP RGB8", 695, 100)
    cell_width, row_height = preview_scale([len(pixels) for pixels in strips.values()])
    text(f"1 unit = {cell_width} screen px", 695, 135)
    text(f"{len(strips)} strips after physical mapping", 695, 165)
    text("No preview brightness / saturation boost", 695, 225)
    text("2D scale diagram; NOT HARDWARE VERIFIED", 695, 275)
    text("COB optics, room reflections and camera", 695, 305)
    text("exposure are not simulated.", 695, 335)
    if audio is not None:
        text(f"AUDIO rms {audio.rms:.3f} onset {audio.onset:.3f}", 20, 390)
    if video is not None:
        text(f"VIDEO analysis t={video.timestamp:.3f}s", 680, 390)
    for index, sid in enumerate(strips):
        pixels = strips[sid]
        y = 425 + row_height * index
        if row_height >= 15:
            text(f"{sid}  {len(pixels):2d}u", 22, y + 14)
        ribbon = np.repeat(pixels[None, :, ::-1], cell_width, axis=1)
        canvas[y:y + min(18, row_height), 210:210 + len(pixels) * cell_width] = ribbon
    return canvas


def _json(value):
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    raise TypeError(type(value).__name__)


def _hash(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _encoder(video, audio, output, start, duration):
    return subprocess.Popen([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
        "-threads", "2", "-f", "rawvideo", "-pixel_format", "bgr24",
        "-video_size", f"{WIDTH}x{HEIGHT}", "-framerate", "30", "-i", "pipe:0",
        "-ss", str(start), "-threads", "2", "-i", str(video),
        "-ss", str(start), "-i", str(audio),
        "-filter_complex_threads", "1", "-filter_complex",
        "[1:v]fps=30,scale=640:360,setsar=1,setpts=PTS-STARTPTS[src];"
        "[0:v][src]overlay=20:20:shortest=1[out]",
        "-map", "[out]", "-map", "2:a:0", "-t", str(duration),
        "-c:v", "libx264", "-threads", "2", "-preset", "fast", "-crf", "16",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart", str(output),
    ], stdin=subprocess.PIPE)


def render(args):
    started = time.perf_counter()
    cpu_started = time.process_time()
    random.seed(args.seed)
    np.random.seed(args.seed)
    config = Config(args.profile)
    fps = config.get("system.output_fps")
    if fps != 30:
        raise ValueError(f"This acceptance render requires the production 30Hz profile, got {fps}")
    engine = Engine(config, clock=ZeroOriginClock(fps))
    strip_order = [strip.id for strip in engine._layout.strips]
    counts = [strip.pixel_count for strip in engine._layout.strips]
    if not counts:
        raise ValueError("Expected mapped digital strips")
    cell_width, _ = preview_scale(counts)
    offsets = np.cumsum([0] + counts)
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    if any((out / name).exists() for name in ("frames.npz", "features.jsonl.gz", "preview.mp4")):
        raise FileExistsError(f"Use a new output directory to preserve render evidence: {out}")
    # Parse a byte-for-byte snapshot, so concurrent artwork revisions cannot
    # change the provenance of a render already in progress.
    show_snapshot = out / "show.yaml"
    show_snapshot.write_bytes(args.show.read_bytes())
    show_hash = _hash(show_snapshot)
    duration = _configure_engine_show(engine, str(show_snapshot))
    start = args.start
    end = duration if args.end is None else args.end
    if not 0 <= start < end <= duration:
        raise ValueError(f"Expected 0 <= start < end <= Show duration ({duration})")
    if any(abs(value * fps - round(value * fps)) > 1e-7 for value in (start, end)):
        raise ValueError("Interval boundaries must lie on the 30Hz sample grid")
    audio = out / "source-audio.wav"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
                    "-i", str(args.audio or args.video), "-map", "0:a:0", "-vn",
                    "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(audio)], check=True)
    engine.load_video(str(args.video))
    decoder_threads = engine._video_reader.decoder_threads
    engine.load_audio(str(audio))
    video_hash, audio_hash = _hash(args.video), _hash(audio)
    stored_source = args.features_from or args.audio_features_from
    if stored_source:
        pcm = StoredProgramFeatures(stored_source, {
            "video_sha256": video_hash, "audio_sha256": audio_hash,
            "effective_config": config.to_dict(), "fps": fps,
            "sampling": SAMPLING, "audio_analysis": AUDIO_ANALYSIS,
            "pcm_capture_model": PCM_MODEL,
        }, end, lambda: engine.timestamp)
        if args.features_from:
            engine._get_video_features = pcm.video
    else:
        pcm = OfflineProgramPCM(config, audio, lambda: engine.timestamp)
    engine._read_audio_input = pcm.read_frame
    expected_frames = round((end - start) * fps)
    stamps, sequences = [], []
    shape = (expected_frames, sum(counts), 3)
    logical_rows = np.empty(shape, dtype=np.float32)
    mapped_rows = np.empty(shape, dtype=np.float32)
    codes = np.empty(shape, dtype=np.uint8)
    current = {}
    ddp = DdpOutput()
    original_transform = engine._output_transform.apply_to_frame
    original_compose = compositor.compose_frame

    def capture_logical(frame):
        current["logical"] = frame
        return original_transform(frame)

    def capture_composition(base, contributions):
        contributions = list(contributions)
        current["composition"] = [{
            "cue_id": c.cue_id, "priority": c.priority, "declaration_index": c.declaration_index,
            "blend": c.blend, "weight": c.weight,
            "digital": [{"strip_id": d.strip_id, "source_start": d.source_start,
                         "pixel_count": len(d.pixels),
                         "participating_pixels": sum(p is not None for p in d.pixels),
                         "nonblack_pixels": sum(p is not None and max(p) > 0 for p in d.pixels)}
                        for d in c.digital],
        } for c in sorted(contributions, key=lambda c: (c.priority, c.declaration_index))]
        return original_compose(base, contributions)

    trace_path = out / "features.jsonl.gz"
    with gzip.open(trace_path, "wt", encoding="utf-8", newline="\n") as trace:
        def record(frame):
            if frame.metadata.get("SAFE_STATE") or not start - 1e-8 <= frame.timestamp < end - 1e-8:
                return
            logical = {strip.strip_id: strip.pixels for strip in current["logical"].strips}
            mapped, quantized = {}, {}
            for node in frame.digital_frames:
                node_pixels = ddp._node_pixels(node)
                cursor = 0
                for output in sorted(node.outputs, key=lambda item: item.output_id):
                    n = len(output.pixels)
                    mapped[output.strip_id] = output.pixels
                    quantized[output.strip_id] = np.asarray(node_pixels[cursor:cursor+n], dtype=np.uint8)
                    cursor += n
            if (mapped.keys() != logical.keys() or mapped.keys() != set(strip_order) or
                    any(len(mapped[sid]) != count or len(logical[sid]) != count or
                        len(quantized[sid]) != count for sid, count in zip(strip_order, counts))):
                raise ValueError("Renderer output length disagrees with physical layout")
            stamps.append(frame.timestamp)
            sequences.append(frame.sequence)
            row = len(stamps) - 1
            logical_rows[row] = np.concatenate([logical[sid] for sid in strip_order])
            mapped_rows[row] = np.concatenate([mapped[sid] for sid in strip_order])
            codes[row] = np.concatenate([quantized[sid] for sid in strip_order])
            trace.write(json.dumps({
                "timestamp": frame.timestamp, "sequence": frame.sequence,
                "composition": current.get("composition", []),
                "audio": asdict(engine._latest_audio_input.features) if engine._latest_audio_input.features else None,
                "video": asdict(engine._latest_video) if engine._latest_video else None,
                "music_control": asdict(engine._latest_audio_input.music)
                if engine._latest_audio_input.music else None,
                "audio_input": asdict(engine._latest_audio_input) if engine._latest_audio_input else None,
                "audio_source": pcm.owner.status(),
                "frame_metadata": current["logical"].metadata,
            }, default=_json, separators=(",", ":")) + "\n")
            if len(stamps) % 300 == 0:
                print(f"{args.label}: {frame.timestamp:.2f}s, {len(stamps)}/{expected_frames} saved", flush=True)

        output = NullOutput()
        output.send_frame = record
        engine._outputs = {"offline-capture": output}
        try:
            with patch.object(engine._output_transform, "apply_to_frame", capture_logical), \
                    patch.object(compositor, "compose_frame", capture_composition), \
                    patch("light_engine.engine.time.sleep", lambda _: None):
                engine.run(max_frames=round(end * fps), duration=end + 1 / fps)
        finally:
            pcm.close()
    if len(stamps) != expected_frames:
        raise RuntimeError(f"Expected {expected_frames} frames, recorded {len(stamps)}")
    np.savez_compressed(out / "frames.npz", timestamps=np.asarray(stamps),
                        sequences=np.asarray(sequences, dtype=np.uint32),
                        strip_ids=np.asarray(strip_order), strip_offsets=offsets,
                        logical_rgb=np.asarray(logical_rows), mapped_rgb=np.asarray(mapped_rows),
                        ddp_rgb8=np.asarray(codes))
    manifest = {
        "label": args.label, "start": start, "end_exclusive": end, "fps": fps,
        "frames": len(stamps), "units": sum(counts), "strip_ids": strip_order,
        "strip_offsets": offsets.tolist(), "unit_metres": 0.05, "display_px_per_unit": cell_width,
        "show": str(args.show.resolve()), "show_sha256": show_hash,
        "show_snapshot": str(show_snapshot),
        "video": str(args.video.resolve()), "video_sha256": video_hash,
        "audio": str(audio.resolve()), "audio_sha256": audio_hash,
        "profile": str(args.profile.resolve()), "effective_config": config.to_dict(),
        "sampling": SAMPLING,
        "audio_analysis": pcm.audio_analysis if stored_source else AUDIO_ANALYSIS,
        "pcm_capture_model": PCM_MODEL,
        "features_from": str(args.features_from.resolve()) if args.features_from else None,
        "audio_features_from": str(args.audio_features_from.resolve()) if args.audio_features_from else None,
        "random_seed": args.seed, "show_runtime_seed": 0,
        "decoder_threads": decoder_threads,
        "preview_status": "skipped" if args.no_preview else "pending",
        "pixel_order": "strip_ids order, ascending physical output index within each strip",
        "logical_rgb": "final ShowRuntime composition and brightness tracks, before OutputTransform",
        "mapped_rgb": "production OutputTransform (brightness/gamma once) then PhysicalMapping",
        "ddp_rgb8": "DdpOutput._node_pixels actual per-channel clamp/round quantization",
        "preview": "mapped DDP RGB8, flat 12px cells; H.264 yuv420p introduces video compression",
        "hardware_status": "NOT HARDWARE VERIFIED; COB optics/reflections/exposure not simulated",
        "elapsed_seconds": time.perf_counter() - started,
        "cpu_seconds": time.process_time() - cpu_started,
        "engine_stats": engine.get_fps_stats(),
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, default=_json), encoding="utf-8")
    # Preserve the complete raw evidence before starting a separate codec phase.
    # Encoding failures never discard an already completed real-engine render.
    if not args.no_preview:
        from scripts.acceptance.assemble_program import encode
        encode(out, out / "preview.mp4")
        manifest["preview_status"] = "complete"
        manifest["elapsed_seconds"] = time.perf_counter() - started
        (out / "manifest.json").write_text(json.dumps(manifest, indent=2, default=_json), encoding="utf-8")
    print(json.dumps({key: manifest[key] for key in ("label", "frames", "units", "elapsed_seconds")}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--show", type=Path, required=True)
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--audio", type=Path, help="Original decoded audio; otherwise extract lossless PCM from video")
    parser.add_argument("--profile", type=Path, default=Path("config/profiles/rk3588-host-service.yaml"))
    parser.add_argument("--output", type=Path, required=True, help="New render evidence directory")
    parser.add_argument("--label", default="C")
    parser.add_argument("--seed", type=int, default=0, help="Global historical-effect RNG seed (ShowRuntime retains production seed0)")
    replay = parser.add_mutually_exclusive_group()
    replay.add_argument("--features-from", type=Path,
                        help="Reuse an authenticated complete real AV feature archive on the same grid")
    replay.add_argument("--audio-features-from", type=Path,
                        help="Keep archived audio/music facts while recomputing video through the production Reader")
    parser.add_argument("--start", type=float, default=0)
    parser.add_argument("--end", type=float)
    parser.add_argument("--no-preview", action="store_true")
    render(parser.parse_args())


if __name__ == "__main__":
    main()
