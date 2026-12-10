"""Shared CLI definitions: console, enums, config lookup, output and failure helpers."""

import os
import uuid
import json
from pathlib import Path
from typing import Optional, List, Dict, Any
from enum import Enum
from rich.console import Console
from rich.markup import escape
from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _config_path, _own_run_id, load_config as _load_config

console = Console()

class Language(str, Enum):
    """Supported programming languages for energy measurement."""
    python = "python"
    cpp = "cpp"
    java = "java"
    c = "c"
    javascript = "javascript"  # analysis works; instrumented measurement needs JS runtime (WIP)

class LogLevel(str, Enum):
    """Logging levels."""
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"

class Granularity(str, Enum):
    """Instrumentation granularity level."""
    coarse = "coarse"  # main entry/exit only (minimal overhead)
    fine = "fine"       # all points from language config (functions, methods, etc.)

def child_env(base: Optional[Dict[str, str]] = None, run_id: Optional[str] = None) -> Dict[str, str]:
    """Environment of a process a command launches: `base` (default os.environ) with this process's own CODEGREEN_RUN_ID (the
    one its library registered under, else CODEGREEN_RUN_ID, else a fresh one exported so a library started later adopts it),
    so a child belongs to the run of the session that launched it and the session registry never lists it as a competing
    measurement. run_id overrides it."""
    return {**(os.environ if base is None else base), "CODEGREEN_RUN_ID": run_id or _own_run_id() or os.environ.setdefault("CODEGREEN_RUN_ID", uuid.uuid4().hex[:16])}


def _is_root() -> bool:
    """Check for root/admin. Safe on all platforms (Windows lacks geteuid)."""
    return getattr(os, 'geteuid', lambda: 1)() == 0

def get_config_path() -> Path:
    """The active config file (codegreen_runtime._config_path: CODEGREEN_CONFIG, ~/.codegreen/config.json, bundled).
    Exported as CODEGREEN_CONFIG so every child runtime and the native library read the same file."""
    path = _config_path()
    os.environ.setdefault("CODEGREEN_CONFIG", str(path))
    return path

def load_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """One config file as written, or (no path) the bundled config merged with the active one. Parse errors raise."""
    if config_path:
        return json.loads(Path(config_path).read_text())
    get_config_path()
    return _load_config()

def _print_validity(validity: Dict[str, Any]) -> None:
    """Text-mode verdict shared by measure, run and project (the --json `validity` block): the status, every fatal
    reason with its detail and every warning."""
    console.print("[bold]Validity:[/bold] [green]valid[/green]" if validity["status"] == "valid"
                  else f"[red]invalid_measurement: {','.join(validity['reasons'])}[/red]")
    for code, text in validity["detail"].items():
        console.print(f"  [red]{code}[/red]: {escape(text)}")
    for code, text in validity["warnings"].items():
        console.print(f"  [yellow]WARNING {code}[/yellow]: {escape(text)}")

def _filter_main_entry_points(points: List, language: str) -> List:
    """Coarse granularity: the frame points of the language's entry functions (instrumentation_config.entry_points),
    else the first frame-opening and the last frame-closing point. A point opens or closes a frame by its insertion
    rule's boundary property (ast_config.insertion_rules.<type>.boundary: enter | exit)."""
    cfg = _load_language_config(language)
    rules = cfg["ast_config"]["insertion_rules"]
    frame = [p for p in points if rules.get(p.type, {}).get("boundary")]
    entry = [p for p in frame if p.name in cfg["instrumentation_config"]["entry_points"]]
    return entry or ([p for p in frame if rules[p.type]["boundary"] == "enter"][:1]
                     + [p for p in frame if rules[p.type]["boundary"] == "exit"][-1:])

def _output_has_error(output: str) -> bool:
    """True if captured output shows a crash/error (traceback or error marker),
    ignoring CodeGreen's own report lines. Distinguishes a crashed run (surface the
    error) from a clean run that simply produced no checkpoints (fall back to coarse)."""
    if not output:
        return False
    for ln in output.splitlines():
        if ln.startswith("Traceback (most recent call last)"):
            return True
        if "CODEGREEN" in ln.upper():
            continue
        low = ln.lower()
        if "error:" in low or ln.strip().endswith("Error") or "exception" in low:
            return True
    return False

def _extract_failure_reason(output: str) -> str:
    """Salient failure line from a failed run's captured output, so a zero-checkpoint
    measurement reports WHY it failed instead of a silent 0 J. Language-agnostic:
    Python tracebacks, then compiler/runtime error markers, else the last output line."""
    if not output or not output.strip():
        return "program produced no checkpoints and no output"
    # Drop CodeGreen's own report/sentinel lines (an atexit handler prints them
    # even after the program crashes), so they don't mask the real error.
    lines = [ln for ln in output.splitlines()
             if ln.strip() and "CODEGREEN" not in ln.upper()]
    if not lines:
        return "program produced no diagnostic output"
    # Python traceback: the exception summary is the first non-indented line after
    # the last 'Traceback' header (call frames are indented).
    tb = max((i for i, ln in enumerate(lines)
              if ln.startswith("Traceback (most recent call last)")), default=None)
    if tb is not None:
        for ln in lines[tb + 1:]:
            if ln and not ln[0].isspace():
                return ln.strip()
    for ln in reversed(lines):
        low = ln.lower()
        if "error:" in low or ln.strip().endswith("Error") or "exception" in low:
            return ln.strip()
    return lines[-1].strip()

def _load_language_config(language: str) -> dict:
    """Load language config JSON. Single source of truth for language-specific settings."""
    config_dir = Path(__file__).resolve().parent.parent / "instrumentation" / "configs"
    config_file = config_dir / f"{language}.json"
    if config_file.exists():
        with open(config_file) as f:
            return json.load(f)
    return {}
