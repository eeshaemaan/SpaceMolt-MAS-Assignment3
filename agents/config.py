"""Tiny config loader. Reads config.json (your private copy of config.example.json).
config.json must NOT contain passwords or API keys."""
import json
import os
from pathlib import Path


def load_config(path=None):
    path = path or os.environ.get("MAS_CONFIG", "config.json")
    if not Path(path).exists():
        path = "config.example.json"  # safe fallback (no secrets in it)
        print(f"[config] config.json not found, using {path}")
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)
