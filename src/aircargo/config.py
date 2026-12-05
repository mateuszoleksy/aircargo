"""Remembered preferences: a small JSON file in the user's config dir (never the secret)."""
from __future__ import annotations

import json
import os
from pathlib import Path


def path() -> Path:
    if env := os.environ.get("AIRCARGO_CONFIG"):
        return Path(env).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "aircargo" / "config.json"


def load() -> dict:
    try:
        data = json.loads(path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(**changes) -> None:
    data = load()
    if all(data.get(k) == v for k, v in changes.items()):
        return
    data.update(changes)
    p = path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        tmp.replace(p)
    except OSError:
        pass  # read-only home, container without a volume … preferences are best-effort
