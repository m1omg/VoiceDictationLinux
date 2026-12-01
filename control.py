"""dictate.py --toggle, --start, --stop, --cancel: tell the running dictation what to do, from a desktop's
own keyboard shortcut (Sway, Hyprland, a GNOME or KDE custom shortcut) or a script.

  --toggle  start dictating, or stop (as a tap of the key does)
  --start   as the key going down: dictating until --stop (bind it to a key's press)
  --stop    as the key going up (bind it to the same key's release: Sway's bindsym --release,
            Hyprland's bindr)
  --cancel  throw the dictation away (as Esc does)

Standard library only, and dictate.py hands these over before it imports anything else, so a shortcut
answers at once. Linux and macOS: a datagram to dictation's socket in its runtime folder; Windows: the
command file the settings window's Stop button uses too (looked at twice a second).
"""
from __future__ import annotations

import os
import socket
import sys
from pathlib import Path

COMMANDS = ("toggle", "start", "stop", "cancel")


def runtime_dir() -> Path:
    """dictate.py's RUNTIME_DIR (tests/unit_control.py checks that they stay the same)."""
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "dictate" / "run"
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/dictate" / "run"
    return Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")


def socket_path() -> Path:
    return runtime_dir() / "dictate-control"


def command_path() -> Path:
    return runtime_dir() / "dictate-command"


def send(command: str) -> bool:
    """Hand a command to the running dictation; False if none is running (or it can't be reached)."""
    if command not in COMMANDS:
        raise ValueError(f"unknown command {command!r}")
    if sys.platform == "win32":
        try:
            command_path().parent.mkdir(parents=True, exist_ok=True)
            command_path().write_text(command + "\n", encoding="utf-8")
            return True
        except OSError:
            return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(command.encode(), str(socket_path()))
        return True
    except OSError:
        return False


def main(command: str) -> int:
    if send(command):
        return 0
    print("dictation isn't running (start it with Dictate from the app menu)", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1].lstrip("-") if len(sys.argv) == 2 else "toggle"))
