"""Auto-discover shows from assets/ subdirectories with optional manifest overlay.

Discovery rules:
  - Each first-level subdir of assets/ becomes a show (show_id = dirname).
  - Media files (.mp4/.mkv/.mov/.mp3/.wav/.flac) → media_path
    (a video uses a unique external audio file or a unique matching stem).
  - .yaml files → show_yaml (dict-order first if multiple; warning logged).
  - Subdirs with neither media nor yaml are skipped with a warning.
  - duration_ms probed via ffprobe; discovery logs probe failures and uses 0.
  - data/shows_manifest.json is an optional overlay: dict keyed by show_id;
    each entry overrides / supplements auto-discovered fields for that show,
    and may introduce new shows not in assets/ (legacy fallback).
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path

import yaml

_log = logging.getLogger(__name__)

_VIDEO_SUFFIXES = {".mp4", ".mkv", ".mov"}
_AUDIO_SUFFIXES = {".mp3", ".wav", ".flac"}
_YAML_SUFFIXES = {".yaml", ".yml"}

_HERE = Path(__file__).resolve().parent.parent  # repo root


def _default_assets_dir() -> Path:
    return _HERE / "assets"


def _default_manifest_path() -> Path:
    return _HERE / "data" / "shows_manifest.json"


class MediaProbeError(Exception):
    """A media file's duration could not be obtained by ffprobe."""


