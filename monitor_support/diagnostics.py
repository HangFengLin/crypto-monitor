"""File-level diagnostics shared by the website and the command-line checker."""

from __future__ import annotations

from pathlib import Path

from runtime_utils import code_fingerprint

MONITOR_FINGERPRINT_FILES = (
    "app.py",
    "config.py",
    "docker-compose.yml",
    "binance_strategy_bot.py",
    "position_manager.py",
    "runtime_utils.py",
    "monitor_faults.py",
    "paper_universe.py",
    "strategy_universe.py",
    "data_client.py",
    "monitor_support/__init__.py",
    "monitor_support/alert_text.py",
    "monitor_support/legacy_ledger.py",
    "monitor_support/values.py",
    "monitor_support/diagnostics.py",
)


def monitor_fingerprint(root: Path) -> str:
    return code_fingerprint(root, MONITOR_FINGERPRINT_FILES)


def env_file_has_key(path: Path, key: str) -> bool:
    if not path.exists():
        return False
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            env_key = line.split("=", 1)[0].strip()
            if env_key.startswith("export "):
                env_key = env_key.removeprefix("export ").strip()
            if env_key == key:
                return True
    except OSError:
        return False
    return False
