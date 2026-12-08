"""Best-effort desktop notification + terminal bell when a long job finishes."""
from __future__ import annotations

import shutil
import subprocess
import sys


def notify(title: str, message: str) -> None:
    sys.stdout.write("\a")  # terminal bell: works over SSH and in most terminals
    sys.stdout.flush()
    try:
        if sys.platform == "darwin" and shutil.which("osascript"):
            script = f"display notification {_q(message)} with title {_q(title)} sound name \"Glass\""
            subprocess.run(["osascript", "-e", script], check=False, timeout=5,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif shutil.which("notify-send"):
            subprocess.run(["notify-send", title, message], check=False, timeout=5,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass


def _q(s: str) -> str:
    """Quote a string for AppleScript."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
