"""Runtime data lives outside the source tree, readable by the current user only."""
import os
from pathlib import Path


def data_dir():
    path = Path(os.environ.get("TOKEN_GUARD_DATA") or Path.home() / ".local/share/token-guard")
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def codex_home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def claude_home():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def private(path):
    try:
        os.chmod(path, 0o600)
    except FileNotFoundError:
        pass
    return path
