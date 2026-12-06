import json
from pathlib import Path
from types import SimpleNamespace

from host_services.shows_loader import load_shows
from light_engine.cli import _load_show_for_config
from light_engine.config import Config
from light_engine.managed import Content
from light_engine.media.mpv_adapter import MpvState
from light_engine.models import AudioInputFrame


REPO = Path(__file__).resolve().parents[1]
ORIGINAL = REPO / 'assets/energy-wakeup/energy-wakeup.yaml'
CANDIDATE = ORIGINAL.parent / 'variants/energy-wakeup-redesign.yaml'
MEDIA = ORIGINAL.with_suffix('.mp4')
PROFILE = REPO / 'config/profiles/rk3588-host-service.yaml'
STRIP_COUNTS = {11: 10, 12: 75, 21: 10, 22: 75, 31: 10, 32: 19, 41: 10, 43: 35, 44: 35}


def test_host_keeps_original_and_explicitly_selects_candidate(tmp_path):
    manifest = tmp_path / 'shows.json'
    shows = {entry['show_id']: entry for entry in load_shows(REPO / 'assets', manifest)}
    assert Path(shows['energy-wakeup']['show_yaml']) == ORIGINAL
    assert 'energy-wakeup-redesign' not in shows

    manifest.write_text(json.dumps({'energy-wakeup-redesign': {
        'name': 'Energy Wakeup candidate', 'media_path': str(MEDIA),
        'show_yaml': str(CANDIDATE), 'duration_ms': 305620,
    }}), encoding='utf-8')
    shows = {entry['show_id']: entry for entry in load_shows(REPO / 'assets', manifest)}
    config = Config.get_instance(PROFILE)
    original, _ = _load_show_for_config(shows['energy-wakeup']['show_yaml'], config)
    candidate, layout = _load_show_for_config(shows['energy-wakeup-redesign']['show_yaml'], config)
    selected = shows['energy-wakeup-redesign']
    assert selected['duration_ms'] == 305620
    assert Path(selected['media_path']) == MEDIA
    command = {
        'role': 'show', 'show': selected,
        'video_generation': 1, 'seek_generation': 0, 'target': {'kind': 'none'},
    }
    definition = Content.prepare(config, command, layout)
    assert definition == candidate
    sample = SimpleNamespace(timeline=(1, 0), state=MpvState(0.5, False, False, 0.5))
    observer = SimpleNamespace(snapshot=lambda: sample)
    content = Content(config, command, layout, definition=definition, media_observer=observer)
    audio = SimpleNamespace(poll=lambda _position, **_options: AudioInputFrame())
    opening_frame = content.render(audio, command)
    assert candidate.id == 'energy-wakeup-redesign'
    assert candidate.id != original.id
    assert candidate.duration == original.duration == 305
    assert {strip.id: strip.pixel_count for strip in layout.strips} == {
        f'strip_{number}': count for number, count in STRIP_COUNTS.items()
    }
    by_strip = {strip.strip_id: strip for strip in opening_frame.strips}
    assert set(by_strip) == {strip.id for strip in layout.strips}
    assert any(max(color) > 0 for color in by_strip['strip_22'].pixels)
    assert all(max(color) == 0 for color in by_strip['strip_12'].pixels)
    sample.state = MpvState(305, False, False, 305)
    assert content.render(audio, command) is None
