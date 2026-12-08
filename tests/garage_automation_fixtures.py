"""Use household automation sources locally and public fixtures in clean checkouts."""

from pathlib import Path

import yaml


def load_garage_automation(filename: str) -> dict:
    tests_dir = Path(__file__).resolve().parent
    local = tests_dir.parent / "automations" / filename
    source = local if local.is_file() else tests_dir / "fixtures" / "garage_automations" / filename
    return yaml.safe_load(source.read_text(encoding="utf-8"))