def probe_media(media_path: str) -> tuple[int, bool]:
    if not Path(media_path).is_file():
        raise MediaProbeError("not a local file")
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "quiet",
                "-print_format", "json",
                "-show_entries", "format=duration:stream=codec_type:stream_disposition=attached_pic",
                media_path,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except FileNotFoundError as exc:
        raise MediaProbeError("ffprobe executable not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaProbeError("ffprobe timed out") from exc
    except OSError as exc:
        raise MediaProbeError(f"could not start ffprobe: {exc}") from exc

    if result.returncode != 0:
        raise MediaProbeError(f"ffprobe could not probe media (exit {result.returncode})")
    try:
        info = json.loads(result.stdout)
        duration_ms = int(float(info["format"]["duration"]) * 1000)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise MediaProbeError("ffprobe returned no usable duration") from exc
    if duration_ms <= 0:
        raise MediaProbeError("ffprobe returned no usable duration")
    streams = info.get("streams", [])
    audio = any(stream.get("codec_type") == "audio" for stream in streams)
    video = any(stream.get("codec_type") == "video" and not stream.get("disposition", {}).get("attached_pic")
                for stream in streams)
    return duration_ms, audio and not video


def _discover_assets(assets_dir: Path, only_id: str | None = None) -> dict[str, dict]:
    """Return {show_id: show_dict} for each valid subdir in assets_dir."""
    shows: dict[str, dict] = {}
    if not assets_dir.is_dir():
        return shows

    for entry in sorted(assets_dir.iterdir()):
        if only_id is not None and entry.name != only_id:
            continue
        if not entry.is_dir():
            continue
        show_id = entry.name

        video_files = sorted(
            p for p in entry.iterdir() if p.suffix.lower() in _VIDEO_SUFFIXES
        )
        audio_files = sorted(
            p for p in entry.iterdir() if p.suffix.lower() in _AUDIO_SUFFIXES
        )
        yaml_files = sorted(
            p for p in entry.iterdir() if p.suffix.lower() in _YAML_SUFFIXES
        )

        if not video_files and not audio_files and not yaml_files:
            _log.warning("shows_loader: %s has no media or yaml; skipped", show_id)
            continue

        media_path: str | None = None
        audio_path: str | None = None
        audio_selection_error: str | None = None

        if video_files:
            video = video_files[0]
            media_path = str(video)
            if len(video_files) > 1:
                _log.warning("shows_loader: %s has multiple video files; using %s",
                             show_id, video.name)
            candidates = audio_files if len(audio_files) <= 1 else [
                path for path in audio_files if path.stem == video.stem
            ]
            if len(candidates) == 1:
                audio_path = str(candidates[0])
            elif audio_files:
                audio_selection_error = "ambiguous external audio; set audio_path in shows_manifest.json"
                _log.warning("shows_loader: %s: %s", show_id, audio_selection_error)
        elif audio_files:
            media_path = str(audio_files[0])
            if len(audio_files) > 1:
                _log.warning("shows_loader: %s has multiple audio files; using %s",
                             show_id, audio_files[0].name)

        show_yaml: str | None = None
        if yaml_files:
            if len(yaml_files) > 1:
                _log.warning(
                    "shows_loader: %s has multiple yaml files; using %s",
                    show_id, yaml_files[0].name,
                )
            show_yaml = str(yaml_files[0])

        duration_ms = 0
        if media_path and only_id is None:
            try:
                duration_ms, _ = probe_media(media_path)
            except MediaProbeError as exc:
                _log.warning("shows_loader: %s: %s: %s", show_id, exc, media_path)

        shows[show_id] = {
            "show_id": show_id,
            "name": show_id,
            "description": None,
            "duration_ms": duration_ms,
            "media_path": media_path,
            "audio_path": audio_path,
            "show_yaml": show_yaml,
            **({"audio_selection_error": audio_selection_error} if audio_selection_error else {}),
        }

    return shows


def _load_manifest_overlay(manifest_path: Path) -> dict[str, dict]:
    """Load optional overlay from manifest JSON. Returns {} if absent."""
    if not manifest_path.exists():
        return {}
    try:
        with open(manifest_path, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as exc:
        _log.warning("shows_loader: failed to read manifest %s: %s", manifest_path, exc)
        return {}

    if isinstance(raw, list):
        # Legacy array format: convert to dict keyed by show_id.
        overlay: dict[str, dict] = {}
        for i, entry in enumerate(raw):
            if not isinstance(entry, dict):
                _log.warning("shows_loader: manifest entry %d is not an object; skipped", i)
                continue
            sid = entry.get("show_id")
            if not sid:
                _log.warning("shows_loader: manifest entry %d missing show_id; skipped", i)
                continue
            overlay[sid] = entry
        return overlay

    if isinstance(raw, dict):
        return raw

    _log.warning("shows_loader: manifest %s has unexpected type %s; ignored", manifest_path, type(raw).__name__)
    return {}


def load_shows(
    assets_dir: str | Path | None = None,
    manifest_path: str | Path | None = None,
    *, only_id: str | None = None,
) -> list[dict]:
    """Discover shows and apply manifest overlay. Returns list of show dicts.

    Each dict contains at minimum: show_id, name, description, duration_ms,
    media_path, show_yaml.  The aux_triggers field (if present in the overlay)
    is preserved and passed through; it is hidden from the API by engine_adapter.
    """
    ad = Path(assets_dir) if assets_dir is not None else _default_assets_dir()
    mp = Path(manifest_path) if manifest_path is not None else _default_manifest_path()

    discovered = _discover_assets(ad, only_id)
    overlay = _load_manifest_overlay(mp)

    # Merge: overlay fields win over auto-discovered ones.
    for show_id, ovr in overlay.items():
        if only_id is not None and show_id != only_id:
            continue
        if show_id in discovered:
            if "audio_path" in ovr:
                discovered[show_id].pop("audio_selection_error", None)
            discovered[show_id].update(ovr)
        else:
            # Overlay-only entry (legacy or explicit-only show).
            entry = {"show_id": show_id, "name": show_id, "description": None,
                     "duration_ms": 0, "media_path": None, "audio_path": None, "show_yaml": None}
            entry.update(ovr)
            discovered[show_id] = entry

    # Validate: show_id and name are required; skip invalid entries.
    result: list[dict] = []
    for show in discovered.values():
        if not show.get("show_id") or not show.get("name"):
            _log.warning("shows_loader: entry missing show_id or name; skipped: %r", show)
            continue
        if only_id is None and not show.get("media_path") and show.get("show_yaml") and not show.get("duration_ms"):
            # 目录只需编排时长。设备目标和效果由开播入口按当前布局校验。
            try:
                with Path(show["show_yaml"]).open(encoding="utf-8") as source:
                    duration = yaml.safe_load(source)["show"]["duration"]
                show["duration_ms"] = int(float(duration) * 1000)
            except (OSError, yaml.YAMLError, ValueError, KeyError, TypeError, OverflowError) as exc:
                _log.warning("编排时长不可用 %s: %s", show["show_id"], exc)
        result.append(show)

    return result
