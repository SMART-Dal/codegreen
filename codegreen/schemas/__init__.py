"""JSON Schema (draft 2020-12) contracts of CodeGreen's outputs, shipped as package data. One file per key of the
config's report.schemas table (its value is the schema version); no validator is bundled, `load` returns the schema for
any JSON Schema library the caller chooses."""
import json
from pathlib import Path

from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import load_config


def names() -> tuple:
    return tuple(load_config()["report"]["schemas"])


def load(name: str) -> dict:
    if name not in names():
        raise ValueError(f"unknown schema {name!r}, expected one of {names()}")
    return json.loads(Path(__file__).with_name(f"{name}.schema.json").read_text())
