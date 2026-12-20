"""Explicit test layers; an unclassified new test stays in production coverage."""

import json
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent
LAYERS = {
    "fast": {"fast"},
    "production": {"fast", "production"},
    "full": {"fast", "production", "full", "history"},
    "history": {"history"},
}


def pytest_addoption(parser):
    parser.addoption("--suite", choices=tuple(LAYERS), default=None,
                     help="Default: production; explicit test paths run without layer filtering.")


def pytest_configure(config):
    config._suite_catalog = json.loads((ROOT / "tests/suites.json").read_text(encoding="utf-8"))
    for path, tier in config._suite_catalog.items():
        if tier not in LAYERS:
            raise pytest.UsageError(f"Invalid test tier for {path}: {tier}")
    config._suite_name = config.getoption("suite") or (
        "full" if config.getoption("file_or_dir") else "production"
    )


def pytest_report_header(config):
    return f"test suite: {config._suite_name} (see tests/README.md)"


def pytest_ignore_collect(collection_path, config):
    if not collection_path.name.startswith("test_") or collection_path.suffix != ".py":
        return None
    try:
        relative = collection_path.relative_to(ROOT).as_posix()
    except ValueError:
        return None
    # Fail open for coverage: new/unclassified tests are production tests.
    tier = config._suite_catalog.get(relative, "production")
    if tier not in LAYERS[config._suite_name]:
        return True
    return None
