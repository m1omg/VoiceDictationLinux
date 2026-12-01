#!/usr/bin/env python3
"""dictate: hold numpad Del to talk; your words are typed into the focused app.

Push-to-talk dictation for Linux (GNOME/KDE on Wayland, X11 desktops), Windows and macOS:
  hotkey  Wayland: xdg-desktop-portal GlobalShortcuts; X11: a key grab; Windows: a low-level
          keyboard hook; macOS: an event tap. The key never reaches the focused app.
  audio   pw-record (PipeWire) or PortAudio; the microphone is open only while the key is held
  speech  faster-whisper kept loaded on the GPU or CPU; English, Slovak or auto-detect
  live    optionally types words while you speak, once two consecutive passes agree on them
  output  the clipboard (X11 CLIPBOARD + PRIMARY on Linux), then Shift+Insert (Cmd+V on macOS)
  menu    a top-bar / tray icon to switch language, model, CPU/GPU, live typing and sounds

Settings: config.toml (~/.config/dictate on Linux). Menu choices: state.json.
Run with --help for the setup and test modes.
"""
from __future__ import annotations

import argparse
import atexit
import ctypes
import faulthandler
import functools
import gc
import glob
import inspect
import itertools
import json
import logging
import math
import os
import queue
import re
import secrets
import select
import shutil
import socket
import signal
import struct
import subprocess
import sys
import sysconfig
import threading
import time
import tomllib
import wave
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

# dictate.py --toggle/--start/--stop/--cancel (a desktop's own shortcut): handed to the running dictation
# before anything else is imported, so the shortcut answers at once (control.py).
if __name__ == "__main__" and len(sys.argv) == 2 and sys.argv[1] in ("--toggle", "--start", "--stop", "--cancel"):
    import control
    sys.exit(control.main(sys.argv[1][2:]))

# numpy's OpenBLAS starts a thread per processor core for every matrix product (the speech model's
# input features) and leaves them spinning: during dictation 3 cores were busy for nothing (a 19 s
# dictation's previews took 60 s of processor time; with one thread 17 s, and no pass got slower).
# It reads this when numpy is imported.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

import numpy as np  # noqa: E402

import control  # noqa: E402
import i18n  # noqa: E402
import keys  # noqa: E402
import models  # noqa: E402
import update  # noqa: E402
from i18n import t  # noqa: E402

WINDOWS, MACOS = sys.platform == "win32", sys.platform == "darwin"
LINUX = not (WINDOWS or MACOS)
APP_ID = "io.github.m1omg.VoiceDictationLinux"  # replaced by the app_id setting at start-up
if WINDOWS:  # one folder holds everything: program, models, settings, log
    APP_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "dictate"
    CONFIG_PATH, STATE_PATH, RUNTIME_DIR = APP_DIR / "config.toml", APP_DIR / "state.json", APP_DIR / "run"
elif MACOS:
    APP_DIR = Path.home() / "Library/Application Support/dictate"
    CONFIG_PATH, STATE_PATH, RUNTIME_DIR = APP_DIR / "config.toml", APP_DIR / "state.json", APP_DIR / "run"
else:
    APP_DIR = Path.home() / ".local/share/dictate"
    CONFIG_PATH = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "dictate/config.toml"
    STATE_PATH = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "dictate/state.json"
    RUNTIME_DIR = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
MODELS_DIR = APP_DIR / "models"
RECORDINGS_DIR = APP_DIR / "recordings"  # config keep_recordings: the last dictations, as 16 kHz WAV files
# Between dictation and its settings window (RUNTIME_DIR is shared with other programs on Linux):
STATUS_PATH = RUNTIME_DIR / "dictate-status.json"  # what dictation is doing, for the window
COMMAND_PATH = RUNTIME_DIR / "dictate-command"  # "quit" from the window's Stop button
LOG_PATH = APP_DIR / "dictate.log"  # used when there is no journal (autostart desktops, Windows, macOS)
RATE = 16000
STALE_SECONDS = 15
C_LOCALE = {**os.environ, "LC_ALL": "C"}  # pw-cat parses numbers with the locale (sk uses ",")
LANGUAGES = {"en": "English", "sk": "Slovenčina", "auto": "Auto-detect (English / Slovak)"}


def language_name(code: str) -> str:
    """A dictation language as the menus show it (each language in its own words, the rest translated)."""
    return t(LANGUAGES[code]) if code == "auto" else LANGUAGES[code]
AUTO_LANGUAGES = ("en", "sk")

# Keep caches inside APP_DIR even when run by hand (the systemd unit sets these as well).
os.environ.setdefault("HF_HOME", str(APP_DIR / "cache/hf"))
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("CUDA_CACHE_PATH", str(APP_DIR / "cache/nv"))
os.environ["XDG_CACHE_HOME"] = str(APP_DIR / "cache")  # onnxruntime (VAD) keeps a device id there

log = logging.getLogger("dictate")

DEFAULTS = {
    "app_id": APP_ID,  # GNOME/KDE remember the approved shortcut under this id (needs <app_id>.desktop)
    "backend": "auto",  # "auto", "wayland" (GNOME/KDE: portal + uinput) or "x11" (e.g. Cinnamon)
    "trigger": "KP_Delete",
    "shortcut_id": "push-to-talk",
    "model": "large-v3-turbo",  # starting values for the menu choices: the model on the GPU,
    "fallback_model": "small",  # the model on the CPU (all are folders in models/),
    "device": "auto",  # "auto" (the GPU when one works), "gpu" or "cpu",
    "language": "en",
    "live_typing": True,
    "tap_to_toggle": True,
    "instant_typing": False,  # live typing types the words heard so far at once and corrects them  # a quick tap starts dictating until the next press (holding works either way)
    "sounds": True,
    "beam_size": 5,
    "cpu_beam_size": 2,  # on the CPU a narrower beam saves time for little accuracy
    "vocabulary": ["Claude", "Claude Code", "GNOME", "Wayland", "Python", "Git", "GitHub", "Linux"],
    "replacements": {},  # spelling fixes, "what Whisper writes" = "what to type"; "en"/"sk" = {...}: only there
    "sound_alikes": {},  # "what Whisper writes" = "a word that sounds close": the recording decides which was said
    "trailing_space": True,
    "remove_fillers": True,
    "sound_volume": 0.5,
    "restore_clipboard": True,
    "paste_chunk_chars": 750,
    "tail_ms": 200,
    "max_seconds": 300,
    "keep_recordings": 0,  # keep the last N dictations as audio files (recordings/), to test changes on your voice
    # Transcribe as the version of 2026-10-04 did: in auto mode one language for the whole dictation,
    # detected once, and one model pass, without the later checks (parts in different languages, long
    # dictations in pieces), which cost time on every dictation. One check stays: a dictation taken for
    # English whose pass is unsure is tried in Slovak too (one more pass, only then). The default; the
    # menu's Transcription switches to the newer way (this is the menu choice's starting value).
    "classic_transcription": True,
    # The languages whose passes get the vocabulary as a hint. On the user's Slovak (and FLEURS: 13.8 ->
    # 12.3 % of the words wrong) the English words pulled Slovak towards English spelling ("transkryptov",
    # "ďalšimi", a word left out); English is better with them (4.3 -> 3.6 %).
    "vocabulary_languages": ["en", "sk"],
    # Starting values of the menu's newer choices (state.json keeps what is chosen there):
    "language_detector": "voxlingua",  # auto-detect asks the VoxLingua107 detector ("whisper": Whisper's own)
    "translate": "off",  # "en" or "sk": type the dictation translated (Canary: both ways; Whisper: into English)
    "microphone": "",  # the microphone to record from ("": the system's default)
    "show_level": True,  # a microphone level bar in the status pop-up and the big panel while recording
    "esc_cancels": True,  # Esc while dictating throws the dictation away (not on Wayland)
    "recent_dictations": True,  # the menu keeps the last dictations (in memory only) to copy or type again
    "unload_after_minutes": 0,  # free the model's memory after this long without dictating (0: never)
    "status_popup": "auto",  # a small pop-up while dictating: "auto" (when the model runs on the processor), "on", "off"
    "big_panel": False,  # large-text mode (low vision): a big status panel while dictating (instead),
    "big_settings": False,  # clicking the tray icon opens the big settings window,
    "ui_scale": 2.0,  # their text size (1-3 times),
    "ui_colors": "yellow-on-black",  # and colours (see COLOR_SCHEMES)
    "panel_position": "bottom",
}
COLOR_SCHEMES = ("yellow-on-black", "white-on-black", "black-on-white", "black-on-yellow")
POPUPS = ("auto", "on", "off")  # the small status pop-up (the big panel, when on, takes its place)
DETECTORS = ("voxlingua", "whisper")
TRANSLATIONS = ("off", "en", "sk")
UNLOAD_MINUTES = (0, 5, 15, 60)
KEEP_FOR_COMPARISON = 200  # dictations kept as audio while the menu's "keep recordings" is on


def load_config() -> SimpleNamespace:
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH, "rb") as f:
            user = tomllib.load(f)
    except FileNotFoundError:
        user = {}
    except tomllib.TOMLDecodeError as e:
        log.error("config: %s is not valid TOML (%s); using defaults", CONFIG_PATH, e)
        notify(t("Dictation settings could not be read"), f"{CONFIG_PATH}: {e}")
        user = {}
    for key, value in user.items():
        default = DEFAULTS.get(key)
        if key not in DEFAULTS:
            log.warning("config: unknown setting %r ignored", key)
        elif type(value) is not type(default) and not (type(default) is float and type(value) is int):
            log.warning("config: %r should be a %s; using %r", key, type(default).__name__, default)
        else:
            cfg[key] = value
    return SimpleNamespace(**cfg)


DEVICES = ("auto", "gpu", "cpu")  # "auto": the GPU when one works, else quietly the CPU


def x11_keysym(name: str) -> int:
    """An X11 key name's keysym, 0 if there's none. (python-xlib spells XF86Launch5 as XF86_Launch5,
    and knows the XF86 keys and AltGr, ISO_Level3_Shift, only after loading their groups.)"""
    from Xlib import XK
    XK.load_keysym_group("xf86")
    XK.load_keysym_group("xkb")
    return XK.string_to_keysym(name) or (XK.string_to_keysym("XF86_" + name[4:]) if name.startswith("XF86") else 0)


def parse_trigger(text: str) -> keys.Trigger:
    """keys.parse, and on Linux a key name outside keys.NAMED must be one X11 knows. Raises ValueError."""
    trigger = keys.parse(text)
    if LINUX and len(trigger.key) > 1 and trigger.key not in keys.NAMED and not x11_keysym(trigger.key):
        raise ValueError(f"X11 has no key called {trigger.key!r}")
    return trigger


def valid_trigger(text: str) -> bool:
    try:
        parse_trigger(text)
        return True
    except ValueError as e:
        log.warning("the key %r can't be used: %s", text, e)
        return False


def shortcut_id(cfg, trigger: str) -> str:
    """The id the desktop stores the approved shortcut under (Wayland). A new key gets a new id, so
    the desktop asks again: GNOME and KDE keep the key a user approved under an id."""
    if trigger == cfg.trigger:
        return cfg.shortcut_id
    return f"{cfg.shortcut_id}-" + re.sub(r"[^a-z0-9]+", "-", trigger.lower()).strip("-")


class UiState:
    """Choices made from the tray menu or the settings window, kept across restarts in state.json
    (config.toml only gives their starting values). Read them as attributes: ui.language, ui.device."""

    def __init__(self, cfg):
        self._defaults = {"language": cfg.language if cfg.language in LANGUAGES else "en",
                          "live": cfg.live_typing, "instant": cfg.instant_typing, "tap": cfg.tap_to_toggle,
                          "classic": cfg.classic_transcription,
                          "sounds": cfg.sounds, "autostart": True,  # (what the system does is the truth)
                          "ui_language": "en",  # menus and messages (the installers ask first)
                          "device": cfg.device if cfg.device in DEVICES else "auto",
                          "gpu_model": cfg.model, "cpu_model": cfg.fallback_model,
                          "trigger": cfg.trigger if valid_trigger(cfg.trigger) else DEFAULTS["trigger"],
                          "popup": cfg.status_popup if cfg.status_popup in POPUPS else "auto",
                          "detector": cfg.language_detector if cfg.language_detector in DETECTORS else "voxlingua",
                          "translate": cfg.translate if cfg.translate in TRANSLATIONS else "off",
                          "microphone": cfg.microphone, "level": cfg.show_level, "esc": cfg.esc_cancels,
                          "recent": cfg.recent_dictations,
                          "unload_after": cfg.unload_after_minutes if cfg.unload_after_minutes in UNLOAD_MINUTES else 0,
                          "keep": cfg.keep_recordings > 0,  # keep dictations as audio, for a comparison of models
                          "parakeet_offered": False,  # an install without a GPU was moved to Parakeet Ultra once
                          "big_panel": cfg.big_panel, "big_settings": cfg.big_settings,
                          "ui_scale": min(3.0, max(1.0, float(cfg.ui_scale))),
                          "ui_colors": cfg.ui_colors if cfg.ui_colors in COLOR_SCHEMES else "yellow-on-black",
                          "panel_position": cfg.panel_position if cfg.panel_position in ("bottom", "top") else "bottom"}
        self._lock = threading.Lock()
        self.listeners: list = []
        self._values = self._read()

    def _read(self) -> dict:
        values = dict(self._defaults)
        try:
            saved = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except FileNotFoundError:
            saved = {}
        except (OSError, ValueError) as e:
            log.warning("state: %s is unreadable (%s); using defaults", STATE_PATH, e)
            saved = {}
        for key, value in saved.items() if isinstance(saved, dict) else ():
            if key == "ui_scale" and type(value) is int:
                value = float(value)
            if key in values and type(value) is type(values[key]) and self._valid(key, value):
                values[key] = value
        return values

    def reload(self) -> set[str]:
        """Take over choices another process (the settings window) saved; returns what changed."""
        with self._lock:
            new = self._read()
            changed = {k for k in new if new[k] != self._values.get(k)}
            self._values = new
        if changed:
            log.info("settings window: %s", ", ".join(f"{k}={new[k]}" for k in sorted(changed)))
            for listener in self.listeners:
                listener()
        return changed

    @staticmethod
    def _valid(key: str, value) -> bool:
        if key == "language":
            return value in LANGUAGES
        if key == "device":
            return value in DEVICES
        if key.endswith("_model"):  # a folder name in models/
            return bool(value) and not value.startswith(".") and not set("/\\:") & set(value)
        if key == "trigger":
            return valid_trigger(value)
        if key == "ui_scale":
            return 1.0 <= value <= 3.0
        if key == "ui_colors":
            return value in COLOR_SCHEMES
        if key == "panel_position":
            return value in ("bottom", "top")
        if key == "popup":
            return value in POPUPS
        if key == "ui_language":
            return value in i18n.LANGUAGES
        if key == "detector":
            return value in DETECTORS
        if key == "translate":
            return value in TRANSLATIONS
        if key == "unload_after":
            return value in UNLOAD_MINUTES
        return True

    def __getattr__(self, name: str):
        values = self.__dict__.get("_values", {})
        if name in values:
            return values[name]
        raise AttributeError(name)

    def set(self, **changes) -> None:
        """Save choices. Only these are written into what state.json holds now, so a choice the other
        process (the daemon's tray, or the settings window) saved meanwhile stays."""
        with self._lock:
            self._values.update(changes)
            try:
                saved = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                saved = {}
            saved = {**(saved if isinstance(saved, dict) else {}), **changes}
            try:
                STATE_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                tmp = STATE_PATH.with_name(f"{STATE_PATH.stem}.{os.getpid()}.tmp")
                tmp.write_text(json.dumps(saved, indent=1) + "\n", encoding="utf-8")
                tmp.replace(STATE_PATH)
            except OSError as e:
                log.warning("state: cannot save %s: %s", STATE_PATH, e)
        log.info("menu: %s", ", ".join(f"{k}={v}" for k, v in changes.items()))
        for listener in self.listeners:
            listener()


def transcription_follows_menu(cfg, ui: UiState) -> None:
    """The menu's Transcription, classic or newer, is what Transcriber and Worker read in
    cfg.classic_transcription, from the next pass on (also when the settings window changes it); so are
    its language detector (cfg.language_detector), Translate (cfg.translate) and keeping recordings
    (cfg.keep_recordings: config.toml's number, or KEEP_FOR_COMPARISON while the menu's switch is on)."""
    configured = cfg.keep_recordings

    def follow():
        if cfg.classic_transcription != ui.classic:
            log.info("transcription: %s", "classic" if ui.classic else "newer")
        cfg.classic_transcription = ui.classic
        cfg.language_detector, cfg.translate = ui.detector, ui.translate
        cfg.keep_recordings = (configured or KEEP_FOR_COMPARISON) if ui.keep else 0
        cfg.recent_dictations, cfg.unload_after_minutes = ui.recent, ui.unload_after
    follow()
    ui.listeners.append(follow)


NOTIFY_HOOK = None  # Windows: the tray icon shows notifications (set by the tray once it runs)


def notify(summary: str, body: str = "") -> None:
    """Desktop notification, used only for problems the user should act on."""
    try:
        if NOTIFY_HOOK is not None:
            NOTIFY_HOOK(summary, body)
        elif MACOS:  # the texts go in as arguments, never into the script
            subprocess.Popen(["osascript", "-e", "on run argv", "-e", 'display notification (item 2 of argv) '
                              'with title "Dictate" subtitle (item 1 of argv)', "-e", "end run", summary, body],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif LINUX:
            subprocess.Popen(["notify-send", "--app-name=Dictate", "--icon=audio-input-microphone",
                              f"--hint=string:desktop-entry:{APP_ID}", summary, body],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        log.debug("notification failed: %s", e)


def sleep_offset() -> float:
    """Grows when the machine suspends: a clock that counts suspended time minus one that doesn't."""
    if WINDOWS:
        from windows import sleep_offset as windows_sleep_offset
        return windows_sleep_offset()
    if MACOS:  # there CLOCK_MONOTONIC keeps counting during sleep and CLOCK_UPTIME_RAW stops
        return time.clock_gettime(time.CLOCK_MONOTONIC) - time.clock_gettime(time.CLOCK_UPTIME_RAW)
    return time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()


def keyboard_repeat() -> tuple[bool, float, float]:
    """GNOME's key-repeat settings: (enabled, delay s, interval s). Elsewhere our own key hook
    ignores repeats and always sees the release, so there is nothing to infer from repeats."""
    if not LINUX:
        return False, 0.5, 0.03

    def get(key):
        out = subprocess.run(["gsettings", "get", "org.gnome.desktop.peripherals.keyboard", key],
                             capture_output=True, text=True, timeout=3).stdout.split()
        return out[-1]
    try:
        return get("repeat") == "true", int(get("delay")) / 1000, int(get("repeat-interval")) / 1000
    except Exception:
        return True, 0.5, 0.03


def single_instance():
    """Holds a lock for the life of the process; exits if another copy holds it."""
    if WINDOWS:
        from windows import single_instance as windows_single_instance
        return windows_single_instance()
    import fcntl
    RUNTIME_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(RUNTIME_DIR / "dictate.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def lock_or_exit():
    lock = single_instance()
    if lock is None:
        sys.exit("dictate is already running" + (" (stop it with: systemctl --user stop dictate)" if LINUX else ""))
    return lock


def dbus_call(conn, msg, timeout=30):
    from jeepney import HeaderFields, MessageType
    reply = conn.send_and_get_reply(msg, timeout=timeout)
    if reply.header.message_type == MessageType.error:
        raise RuntimeError(f"{reply.header.fields.get(HeaderFields.error_name)}: {reply.body}")
    return reply.body


def screen_locked() -> bool:
    if WINDOWS:
        from windows import screen_locked as windows_screen_locked
        return windows_screen_locked()
    if MACOS:
        from macos import screen_locked as macos_screen_locked
        return macos_screen_locked()
    try:
        from jeepney import DBusAddress, new_method_call
        from jeepney.io.blocking import open_dbus_connection
        with open_dbus_connection("SESSION") as conn:
            for name in ("org.gnome.ScreenSaver", "org.cinnamon.ScreenSaver", "org.freedesktop.ScreenSaver"):
                path = "/" + name.replace(".", "/")
                try:
                    if dbus_call(conn, new_method_call(DBusAddress(path, name, name), "GetActive"), timeout=2)[0]:
                        return True
                except Exception:
                    continue
    except Exception as e:
        log.debug("screensaver query failed: %s", e)
    return False


class Cues:
    """Short generated tones, played without blocking (pw-play or paplay, winsound, afplay)."""
    TONES = {"start": [(880, 0.07)], "stop": [(587, 0.07)],
             "error": [(220, 0.09), (0, 0.06), (220, 0.09)]}

    def __init__(self, enabled, volume: float):
        self.enabled = enabled  # a callable: sounds can be switched from the menu
        self.dir = RUNTIME_DIR / "dictate-sounds"
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.player = None if WINDOWS else "afplay" if MACOS else shutil.which("pw-play") or "paplay"
        for name, parts in self.TONES.items():
            self._write(self.dir / f"{name}.wav", parts, 0.35 * min(max(volume, 0.0), 1.0))

    @staticmethod
    def _write(path: Path, parts, amplitude: float, rate=48000):
        pieces = []
        for freq, seconds in parts:
            t = np.arange(int(rate * seconds)) / rate
            fade = np.minimum(1.0, np.minimum(t, seconds - t) / 0.008)  # 8 ms ramps avoid clicks
            pieces.append(np.sin(2 * np.pi * freq * t) * fade if freq else np.zeros_like(t))
        pcm = (np.concatenate(pieces) * amplitude * 32767).astype("<i2")
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(pcm.tobytes())

    def play(self, name: str) -> None:
        if not self.enabled():
            return
        path = str(self.dir / f"{name}.wav")
        try:
            if WINDOWS:
                import winsound
                winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
            else:
                subprocess.Popen([self.player, path], env=C_LOCALE, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        except (OSError, RuntimeError):
            pass


class VirtualKeyboard:
    """A uinput keyboard used only to press Shift+Insert (keycodes, so the layout doesn't matter)."""
    UI_SET_EVBIT, UI_SET_KEYBIT, UI_DEV_SETUP = 0x40045564, 0x40045565, 0x405C5503
    UI_DEV_CREATE, UI_DEV_DESTROY = 0x5501, 0x5502
    EV_SYN, EV_KEY, KEY_LEFTSHIFT, KEY_INSERT, KEY_BACKSPACE = 0, 1, 42, 110, 14

    def __init__(self):
        import fcntl
        self.ioctl = fcntl.ioctl
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        fcntl.ioctl(self.fd, self.UI_SET_EVBIT, self.EV_KEY)
        for code in range(1, 120):  # ESC..D are what udev needs to call it a keyboard
            if code != 116:  # skip KEY_POWER so logind never treats this device as a power button
                fcntl.ioctl(self.fd, self.UI_SET_KEYBIT, code)
        setup = struct.pack("HHHH80sI", 0x06, 0x1209, 0xD1C7, 1, b"dictate virtual keyboard", 0)
        fcntl.ioctl(self.fd, self.UI_DEV_SETUP, setup)
        fcntl.ioctl(self.fd, self.UI_DEV_CREATE)
        self.created = time.monotonic()
        self.lock = threading.Lock()

    def shift_insert(self) -> None:
        """Press and release Shift+Insert in one write, so no real key event can land in between
        (a physical key released while our Shift is down would reach GNOME as Shift+key)."""
        with self.lock:
            time.sleep(max(0.0, 1.0 - (time.monotonic() - self.created)))  # let mutter adopt the device
            events = [(self.KEY_LEFTSHIFT, 1), (self.KEY_INSERT, 1), (self.KEY_INSERT, 0), (self.KEY_LEFTSHIFT, 0)]
            self._write(events)

    def backspace(self, count: int) -> None:
        """Delete `count` characters before the cursor (instant live typing corrects itself so)."""
        with self.lock:
            time.sleep(max(0.0, 1.0 - (time.monotonic() - self.created)))
            self._write([(self.KEY_BACKSPACE, value) for _ in range(count) for value in (1, 0)])

    def _write(self, events) -> None:
        os.write(self.fd, b"".join(struct.pack("llHHi", 0, 0, self.EV_KEY, code, value)
                                   + struct.pack("llHHi", 0, 0, self.EV_SYN, 0, 0) for code, value in events))

    def close(self) -> None:
        try:
            self.ioctl(self.fd, self.UI_DEV_DESTROY)
            os.close(self.fd)
        except OSError:
            pass


class XTestKeyboard:
    """Presses Shift+Insert through the XTEST extension (X11 desktops; no /dev/uinput needed)."""

    def __init__(self):
        from Xlib import X, XK, display
        from Xlib.ext import xtest
        self.X, self.xtest = X, xtest
        self.d = display.Display()
        if not self.d.has_extension("XTEST"):
            raise OSError("the X server has no XTEST extension")
        self.shift = self.d.keysym_to_keycode(XK.string_to_keysym("Shift_L"))
        self.insert = self.d.keysym_to_keycode(XK.string_to_keysym("Insert"))
        self.backspace_code = self.d.keysym_to_keycode(XK.string_to_keysym("BackSpace"))
        self.lock = threading.Lock()

    def backspace(self, count: int) -> None:
        """Delete `count` characters before the cursor (instant live typing corrects itself so)."""
        with self.lock:
            for _ in range(count):
                self.xtest.fake_input(self.d, self.X.KeyPress, self.backspace_code)
                self.xtest.fake_input(self.d, self.X.KeyRelease, self.backspace_code)
            self.d.sync()

    def shift_insert(self) -> None:
        X = self.X
        with self.lock:
            for kind, code in ((X.KeyPress, self.shift), (X.KeyPress, self.insert),
                               (X.KeyRelease, self.insert), (X.KeyRelease, self.shift)):
                self.xtest.fake_input(self.d, kind, code)
            self.d.sync()

    def modifiers_held(self) -> bool:
        """Ctrl, Alt, Shift or Super down (our Shift+Insert would arrive as e.g. Ctrl+Shift+Insert)."""
        with self.lock:
            X = self.X
            return bool(self.d.screen().root.query_pointer().mask
                        & (X.ShiftMask | X.ControlMask | X.Mod1Mask | X.Mod4Mask))

    def close(self) -> None:
        self.d.close()


class SelectionOwner(threading.Thread):
    """Owns the X11 CLIPBOARD and PRIMARY selections on XWayland.

    mutter bridges X11 selections to Wayland apps without any focus requirement; it's the
    only focus-free way to set the clipboard on GNOME. Every Xlib call runs on this thread;
    other threads submit work through call(). Dictated text is offered as UTF8_STRING only,
    because offering STRING as well makes mutter mangle accented characters (mutter #5057).
    On plain X11 what was on CLIPBOARD and PRIMARY before is put back afterwards in all the
    formats it was offered in (snapshot / restore): an image, copied files, formatted text.
    """

    def __init__(self, bridged: bool = True):
        super().__init__(name="x11", daemon=True)
        self.bridged = bridged  # XWayland: wait until the compositor has picked up our offer
        self.jobs: queue.Queue = queue.Queue()
        self.wake_r, self.wake_w = os.pipe()
        self.connected = threading.Event()

    # --- called from other threads ---------------------------------------------------
    def call(self, fn, *args, timeout=3.0):
        if not self.connected.wait(timeout):
            log.warning("x11: not connected")
            return None
        done, box = threading.Event(), {}

        def job():
            try:
                box["value"] = fn(*args)
            except Exception as e:
                log.warning("x11: %s failed: %r", fn.__name__, e)
            finally:
                done.set()
        self.jobs.put(job)
        os.write(self.wake_w, b"x")
        done.wait(timeout)
        return box.get("value")

    def publish(self, text: str, immediate: bool = False) -> bool:
        """Put text on CLIPBOARD and PRIMARY; True once mutter has taken over both offers. (immediate
        is for Windows: on X11 the text always needs this process to answer.)"""
        return bool(self.call(self._publish, text.encode()))

    def counts(self):
        return self.call(lambda: (self.data_requests[self.CLIPBOARD], self.data_requests[self.PRIMARY]))

    def wait_served(self, base, timeout: float) -> bool:
        """Wait for an app to fetch the text after the paste keystroke."""
        return bool(self.call(self._wait_served, base, timeout, timeout=timeout + 2))

    def read_clipboard(self):
        return self.call(self._read_clipboard, timeout=5.0)

    def restore_clipboard(self, data: bytes) -> bool:
        return bool(self.call(self._restore_clipboard, data))

    def snapshot(self) -> dict:
        """What CLIPBOARD and PRIMARY hold now, in every format worth keeping: {selection: {target:
        (type, format, data)}} (empty for a selection that holds nothing)."""
        return self.call(self._snapshot, timeout=self.SNAPSHOT_SECONDS + 3.0) or {}

    def restore(self, snap: dict) -> list:
        """Put a snapshot back on each selection that still holds our text (one the user took
        meanwhile keeps theirs). Returns [(selection name, formats, bytes)] for those put back."""
        return self.call(self._restore, snap) or []

    # --- X thread ----------------------------------------------------------------------
    def run(self):
        delay = 1.0
        while True:
            try:
                self._connect()
                self.connected.set()
                delay = 1.0
                while True:
                    self._pump(lambda: False)  # returns when a job is queued
                    while True:
                        try:
                            job = self.jobs.get_nowait()
                        except queue.Empty:
                            break
                        job()
            except Exception as e:
                self.connected.clear()
                log.warning("x11: %r; reconnecting in %.0f s", e, delay)
                time.sleep(delay)
                delay = min(delay * 2, 30)

    def _connect(self):
        from Xlib import X, Xatom, display
        self.X, self.Xatom = X, Xatom
        self.d = display.Display()
        self.d.set_error_handler(lambda err, *_: log.debug("x11 error: %s", err))
        atom = self.d.intern_atom
        self.CLIPBOARD, self.PRIMARY = atom("CLIPBOARD"), Xatom.PRIMARY
        self.TARGETS, self.UTF8 = atom("TARGETS"), atom("UTF8_STRING")
        self.TIMESTAMP, self.INCR = atom("TIMESTAMP"), atom("INCR")
        self.PROP, self.CLOCK = atom("DICTATE_SELECTION"), atom("DICTATE_CLOCK")  # transfer / timestamp
        self.win = self.d.screen().root.create_window(-10, -10, 1, 1, 0, X.CopyFromParent,
                                                      event_mask=X.PropertyChangeMask)  # never mapped
        self.offer = {self.CLIPBOARD: {}, self.PRIMARY: {}}  # selection -> {target: (type, format, data)}
        self.data_requests = {self.CLIPBOARD: 0, self.PRIMARY: 0}
        self.sending: dict[tuple, list] = {}  # (requestor window, property) -> a transfer in parts (INCR)
        self.chunk = self.d.display.info.max_request_length * 4 - 1024  # bytes in one property write
        self.names: dict[int, str] = {}
        self.owned: dict[int, int] = {}  # selection -> timestamp we took it with
        self.targets_pending: set[int] = set()
        self.prop_time = None
        self.prop_new = False
        self.notify_event = None
        self.d.flush()

    def _pump(self, until, deadline=None) -> bool:
        """Dispatch X events until until() holds. Without a deadline, also return on a new job."""
        while not until():
            while self.d.pending_events():
                self._dispatch(self.d.next_event())
                if until():
                    return True
            timeout = None if deadline is None else deadline - time.monotonic()
            if timeout is not None and timeout <= 0:
                return False
            fds = [self.d.fileno()] + ([self.wake_r] if deadline is None else [])
            ready, _, _ = select.select(fds, [], [], timeout)
            if self.wake_r in ready:
                os.read(self.wake_r, 512)
                return False
        return True

    def _dispatch(self, e):
        X = self.X
        if (e.type == X.PropertyNotify and e.state == X.PropertyDelete
                and (e.window.id, e.atom) in self.sending):  # the requestor took a part: the next one
            self._send_next((e.window.id, e.atom))
        elif e.type == X.SelectionRequest:
            self._answer(e)
        elif e.type == X.SelectionClear and e.window.id == self.win.id:
            self.owned.pop(e.atom, None)
            self.targets_pending.discard(e.atom)
        elif e.type == X.PropertyNotify and e.window.id == self.win.id:
            if e.atom == self.CLOCK:
                self.prop_time = e.time
            elif e.atom == self.PROP:
                self.prop_new = self.prop_new or e.state == X.PropertyNewValue
        elif e.type == X.SelectionNotify and e.requestor.id == self.win.id:
            self.notify_event = e

    def _answer(self, e):
        from Xlib.protocol import event
        prop, ok = e.property or e.target, False  # obsolete requestors pass no property
        if e.selection in self.owned:
            offer = self.offer[e.selection]
            if e.target == self.TARGETS:
                atoms = [self.TARGETS] + [a for a in offer if a not in (self.TARGETS, self.TIMESTAMP)] + [self.TIMESTAMP]
                e.requestor.change_property(prop, self.Xatom.ATOM, 32, atoms)
                self.targets_pending.discard(e.selection)
                ok = True
            elif e.target == self.TIMESTAMP:
                e.requestor.change_property(prop, self.Xatom.INTEGER, 32, [self.owned[e.selection]])
                ok = True
            elif e.target in offer:
                self._send(e.requestor, prop, *offer[e.target])
                self.data_requests[e.selection] += 1
                ok = True
        e.requestor.send_event(event.SelectionNotify(time=e.time, requestor=e.requestor, selection=e.selection,
                                                     target=e.target, property=prop if ok else self.X.NONE))
        self.d.flush()

    def _server_time(self) -> int:
        """A real server timestamp (ICCCM forbids CurrentTime for taking selections)."""
        self.prop_time = None
        self.win.change_property(self.CLOCK, self.Xatom.STRING, 8, b"", self.X.PropModeAppend)
        self.d.flush()
        self._pump(lambda: self.prop_time is not None, time.monotonic() + 0.3)
        return self.prop_time or self.X.CurrentTime

    def _send(self, requestor, prop, kind: int, fmt: int, data) -> None:
        """Answer with data; more than one request can carry goes in parts (ICCCM INCR: the requestor
        deletes each part, _dispatch then writes the next, and an empty one ends it)."""
        now = time.monotonic()
        for key in [k for k, v in self.sending.items() if v[4] < now]:  # abandoned transfers
            del self.sending[key]
        if fmt != 8 or len(data) <= self.chunk:
            requestor.change_property(prop, kind, fmt, data)
            return
        requestor.change_attributes(event_mask=self.X.PropertyChangeMask)
        requestor.change_property(prop, self.INCR, 32, [len(data)])
        self.sending[(requestor.id, prop)] = [requestor, kind, data, 0, now + 15.0]

    def _send_next(self, key) -> None:
        requestor, kind, data, at, _ = self.sending[key]
        piece = data[at:at + self.chunk]
        requestor.change_property(key[1], kind, 8, piece)
        if piece:
            self.sending[key][3] = at + len(piece)
        else:
            del self.sending[key]
        self.d.flush()

    def _own(self, selection: int, data, when: int):
        """Take a selection, offering data: dictated text (bytes, as UTF8_STRING) or a snapshot's formats."""
        self.offer[selection] = data if isinstance(data, dict) else {self.UTF8: (self.UTF8, 8, data)}
        self.data_requests[selection] = 0
        self.win.set_selection_owner(selection, when)
        self.owned[selection] = when

    def _publish(self, data: bytes) -> bool:
        when = self._server_time()
        selections = (self.CLIPBOARD, self.PRIMARY)
        for selection in selections:
            self._own(selection, data, when)
        self.d.flush()
        mine = {s for s in selections if getattr(self.d.get_selection_owner(s), "id", 0) == self.win.id}
        if len(mine) != len(selections):
            return False
        if not self.bridged:  # plain X11: apps ask us directly when they paste
            return True
        # mutter fetches TARGETS from a new owner before Wayland apps see the new offer.
        self.targets_pending = set(selections)
        if not self._pump(lambda: not self.targets_pending, time.monotonic() + 0.4):
            return False
        # mutter's clipboard manager copies new CLIPBOARD text right away; let that request
        # pass so it isn't mistaken for the paste.
        self._pump(lambda: self.data_requests[self.CLIPBOARD] > 0, time.monotonic() + 0.15)
        return True

    def _wait_served(self, base, timeout: float) -> bool:
        current = lambda: (self.data_requests[self.CLIPBOARD], self.data_requests[self.PRIMARY])
        return self._pump(lambda: current() != base, time.monotonic() + timeout)

    def _read_clipboard(self, timeout=0.3):
        """The current CLIPBOARD text as bytes, or None (empty, not text, or owner not answering)."""
        if self.CLIPBOARD in self.owned:
            item = self.offer[self.CLIPBOARD].get(self.UTF8)
            return bytes(item[2]) if item else None
        item = self._fetch(self.CLIPBOARD, self.UTF8, time.monotonic() + timeout)
        return bytes(item[2]) if item and item[1] == 8 else None

    def _fetch(self, selection: int, target: int, deadline: float):
        """One format of a selection from its owner: (type, format, data), data bytes for 8-bit formats
        and a list of numbers otherwise, or None (refused, or no answer by the deadline)."""
        when = self._server_time()
        self.win.delete_property(self.PROP)
        self.notify_event = None
        self.win.convert_selection(selection, target, self.PROP, when)
        self.d.flush()
        answered = lambda: (self.notify_event is not None and self.notify_event.selection == selection  # noqa: E731
                            and self.notify_event.target == target)
        if not self._pump(answered, deadline) or self.notify_event.property == self.X.NONE:
            return None
        prop = self.win.get_full_property(self.PROP, self.X.AnyPropertyType)
        if prop is None:
            return None
        value = lambda p: bytes(p.value) if p.format == 8 else list(p.value)  # noqa: E731
        if prop.property_type != self.INCR:
            self.win.delete_property(self.PROP)
            self.d.flush()
            return prop.property_type, prop.format, value(prop)
        # Large contents arrive incrementally (ICCCM INCR): delete, wait for a chunk, repeat.
        data, kind, fmt, until = None, None, 8, max(deadline, time.monotonic() + 3.0)
        while True:
            self.prop_new = False
            self.win.delete_property(self.PROP)
            self.d.flush()
            if not self._pump(lambda: self.prop_new, until):
                return None
            chunk = self.win.get_full_property(self.PROP, self.X.AnyPropertyType)
            if chunk is None or not len(chunk.value):
                self.win.delete_property(self.PROP)
                self.d.flush()
                return (kind, fmt, data) if data is not None else None
            kind, fmt = chunk.property_type, chunk.format
            data = value(chunk) if data is None else data + value(chunk)

    # Formats not kept: about the selection itself, or requests that do something rather than data.
    META = {"TARGETS", "TIMESTAMP", "MULTIPLE", "SAVE_TARGETS", "DELETE", "INSERT_PROPERTY", "INSERT_SELECTION",
            "LENGTH", "CLIENT_WINDOW", "HOST_NAME", "USER", "OWNER_OS", "FILE_NAME", "PROCESS", "TASK"}
    # Fetched first, so a slow owner still leaves the ones pasting mostly uses.
    FIRST = ("UTF8_STRING", "text/plain;charset=utf-8", "text/html", "x-special/gnome-copied-files",
             "text/uri-list", "image/png", "STRING", "TEXT", "text/plain")
    SNAPSHOT_SECONDS, SNAPSHOT_BYTES = 1.5, 64 << 20  # per snapshot: while the dictation is transcribed

    def _atom_name(self, atom: int) -> str:
        if atom not in self.names:
            try:
                self.names[atom] = self.d.get_atom_name(atom)
            except Exception:
                self.names[atom] = ""
        return self.names[atom]

    def _snapshot(self) -> dict:
        deadline = time.monotonic() + self.SNAPSHOT_SECONDS
        return {selection: self._formats(selection, deadline) for selection in (self.CLIPBOARD, self.PRIMARY)}

    def _formats(self, selection: int, deadline: float) -> dict:
        """What a selection offers now: every format but META and, of images, one (PNG if offered: the
        others are conversions of the same picture). Bridged (XWayland), text only, as dictation offers."""
        if selection in self.owned:
            return dict(self.offer[selection])
        if self.bridged:
            item = self._fetch(selection, self.UTF8, min(deadline, time.monotonic() + 0.3))
            return {self.UTF8: item} if item and item[1] == 8 and item[2] else {}
        listed = self._fetch(selection, self.TARGETS, min(deadline, time.monotonic() + 0.3))
        if not listed or listed[1] != 32:
            return {}
        targets = [a for a in dict.fromkeys(listed[2]) if a and self._atom_name(a) and self._atom_name(a) not in self.META]
        images = [a for a in targets if self._atom_name(a).startswith("image/")]
        image = next((a for a in images if self._atom_name(a) == "image/png"), images[0] if images else None)
        targets = [a for a in targets if a not in images or a == image]
        rank = {name: i for i, name in enumerate(self.FIRST)}
        targets.sort(key=lambda a: rank.get(self._atom_name(a), len(rank)))
        out, size = {}, 0
        for target in targets:
            if time.monotonic() >= deadline:
                log.info("clipboard: %s kept in %d of %d formats (the owner was slow)", self._atom_name(selection),
                         len(out), len(targets))
                break
            item = self._fetch(selection, target, deadline)
            if item is None or not len(item[2]):
                continue
            size += len(item[2]) * (item[1] // 8)
            if size > self.SNAPSHOT_BYTES:
                break
            out[target] = item
        return out

    def _restore(self, snap: dict) -> list:
        done, when = [], None
        for selection, formats in snap.items():
            if not formats or selection not in self.owned:  # (nothing to put back, or the user copied meanwhile)
                continue
            when = when or self._server_time()
            self._own(selection, formats, when)
            done.append((self._atom_name(selection), len(formats), sum(len(d) * (f // 8) for _k, f, d in formats.values())))
        self.d.flush()
        return done

    def _restore_clipboard(self, data: bytes) -> bool:
        if self.CLIPBOARD not in self.owned:  # the user copied something meanwhile; keep it
            return False
        self._own(self.CLIPBOARD, data, self._server_time())
        self.d.flush()
        return True


class NotApproved(Exception):
    pass


class PortalShortcut(threading.Thread):
    """The push-to-talk key, via the xdg-desktop-portal GlobalShortcuts interface.

    GNOME grabs the key (apps never see it) and reports press and release. The first bind of
    a new shortcut id shows GNOME's "Add Keyboard Shortcuts" dialog; later binds are silent.
    """

    def __init__(self, cfg, emit):
        super().__init__(name="portal", daemon=True)
        self.cfg, self.emit = cfg, emit

    def run(self):
        delay = 1.0
        while True:
            started = time.monotonic()
            try:
                self._session()
            except NotApproved as e:
                self.emit("not_approved", str(e))
                return
            except Exception as e:
                log.warning("portal: %s", e)
                if any(name in str(e) for name in ("UnknownMethod", "UnknownInterface", "ServiceUnknown")):
                    self.emit("no_shortcuts")  # e.g. Sway, Hyprland: dictate.py --start/--stop from their bindings
                    return
            self.emit("key_lost")
            delay = 1.0 if time.monotonic() - started > 60 else min(delay * 2, 30)
            time.sleep(delay)

    def _session(self):
        from jeepney import DBusAddress, HeaderFields, MatchRule, new_method_call
        from jeepney.bus_messages import message_bus
        from jeepney.io.blocking import open_dbus_connection

        desktop = DBusAddress("/org/freedesktop/portal/desktop", bus_name="org.freedesktop.portal.Desktop")
        shortcuts = desktop.with_interface("org.freedesktop.portal.GlobalShortcuts")
        field_of = lambda msg, name: msg.header.fields.get(getattr(HeaderFields, name))
        restarted = lambda msg: field_of(msg, "member") == "NameOwnerChanged" and msg.body[1] != ""

        with open_dbus_connection("SESSION") as conn:
            def subscribe(q, arg0=None, **match):
                rule = MatchRule(type="signal", **match)
                if arg0 is not None:
                    rule.add_arg_condition(0, arg0)
                conn.filter(rule, queue=q)
                dbus_call(conn, message_bus.AddMatch(rule))

            # Must be the first portal call on this connection: it gives us an app id.
            registry = desktop.with_interface("org.freedesktop.host.portal.Registry")
            dbus_call(conn, new_method_call(registry, "Register", "sa{sv}", (APP_ID, {})))

            sender = conn.unique_name.lstrip(":").replace(".", "_")
            responses, signals = deque(), deque(maxlen=1000)
            subscribe(responses, interface="org.freedesktop.portal.Request", member="Response",
                      path_namespace=f"/org/freedesktop/portal/desktop/request/{sender}")
            for member in ("Activated", "Deactivated"):
                subscribe(signals, interface="org.freedesktop.portal.GlobalShortcuts", member=member,
                          path=desktop.object_path)
            for name in ("org.freedesktop.portal.Desktop", "org.freedesktop.impl.portal.desktop.gnome"):
                subscribe(signals, arg0=name, sender="org.freedesktop.DBus", interface="org.freedesktop.DBus",
                          member="NameOwnerChanged", path="/org/freedesktop/DBus")

            def request(method, signature, args, options=None):
                opts = dict(options or {}, handle_token=("s", "dictate_" + secrets.token_hex(6)))
                (handle,) = dbus_call(conn, new_method_call(shortcuts, method, signature, (*args, opts)))
                while True:  # may wait for a while if GNOME shows its dialog
                    try:
                        msg = conn.recv_until_filtered(responses, timeout=1.0)
                    except TimeoutError:
                        if any(restarted(m) for m in signals):
                            raise RuntimeError("the portal restarted")
                        continue
                    if field_of(msg, "path") == handle:
                        return msg.body

            code, results = request("CreateSession", "a{sv}", (),
                                    {"session_handle_token": ("s", "dictate_" + secrets.token_hex(6))})
            if code != 0:
                raise RuntimeError(f"CreateSession failed (response {code})")
            session = results["session_handle"][1]
            subscribe(signals, interface="org.freedesktop.portal.Session", member="Closed", path=session)

            asked = time.monotonic()
            wanted = {"description": ("s", "Hold to dictate"),
                      "preferred_trigger": ("s", keys.portal(keys.parse(self.cfg.trigger)))}
            code, results = request("BindShortcuts", "oa(sa{sv})sa{sv}",
                                    (session, [(self.cfg.shortcut_id, wanted)], ""))
            if code != 0:
                if time.monotonic() - asked > 1.5:  # a person answered the dialog
                    raise NotApproved("the keyboard shortcut was not approved")
                raise RuntimeError(f"BindShortcuts failed (response {code})")
            bound = dict(results.get("shortcuts", ("", []))[1])
            trigger = bound.get(self.cfg.shortcut_id, {}).get("trigger_description", ("s", "?"))[1]
            log.info("push-to-talk key bound: %s", trigger)
            self.emit("key_ready", trigger)

            while True:
                msg = conn.recv_until_filtered(signals)
                member = field_of(msg, "member")
                if member in ("Activated", "Deactivated"):
                    if msg.body[0] == session and msg.body[1] == self.cfg.shortcut_id:
                        self.emit("press" if member == "Activated" else "release", time.monotonic())
                elif member == "Closed":
                    raise RuntimeError("the portal closed our session")
                elif restarted(msg):
                    raise RuntimeError(f"{msg.body[0]} restarted")


CLEANUPS: list = []  # (function, args) to run when dictation ends, and before it restarts itself


def at_exit(fn, *args) -> None:
    CLEANUPS.append((fn, args))
    atexit.register(fn, *args)


def restore_repeat(code: int) -> None:
    """Give an X11 key its auto-repeat back (when dictation ends or restarts)."""
    try:
        from Xlib import X, display
        d = display.Display()
        d.change_keyboard_control(key=code, auto_repeat_mode=X.AutoRepeatModeDefault)
        d.sync()
        d.close()
    except Exception as e:
        log.debug("auto-repeat not restored: %s", e)


class X11Hotkey(threading.Thread):
    """The push-to-talk key on an X11 desktop (e.g. Cinnamon on LMDE).

    A passive grab on the root window catches the press and keeps it from apps. X11 then gives
    us the whole keyboard until the key is released, which would swallow our own Shift+Insert,
    so the grab is handed back at once and the release is found by polling the key state.
    Auto-repeat is switched off for this one key (again whenever a keyboard is plugged in or
    comes back after a suspend), because every repeat would grab the keyboard once more; it comes
    back when dictation ends.
    A combination (Ctrl+Alt+D) is grabbed with its modifiers; it ends when its key is released. Its
    key (D) keeps repeating for typing: nothing is pasted while Ctrl and Alt are held anyway.
    A modifier key on its own (Right Ctrl) is still a modifier: pressing another key while it is
    held means a shortcut, so the dictation is cancelled (the shortcut works as usual).
    """

    LOCKS = (0, 0x10, 0x02, 0x12)  # NumLock (Mod2) / CapsLock (Lock) on or off

    def __init__(self, cfg, emit):
        super().__init__(name="x11-key", daemon=True)
        self.cfg, self.emit = cfg, emit
        self.want_escape = False  # Esc is grabbed while a dictation records (the menu's "Esc cancels")
        self.wake_r, self.wake_w = os.pipe()  # wakes the thread from waiting for X events
        os.set_blocking(self.wake_w, False)  # (never blocks the controller, even if this thread has ended)
        self.esc = 0  # Esc's keycode, once the display is open

    def arm_escape(self, on: bool) -> None:
        if on != self.want_escape:
            self.want_escape = on
            try:
                os.write(self.wake_w, b"!")
            except BlockingIOError:
                pass

    def _sync_escape(self, d, root, grabbed: bool) -> bool:
        """Grab plain Esc on the root window while wanted (it reaches no app then), release it after."""
        from Xlib import X, error
        if self.want_escape == grabbed or not self.esc:
            return grabbed
        for mods in self.LOCKS:
            if self.want_escape:
                root.grab_key(self.esc, mods, True, X.GrabModeAsync, X.GrabModeAsync,
                              onerror=error.CatchError(error.BadAccess))
            else:
                root.ungrab_key(self.esc, mods)
        d.flush()
        return self.want_escape

    def run(self):
        from Xlib import X, XK, display, error
        from Xlib.ext import xinput
        try:
            trigger = keys.parse(self.cfg.trigger)
            d = display.Display()
            root = d.screen().root
            code = d.keysym_to_keycode(x11_keysym(trigger.key))
            if not code:
                raise RuntimeError(f"no key on this keyboard produces {trigger.key}")
            self.esc = d.keysym_to_keycode(XK.XK_Escape)
            if self.esc == code:
                self.esc = 0
            catch = error.CatchError(error.BadAccess)
            for mods in self.LOCKS:
                root.grab_key(code, keys.x11_mask(trigger) | mods, True, X.GrabModeAsync, X.GrabModeAsync,
                              onerror=catch)
            no_repeat = not trigger.mods  # a single key (a combination's key is a typing key)
            if no_repeat:
                d.change_keyboard_control(key=code, auto_repeat_mode=X.AutoRepeatModeOff)
                at_exit(restore_repeat, code)
            root.xinput_select_events([(xinput.AllDevices, xinput.HierarchyChangedMask)])
            d.sync()
            if catch.get_error():
                raise RuntimeError(f"another program already uses {self.cfg.trigger}")
        except Exception as e:
            self.emit("fatal", t("The dictation key could not be set up: {error}", error=e))
            return
        log.info("push-to-talk key grabbed: %s (X11)", trigger)
        self.emit("key_ready", self.cfg.trigger)
        held = lambda keymap: keymap[code // 8] & (1 << (code % 8))
        down, before = False, None  # keys already down when the trigger went down
        escape = False  # Esc is grabbed now
        while True:
            escape = self._sync_escape(d, root, escape)
            if down and not d.pending_events():
                ready = select.select([d.fileno(), self.wake_r], [], [], 0.02)[0]  # a repeat wakes us at once
                if self.wake_r in ready:
                    os.read(self.wake_r, 64)
                if d.pending_events() or self.wake_r in ready:
                    continue
                keymap = d.query_keymap()
                if not held(keymap):
                    down = False
                    self.emit("release", time.monotonic())
                elif trigger.lone_modifier and any(k & ~b for k, b in zip(keymap, before)):
                    self.emit("cancel")  # another key went down: Right Ctrl was part of a shortcut
                    before = keymap
                continue
            if not d.pending_events():  # wait for X, or for Esc to be grabbed or released
                if self.wake_r in select.select([d.fileno(), self.wake_r], [], [])[0]:
                    os.read(self.wake_r, 64)
                    continue
                if not d.pending_events():
                    continue
            e = d.next_event()
            if e.type == X.KeyPress and escape and e.detail == self.esc:
                d.ungrab_keyboard(X.CurrentTime)  # (the grab took the whole keyboard until Esc is up)
                d.flush()
                self.emit("escape", time.monotonic())
                if trigger.lone_modifier:  # (Esc with Right Ctrl held isn't a shortcut of its own)
                    before = d.query_keymap()
            elif e.type == X.KeyPress and e.detail == code:
                d.ungrab_keyboard(X.CurrentTime)  # let our Shift+Insert reach the app while the key is held
                if down and no_repeat:  # a repeat: some keyboard still repeats the key
                    d.change_keyboard_control(key=code, auto_repeat_mode=X.AutoRepeatModeOff)
                d.flush()
                keymap = d.query_keymap()
                if not down and held(keymap):  # not a repeat, nor a press that is already over
                    down, before = True, keymap
                    self.emit("press", time.monotonic())
            elif getattr(e, "evtype", None) == xinput.HierarchyChanged and no_repeat:  # a keyboard came (back)
                d.change_keyboard_control(key=code, auto_repeat_mode=X.AutoRepeatModeOff)
                d.flush()


def microphone() -> str:
    """The default input device and its volume, for the log when only silence came in."""
    if not LINUX:
        try:
            with PortAudioRecorder.lock:  # not while another thread re-initialises PortAudio
                import sounddevice as sd
                return sd.query_devices(kind="input")["name"]
        except Exception as e:
            return f"unknown ({e})"
    try:
        wpctl = lambda *args: subprocess.run(["wpctl", *args, "@DEFAULT_AUDIO_SOURCE@"], capture_output=True,
                                             text=True, timeout=2).stdout
        name = re.search(r'node\.description = "([^"]*)"', wpctl("inspect"))
        return f"{name.group(1) if name else '?'}, {wpctl('get-volume').strip() or 'volume unknown'}"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown (no wpctl)"


class Microphones:
    """The recording devices the menu offers (its Microphone): [(id, name)], read again in the background
    at most every few seconds, so neither a key press nor opening the menu waits for it. Linux: PipeWire's
    sources (pw-dump; the id is the node name pw-record --target takes), else PulseAudio's (pactl; parecord
    --device); Windows and macOS: PortAudio's input devices of the system's default kind (its name)."""
    FRESH = 5.0

    def __init__(self):
        self.items: list[tuple[str, str]] = []
        self.read_at: float | None = None  # monotonic time of the last reading (None: never read)
        self.lock = threading.Lock()
        self.reading = False
        self.on_change = lambda: None  # the menu shows the new list

    def get(self) -> list[tuple[str, str]]:
        """The list as last read; starts reading it again if it is older than FRESH seconds."""
        with self.lock:
            stale = self.read_at is None or time.monotonic() - self.read_at > self.FRESH
            if stale and not self.reading:
                self.reading = True
                threading.Thread(target=self._read, name="microphones", daemon=True).start()
            return list(self.items)

    def _read(self) -> None:
        try:
            items = self.query()
        except Exception as e:
            log.debug("listing the microphones failed: %s", e)
            items = None
        with self.lock:
            changed = items is not None and items != self.items
            if items is not None:
                self.items = items
            self.read_at, self.reading = time.monotonic(), False
        if changed:
            self.on_change()

    @staticmethod
    def query() -> list[tuple[str, str]]:
        if not LINUX:
            with PortAudioRecorder.lock:
                import sounddevice as sd
                api = sd.query_devices(kind="input")["hostapi"]
                return list(dict.fromkeys((d["name"], d["name"]) for d in sd.query_devices()
                                          if d["max_input_channels"] > 0 and d["hostapi"] == api))
        if shutil.which("pw-record") and shutil.which("pw-dump"):
            nodes = json.loads(subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5).stdout or "[]")
            found = []
            for node in nodes:
                props = (node.get("info") or {}).get("props") or {}
                if node.get("type") == "PipeWire:Interface:Node" and props.get("media.class") in (
                        "Audio/Source", "Audio/Source/Virtual") and props.get("node.name"):
                    found.append((props["node.name"], props.get("node.description") or props.get("node.nick")
                                  or props["node.name"]))
            return found
        out = subprocess.run(["pactl", "list", "short", "sources"], capture_output=True, text=True, timeout=5).stdout
        names = [line.split("\t")[1] for line in out.splitlines() if line.count("\t") >= 1]
        return [(name, name) for name in names if not name.endswith(".monitor")]

    def usable(self, wanted: str) -> str:
        """The device to record from: the chosen one while it is there (or while the list is unknown),
        else the system's default ("") until it comes back."""
        items = self.get()
        if not wanted or self.read_at is None or any(key == wanted for key, _ in items):
            return wanted
        log.info("the chosen microphone is not connected; recording from the default one")
        return ""

    def name(self, key: str) -> str:
        return next((name for k, name in self.items if k == key), key)


MICROPHONES = Microphones()


class Recorder:
    """16 kHz mono float32 from the default PipeWire source (or the chosen one), via pw-record. One per
    key press."""

    def __init__(self, emit, device: str = ""):
        self.emit = emit
        self.device = device  # Microphones' id ("": the system's default)
        self.proc = None
        self.reader = None
        self.buf = bytearray()
        self.t_first = None

    def level(self) -> float:
        """How loud the last tenth of a second was, 0-1 (a bar: -55 dBFS empty, 0 dBFS full; speech
        close to a microphone fills about half to three quarters of it)."""
        end = len(self.buf) // 4 * 4
        tail = np.frombuffer(bytes(self.buf[max(0, end - RATE // 10 * 4):end]), dtype="<f4")
        if not tail.size:
            return 0.0
        rms = float(np.sqrt(np.mean(tail.astype(np.float64) ** 2)))
        return max(0.0, min(1.0, (20 * math.log10(max(rms, 1e-9)) + 55) / 55))

    def start(self) -> None:
        self.buf, self.t_first = bytearray(), None
        if shutil.which("pw-record"):
            command = ["pw-record", "--raw", "--rate=16000", "--channels=1", "--format=f32", "--latency=20ms",
                       "-P", '{ application.name = "Dictate", node.description = "Dictation" }',
                       *([f"--target={self.device}"] if self.device else []), "-"]
        else:  # PulseAudio systems
            command = ["parecord", "--raw", "--format=float32le", "--rate=16000", "--channels=1",
                       "--latency-msec=20", "--client-name=Dictate", *([f"--device={self.device}"] if self.device else [])]
        self.proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=C_LOCALE)
        self.reader = threading.Thread(target=self._read, args=(self.proc, self.buf), name="audio", daemon=True)
        self.reader.start()

    def _read(self, proc, buf: bytearray) -> None:
        while chunk := proc.stdout.read1(65536):
            if self.t_first is None:
                self.t_first = time.monotonic()
                self.emit("first_audio", self.t_first)
            buf += chunk

    def seconds(self) -> float:
        return len(self.buf) / 4 / RATE

    def snapshot(self) -> np.ndarray:
        """Everything recorded so far (the recording keeps going)."""
        data = bytes(self.buf)
        return np.frombuffer(data[: len(data) // 4 * 4], dtype="<f4").copy()

    def stop(self) -> np.ndarray:
        proc, self.proc = self.proc, None
        if proc is None:
            return np.zeros(0, np.float32)
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        self.reader.join(timeout=1)
        return self.snapshot()


class PortAudioRecorder(Recorder):
    """The same, through PortAudio (sounddevice) on Windows and macOS. If the device can't record
    at 16 kHz itself, its own rate is converted by linear interpolation."""
    lock = threading.Lock()  # PortAudio is re-initialized between recordings to see new devices

    def start(self) -> None:
        import sounddevice as sd
        self.buf, self.t_first, self.carry, self.pos = bytearray(), None, np.zeros(0, np.float32), 0.0
        with self.lock:
            device = None  # the default input
            if self.device:  # the chosen one, by its name, among the devices of the default kind (WASAPI, ...)
                api = sd.query_devices(kind="input")["hostapi"]
                device = next((i for i, d in enumerate(sd.query_devices()) if d["name"] == self.device
                               and d["max_input_channels"] > 0 and d["hostapi"] == api), None)
            try:
                self.rate = RATE
                self.proc = sd.InputStream(samplerate=RATE, channels=1, dtype="float32", latency="low",
                                           callback=self._callback, device=device)
            except sd.PortAudioError:
                self.rate = float(sd.query_devices(device, kind="input")["default_samplerate"])
                self.proc = sd.InputStream(samplerate=self.rate, channels=1, dtype="float32", latency="low",
                                           callback=self._callback, device=device)
            self.proc.start()

    def _callback(self, indata, frames, time_info, status) -> None:
        if self.t_first is None:
            self.t_first = time.monotonic()
            self.emit("first_audio", self.t_first)
        mono = indata[:, 0]
        self.buf += (mono if self.rate == RATE else self._resample(mono)).astype("<f4").tobytes()

    def _resample(self, x: np.ndarray) -> np.ndarray:
        x = np.concatenate([self.carry, x])
        step = self.rate / RATE
        n = int((len(x) - 1 - self.pos) // step) + 1 if len(x) - 1 >= self.pos else 0
        out = np.interp(self.pos + np.arange(n) * step, np.arange(len(x)), x)
        end = self.pos + n * step  # where the next output sample falls, maybe past this block's end
        start = min(int(end), len(x))
        self.carry, self.pos = x[start:], end - start
        return out

    def stop(self) -> np.ndarray:
        stream, self.proc = self.proc, None
        if stream is None:
            return np.zeros(0, np.float32)
        try:
            stream.stop()
            stream.close()
        except Exception as e:
            log.warning("closing the microphone stream failed: %s", e)
        threading.Thread(target=self.refresh, name="audio-devices", daemon=True).start()
        return self.snapshot()

    @classmethod
    def warm_up(cls) -> None:
        """Load PortAudio (it lists the devices then, slowly on Windows) before the first key press."""
        with cls.lock:
            import sounddevice  # noqa: F401

    @classmethod
    def refresh(cls) -> None:
        """Re-read the device list, so a headset plugged in since start-up becomes the default."""
        import sounddevice as sd
        with cls.lock:
            try:
                sd._terminate()
                sd._initialize()
            except Exception as e:
                log.debug("PortAudio re-initialization failed: %s", e)


def new_recorder(emit, device: str = "") -> Recorder:
    return Recorder(emit, device) if LINUX else PortAudioRecorder(emit, device)


ROCM_LIBS = ("_rocm_sdk_core/lib/libamdhip64.so.7",  # what CTranslate2's ROCm build links against
             "_rocm_sdk_libraries/lib/libhipblas.so.3", "_rocm_sdk_libraries/lib/libhiprand.so.1")


def amd_gpu() -> tuple[str | None, str | None]:
    """The AMD GPU's target (e.g. gfx1031) and the one whose ROCm device code is installed (e.g. gfx1030)."""
    gpu = None
    for props in sorted(glob.glob("/sys/class/kfd/kfd/topology/nodes/*/properties")):
        try:
            found = re.search(r"^gfx_target_version (\d+)$", Path(props).read_text(), re.MULTILINE)
        except OSError:
            continue
        v = int(found.group(1)) if found else 0
        if v:  # e.g. 100301 = gfx1031 (major 10, minor 3, stepping 1); CPU nodes have 0
            gpu = f"gfx{v // 10000}{v // 100 % 100:x}{v % 100:x}"
            break
    site = sysconfig.get_paths()["purelib"]
    installed = sorted(p.name.split("-")[0].removeprefix("rocm_sdk_device_")
                       for p in Path(site).glob("rocm_sdk_device_gfx*.dist-info"))
    return gpu, (gpu if gpu in installed else installed[0] if installed else None)


def preload_gpu_libraries() -> tuple[str, list[str]]:
    """Load the pip-installed GPU libraries so ctranslate2 finds them without LD_LIBRARY_PATH:
    cuBLAS for its CUDA build (NVIDIA), the ROCm runtime for its ROCm build (AMD).
    Returns the platform ("cuda", "rocm", or "cpu" when neither is installed) and the libraries loaded."""
    if WINDOWS:
        from windows import preload_gpu_libraries as windows_preload
        return windows_preload()
    if MACOS:  # CTranslate2 has no GPU support on macOS
        return "cpu", []
    site = sysconfig.get_paths()["purelib"]
    if not Path(site, ROCM_LIBS[0]).exists():
        loaded = []
        for lib in ("libcublasLt.so.12", "libcublas.so.12"):  # Lt first: libcublas depends on it
            hits = glob.glob(f"{site}/nvidia/**/{lib}", recursive=True)
            if hits:
                ctypes.CDLL(hits[0], mode=ctypes.RTLD_GLOBAL)
                loaded.append(hits[0])
        return ("cuda" if loaded else "cpu"), loaded
    gpu, code = amd_gpu()
    if gpu and code and code != gpu:  # e.g. an RX 6700 XT (gfx1031) runs the gfx1030 code
        os.environ.setdefault("HSA_OVERRIDE_GFX_VERSION", f"{int(code[3:-2])}.{int(code[-2], 16)}.{int(code[-1], 16)}")
    # The default stream-ordered allocator (hipMallocAsync) hung on its first allocation on an
    # RX 6700 XT (ROCm 7.14, kernel 6.12); CTranslate2's caching allocator works.
    os.environ.setdefault("CT2_CUDA_ALLOCATOR", "cub_caching")
    loaded = []
    for lib in ROCM_LIBS:
        ctypes.CDLL(f"{site}/{lib}", mode=ctypes.RTLD_GLOBAL)
        loaded.append(f"{site}/{lib}")
    return "rocm", loaded


def release_memory() -> None:
    """Free a dropped model's memory for real: glibc keeps freed memory in the loading thread's
    arena, so switching models back and forth would otherwise grow the process (measured: base
    and tiny alternating on the worker thread went from 380 MB to 730 MB; with this, ~490 MB)."""
    gc.collect()
    if LINUX:
        try:
            ctypes.CDLL(None).malloc_trim(0)
        except (OSError, AttributeError):  # not glibc (e.g. musl)
            pass


def model_dir(name: str) -> str:
    path = str(MODELS_DIR / name)
    if WINDOWS and not path.isascii():  # e.g. C:\\Users\\Ján: hand CTranslate2 the 8.3 short path
        from windows import short_path
        return short_path(path)
    return path


class Transcriber:
    """The speech model dictation uses: a Whisper model (faster-whisper on CTranslate2: CUDA, ROCm or the
    processor), or Parakeet or Canary (transcribe.cpp: Vulkan or Metal, or the processor; cppmodels.py),
    plus the spoken-language detector when it is used. A pass returns faster-whisper's kind of segments
    either way. kind: "whisper", "parakeet" (writes the language it hears, can't translate) or "canary"
    (must be told the language, types when the key is up)."""
    engine = detector = gpu_whisper = gpu_cpp = None  # (defaults also for an instance made without __init__)
    kind, detector_failed = "whisper", False

    def __init__(self, cfg):
        self.cfg = cfg
        self.model = self.batched = None  # Whisper (faster-whisper)
        self.engine = None  # Parakeet or Canary (cppmodels.Engine)
        self.detector = None  # cppmodels.LanguageDetector, loaded when first needed
        self.detector_failed = False  # it couldn't be loaded: Whisper's own detection then, if there is one
        self.kind = "whisper"
        self.desc, self.name, self.on_cpu = "not loaded", None, False
        self.gpu_available = None  # known after the first load: a GPU this install can use for the GPU's model
        self.gpu_whisper = None  # CTranslate2 found a GPU (CUDA or ROCm)
        self.gpu_cpp = None  # transcribe.cpp found one (Vulkan or Metal)
        self.ready = threading.Event()
        # hotwords are added to every 30 s window (initial_prompt only reaches the first one)
        self.hotwords = ", ".join(cfg.vocabulary) + "." if cfg.vocabulary else None

    @property
    def writes_language(self) -> bool:
        """Parakeet: no language is decided before a pass; the text is in the language that was spoken."""
        return self.kind == "parakeet"

    @property
    def types_live(self) -> bool:
        """Can passes type while the key is held? Canary gives no word times in transcribe.cpp."""
        return self.engine is None or self.engine.words

    @property
    def can_translate(self) -> set[str]:
        """The languages this model can translate into (Canary: both; Whisper: English; Parakeet: none)."""
        if self.engine is not None:
            return {lang for lang in AUTO_LANGUAGES if self.engine.translates and lang in self.engine.targets}
        return {"en"} if self.model is not None and not (self.name or "").endswith(".en") else set()

    def gpu_for(self, name: str | None) -> bool | None:
        """Whether a GPU this install can use runs this model's engine (None: not known yet)."""
        return self.gpu_cpp if models.is_gguf(name) else self.gpu_whisper

    def _close(self) -> None:
        """Free the loaded model (before another one loads: two never share the GPU's memory)."""
        self.ready.clear()
        self.model = self.batched = None
        engine, self.engine = self.engine, None
        if engine is not None:
            engine.close()
        release_memory()

    def unload(self) -> None:
        """Free the model's memory (dictation idle for a while); the next dictation loads it again."""
        self._close()
        detector, self.detector = self.detector, None
        if detector is not None:
            detector.close()
        self.desc = "not loaded"
        release_memory()

    def load(self, device: str = "auto", gpu_model: str | None = None, cpu_model: str | None = None) -> None:
        """Load the model for `device` ("auto", "gpu" or "cpu"): the GPU model (Whisper in the best
        compute type the GPU supports: GTX 10xx cards have no fast float16; Parakeet or Canary on the
        first Vulkan or Metal device), else the CPU model. The previous model is freed first, so two
        models never share the GPU's memory. If the processor's model can't load either (no
        transcribe.cpp here, say), an installed Whisper model stands in."""
        self._close()
        gpu_model, cpu_model = gpu_model or self.cfg.model, cpu_model or self.cfg.fallback_model
        platform, _libs = preload_gpu_libraries()
        import ctranslate2
        self.gpu_whisper = platform != "cpu" and ctranslate2.get_cuda_device_count() > 0
        if self.gpu_cpp is None and (models.is_gguf(gpu_model) or models.is_gguf(cpu_model)):
            import cppmodels
            self.gpu_cpp = cppmodels.available() and bool(cppmodels.gpus())
            if self.gpu_cpp:
                log.info("graphics devices for Parakeet and Canary: %s", cppmodels.describe_gpus())
        self.gpu_available = self.gpu_for(gpu_model)
        ladder = []
        if device != "cpu" and self.gpu_available:
            if models.is_gguf(gpu_model):
                ladder.append(("gpu", None, gpu_model))
            else:
                supported = ctranslate2.get_supported_compute_types("cuda")
                ladder += [("cuda", t, gpu_model) for t in ("float16", "int8_float16", "int8", "float32") if t in supported]
        supported = ctranslate2.get_supported_compute_types("cpu")
        cpu_ladder = lambda name: ([("cpu", None, name)] if models.is_gguf(name)  # noqa: E731
                                   else [("cpu", t, name) for t in ("int8", "float32") if t in supported])
        ladder += cpu_ladder(cpu_model)
        if models.is_gguf(cpu_model):  # a last resort: an installed Whisper model on the processor
            ladder += [rung for name in ("small", "base", "tiny", "large-v3-turbo") for rung in cpu_ladder(name)]
        wanted_gpu = device == "gpu" or (device == "auto" and self.gpu_available)
        for where, compute_type, name in ladder:
            if not models.installed(MODELS_DIR, name):
                if name in (gpu_model, cpu_model):
                    log.warning("model %s is missing or incomplete", MODELS_DIR / name)
                continue
            started = time.monotonic()
            try:
                if models.is_gguf(name):
                    self._load_cpp(name, gpu=where == "gpu")
                else:
                    self._load_whisper(name, where, compute_type, platform)
            except Exception as e:
                log.warning("loading %s on %s failed: %s", name, where if compute_type is None else
                            f"{where}/{compute_type}", e)
                self._close()
                continue
            log.info("model ready: %s (%.1f s)", self.desc, time.monotonic() - started)
            if where == "cpu" and wanted_gpu:
                notify(t("Dictation is running on the CPU"),
                       t("The GPU could not be used, so the {model} model runs on the processor instead.", model=name))
            self.ready.set()
            return
        raise RuntimeError("no speech model could be loaded")

    def _load_whisper(self, name: str, where: str, compute_type: str, platform: str) -> None:
        from faster_whisper import BatchedInferencePipeline, WhisperModel
        model = WhisperModel(model_dir(name), device=where, compute_type=compute_type,
                             cpu_threads=models.cpu_threads() if where == "cpu" else 0)
        warmup = np.random.default_rng(0).standard_normal(RATE).astype(np.float32) * 0.01
        list(model.transcribe(warmup, language="en", beam_size=1, max_new_tokens=8, without_timestamps=True)[0])
        self.model, self.batched, self.kind = model, BatchedInferencePipeline(model), "whisper"
        self.name, self.on_cpu = name, where == "cpu"
        self.desc = f"{name} on {platform if where == 'cuda' else where}/{compute_type}"

    def _load_cpp(self, name: str, gpu: bool) -> None:
        import cppmodels
        path = Path(model_dir(name)) / models.source(name)[2]
        engine = cppmodels.Engine(path, gpu=gpu, threads=models.cpu_threads())
        try:
            engine.run(np.random.default_rng(0).standard_normal(RATE).astype(np.float32) * 0.01, "en")
        except Exception:
            engine.close()
            raise
        self.engine, self.kind = engine, "parakeet" if engine.detects else "canary"
        self.name, self.on_cpu = name, not gpu
        self.desc = f"{name} on {engine.where}"

    def uses_detector(self) -> bool:
        """Is the language detector (VoxLingua107) deciding the language? For Canary always (it can't
        tell); for Whisper when chosen in the menu (cfg.language_detector, the default)."""
        return self.kind == "canary" or getattr(self.cfg, "language_detector", "voxlingua") == "voxlingua"

    def _detector(self):
        """The language detector, loaded on first use (on the processor; None if it isn't downloaded or
        can't load: then Whisper's own detection, where there is one)."""
        if self.detector is None and not self.detector_failed:
            if not models.installed(MODELS_DIR, models.DETECTOR):
                return None  # (ModelSwitch downloads it)
            try:
                import cppmodels
                path = Path(model_dir(models.DETECTOR)) / models.source(models.DETECTOR)[2]
                self.detector = cppmodels.LanguageDetector(path, threads=min(2, models.cpu_threads()))
                log.info("language detector ready")
            except Exception as e:
                log.warning("the language detector could not be loaded: %s", e)
                self.detector_failed = True
        return self.detector

    def _detector_shares(self, speech: np.ndarray, allowed=AUTO_LANGUAGES) -> dict[str, float] | None:
        detector = self._detector()
        if detector is None:
            return None
        try:
            return detector.shares(speech, allowed)
        except Exception as e:
            log.warning("language detection failed: %s", e)
            return None

    # Whisper leaves out whole sentences when one window holds a lot of speech, in Slovak: FLEURS sentences
    # joined into dictations of 34-57 s, 3 of 20 lost one or two (tests/bench_long.py), which pieces cut at
    # the longest pauses and decoded in one batch bring back. But real pauses for thought are as long as
    # those between sentences (0.5-2.3 s), so pieces also break sentences where nothing was lost: "Spraviš
    # mi... Hru", "a single click. Should", in 8 of the user's 9 dictations over 20 s. So the whole pass
    # stays, unless a Slovak one with more than PIECE_LIMIT s of speech wrote under LOST_RATE characters
    # (without spaces) per second of it and pieces write at least PIECE_GAIN as many words. Pieces found
    # 1.32-1.49x the words where sentences were lost, at most 1.07x elsewhere; the user's never above 1.00x.
    # Not on a processor, where each piece costs an encoder pass of its own.
    PIECE_LIMIT = 20.0
    LOST_RATE = 9.5
    PIECE_GAIN = 1.15

    # Parakeet and Canary keep their accuracy for about 30 s in one pass; longer audio is cut at its longest
    # pauses into pieces of at most that (as Handy does: a clip of 40 s or less stays whole).
    CPP_WHOLE = 40.0
    CPP_PIECE = 30.0

    def translation(self, language: str | None) -> str | None:
        """The language to translate into (the menu's Translate, cfg.translate), if this model can and the
        dictation isn't in it already."""
        target = getattr(self.cfg, "translate", "off")
        return target if target != "off" and target != language and target in self.can_translate else None

    def run(self, audio: np.ndarray, language: str, *, words=False, prompt=None, beam_size=None,
            hotwords=True) -> list:
        """One model pass; returns the segments (with word timings if words=True). Vocabulary
        hints are left out for very short audio, where whisper tends to just echo them, and in
        languages not in the setting vocabulary_languages. Parakeet gets the vocabulary always (it is
        phrase boosting there, which can't make words up); it ignores the language and the prompt."""
        audio = lifted(audio)
        if self.engine is not None:
            return self._run_cpp(audio, language)
        hotwords = hotwords and (language is None or language in self.cfg.vocabulary_languages)
        beam_size = beam_size or (self.cfg.cpu_beam_size if self.on_cpu else self.cfg.beam_size)
        batched = len(audio) > 30 * RATE and not words
        fn = self.batched.transcribe if batched else self.model.transcribe
        opts = dict(language=language, beam_size=beam_size, vad_filter=True,
                    condition_on_previous_text=False, without_timestamps=not words, word_timestamps=words,
                    hotwords=self.hotwords if hotwords else None, initial_prompt=prompt)
        if self.translation(language) == "en":
            opts["task"] = "translate"
        if batched:
            opts["batch_size"] = 8
        accepted = inspect.signature(fn).parameters
        segments, _info = fn(audio, **{k: v for k, v in opts.items() if k in accepted})
        segments = list(segments)
        if (language != "en" and not words and not self.on_cpu and not self.cfg.classic_transcription
                and len(audio) > self.PIECE_LIMIT * RATE and "task" not in opts):
            return self._recover_lost(audio, language, prompt, beam_size, hotwords, segments)
        return segments

    def _run_cpp(self, audio: np.ndarray, language: str | None) -> list:
        vocabulary = self.cfg.vocabulary or None
        target = self.translation(language)
        if len(audio) <= self.CPP_WHOLE * RATE:
            return self.engine.run(audio, language, vocabulary, target)
        segments = []
        for start, end in split_speech(audio, self.CPP_PIECE):
            segments += self.engine.run(audio[start:end], language, vocabulary, target, offset=start / RATE)
        return segments

    def _recover_lost(self, audio: np.ndarray, language: str, prompt, beam_size: int, hotwords: bool,
                      segments: list) -> list:
        """The whole pass's segments, or those of a pass in pieces if the whole one seems to have left
        out sentences and the pieces do bring back words (see PIECE_LIMIT)."""
        speech = speech_total(audio)
        written = sum(len("".join(seg.text.split())) for seg in segments)
        if speech <= self.PIECE_LIMIT or written >= self.LOST_RATE * speech:
            return segments
        pieces = self._run_pieces(audio, language, prompt, beam_size, hotwords)
        if pieces is None:
            return segments
        words_in = lambda found: sum(len(seg.text.split()) for seg in found)  # noqa: E731
        better = words_in(pieces) >= self.PIECE_GAIN * words_in(segments)
        log.info("long pass of %.1f s of speech, %.1f characters per second: %d words in one pass, %d in pieces: %s",
                 speech, written / speech, words_in(segments), words_in(pieces), "pieces" if better else "one pass")
        return pieces if better else segments

    def _run_pieces(self, audio: np.ndarray, language: str, prompt, beam_size: int, hotwords: bool) -> list | None:
        """A pass over more than PIECE_LIMIT s of speech (None: there is less): the recording cut at
        its longest pauses (split_speech), each piece's speech as a pass with vad_filter hears it
        (silences of 2 s and more taken out), the pieces decoded as one batch, the segments' times put
        back on the recording's. (Cut after taking the silences out, a cut can't tell a long pause from
        a short one: Slovak 8.7 % instead of 6.1 % for 4 sentences.)"""
        from faster_whisper.vad import SpeechTimestampsMap, VadOptions, get_speech_timestamps
        stamps = get_speech_timestamps(audio, VadOptions())
        if sum(stamp["end"] - stamp["start"] for stamp in stamps) <= self.PIECE_LIMIT * RATE:
            return None
        chunks, clips, maps, at = [], [], [], 0
        for start, end in split_speech(audio, self.PIECE_LIMIT):
            kept = [{"start": max(stamp["start"], start), "end": min(stamp["end"], end)} for stamp in stamps
                    if stamp["end"] > start and stamp["start"] < end]
            if not kept:
                continue
            chunks += [audio[k["start"]:k["end"]] for k in kept]
            length = sum(k["end"] - k["start"] for k in kept)
            clips.append({"start": at / RATE, "end": (at + length) / RATE})
            maps.append(SpeechTimestampsMap(kept, RATE))
            at += length
        segments, _info = self.batched.transcribe(
            np.concatenate(chunks), language=language, beam_size=beam_size, vad_filter=False, clip_timestamps=clips,
            condition_on_previous_text=False, without_timestamps=True, initial_prompt=prompt,
            hotwords=self.hotwords if hotwords else None, batch_size=8)
        out = []
        for seg in segments:
            i = max(k for k, clip in enumerate(clips) if clip["start"] <= seg.start + 1e-3 or k == 0)
            offset = clips[i]["start"]
            out.append(SimpleNamespace(**{**vars(seg), "start": maps[i].get_original_time(seg.start - offset),
                                          "end": maps[i].get_original_time(seg.end - offset, is_end=True)}))
        return out

    # Log-probability (of a segment's whole text) by which the written word may beat its sound-alike, which
    # still wins: on the user's voice "Korea" said led by 3.6 to 10.5, "Krea" said (written Korea) by 2.3 to 2.6.
    ALIKE_MARGIN = 3.0

    def prefer_alikes(self, audio: np.ndarray, segments: list) -> list:
        """The settings' sound-alikes (`sound_alikes`, e.g. "Korea" = "Krea"): Whisper writes the common
        word for a rare one that sounds close, even with the rare one in the vocabulary. Where a
        segment has the written word, its text is scored against its audio with each word (forced
        alignment, the vocabulary as the prompt, in the language the sentence looks like: an English
        sentence in a Slovak pass scored as Slovak kept a spoken Krea as Korea), and the sound-alike is
        typed unless the written word is more probable by ALIKE_MARGIN. Segments with a change come
        back as copies."""
        table = {k.lower(): v for k, v in (getattr(self.cfg, "sound_alikes", None) or {}).items()
                 if isinstance(v, str) and k.strip() and v.strip()}
        if not table or self.model is None or self.engine is not None:  # (Parakeet, Canary: can't score a text)
            return segments
        pattern = re.compile(r"(?<![\w])(?:" + "|".join(re.escape(k) for k in sorted(table, key=len, reverse=True))
                             + r")(?![\w])", re.IGNORECASE)
        out = []
        for seg in segments:
            start, end = max(0, int((seg.start - 0.2) * RATE)), min(len(audio), int((seg.end + 0.2) * RATE))
            if not pattern.search(seg.text) or not 0 < end - start <= 30 * RATE:
                out.append(seg)
                continue
            try:
                score = self._scorer(audio[start:end])
                text, at = seg.text, 0
                while match := pattern.search(text, at):
                    written = match.group()
                    alike = _styled_like(table[written.lower()], written)
                    other = text[:match.start()] + alike + text[match.end():]
                    begin = max(text.rfind(mark, 0, match.start()) for mark in ".!?…") + 1
                    ends = [i for i in (text.find(mark, match.end()) for mark in ".!?…") if i >= 0]
                    said = "sk" if looks_slovak(text[begin:min(ends, default=len(text))]) else "en"
                    kept, tried = score(text, said), score(other, said)
                    switch = tried >= kept - self.ALIKE_MARGIN
                    log.info("sound-alike: %s, not %s (%.1f against %.1f)", *((alike, written, tried, kept) if switch
                             else (written, alike, kept, tried)))
                    text, at = (other, match.start() + len(alike)) if switch else (text, match.end())
            except Exception as e:
                log.warning("the sound-alike check failed: %s", e)
                out.append(seg)
                continue
            out.append(seg if text == seg.text else SimpleNamespace(**{**vars(seg), "text": text}))
        return out

    def _scorer(self, piece: np.ndarray):
        """A function giving a text's log-probability in a language for this audio (≤ 30 s): the
        model's probability of each of its tokens, read by forced alignment, after the vocabulary
        prompt as in a pass. (The audio is encoded once.)"""
        from faster_whisper.audio import pad_or_trim
        from faster_whisper.tokenizer import Tokenizer
        model = self.model
        features = model.feature_extractor(lifted(piece))
        frames = min(features.shape[-1], 3000)
        encoded = model.encode(pad_or_trim(features, 3000))

        @functools.lru_cache(maxsize=None)
        def prompt(language: str) -> tuple:
            tokenizer = Tokenizer(model.hf_tokenizer, model.model.is_multilingual, task="transcribe", language=language)
            start = list(tokenizer.sot_sequence)
            if self.hotwords:
                start = [tokenizer.sot_prev] + tokenizer.encode(" " + self.hotwords.strip()) + start
            return tokenizer, start

        def score(text: str, language: str) -> float:
            tokenizer, start = prompt(language)
            ids = tokenizer.encode(" " + text.strip())
            probabilities = model.model.align(encoded, start, [ids], frames)[0].text_token_probs
            return sum(math.log(max(p, 1e-12)) for p in probabilities[:len(ids)])
        return score

    def detect(self, audio: np.ndarray, allowed=AUTO_LANGUAGES) -> tuple[str, float]:
        """The most likely of the allowed languages (whisper alone might say Czech or Polish) and
        its share of their combined probability. The language detector hears the recording's speech
        (silence cut out, at most 30 s of it, as Handy does); on FLEURS it told English from Slovak
        45/45 from 2 s of speech, 43/45 at 1.5 s, in 20-40 ms on a processor."""
        if self.uses_detector():
            shares = self._detector_shares(speech_only(audio), allowed)
            if shares:
                best = max(allowed, key=lambda lang: shares.get(lang, 0.0))
                return best, shares.get(best, 0.0)
        if self.model is None:  # (Canary with the detector missing, or too little speech for it)
            return allowed[0], 0.0
        try:
            probs = dict(self.model.detect_language(audio, vad_filter=True)[2])
        except Exception as e:
            log.debug("language detection failed: %s", e)
            return allowed[0], 0.0
        best = max(allowed, key=lambda lang: probs.get(lang, 0.0))
        return best, probs.get(best, 0.0) / (sum(probs.get(lang, 0.0) for lang in allowed) or 1.0)

    # Language detection runs the encoder on 30 s of audio, the speech padded with silence: a third of
    # a pass. Padded to 10 s instead it is 4x cheaper and as accurate from 1.5 s of speech on (FLEURS;
    # 5 s, or the piece alone, took most Slovak for English). One piece is at most 8 s of speech.
    PIECE_FRAMES = 1000  # 10 s of features
    DETECTIONS = (12, 3)  # stretches whose language is detected in one recording: graphics card, processor

    def shares(self, piece: np.ndarray, frames: int = PIECE_FRAMES, allowed=AUTO_LANGUAGES) -> dict[str, float] | None:
        """The allowed languages' shares of their combined probability for a piece of speech, padded to
        `frames` (None: this model can't tell, e.g. an English-only one). With the language detector:
        its shares for the piece itself (None under half a second of it)."""
        from faster_whisper.audio import pad_or_trim
        if self.uses_detector():
            shares = self._detector_shares(piece, allowed)
            if shares or self.model is None:
                return shares
        try:
            features = self.model.feature_extractor(piece[: 8 * RATE] if frames < 3000 else piece)
            encoded = self.model.encode(pad_or_trim(features, frames))
            probs = {token[2:-2]: p for token, p in self.model.model.detect_language(encoded)[0]}
        except Exception as e:
            log.debug("language detection failed: %s", e)
            return None
        total = sum(probs.get(lang, 0.0) for lang in allowed) or 1.0
        return {lang: probs.get(lang, 0.0) / total for lang in allowed}

    def language_parts(self, audio: np.ndarray, known: list | None = None) -> list[tuple[int, int, str]]:
        """The recording's parts in one language each, as the language detection hears them:
        [(first sample, end, "en" or "sk")], covering it all (one part: no switch). Every stretch of
        speech between pauses gets a detection (on a processor only the first, the last and the
        longest), weighed by decide_languages(). Empty if there is no speech. known: stretches checked
        while recording, [(first sample, end, shares)], used where a stretch is the same (within
        0.15 s). (A part in another language than most of the recording is confirmed by decoding it:
        Worker._better_language.)"""
        regions = speech_regions(audio)
        if not regions:
            return []
        seconds = [(end - start) / RATE for start, end in regions]
        candidates = [i for i, length in enumerate(seconds) if length >= 0.5]
        budget = self.DETECTIONS[1 if self.on_cpu else 0]
        if len(candidates) > budget:  # the first, the last and the longest ones
            keep = {candidates[0], candidates[-1], *sorted(candidates, key=lambda i: -seconds[i])[:budget - 2]}
            candidates = [i for i in candidates if i in keep]
        evidence = [0.0] * len(regions)
        near = 0.15 * RATE
        for i in candidates:
            start, end = regions[i]
            shares = next((shares for k_start, k_end, shares in known or () if abs(k_start - start) <= near
                           and abs(k_end - end) <= near), None) or self.shares(audio[start:end])
            evidence[i] = language_evidence(seconds[i], shares)
        return language_runs(regions, decide_languages(evidence), len(audio))


_FILLERS = {"en": r"(?:u+h+m*|u+m+|e+r+m+)",  # um, umm, uh, uhh, uhm, erm (not "uh-oh", "umbrella")
            "sk": r"(?:e+h*m+|e{3,}|h+m+)"}  # ehm, eee, hmm


@functools.lru_cache(maxsize=None)
def _filler_regexes(language: str):
    word = _FILLERS.get(language, _FILLERS["en"])
    f = word + r"(?![\w'’-])"
    return (re.compile(rf"(^|[.!?…]\s+)(?:{f},?\s*)+", re.IGNORECASE),  # "Um, uh, so" at a sentence start
            re.compile(rf",\s+{f},(?=\s)", re.IGNORECASE),  # "I, um, think"
            re.compile(rf"\s*(?<![\w'’-]){f},?", re.IGNORECASE),  # "I think um maybe"
            re.compile(rf"{word}[,.!?…]*", re.IGNORECASE))  # a whole word (live typing)


def _drop_fillers(text: str, language: str = "en") -> str:
    start, middle, anywhere, _ = _filler_regexes(language)
    cleaned = start.sub(lambda m: m.group(1) + "\0", text)  # \0 marks "capitalize next"
    cleaned = anywhere.sub("", middle.sub("", cleaned))
    cleaned = re.sub(r"\0\s*(\w)", lambda m: m.group(1).upper(), cleaned).replace("\0", "")
    if cleaned == text:
        return text
    cleaned = re.sub(r"\s+([,.!?…;:])", r"\1", cleaned)  # no space before punctuation
    cleaned = re.sub(r",(?=[.!?…])", "", cleaned)  # ",." -> "."
    cleaned = re.sub(r"^[\s,.;:]+", "", cleaned)
    return " ".join(cleaned.split())


def lifted(audio: np.ndarray) -> np.ndarray:
    """Quiet input lifted (peak below 0.3: up to 0.9, at most 10x), as every model pass hears it."""
    peak = float(np.abs(audio).max()) if audio.size else 0.0
    return audio * min(0.9 / peak, 10.0) if 1e-4 <= peak < 0.3 else audio


def _styled_like(word: str, model: str) -> str:
    """word with the capitals of model (all capitals: KREA for KOREA; a capital first letter)."""
    core = re.sub(r"[^\w]", "", model)
    if len(core) > 1 and core.isupper():
        return word.upper()
    return word[:1].upper() + word[1:] if core[:1].isupper() else word


SLOVAK_LETTERS = frozenset("áäčďéíĺľňóôŕšťúýž")


def looks_slovak(text: str) -> bool:
    """Has letters English never writes (a Slovak sentence nearly always has one)."""
    return not SLOVAK_LETTERS.isdisjoint(text.lower())


@functools.lru_cache(maxsize=8)
def _spelling_rules(table: str, language: str | None) -> list:
    """The fixes for every language and for this one (from the settings, as JSON so it can be
    cached), longest first: [(pattern, replacement)]."""
    replacements = json.loads(table)
    fixes = {k: v for k, v in replacements.items() if isinstance(v, str)}
    if language and isinstance(replacements.get(language), dict):
        fixes.update({k: v for k, v in replacements[language].items() if isinstance(v, str)})
    rules = []
    for wrong in sorted(fixes, key=len, reverse=True):
        words = [re.escape(w) for w in wrong.split()]
        if words:  # (a space also matches a hyphen, or nothing: "Cashew-OS", "cashewOS")
            rules.append((re.compile(r"(?<![\w])" + r"[\s-]*".join(words) + r"(?![\w])", re.IGNORECASE), fixes[wrong]))
    return rules


def fix_spelling(text: str, cfg, language: str = "en", starts_sentence: bool = True, context: str = "") -> str:
    """The settings' spelling fixes (`replacements`): whole words, any capitals; a fix that starts a
    sentence starts with a capital. Unlike the vocabulary, which Whisper may hear in similar words
    (CachyOS for "kešu"), these change only what was written. The fixes for one language apply to
    the sentences that look like it (Slovak letters or none), whatever language the pass was in: a
    short Slovak sentence can sit in a part taken for English. context: the unfinished sentence
    before `text` (live typing)."""
    table = getattr(cfg, "replacements", None)
    if not table or not text:
        return text
    table = json.dumps(table, sort_keys=True)
    out = []
    for k, sentence in enumerate(re.split(r"(?<=[.!?…])(?=\s)", text)):
        judged = (context if k == 0 else "") + sentence
        sentence_language = "sk" if looks_slovak(judged) else "en" if re.search(r"[^\W\d_]", judged) else language
        starts = starts_sentence if k == 0 else True

        def fix(match, right):
            if match.group()[:1].isupper() and (not sentence[:match.start()].strip() and starts):
                return right[:1].upper() + right[1:]
            return right
        for pattern, right in _spelling_rules(table, sentence_language):
            sentence = pattern.sub(lambda m: fix(m, right), sentence)
        out.append(sentence)
    return "".join(out)


def clean_text(text: str, cfg, language: str = "en") -> str:
    """One tidy line: no control characters (no Enter or ESC reaches a terminal), the settings'
    spelling fixes, no um/uh."""
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    text = fix_spelling(text, cfg, language)
    if cfg.remove_fillers:
        text = _drop_fillers(text, language)
    if text and cfg.trailing_space:
        text += " "
    return text


class LiveText:
    """The text typed live for one dictation, built word by word: one line, no fillers."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.typed = ""
        self.capitalize = False

    def add(self, words, language: str, final=False) -> str:
        filler = _filler_regexes(language)[3]
        piece = ""
        for _start, _end, word in words:
            word = "".join(ch for ch in word if ch.isprintable()).strip()
            if not word:
                continue
            so_far = (self.typed + piece).rstrip()
            if self.cfg.remove_fillers and filler.fullmatch(word):
                self.capitalize = self.capitalize or not so_far or so_far[-1] in ".!?…"
                continue
            if self.capitalize or not so_far or so_far[-1] in ".!?…":  # sentence start
                word, self.capitalize = word[0].upper() + word[1:], False
            piece += (" " if so_far else "") + word
        if piece:  # (a fix can't reach over two pieces typed apart)
            before = self.typed.rstrip()
            starts = not before or before[-1] in ".!?…"
            unfinished = "" if starts else re.split(r"[.!?…]\s", before)[-1]
            piece = fix_spelling(piece, self.cfg, language, starts_sentence=starts, context=unfinished)
        if final and self.cfg.trailing_space and (self.typed + piece):
            piece += " "
        self.typed += piece
        return piece


def split_chunks(text: str, limit: int) -> list[str]:
    """Split at sentence ends so each paste stays below Claude Code's 800-character collapse."""
    if limit <= 0 or len(text) <= limit:
        return [text]
    chunks, current = [], ""
    for sentence in re.findall(r"[^.!?…]*[.!?…]+\s*|[^.!?…]+\s*$", text):
        while len(sentence) > limit:  # one huge sentence: cut after a space
            cut = sentence.rfind(" ", 0, limit) + 1 or limit
            if current:
                chunks.append(current)
                current = ""
            chunks.append(sentence[:cut])
            sentence = sentence[cut:]
        if len(current) + len(sentence) > limit:
            chunks.append(current)
            current = ""
        current += sentence
    chunks.append(current)
    return [c for c in chunks if c]


def speech_seconds(audio: np.ndarray) -> float:
    """How long ago speech started in this audio (Silero VAD)."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    stamps = get_speech_timestamps(audio, VadOptions())
    return (len(audio) - stamps[0]["start"]) / RATE if stamps else 0.0


def speech_total(audio: np.ndarray) -> float:
    """Seconds of actual speech in this audio (Silero VAD, without its 0.4 s of padding)."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    return sum(s["end"] - s["start"] for s in get_speech_timestamps(audio, VadOptions(speech_pad_ms=0))) / RATE


def speech_only(audio: np.ndarray, limit: float = 30.0) -> np.ndarray:
    """The recording's speech joined, without its pauses, at most `limit` seconds of it (Silero VAD, as
    padded for a pass): what the language detector hears, so a window of N seconds is N seconds of speech."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    stamps = get_speech_timestamps(audio, VadOptions())
    if not stamps:
        return audio[: int(limit * RATE)]
    return np.concatenate([audio[s["start"]:s["end"]] for s in stamps])[: int(limit * RATE)]


def render_words(cfg, words, language: str, final=False) -> str:
    """The whole text for these words, as live typing types it (one line, no fillers)."""
    return LiveText(cfg).add(words, language, final)


def silence_seconds(audio: np.ndarray) -> float:
    """How long the speaker has been quiet at the end of this audio (Silero VAD, which ends speech
    only after 2 s of silence and pads it by 0.4 s, so this jumps from 0 to 1.6 s)."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    stamps = get_speech_timestamps(audio, VadOptions())
    return (len(audio) - stamps[-1]["end"]) / RATE if stamps else len(audio) / RATE


# --- dictations that switch language (auto mode) -------------------------------------------------
# Whisper transcribes a recording in one language and translates speech in any other, so auto mode
# finds the language of each stretch of speech between pauses and transcribes each part in its own
# (tests/bench_mixed.py: FLEURS sentences joined with pauses).
PART_PAUSE = 0.3  # seconds: a pause this long can separate two languages (0.2 s split inside sentences)
SWITCH_COST = 0.75  # evidence (log-odds) a change of language needs beyond the stretches around it


def speech_regions(audio: np.ndarray, pause: float = PART_PAUSE) -> list[tuple[int, int]]:
    """The stretches of speech (sample offsets) between pauses of at least `pause` seconds (Silero VAD,
    unpadded)."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    stamps = get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=int(pause * 1000), speech_pad_ms=0))
    return [(stamp["start"], stamp["end"]) for stamp in stamps]


def split_speech(audio: np.ndarray, limit: float) -> list[tuple[int, int]]:
    """Where to cut a recording into pieces of at most `limit` seconds of it, for
    Transcriber._run_pieces: at its longest pauses (speech_regions), each piece reaching into half of
    the pause on either side, all of it covered: [(first sample, end)]. A stretch longer than a
    window (30 s) without a pause is cut into equal parts."""
    def cut(group):
        if group[-1][1] - group[0][0] <= limit * RATE or len(group) == 1:
            return [(group[0][0], group[-1][1])]
        _pause, i = max((group[k + 1][0] - group[k][1], k) for k in range(len(group) - 1))
        return cut(group[:i + 1]) + cut(group[i + 1:])
    pieces = cut(speech_regions(audio) or [(0, len(audio))])
    bounds = [0] + [(end + start) // 2 for (_, end), (start, _) in zip(pieces, pieces[1:])] + [len(audio)]
    out = []
    for start, end in zip(bounds, bounds[1:]):
        parts = math.ceil((end - start) / (30 * RATE))
        edges = [start + (end - start) * k // parts for k in range(parts + 1)]
        out += list(zip(edges, edges[1:]))
    return out


def language_evidence(seconds: float, shares: dict[str, float] | None) -> float:
    """How strongly a stretch of speech says Slovak (positive) or English (negative): the log-odds of
    the language detection, clipped and weighted by the stretch's length. Whisper takes short Slovak
    for English (a fifth of 1 s pieces, often confidently) but not short English for Slovak, so an
    English verdict on less than 2 s of speech counts for little."""
    if not shares:
        return 0.0
    odds = math.log(max(shares.get("sk", 0.0), 1e-6) / max(shares.get("en", 0.0), 1e-6))
    odds = max(-5.0, min(5.0, odds))
    if odds > 0:
        return odds * min(1.0, seconds / 2.0)
    return odds * min(1.0, seconds / 3.0) * (0.4 if seconds < 2.0 else 1.0)


def decide_languages(evidence: list[float], switch: float = SWITCH_COST) -> list[str]:
    """The language of each stretch: the sequence that agrees best with the evidence when each change
    of language costs `switch` (Viterbi over English and Slovak), so a single weak stretch doesn't
    switch, and a language returns after a stretch in the other one only on strong evidence."""
    if not evidence:
        return []
    best, back = [-evidence[0] / 2, evidence[0] / 2], []  # (English, Slovak)
    for e in evidence[1:]:
        row, came = [], []
        for state, sign in ((0, -1), (1, 1)):
            stay, move = best[state], best[1 - state] - switch
            row.append(max(stay, move) + sign * e / 2)
            came.append(state if stay >= move else 1 - state)
        best, back = row, back + [came]
    state = 0 if best[0] >= best[1] else 1
    states = [state]
    for came in reversed(back):
        state = came[state]
        states.append(state)
    return ["sk" if state else "en" for state in reversed(states)]


def language_runs(regions: list[tuple[int, int]], labels: list[str], length: int) -> list[tuple[int, int, str]]:
    """Stretches in the same language joined into parts that cover the whole recording, each ending
    in the middle of the pause before the next part: [(first sample, end, language)]."""
    runs: list[list] = []
    for (start, end), language in zip(regions, labels):
        if runs and runs[-1][2] == language:
            runs[-1][1] = end
            continue
        if runs:
            start = runs[-1][1] = (runs[-1][1] + start) // 2
        runs.append([0 if not runs else start, end, language])
    if runs:
        runs[-1][1] = length
    return [tuple(run) for run in runs]


def unsure_english(segments, below: float) -> bool:
    """Is this English pass unsure of itself (log-probability per token under `below`), or did it write
    letters English doesn't have (Slovak heard as English comes out Polish: "Czemu się inaczej")?"""
    if not any(seg.text.strip() for seg in segments):
        return False
    text = " ".join(seg.text for seg in segments)
    return confidence(segments) < below or any(ch.isalpha() and not ch.isascii() for ch in text)


def confidence(segments) -> float:
    """How sure a pass was of its text: the average log-probability per token (-inf: no text)."""
    tokens = sum(len(seg.tokens or ()) for seg in segments)
    if not tokens:
        return float("-inf")
    return sum(seg.avg_logprob * len(seg.tokens or ()) for seg in segments) / tokens


def keep_recording(cfg, audio: np.ndarray, label: str, folder: Path | None = None) -> None:
    """Save a dictation's audio when the settings ask for it (keep_recordings = N: the last N are kept,
    older ones deleted), in a folder only this user can read: real recordings to test changes on."""
    keep = getattr(cfg, "keep_recordings", 0)
    if keep <= 0 or audio is None or not audio.size:
        return
    folder = folder or RECORDINGS_DIR
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / f"{time.strftime('%Y-%m-%d_%H-%M-%S')}_{label}.wav"
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes((np.clip(audio, -1.0, 1.0) * 32767).astype("<i2").tobytes())
    for old in sorted(folder.glob("*.wav"))[:-keep]:
        old.unlink(missing_ok=True)


def describe_parts(parts: list[tuple[int, int, str]]) -> str:
    """For the log: "sk 0.0-7.9 s, en 7.9-15.2 s"."""
    return ", ".join(f"{language} {start / RATE:.1f}-{end / RATE:.1f} s" for start, end, language in parts)


def _norm(word: str) -> str:
    return re.sub(r"[^\w]", "", word.lower())


class Streamer:
    """Decides which words of a growing recording are settled enough to type (LocalAgreement).

    Each pass re-transcribes the current window: the audio since the last committed sentence, so
    whisper hears the whole sentence it is working on. A word is committed once two consecutive
    passes agree on it and on the word after it, so its punctuation is settled too; the last word
    of a sentence is also committed once the speaker pauses after it. Committed text that has
    left the window is fed back as the prompt, for continuity.
    """
    TRIM_AFTER = 15.0  # once the window is this long, drop it up to the last committed sentence
    FORCE_AFTER = 10.0  # nothing settled for this long: commit everything but the last 3 s
    PAUSE = 0.8  # silence after a sentence's last word that settles it without a next word

    def __init__(self):
        self.committed: list[tuple[float, float, str]] = []
        self.pending: list[tuple[float, float, str]] = []
        self.window_start = 0.0
        self.prompt_from = 0.0  # where the language part began: earlier words (another language) are no prompt

    @property
    def commit_time(self) -> float:
        return self.committed[-1][1] if self.committed else 0.0

    def prompt(self) -> str | None:
        return "".join(w[2] for w in self.committed
                       if self.prompt_from <= w[0] and w[1] <= self.window_start).strip()[-200:] or None

    def restart_at(self, at: float) -> None:
        """Another language from `at` seconds on: the words from there on go (none of them was typed),
        and the window and the prompt start there."""
        self.committed = [w for w in self.committed if w[0] < at]
        self.pending = []
        self.window_start = self.prompt_from = at

    @property
    def preview(self) -> str:
        return "".join(w[2] for w in self.committed + self.pending).strip()

    def words_after_commit(self, segments, offset: float) -> list[tuple[float, float, str]]:
        words = [(offset + w.start, offset + w.end, w.word) for s in segments for w in (s.words or [])]
        words = [w for w in words if w[0] > self.commit_time - 0.1]
        if words and self.committed and abs(words[0][0] - self.commit_time) < 1.0:
            tail = [_norm(w[2]) for w in self.committed[-5:]]
            for k in range(min(len(tail), len(words)), 0, -1):  # words heard again at the boundary
                if tail[-k:] == [_norm(w[2]) for w in words[:k]]:
                    return words[k:]
        return words

    def step(self, words, audio_seconds: float) -> list[tuple[float, float, str]]:
        """Feed one pass's words; returns the words that just became settled."""
        agree = 0
        while agree < min(len(words), len(self.pending)) and _norm(words[agree][2]) == _norm(self.pending[agree][2]):
            agree += 1
        n = max(agree - 1, 0)  # the last agreed word waits until the word after it agrees too
        last = words[-1][2].rstrip() if words else ""
        if (agree == len(words) > 0 and audio_seconds - words[-1][1] >= self.PAUSE
                and last.endswith((".", "?", "!")) and not last.endswith("..")):
            n = agree  # ...unless it ends a sentence and the speaker paused ("..." trails off instead)
        if audio_seconds - self.commit_time > self.FORCE_AFTER:
            n = max(n, sum(1 for w in words if w[1] < audio_seconds - 3.0))
        new, self.pending = words[:n], words[n:]
        self.committed += new
        if audio_seconds - self.window_start > self.TRIM_AFTER:
            # Not up to a sentence that nothing follows yet (a pause): whisper invents words on a
            # window of silence.
            settled = self.committed if self.pending else self.committed[:-1]
            ends = [w[1] for w in settled if w[1] > self.window_start and w[2].rstrip().endswith((".", "?", "!", "…"))]
            if ends:
                self.window_start = ends[-1]
            elif audio_seconds - self.window_start > self.TRIM_AFTER + 10 and self.committed:
                self.window_start = max(self.window_start, self.commit_time)  # no sentence end in sight
        return new


@dataclass
class Session:
    """One press of the key: its recording and everything decided while transcribing it."""
    id: int
    rec: Recorder | None
    mode: str  # "en", "sk" or "auto", as chosen when the key went down
    live: bool
    sleep_offset: float
    t_press: float = 0.0
    language: str | None = None  # None until auto-detect has decided
    text: LiveText | None = None
    streamer: Streamer = field(default_factory=Streamer)
    held: list = field(default_factory=list)  # settled words not typed yet (auto mode: language not checked yet)
    verified: float = 0.0  # auto mode, live: the speech up to here (seconds) is in `language`, or was typed
    hold_from: float | None = None  # auto mode, live: a stretch from here on waits for its language check
    parts: list = field(default_factory=list)  # auto mode, live: (seconds, language) where a language began
    settled: bool = False  # auto mode: the first language is decided; from now on, stretch by stretch
    checked: list = field(default_factory=list)  # auto mode: (first sample, end, shares) of stretches checked live
    passed_at: float = 0.0  # seconds of audio at the last live pass
    live_ok: bool = True  # switched off for this session if a live pass fails
    instant: bool = False  # live words are shown at once and corrected with Backspace
    shown: str = ""  # instant mode: what this dictation has put into the app so far
    dropped: bool = False
    audio: np.ndarray | None = None
    t_release: float = 0.0
    key_up_at: float = 0.0  # when the key that started it went up (0: still held)

    @property
    def typed(self) -> bool:
        """Did words already go into the app while the key was held?"""
        return bool(self.shown or (self.text and self.text.typed))


@dataclass
class PasteItem:
    text: str
    session: Session
    final: bool
    delete: int = 0  # instant mode: characters to delete before typing `text`
    full: str | None = None  # instant mode: the whole text of the dictation after this item
    copy_only: bool = False  # the menu's Copy: onto the clipboard, and left there


class Worker(threading.Thread):
    """Runs every model pass: live passes while the key is held, the final pass after release."""
    STEP = 0.4  # seconds of new audio between live passes
    # silence_seconds() above this: the speaker has been quiet for 2 s. Live passes then wait for
    # speech, because whisper invents words ("Thank you.", "Bye.") for windows of silence.
    QUIET = 1.0
    AUTO_TYPE_AFTER = 3.0  # auto mode: seconds of speech before the first live word is typed (safe mode)
    AUTO_SETTLED = 6.0  # auto mode, instant typing: the language is checked again until this much speech
    SHORT = 2.0  # less speech than this: too little to tell Slovak from English
    CHECK_AFTER = 1.5  # auto mode, live: seconds of a stretch of speech after a pause before its language is checked
    SWITCH_MARGIN = 0.1  # log-probability per token by which a part's own language must beat the dictation's
    # An English pass less sure than this (log-probability per token) may be Slovak taken for English: on the
    # user's voice English came out at -0.02 to -0.23 (clips of 1-3 s lower), Slovak in English at -0.34 to -0.78;
    # 2026-11-02, 60 recordings: English -0.07 to -0.28, the three taken for English -0.42 to -0.78.
    ENGLISH_SURE = -0.3
    # In a recording that switches language Slovak was heard already, so an English part is checked unless its
    # pass is very sure: "OK, now how it is. OK. Toto je ovele, ovele lepšie" came out at -0.26 (FLEURS English
    # parts: -0.05 to -0.13).
    PART_ENGLISH_SURE = -0.15

    RECENT = 5  # dictations the menu keeps (in memory only) to copy or type again

    def __init__(self, cfg, transcriber: Transcriber, paster, cues: Cues, topbar):
        super().__init__(name="transcribe", daemon=True)
        self.cfg, self.transcriber, self.paster, self.cues, self.topbar = cfg, transcriber, paster, cues, topbar
        self.cond = threading.Condition()
        self.active: Session | None = None
        self.finished: deque = deque()
        self.busy: tuple[float, float] | None = None  # (since, seconds of audio) while a pass runs
        self.loading: float | None = None  # since when a model has been loading
        self.wanted: tuple | None = None  # (device, gpu model, cpu model) to load next
        self.choice: tuple = ("auto", None, None)  # what was loaded last (or is loading)
        self.last_language: str | None = None  # of the last dictation: short ones in auto mode keep it
        self.pace: float | None = None  # seconds of work per second of audio, for the pop-up's estimate
        self.recent: deque = deque(maxlen=self.RECENT)  # (time.time(), text, model): newest first, never saved
        self.last: SimpleNamespace | None = None  # the last dictation's audio, mode and language: to try other models
        self.jobs: deque = deque()  # other work for this thread: ("retry", model)
        self.used_at = time.monotonic()  # the last dictation or load (see _unload_due)
        self.unloaded = False  # the model was freed after a while without dictating
        self.paste_ids = itertools.count(1_000_000)  # sessions of text typed again from the menu

    def want(self, choice: tuple) -> None:
        """Load this model choice once nothing is being dictated; the latest request wins. All loading
        happens on this thread, between passes, so a pass never meets a half-swapped model."""
        with self.cond:
            self.wanted = choice
            self.unloaded = False
            self.cond.notify()

    def begin(self, session: Session) -> None:
        with self.cond:
            self.active = session
            if self.unloaded:  # freed while idle: loaded again now, while this dictation records
                log.info("loading the speech model again")
                self.wanted, self.unloaded = self.choice, False
            self.cond.notify()

    # --- the menu's last and recent dictations (memory only) ---
    def remember(self, text: str, s: Session) -> None:
        """Keep a dictation's text (and its audio, to try another model on) while the menu's Recent
        dictations is on."""
        if not getattr(self.cfg, "recent_dictations", True) or not text.strip():
            return
        model = getattr(self.transcriber, "name", None)
        self.recent.appendleft((time.time(), text.strip(), model))
        self.last = SimpleNamespace(audio=s.audio, mode=s.mode, language=s.language, model=model)
        self.topbar.update(recent=len(self.recent))

    def forget(self) -> None:
        self.recent.clear()
        self.last = None
        self.topbar.update(recent=0)

    def type_again(self, text: str) -> None:
        """Type a remembered dictation into the focused app (after the menu has closed)."""
        def paste():
            now = time.monotonic()
            session = Session(next(self.paste_ids), None, "en", False, sleep_offset(), t_press=now, t_release=now,
                              language="en")
            self.paster.put(PasteItem(text + (" " if self.cfg.trailing_space else ""), session, final=True))
        threading.Timer(0.5, paste).start()

    def copy(self, text: str) -> None:
        """Put a remembered dictation on the clipboard (and leave it there)."""
        session = Session(next(self.paste_ids), None, "en", False, sleep_offset(), language="en")
        self.paster.put(PasteItem(text, session, final=True, copy_only=True))

    def retry(self, name: str) -> None:
        """Transcribe the last dictation again with another model (menu: Try it with …)."""
        with self.cond:
            if self.last is not None:
                self.jobs.append(("retry", name))
                self.cond.notify()

    def _retry(self, name: str) -> None:
        """The last dictation through `name`, loaded beside the running model for this one pass (on the
        graphics card when its engine can use it, as the menu's Run on says), then freed. Its text goes on
        the clipboard and into the recent dictations, and a notification shows it."""
        last = self.last
        if last is None:
            return
        other = Transcriber(self.cfg)
        self.topbar.busy(+1)
        try:
            other.load(self.choice[0], name, name)
            if other.name != name:
                raise RuntimeError(t("the model could not be loaded"))
            started = time.monotonic()
            self.busy = (started, len(last.audio) / RATE)
            language = (None if other.writes_language else last.mode if last.mode != "auto"
                        else other.detect(last.audio)[0])
            text = " ".join(seg.text.strip() for seg in other.run(last.audio, language))
            language = language or self.written_in([text])
            text = clean_text(text, self.cfg, other.translation(language) or language).strip()
            log.info("tried the last dictation with %s: %d chars in %.2f s", other.desc, len(text),
                     time.monotonic() - started)
        except Exception as e:
            log.warning("trying the last dictation with %s failed: %s", name, e)
            notify(t("Could not try the {model} model", model=name), str(e))
            return
        finally:
            self.busy = None
            other.unload()
            self.topbar.busy(-1)
        if text:
            self.recent.appendleft((time.time(), text, name))
            self.topbar.update(recent=len(self.recent))
            self.copy(text)
        notify(t("{model} heard this (it is on the clipboard):", model=name) if text else
               t("{model} heard nothing.", model=name), text[:300])

    # --- freeing the model's memory while dictation isn't used ---
    def _unload_due(self) -> bool:
        minutes = getattr(self.cfg, "unload_after_minutes", 0)
        return (minutes > 0 and not self.unloaded and self.transcriber.ready.is_set() and self.active is None
                and not self.finished and not self.jobs and self.wanted is None
                and time.monotonic() - self.used_at > minutes * 60)

    def _unload(self) -> None:
        with self.cond:  # (from here on a key press asks for the model again: begin())
            if not self._unload_due():
                return
            self.unloaded = True
        log.info("no dictation for %d minutes: the speech model's memory is freed", self.cfg.unload_after_minutes)
        self.transcriber.unload()
        self.topbar.update(model=None, unloaded=True)

    def end(self, session: Session, audio: np.ndarray, t_release: float) -> None:
        session.audio, session.t_release = audio, t_release
        self.topbar.busy(+1)
        with self.cond:
            if self.active is session:
                self.active = None
            self.finished.append(session)
            self.cond.notify()

    def drop(self, session: Session) -> None:
        with self.cond:
            if self.active is session:
                self.active = None
            session.dropped = True
            typed = session.typed
        if typed:  # live words already went out: let the paster finish the session (clipboard)
            self.paster.put(PasteItem("", session, final=True))

    def run(self):
        while True:
            choice = session = job = None
            final = False
            with self.cond:
                while not (self.finished or self._live_due() or self._load_due() or self.jobs or self._unload_due()):
                    self.cond.wait(0.1)
                if self._load_due():
                    choice, self.wanted = self.wanted, None
                elif self.finished or self._live_due():
                    session, final = (self.finished.popleft(), True) if self.finished else (self.active, False)
                elif self.jobs:
                    job = self.jobs.popleft()
            if choice is not None:
                self._load(choice)
            elif job is not None:
                try:
                    self._retry(job[1])
                except Exception:
                    log.exception("the menu's job failed")
            elif session is None:
                self._unload()
            elif final:
                try:
                    if self.transcriber.ready.is_set():
                        self.busy = (time.monotonic(), len(session.audio) / RATE)
                        self._final(session)
                    else:  # the last load failed; the tray says why
                        log.info("no speech model is loaded; dictation dropped")
                        self.cues.play("error")
                        self.topbar.event("error", t("No speech model is loaded (the tray icon says why)."))
                        if session.typed:  # let the paster restore the clipboard
                            self.paster.put(PasteItem("", session, final=True))
                finally:
                    self.busy = None
                    self.topbar.busy(-1)
            else:
                self.busy = (time.monotonic(), session.rec.seconds())
                try:
                    self._live(session)
                except Exception as e:
                    log.warning("live pass failed: %s", e)
                    session.live_ok = False
                self.busy = None

    def _load_due(self) -> bool:
        """A load waits until nothing is being dictated, unless there is no model at all yet."""
        return self.wanted is not None and (not self.transcriber.ready.is_set()
                                            or (self.active is None and not self.finished))

    def _load(self, choice: tuple) -> None:
        self.choice, self.loading = choice, time.monotonic()
        self.pace = None  # another model, or device
        self.topbar.update(loading=True, unloaded=False)
        try:
            self.transcriber.load(*choice)
            self.topbar.update(loading=False, model_problem=None, model=self.transcriber.desc)
        except Exception as e:
            log.exception("model loading failed")
            problem = t("The speech model could not be loaded: {error}", error=e)
            self.topbar.update(loading=False, model_problem=problem, model=None)
            notify(t("Dictation can't transcribe"), problem)
        finally:
            self.loading = None
            self.used_at = time.monotonic()

    def _live_due(self) -> bool:
        s = self.active
        # On the CPU a preview-only pass (live typing off) would delay the final pass. Canary has no
        # word times to type live with: it transcribes once the key is up.
        return (s is not None and s.live_ok and self.transcriber.ready.is_set() and self.transcriber.types_live
                and (s.live or not self.transcriber.on_cpu)
                and s.rec.seconds() - s.passed_at >= self.STEP)

    @staticmethod
    def written_in(words) -> str:
        """The language of Parakeet's text (it decides none beforehand): Slovak when it has letters English
        never writes. (For the fillers to drop and the spelling fixes to apply.)"""
        return "sk" if looks_slovak(" ".join(w[2] if isinstance(w, tuple) else w for w in words)) else "en"

    def _live(self, s: Session) -> None:
        audio = s.rec.snapshot()
        seconds = len(audio) / RATE
        s.passed_at = seconds
        hold = False
        # Auto mode: the language can still change until a word is typed (instant mode, which takes
        # words back, and the preview without live typing keep checking for the first AUTO_SETTLED
        # seconds of speech). After that each new stretch of speech gets a check of its own. Parakeet
        # decides no language: it writes the one it hears.
        speech = None
        classic = self.cfg.classic_transcription
        auto = s.mode == "auto" and not self.transcriber.writes_language
        if classic and auto and s.language is None:  # (as on 2026-10-04: decided once, never changed)
            heard = speech_seconds(audio)
            if heard < 1.5:
                return
            language, share = self.transcriber.detect(audio)
            if share < 0.9 and heard < 2.5:
                return
            s.language, s.parts, s.settled = language, [(0.0, language)], True
            log.info("detected language: %s (%.0f%% sure after %.1f s of speech)", language, share * 100, heard)
            self.topbar.update(detected=language)
        if auto and not s.settled:
            speech = speech_seconds(audio)
            if s.language and (s.typed or not s.live) and speech >= self.AUTO_SETTLED:
                s.settled, speech = True, None
        if auto and s.live and not s.instant and s.typed:
            s.settled, speech = True, None
        if speech is not None:
            if speech < 1.5:
                return
            language, share = self.transcriber.detect(audio)
            if language != s.language:
                if s.language is None:
                    log.info("detected language: %s (%.0f%% sure after %.1f s of speech)", language, share * 100, speech)
                else:  # start over in the other language (instant mode retypes what it showed)
                    log.info("language: %s after all (%.0f%% sure after %.1f s of speech)", language, share * 100, speech)
                    s.streamer, s.held = Streamer(), []
                s.language = language
                s.parts = [(0.0, language)]
                self.topbar.update(detected=language)
            s.verified = seconds  # (the detection heard all of it)
            if share < 0.9 and speech < 2.5:
                return
            # Real Slovak can look like English for ~2 s. The safe mode can't take typed words back,
            # so it waits; instant mode corrects itself.
            hold = not s.instant and speech < self.AUTO_TYPE_AFTER
        elif auto and s.language and not self.transcriber.on_cpu and not classic:
            self._follow_language(s, audio)
        st = s.streamer
        start = st.window_start
        window = audio[int(start * RATE):]
        if len(window) < RATE or silence_seconds(window[-30 * RATE:]) > self.QUIET:
            return
        segments = self.transcriber.run(window, s.language, words=True, prompt=st.prompt(),
                                        beam_size=None if s.live else 1, hotwords=len(window) >= 2 * RATE)
        new = st.step(st.words_after_commit(segments, start), seconds)
        self.topbar.update(preview=st.preview)
        written = s.language or self.written_in(st.committed + st.pending)
        if s.instant:  # what the top bar shows goes into the app at once, corrected as it changes
            if not hold:
                self._show(s, render_words(self.cfg, st.committed + st.pending, written))
            return
        if s.live:
            s.held += new
        # (words of a stretch whose language isn't checked yet wait)
        ready = s.held if s.hold_from is None else [w for w in s.held if w[0] < s.hold_from]
        if s.live and ready and not hold:
            with self.cond:
                if s.dropped:
                    return
                piece = s.text.add(ready, written)
                s.held = s.held[len(ready):]
                if piece:
                    self.paster.put(PasteItem(piece, s, final=False))

    def _follow_language(self, s: Session, audio: np.ndarray, final: bool = False) -> None:
        """Auto mode while typing live: each stretch of speech that starts after a pause gets its
        language checked once it has CHECK_AFTER s of speech, or has ended. One in the other language
        (if it is also written better in it: _better_language) starts a new part from the middle of
        the pause before it. Until a stretch is checked, s.hold_from keeps its
        words from being typed (safe mode), so none are typed in the wrong language. final: the key
        is up, so every stretch has ended."""
        s.hold_from = None
        origin = max(0, int((s.verified - 1.0) * RATE))  # (from a second before: the pause before a new stretch)
        regions = [(origin + start, origin + end) for start, end in speech_regions(audio[origin:])]
        previous_end = None
        for start, end in regions:
            ended = final or len(audio) - end >= PART_PAUSE * RATE
            if start < s.verified * RATE:  # the stretch checked already, still going on
                s.verified = max(s.verified, (end if ended else len(audio)) / RATE)
                previous_end = end
                continue
            seconds = (end - start) / RATE
            if seconds < self.CHECK_AFTER and not ended:
                s.hold_from = start / RATE
                return
            other = "en" if s.language == "sk" else "sk"
            if seconds >= 0.5:
                shares = self.transcriber.shares(audio[start:end])
                if ended:  # (the final pass needn't check it again)
                    s.checked.append((start, end, shares))
                evidence = language_evidence(seconds, shares)
                says_other = (evidence > SWITCH_COST) if other == "sk" else (evidence < -SWITCH_COST)
                if says_other and self._better_language(audio[start:end], s.language, other)[0] == other:
                    at = ((previous_end if previous_end is not None else start) + start) / 2 / RATE
                    log.info("language: %s from %.1f s on (%.1f s of speech)", other, at, seconds)
                    s.language = other
                    s.parts.append((at, other))
                    s.streamer.restart_at(at)
                    s.held = [w for w in s.held if w[0] < at]
                    self.topbar.update(detected=other)
            s.verified = (end if ended else len(audio)) / RATE
            previous_end = end
            if not ended:
                return

    def _show(self, s: Session, target: str, final: bool = False) -> None:
        """Instant mode: make the app show `target`. Deletes only the end of what this dictation typed
        that differs from it, then types the rest."""
        keep = 0
        for a, b in zip(s.shown, target):
            if a != b:
                break
            keep += 1
        delete, insert = len(s.shown) - keep, target[keep:]
        with self.cond:
            if s.dropped or not (delete or insert or final):
                return
            s.shown = target
            self.paster.put(PasteItem(insert, s, final=final, delete=delete, full=target))

    def _final(self, s: Session) -> None:
        started = time.monotonic()
        typed_live = s.live and s.typed
        instant = typed_live and s.instant
        seconds = len(s.audio) / RATE
        if not typed_live:  # the whole recording: on a processor that can take a while, so the pop-up counts
            self.topbar.update(working={"since": time.time(), "expected": self.pace * seconds if self.pace else None})
        try:
            piece, problem = self._final_instant(s) if instant else self._final_text(s, typed_live)
        except Exception:
            log.exception("transcription failed")
            piece, problem = (s.shown, None) if instant else ("", "transcription error")
        finally:
            self.topbar.update(working=None)
        if not typed_live and not problem and seconds >= 2:
            pace = (time.monotonic() - started) / seconds
            self.pace = pace if self.pace is None else 0.6 * self.pace + 0.4 * pace
        if problem:
            peak = float(np.abs(s.audio).max()) if s.audio.size else 0.0
            log.info("%s in %.1f s of audio (peak %.0f dBFS)", problem, seconds, 20 * np.log10(max(peak, 1e-9)))
            self.cues.play("error")
            self.topbar.event({"muted": "muted", "no speech": "nothing"}.get(problem, "error"), t(problem))
            if problem == "muted":
                log.info("default microphone: %s", microphone())
                notify(t("Microphone is muted"),
                       t("Only silence was recorded. Check the headset's mute switch, and that Dictate may use the "
                         "microphone (System Settings > Privacy & Security).") if MACOS
                       else t("Only silence was recorded. Check the headset's mute switch."))
        else:
            self.last_language = s.language
            log.info("transcribed %.1f s of %s audio in %.2f s (%d chars%s)", seconds, s.language,
                     time.monotonic() - started, len(piece) if instant or not typed_live else len(s.text.typed),
                     ", typed instantly" if instant else ", typed live" if typed_live else "")
            log.debug("text: %r", piece if instant or not typed_live else s.text.typed)
            self.remember(piece if instant or not typed_live else s.text.typed, s)
        self.used_at = time.monotonic()
        if instant:
            self._show(s, piece, final=True)
        elif piece or typed_live:
            self.paster.put(PasteItem(piece, s, final=True))
        try:
            keep_recording(self.cfg, s.audio, f"{s.mode}-{s.language or 'none'}-{seconds:.1f}s")
        except OSError as e:
            log.warning("could not keep the recording: %s", e)

    def _final_instant(self, s: Session) -> tuple[str, None]:
        """Instant mode after release: the whole text, with the end transcribed once more. In auto mode
        the languages of the whole recording's parts may overrule those the live passes used; then all
        of it is retyped."""
        audio = s.audio
        auto = s.mode == "auto" and not self.transcriber.writes_language
        if auto and not self.cfg.classic_transcription and speech_total(audio) >= self.SHORT:
            parts = self.transcriber.language_parts(audio, known=s.checked)
            if any(language != self._live_language(s, (start + end) / 2 / RATE) for start, end, language in parts):
                log.info("languages: %s after all (the whole recording); retyping", describe_parts(parts))
                text, _problem = self._final_parts(s, audio, parts)
                if text:  # (nothing heard after all: what it showed stays)
                    return text, None
            if not self.transcriber.on_cpu:
                self._follow_language(s, audio, final=True)
        st = s.streamer
        window = audio[int(st.window_start * RATE):]
        words = []
        if len(window) >= RATE // 4 and (st.pending or silence_seconds(window[-30 * RATE:]) <= self.QUIET):
            words = st.words_after_commit(self._run(window, s.language, words=True, prompt=st.prompt(),
                                                    hotwords=len(window) >= 2 * RATE), st.window_start)
        if s.language is None:  # Parakeet in auto mode: the text says which language it was
            s.language = self.written_in(st.committed + words)
        return render_words(self.cfg, st.committed + words, s.language, final=True), None

    def _final_text(self, s: Session, typed_live: bool) -> tuple[str, str | None]:
        audio = s.audio
        if not typed_live and (not audio.size or float(np.abs(audio).max()) < 1e-4):
            return "", "muted"
        classic = self.cfg.classic_transcription
        speech = None if classic else speech_total(audio)
        tr = self.transcriber
        auto = s.mode == "auto" and not tr.writes_language  # (Parakeet: the text says which language it was)
        if auto and not typed_live and classic:  # one language for all of it, as on 2026-10-04
            first = s.language
            s.language, share = tr.detect(audio)
            if first and first != s.language:
                log.info("language: %s after all (%.0f%% sure on the whole recording)", s.language, share * 100)
        elif auto and not typed_live:  # nothing typed yet: the whole recording decides
            first = s.language  # guessed from the first ~2 s of speech, if the live passes got that far
            parts = self.transcriber.language_parts(audio, known=s.checked)
            if len({language for _start, _end, language in parts}) > 1:  # it switches language
                log.info("languages: %s", describe_parts(parts))
                return self._final_parts(s, audio, parts)
            s.language = parts[0][2] if parts else self.transcriber.detect(audio)[0]
            # Whisper takes short or unclear non-English speech for English (real Slovak dictation was
            # read as English at 95-100 %), but hardly the other way round: so a short clip that only
            # seems English keeps the previous dictation's language.
            if speech < self.SHORT and s.language == "en" and self.last_language not in (None, "en"):
                s.language = self.last_language
                log.info("language: %s as last time (only %.1f s of speech, which seemed English)", s.language, speech)
            elif first and first != s.language:
                log.info("language: %s after all (the whole recording)", s.language)
        elif s.language is None and not (s.mode == "auto" and tr.writes_language):
            s.language = s.mode
        if typed_live:  # only the part after the last typed word is left
            if auto and not tr.on_cpu and not classic:
                self._follow_language(s, audio, final=True)
            st = s.streamer
            held = s.held  # words that waited for a language check: transcribed again with the rest
            if held and st.committed[-len(held):] == held:
                del st.committed[-len(held):]
            s.held = []
            start = st.window_start
            window = audio[int(start * RATE):]
            words = []
            if len(window) >= RATE // 4 and (held or st.pending or silence_seconds(window[-30 * RATE:]) <= self.QUIET):
                words = st.words_after_commit(self._run(window, s.language, words=True, prompt=st.prompt(),
                                                        hotwords=len(window) >= 2 * RATE), start)
            if s.language is None:
                s.language = self.written_in(st.committed + words)
            return s.text.add(words, s.language, final=True), None
        segments = self._run(audio, s.language, hotwords=classic or speech >= 1.0)  # below 1 s whisper may echo them
        if auto and tr.kind == "whisper" and s.language == "en" and unsure_english(segments, self.ENGLISH_SURE):
            # Slovak taken for English is translated ("I'm trying to give the 2 check." for "Skúšam dať ten
            # dvojček") or written as it sounds in another language ("Czemu się inaczej winujesz?"), and the
            # English pass is unsure of it: written better in Slovak, it is Slovak. Classic mode too: it
            # costs one pass, only then. (Both passes with the vocabulary as any dictation gets it.)
            s.language, segments, _same = self._better_language(audio, "en", "sk", kept=segments,
                                                                 hotwords=classic or speech >= 1.0)
        segments = tr.prefer_alikes(audio, segments)
        text = " ".join(seg.text.strip() for seg in segments)
        if s.language is None:
            s.language = self.written_in([text])
        text = clean_text(text, self.cfg, tr.translation(s.language) or s.language)
        return (text, None) if text else ("", "no speech")

    def _final_parts(self, s: Session, audio: np.ndarray, parts: list[tuple[int, int, str]]) -> tuple[str, str | None]:
        """A recording that switches language: each part transcribed in its own language, the texts
        joined. A part in another language than most of the recording is kept in it only if it is
        written better in it (_better_language). So is an English part of a mostly English one whose
        pass isn't sure of itself (below PART_ENGLISH_SURE): the detection takes Slovak for English even where
        that is most of the recording (9.8 s of real Slovak after 7.7 s, transcribed in English
        unchecked: "Prepizhlas un tekst"), but hardly ever English for Slovak. A part written the same in
        both languages is in the one its words look like (Slovak letters or none: Whisper wrote what it
        heard; kept in the main language, an English part went into one Slovak pass with its neighbours,
        which translated it: FLEURS 5 % -> 33 % of the words wrong). Neighbouring parts that end up in
        the same language are transcribed again as one (a part alone lacks the rest of its sentence:
        "Prepis, hlas un tekst" where the whole said "prepis hlasu na text"). The dictation counts as
        being in the language most of it is in."""
        main = max(AUTO_LANGUAGES, key=lambda lang: sum(end - start for start, end, language in parts
                                                        if language == lang))
        other = next(lang for lang in AUTO_LANGUAGES if lang != main)
        decided = []  # [start, end, language, its pass's segments (None: not transcribed as one yet)]
        for start, end, detected in parts:
            piece = audio[start:end]
            language, same, segments = main, False, None  # (a Slovak part of a mostly Slovak one: its pass below)
            if self.transcriber.kind != "whisper":  # Canary: its passes say nothing about the language
                language = detected  # (told the wrong one, it translates fluently): the detector decides
            elif detected == main == "en":
                hints = speech_total(piece) >= 1.0
                segments = self._run(piece, main, hotwords=hints)
                if -math.inf < confidence(segments) < self.PART_ENGLISH_SURE:  # (-inf: nothing heard)
                    language, segments, same = self._better_language(piece, main, other, kept=segments, hotwords=hints)
            elif detected != main:
                english = self._run(piece, "en", hotwords=False) if other == "en" else None
                if english is not None and -math.inf < confidence(english) < self.ENGLISH_SURE:
                    # Slovak the detection took for English: this unsure, it stays in the Slovak pass below,
                    # without decoding the piece in Slovak as well just to compare.
                    log.info("language part of %.1f s: %s (%s %.2f per token: unsure)", len(piece) / RATE, main, other,
                             confidence(english))
                else:
                    language, segments, same = self._better_language(piece, main, other, tried=english)
            if same:
                language = "sk" if looks_slovak(" ".join(seg.text for seg in segments)) else "en"
            if decided and decided[-1][2] == language:
                decided[-1][1], decided[-1][3] = end, None
            else:
                decided.append([start, end, language, segments])
        texts, length = [], dict.fromkeys(AUTO_LANGUAGES, 0)
        for start, end, language, segments in decided:
            piece = audio[start:end]
            if segments is None:
                segments = self._run(piece, language, hotwords=speech_total(piece) >= 1.0)  # (below 1 s whisper may echo them)
            segments = self.transcriber.prefer_alikes(piece, segments)
            text = " ".join(seg.text.strip() for seg in segments)
            texts.append(clean_text(text, self.cfg, language).strip())
            length[language] += end - start
        s.language = max(AUTO_LANGUAGES, key=length.get)
        text = " ".join(t for t in texts if t)
        if not text:
            return "", "no speech"
        return text + (" " if self.cfg.trailing_space else ""), None

    def _better_language(self, piece: np.ndarray, main: str, other: str, kept: list | None = None,
                         tried: list | None = None, hotwords: bool = False) -> tuple[str, list, bool]:
        """Is this piece written better in `other` than in the dictation's `main` language (whichever
        the language detection put it in)? Decoded in both, by default without the vocabulary (a pass in
        the wrong language copies it into its guesses), `other` must be more confident by SWITCH_MARGIN
        and say something else; otherwise it stays in `main`. (The detection put real Slovak at 100 %
        English, and an English pass then made up "Give me a CachyOS to get some now".) kept, tried: a
        pass already made in `main` or `other` (with `hotwords` as given for the one left to make), not
        decoded again. Returns the language, its pass's segments, and whether both passes wrote the same
        words."""
        kept = self._run(piece, main, hotwords=hotwords) if kept is None else kept
        tried = self._run(piece, other, hotwords=hotwords) if tried is None else tried
        sure_kept, sure_tried = confidence(kept), confidence(tried)
        same = [_norm(w) for seg in kept for w in seg.text.split()] == [_norm(w) for seg in tried for w in seg.text.split()]
        switch = sure_tried >= sure_kept + self.SWITCH_MARGIN and not same
        log.info("language part of %.1f s: %s (%s %.2f, %s %.2f per token%s)", len(piece) / RATE, other if switch
                 else main, main, sure_kept, other, sure_tried, ", the same words" if same else "")
        return (other, tried, same) if switch else (main, kept, same)

    @staticmethod
    def _live_language(s: Session, at: float) -> str | None:
        """The language the live passes used at `at` seconds."""
        language = s.parts[0][1] if s.parts else s.language
        for start, part_language in s.parts:
            if start <= at:
                language = part_language
        return language

    def _run(self, audio, language, **kw):
        """A model pass that survives a dead CUDA context (e.g. after suspend) by reloading once."""
        try:
            return self.transcriber.run(audio, language, **kw)
        except Exception as e:
            log.warning("transcription failed (%s); reloading the model", e)
            self.busy = None  # the watchdog times loads separately
            self._load(self.choice)
            self.busy = (time.monotonic(), len(audio) / RATE)
            return self.transcriber.run(audio, language, **kw)


class Watchdog(threading.Thread):
    """Restarts dictate when a model pass hangs, instead of leaving it "Transcribing…" forever.

    A pass normally takes 0.3-1.5 s on a GPU. Once one has run for 30 s plus a quarter of its
    audio's length (on a processor: plus its whole length, since a big model on a 2-core laptop is
    many times slower), or a model load for 3 minutes, every thread's stack goes to the log (to find
    the cause) and the program starts over.
    """

    def __init__(self, worker: Worker):
        super().__init__(name="watchdog", daemon=True)
        self.worker = worker

    LOAD_LIMIT = 180  # loading a model: slow disks, a virus scanner reading model.bin, a 2-core CPU

    def run(self):
        while True:
            time.sleep(2)
            busy, loading, now = self.worker.busy, self.worker.loading, time.monotonic()
            if busy is not None and now - busy[0] >= 30 + busy[1] * (1.0 if self.worker.transcriber.on_cpu else 0.25):
                log.error("a model pass has run for %.0f s (%.1f s of audio); thread stacks follow",
                          now - busy[0], busy[1])
            elif loading is not None and now - loading >= self.LOAD_LIMIT:
                log.error("loading the model has taken %.0f s; thread stacks follow", now - loading)
            else:
                continue
            if sys.stderr is not None:  # the log file or the journal
                faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
            if time.time() - float(os.environ.get("DICTATE_RESTARTED", 0)) < 600:
                notify(t("Dictation is stuck"), t("It already restarted itself recently. Restart the computer if "
                                                  "it stays stuck."))
                return
            if loading is not None and self.worker.choice[0] != "cpu" and self.worker.transcriber.gpu_available:
                os.environ["DICTATE_FORCE_CPU"] = "1"  # for the restarted copy, until dictation is started anew
                notify(t("Dictation restarted on the processor"), t("The graphics card did not respond while the "
                       "speech model was loading, so the model now runs on the CPU."))
            else:
                notify(t("Dictation restarted"), t("Transcribing got stuck, so dictation started over. The last "
                                                   "dictation was lost."))
            os.environ["DICTATE_RESTARTED"] = str(time.time())
            restart_self()


class ModelSwitch:
    """Applies the model and device chosen in the menu: a missing model is downloaded first, in a
    child process (dictate.py --download NAME), while the current one keeps working."""
    STAND_INS = {"gpu_model": ("large-v3-turbo", "parakeet-ultra", "medium", "small", "base", "tiny"),
                 "cpu_model": ("parakeet-ultra", "small", "base", "tiny", "large-v3-turbo", "medium")}

    def __init__(self, ui: UiState, worker: Worker, topbar):
        self.ui, self.worker, self.topbar = ui, worker, topbar
        self.downloading: set[str] = set()
        self.lock = threading.Lock()
        # After a GPU hang the CPU is used until the user picks a model or device again.
        self.held = (ui.device, ui.gpu_model, ui.cpu_model) if os.environ.get("DICTATE_FORCE_CPU") else None

    def start(self) -> None:
        """The first load. A chosen model that isn't there (dictation restarted during its download,
        say) is replaced by an installed one, and downloaded once it's known which one runs."""
        device = "cpu" if os.environ.get("DICTATE_FORCE_CPU") else self.ui.device  # see Watchdog
        choice = {"device": device, "gpu_model": self.ui.gpu_model, "cpu_model": self.ui.cpu_model}
        missing = False
        for key, order in self.STAND_INS.items():
            if not models.installed(MODELS_DIR, choice[key]):
                missing = True
                choice[key] = next((m for m in order if models.installed(MODELS_DIR, m)), choice[key])
        self.worker.want((choice["device"], choice["gpu_model"], choice["cpu_model"]))
        self.detector_needed()
        if missing:
            threading.Thread(target=self._after_first_load, name="models", daemon=True).start()

    def detector_needed(self) -> None:
        """Download the language detector (45 MB) when auto-detect asks it, or Canary needs it, and it
        isn't there (installs from before it, or a failed download)."""
        on_gpu, name = self.target((self.ui.device, self.ui.gpu_model, self.ui.cpu_model))
        wanted = models.needs_language(name) or (self.ui.detector == "voxlingua" and not models.is_gguf(name))
        if wanted and not models.installed(MODELS_DIR, models.DETECTOR):
            self.download(models.DETECTOR, "")

    def _after_first_load(self) -> None:
        while self.worker.choice == ("auto", None, None) or self.worker.loading or self.worker.wanted:
            time.sleep(0.5)
        self.changed()

    def loaded(self) -> tuple[bool, str] | None:
        """What runs now: (on the GPU?, the model), or None while no model is loaded."""
        tr = self.worker.transcriber
        return (not tr.on_cpu, tr.name) if tr.ready.is_set() else None

    def on_gpu(self) -> bool:
        """Whether the choice in the menu means the GPU (as far as one can be used)."""
        return self.target((self.ui.device, self.ui.gpu_model, self.ui.cpu_model))[0]

    def target(self, choice: tuple) -> tuple[bool, str]:
        """What a choice means: (on the GPU?, the model that runs). Whether a GPU can run the model depends
        on its engine: CUDA or ROCm for Whisper, Vulkan or Metal for Parakeet and Canary."""
        device, gpu_model, cpu_model = choice
        gpu_for = getattr(self.worker.transcriber, "gpu_for", None)
        usable = gpu_for(gpu_model) if gpu_for else self.worker.transcriber.gpu_available
        on_gpu = device != "cpu" and usable is not False
        return on_gpu, gpu_model if on_gpu else cpu_model

    def changed(self) -> None:
        choice = (self.ui.device, self.ui.gpu_model, self.ui.cpu_model)
        self.detector_needed()
        if self.held is not None:
            if choice == self.held:
                return
            self.held = None
        pending = self.worker.wanted or (self.worker.choice if self.worker.loading else None)
        if self.target(choice) == (self.target(pending) if pending else self.loaded()):
            return  # e.g. a language change, or "auto" -> "gpu" with a GPU already in use
        on_gpu, name = self.target(choice)
        if not models.installed(MODELS_DIR, name):
            if name in models.MODELS:
                self.download(name, "gpu_model" if on_gpu else "cpu_model")
            else:
                notify(t("Speech model not found"), t("There is no model called {model} in {folder}.", model=name,
                                                      folder=MODELS_DIR))
            return
        self.worker.want(choice)

    def download(self, name: str, key: str) -> None:
        with self.lock:
            if name in self.downloading:
                return
            self.downloading.add(name)
        threading.Thread(target=self._download, args=(name, key), name="download", daemon=True).start()

    def _download(self, name: str, key: str) -> None:
        detector = name == models.DETECTOR  # (small, needed in the background: no notification)
        if not detector:
            notify(t("Downloading the {model} speech model", model=name),
                   t("{size}. Dictation keeps working with the current model meanwhile.", size=models.size_label(name)))
        log.info("downloading the %s model", name)
        env = {**os.environ, "HF_HUB_DISABLE_PROGRESS_BARS": "1"}
        try:
            proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--download", name], env=env,
                                    stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, **child_streams())
            expected = models.source(name)[3] if detector else models.MODELS[name][1] * 1e6
            while proc.poll() is None:
                done = models.partial_bytes(MODELS_DIR, name) / expected
                if not detector:
                    self.topbar.update(download=f"{name} {min(99, int(done * 100))} %")
                time.sleep(1)
            ok = models.installed(MODELS_DIR, name)  # (also if a copy started before a restart finished it)
        except OSError as e:
            log.error("cannot start the download: %s", e)
            ok = False
        finally:
            with self.lock:
                self.downloading.discard(name)
            if not detector:
                self.topbar.update(download=None)
        if detector:  # used from the next dictation on (or Whisper's own detection meanwhile)
            log.info("the language detector is %s", "downloaded" if ok else "not downloaded")
            self.worker.transcriber.detector_failed = False
            return
        if ok:
            log.info("the %s model is downloaded", name)
            self.changed()
        else:
            notify(t("The {model} model could not be downloaded", model=name),
                   t("Check the internet connection. The log has the details."))
            loaded = self.loaded()
            if loaded and loaded[1] != name and key == ("gpu_model" if loaded[0] else "cpu_model"):
                self.ui.set(**{key: loaded[1]})  # the menu shows what really runs; picking it again retries


def restart_self() -> None:
    """Start this program over with the same arguments (systemd keeps seeing the same PID on Linux)."""
    for handler in logging.getLogger().handlers:
        handler.flush()
    for fn, args in CLEANUPS:  # e.g. a key's auto-repeat back (execv skips atexit; the new copy redoes its own)
        fn(*args)
    if not WINDOWS:
        os.execv(sys.executable, sys.orig_argv)
    # Windows' execv doesn't quote arguments with spaces and changes the PID anyway: start a new copy,
    # which waits for our single-instance lock, then leave.
    from windows import release_single_instance
    release_single_instance()
    subprocess.Popen([sys.executable, *sys.orig_argv[1:]], close_fds=True, stdin=subprocess.DEVNULL,
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP, **child_streams())
    os._exit(0)


class Paster(threading.Thread):
    """Types text into the focused app (clipboard + Shift+Insert) and restores the clipboard."""

    def __init__(self, cfg, selection: SelectionOwner, keyboard: VirtualKeyboard | None, no_keyboard=None):
        super().__init__(name="paste", daemon=True)
        self.cfg, self.sel, self.kbd = cfg, selection, keyboard
        self.no_keyboard = no_keyboard or "/dev/uinput is not available"  # why kbd is None
        self.jobs: queue.Queue = queue.Queue()
        self.on_inject = lambda: None  # set by the controller (our keystrokes stop the key's auto-repeat)
        self.on_done = lambda kind, text: None  # "typed" (the whole text) or "copied" (why), for the panel
        self.saved: dict = {}  # session id -> the clipboard from before it (snapshot, or text without one)
        self.pending: dict[int, tuple] = {}  # session id -> (done, box): a snapshot being taken
        # A combination (Ctrl+Alt+D) or a lone modifier as the key, with a keyboard that can't see
        # whether Ctrl/Alt are down (uinput, on Wayland): words wait until the key is up, or our
        # Shift+Insert would arrive as Ctrl+Alt+Shift+Insert, which no app pastes on.
        trigger = keys.parse(cfg.trigger) if valid_trigger(cfg.trigger) else None
        self.wait_for_key = (keyboard is not None and not hasattr(keyboard, "modifiers_held")
                             and trigger is not None and bool(trigger.mods or trigger.lone_modifier))
        self.diverted: dict[int, tuple[str, str]] = {}  # session id -> (why not typed, text so far)
        self.can_correct = keyboard is not None and hasattr(keyboard, "backspace")  # instant live typing
        self.live_started: set[int] = set()

    def put(self, item: PasteItem) -> None:
        self.jobs.put(item)

    def prepare(self, s: Session) -> None:
        """Save the clipboard as the dictation ends, while it is transcribed (all its formats can take a
        moment, e.g. an image). Live typing saves it before its first words instead."""
        if not self.cfg.restore_clipboard or not hasattr(self.sel, "snapshot") or s.id in self.saved or s.id in self.pending:
            return
        done, box = threading.Event(), {}

        def save():
            try:
                box["snap"] = self.sel.snapshot()
            finally:
                done.set()
        self.pending[s.id] = (done, box)
        threading.Thread(target=save, name="clipboard", daemon=True).start()

    def _save(self, s: Session):
        if not self.cfg.restore_clipboard:
            return None
        if s.id in self.pending:
            done, box = self.pending.pop(s.id)
            if done.wait(self.sel.SNAPSHOT_SECONDS + 3.0) and "snap" in box:
                return box["snap"]
        return self.sel.snapshot() if hasattr(self.sel, "snapshot") else self.sel.read_clipboard()

    def run(self):
        while True:
            item = self.jobs.get()
            try:
                self.paste(item)
            except Exception:
                log.exception("paste failed")

    def _problem(self, item: PasteItem) -> str | None:
        s = item.session
        if self.kbd is None:
            return self.no_keyboard
        if screen_locked():
            return "the screen is locked"  # (in English: the log; t() when shown)
        if sleep_offset() - s.sleep_offset > 2:
            return "the computer was asleep"
        if item.final and s.t_release and time.monotonic() - s.t_release > STALE_SECONDS:
            return "transcribing took too long"
        return None

    def paste(self, item: PasteItem) -> None:
        s = item.session
        if item.copy_only:
            if self.sel.publish(item.text, immediate=True):
                log.info("copied %d chars to the clipboard (menu)", len(item.text))
            return
        if s.dropped and not item.final:  # cancelled (the key was part of a shortcut): no more words
            return
        problem = None if s.id in self.diverted else self._problem(item)
        if problem:
            self.diverted[s.id] = (problem, "")
        if s.id in self.diverted:
            why, text = self.diverted[s.id]
            self.diverted[s.id] = (why, item.full if item.full is not None else text + item.text)
            if item.final:
                self._give_up(s, *self.diverted.pop(s.id))
            return
        if s.id not in self.saved:
            self.saved[s.id] = self._save(s)
        chunks = split_chunks(item.text, self.cfg.paste_chunk_chars) if item.text else []
        if (chunks or item.delete) and not self._modifiers_up(item):
            self.diverted[s.id] = ("a modifier key stayed pressed", item.full if item.full is not None else "".join(chunks))
            if item.final:
                self._give_up(s, *self.diverted.pop(s.id))
            return
        if s.dropped and not item.final:  # cancelled while it waited for Ctrl to come up
            return
        if item.delete:  # instant mode: take back the end of what was typed before
            try:
                self.kbd.backspace(item.delete)
            except OSError as e:
                self.diverted[s.id] = (f"the keys could not be pressed ({e})", item.full or "")
                if item.final:
                    self._give_up(s, *self.diverted.pop(s.id))
                return
            self.on_inject()
        for i, chunk in enumerate(chunks):
            if not self.sel.publish(chunk):
                self.diverted[s.id] = ("the clipboard handoff could not be confirmed",
                                       item.full if item.full is not None else "".join(chunks[i:]))
                if item.final:
                    self._give_up(s, *self.diverted.pop(s.id))
                return
            base = self.sel.counts()
            why = None
            try:
                self.kbd.shift_insert()
            except OSError as e:
                log.warning("pressing the paste keys failed: %s", e)
                why = "the paste keys could not be pressed"
            else:
                self.on_inject()
                if not self.sel.wait_served(base, 1.5 if item.final else 0.8):
                    if WINDOWS:  # a paste always fetches there: the keys didn't arrive
                        why = "the app didn't take it (it may run as administrator, or not paste with Shift+Insert)"
                    else:
                        log.info("no app fetched the pasted text")
            if why:
                self.diverted[s.id] = (why, item.full if item.full is not None else "".join(chunks[i:]))
                if item.final:
                    self._give_up(s, *self.diverted.pop(s.id))
                return
            if not item.final and s.id not in self.live_started:
                self.live_started.add(s.id)
                log.info("first live words typed %.1f s after the key went down", time.monotonic() - s.t_press)
            if i + 1 < len(chunks):
                time.sleep(0.15)
        if not item.final:
            return
        if s.t_release:
            log.info("typed; release -> done %.2f s", time.monotonic() - s.t_release)
        if not s.dropped:
            self.on_done("typed", s.shown or (s.text.typed if s.text and s.text.typed else item.text))
        old = self.saved.pop(s.id, None)
        if isinstance(old, dict):  # X11: every format of CLIPBOARD and PRIMARY
            if any(old.values()):
                time.sleep(0.3)
                for name, formats, size in self.sel.restore(old):
                    log.info("restored the previous %s (%d bytes in %d formats)", name.lower(), size, formats)
        elif old:  # text only (Windows, macOS): nothing to restore if it was empty or held an image
            time.sleep(0.3)
            if self.sel.restore_clipboard(old):
                log.info("restored the previous clipboard (%d bytes)", len(old))
            else:
                log.info("clipboard changed meanwhile; not restoring")

    def _modifiers_up(self, item: PasteItem) -> bool:
        """Wait while Ctrl/Alt/Shift/Super are held: with a Ctrl+Alt+D key (or Right Ctrl on X11) our
        Shift+Insert would arrive as Ctrl+Alt+Shift+Insert. Live words wait as long as it takes. A
        keyboard that can't see the modifiers waits until the key is up (see wait_for_key). False:
        they stayed down too long; a session cancelled meanwhile returns at once."""
        s = item.session
        held = getattr(self.kbd, "modifiers_held", None)
        if held is None:
            if not self.wait_for_key:
                return True
            held = lambda: not s.key_up_at or time.monotonic() - s.key_up_at < 0.25  # noqa: E731
        if not held():
            return True
        log.info("waiting for Ctrl/Alt/Shift to be released before typing")
        deadline = time.monotonic() + (STALE_SECONDS if item.final else self.cfg.max_seconds)
        while time.monotonic() < deadline and not s.dropped:
            time.sleep(0.05)
            if not held():
                return True
        return s.dropped

    def _give_up(self, s: Session, why: str, text: str) -> None:
        self.saved.pop(s.id, None)
        self.pending.pop(s.id, None)
        if not text.strip():
            return
        log.info("left %d chars on the clipboard: %s", len(text), why)
        self.sel.publish(text, immediate=True)
        self.on_done("copied", why)
        notify(t("Dictation copied to the clipboard"),
               t("It was not typed because {why}. Paste it with {keys}.", why=t(why), keys="Cmd+V" if MACOS else "Ctrl+V"))


def open_text_file(path: Path) -> None:
    """Open a settings file in a text editor (.toml often has no app associated with it)."""
    command = (["notepad.exe", str(path)] if WINDOWS else ["open", "-t", str(path)] if MACOS
               else ["gio", "open", str(path)])
    try:
        subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        log.warning("cannot open %s: %s", path, e)


LOGIN_KINDS = {"systemd": "systemd user service", "autostart": "autostart entry", "launchagent": "LaunchAgent",
               "startup": "shortcut in the Startup folder"}


def login_item(app_id: str) -> tuple[str, Path]:
    """How dictation starts at login here (a key of LOGIN_KINDS), and the file that makes it start."""
    if WINDOWS:
        from windows import known_folder
        return "startup", known_folder("Startup") / "Dictate.lnk"
    if MACOS:
        return "launchagent", Path.home() / f"Library/LaunchAgents/{app_id}.plist"
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if (config / "systemd/user/dictate.service").exists():  # installed where the session runs on systemd
        return "systemd", config / "systemd/user/graphical-session.target.wants/dictate.service"  # = enabled
    return "autostart", config / "autostart/dictate.desktop"


def starts_at_login(app_id: str) -> bool:
    """Whether dictation starts at the next login. Read from the system every time, so a switch made
    elsewhere (the desktop's startup settings, systemctl) shows too."""
    try:
        kind, path = login_item(app_id)
        if not path.exists():
            return False
        if kind == "autostart":  # the desktop's own startup settings switch an entry off like this
            text = path.read_text(encoding="utf-8", errors="replace")
            return not re.search(r"^\s*(Hidden\s*=\s*true|X-GNOME-Autostart-enabled\s*=\s*false)\s*$", text, re.M | re.I)
        if kind == "startup":
            from windows import startup_disabled
            return not startup_disabled(path.name)
        return True
    except OSError as e:
        log.debug("start at login: %s", e)
        return False


def set_start_at_login(on: bool, app_id: str) -> None:
    """Switch starting at login on or off; the program keeps running. Raises OSError, with a message
    for the user, when it can't."""
    kind, path = login_item(app_id)
    if kind == "systemd":
        try:
            done = subprocess.run(["systemctl", "--user", "enable" if on else "disable", "dictate.service"],
                                  capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired:
            raise OSError("systemctl did not answer") from None
        if done.returncode != 0:
            raise OSError(done.stderr.strip() or f"systemctl failed ({done.returncode})")
        return
    if not on:
        path.unlink(missing_ok=True)
        return
    if kind == "startup":  # the same shortcut as the Start menu's (made by install.ps1)
        from windows import allow_startup, known_folder
        source = known_folder("Programs") / "Dictate.lnk"
        if not source.exists():
            raise OSError(f"{source} is missing; run the installer again")
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, path)
        allow_startup(path.name)
        return
    if kind == "launchagent":  # opens Dictate.app, which macOS gave the permissions to
        import plistlib
        app = Path.home() / "Applications/Dictate.app"
        data = plistlib.dumps({"Label": app_id, "ProgramArguments": ["/usr/bin/open", "-g", "-a", str(app)],
                               "RunAtLoad": True})
    else:
        start = f"sh -c 'exec \"{APP_DIR}/venv/bin/python\" \"{APP_DIR}/dictate.py\" >> \"{LOG_PATH}\" 2>&1'"
        data = ("[Desktop Entry]\nType=Application\nName=Dictate\nComment=Push-to-talk dictation\n"
                f"Exec={start}\nIcon=audio-input-microphone\nNoDisplay=true\nX-GNOME-Autostart-enabled=true\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def run_start_at_login(cfg, on: bool) -> int:
    """--start-at-login (the installers): set it up as last chosen in the menu, or off."""
    try:
        kind, _path = login_item(cfg.app_id)
        set_start_at_login(on, cfg.app_id)
    except OSError as e:
        print("    " + t("could not set up start-at-login: {error}", error=e))
        return 1
    how = t(LOGIN_KINDS[kind])
    print("    " + (t("on ({how})", how=how) if on else t("off ({how}); the menu's Start at login switches it on", how=how)))
    return 0


HERE = Path(__file__).resolve().parent
NO_WINDOW = 0x08000000 if WINDOWS else 0  # CREATE_NO_WINDOW: child processes without a console window


def child_streams() -> dict:
    """Output for a child process. pythonw.exe has no standard handles, and a child started without
    them gets a pipe that nobody reads, so its first print fails: it gets our log file instead."""
    return {"stdout": sys.stderr, "stderr": subprocess.STDOUT} if WINDOWS and sys.__stderr__ is None else {}


def open_web_settings():
    """The settings as a page in the web browser (websettings.py), which screen readers can read."""
    try:
        return subprocess.Popen([sys.executable, str(HERE / "websettings.py")], creationflags=NO_WINDOW,
                                stdin=subprocess.DEVNULL, start_new_session=not WINDOWS, **child_streams())
    except OSError as e:
        log.warning("cannot open the settings page: %s", e)
        return None


def screen_reader_on() -> bool:
    """Whether a screen reader runs (Orca, NVDA, Narrator, VoiceOver): then the settings open as the
    browser page, since the big settings window's pictures can't be read aloud."""
    try:
        if WINDOWS:
            import ctypes
            on = ctypes.c_int(0)  # SPI_GETSCREENREADER
            return bool(ctypes.windll.user32.SystemParametersInfoW(0x0046, 0, ctypes.byref(on), 0) and on.value)
        if MACOS:
            import AppKit
            return bool(AppKit.NSWorkspace.sharedWorkspace().isVoiceOverEnabled())
        from jeepney import DBusAddress, Properties
        from jeepney.io.blocking import open_dbus_connection
        with open_dbus_connection("SESSION") as conn:  # AT-SPI's own switch, which Orca turns on
            status = DBusAddress("/org/a11y/bus", bus_name="org.a11y.Bus", interface="org.a11y.Status")
            reply = conn.send_and_get_reply(Properties(status).get("ScreenReaderEnabled"), timeout=2)
            return bool(reply.body and reply.body[0][1])
    except Exception as e:  # no D-Bus, no AT-SPI, an old macOS: then none that we know of
        log.debug("screen reader check: %s", e)
        return False


def start_comparison() -> None:
    """The menu's Compare the models: dictate.py --compare in a process of its own (at low priority); a
    page opens in the browser when it is done."""
    count = len(list(RECORDINGS_DIR.glob("*.wav"))) if RECORDINGS_DIR.is_dir() else 0
    try:
        subprocess.Popen([sys.executable, str(HERE / "dictate.py"), "--compare"], creationflags=NO_WINDOW,
                         stdin=subprocess.DEVNULL, start_new_session=not WINDOWS, **child_streams())
    except OSError as e:
        notify(t("The comparison could not start"), str(e))
        return
    notify(t("Comparing the models on {count} recordings", count=count),
           t("Each downloaded model transcribes them in turn; a page opens in the web browser when it is done."))


def delete_recordings() -> None:
    """The menu's Delete the kept recordings: the audio files and the comparison page made from them."""
    removed = 0
    for path in [*(RECORDINGS_DIR.glob("*.wav") if RECORDINGS_DIR.is_dir() else []), APP_DIR / "comparison.html"]:
        try:
            path.unlink()
            removed += path.suffix == ".wav"
        except OSError:
            pass
    log.info("deleted %d kept recordings", removed)
    notify(t("The kept recordings are deleted"), t("{count} recordings and the comparison page.", count=removed))


def open_settings_window():
    """The big settings window (bigui.py settings), a process of its own (it opens the browser page
    instead while a screen reader runs)."""
    try:
        return subprocess.Popen([sys.executable, str(HERE / "bigui.py"), "settings"], creationflags=NO_WINDOW,
                                stdin=subprocess.DEVNULL, start_new_session=not WINDOWS, **child_streams())
    except OSError as e:
        log.warning("cannot open the settings window: %s", e)
        return None


class StateWatcher(threading.Thread):
    """Applies what the big settings window changes (it saves state.json) and runs its commands; also
    passes on how an update ended (update.py writes it once the new version runs, or the old one is
    back)."""

    def __init__(self, ui: UiState, emit, on_update_result=lambda result: None):
        super().__init__(name="state", daemon=True)
        self.ui, self.emit, self.on_update_result = ui, emit, on_update_result
        self.mtime = self._mtime()

    @staticmethod
    def _mtime() -> int:
        try:
            return STATE_PATH.stat().st_mtime_ns
        except OSError:
            return 0

    def run(self):
        command = COMMAND_PATH
        while True:
            time.sleep(0.5)
            mtime = self._mtime()
            if mtime != self.mtime:
                self.mtime = mtime
                self.ui.reload()  # our own saves come back here too: then nothing has changed
            if update.RESULT_PATH.exists():
                result = update.take_result()
                if result:
                    self.on_update_result(result)
            try:
                text = command.read_text(encoding="utf-8").strip()
                command.unlink()
            except OSError:
                continue
            if text == "quit":
                self.emit("quit")
            elif text in control.COMMANDS:  # dictate.py --toggle etc. on Windows
                self.emit("remote", text)


class ControlServer(threading.Thread):
    """dictate.py --toggle/--start/--stop/--cancel (control.py): datagrams on a socket in the runtime
    folder, which only this user can reach (Linux and macOS; Windows: the command file, StateWatcher)."""

    def __init__(self, emit):
        super().__init__(name="control", daemon=True)
        self.emit = emit

    def run(self):
        if WINDOWS:
            return
        path = control.socket_path()
        try:
            path.unlink(missing_ok=True)  # (left by a dictation that ended without cleaning up; we hold the lock)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            sock.bind(str(path))
            os.chmod(path, 0o600)
        except OSError as e:
            log.warning("dictate.py --toggle etc. won't reach this dictation: %s", e)
            return
        at_exit(lambda: path.unlink(missing_ok=True))
        while True:
            try:
                command = sock.recv(64).decode("utf-8", "replace").strip()
            except OSError as e:
                log.warning("the control socket failed: %s", e)
                return
            if command in control.COMMANDS:
                log.info("command: %s", command)
                self.emit("remote", command)


class PanelProcess:
    """The big status panel (bigui.py panel): one JSON message per line on its stdin. It quits when
    dictation ends (its stdin closes); if it crashes it is started again, at most every 30 s."""

    def __init__(self, ui: UiState, mode):
        self.ui, self.mode, self.proc, self.started = ui, mode, None, -60.0  # mode(): "small", "large" or "off"
        self.lock = threading.Lock()

    def send(self, msg: dict | None) -> None:
        """Show msg on the panel; None only starts the panel (or stops it when it was switched off).
        It is started ahead of the first dictation: a window shown for the first time can take the
        keyboard focus on Windows."""
        with self.lock:
            size = self.mode()
            if size == "off":
                self._stop()
                return
            if self.proc is None or self.proc.poll() is not None:
                if time.monotonic() - self.started < 30:
                    return
                self.started = time.monotonic()
                try:
                    self.proc = subprocess.Popen([sys.executable, str(HERE / "bigui.py"), "panel"], text=True,
                                                 encoding="utf-8", stdin=subprocess.PIPE, creationflags=NO_WINDOW,
                                                 **child_streams())
                except OSError as e:
                    log.warning("cannot start the big status panel: %s", e)
                    self.proc = None
                    return
            if msg is None:
                return
            msg = {**msg, "size": size, "scale": self.ui.ui_scale, "colors": self.ui.ui_colors,
                   "position": self.ui.panel_position, "lang": i18n.language}
            try:
                self.proc.stdin.write(json.dumps(msg) + "\n")
                self.proc.stdin.flush()
            except (OSError, ValueError):
                self.proc = None

    def _stop(self) -> None:
        if self.proc is not None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            self.proc = None


class Quiet:
    """Stands in for the top-bar icon in the test modes."""

    def update(self, **changes):
        pass

    def busy(self, delta):
        pass

    def event(self, kind, text=""):
        pass

    def show_level(self, level):
        pass


class TopBar:
    """The top-bar (tray) icon: shows ready / recording / working / problem plus the language; its
    menu switches language, model, device, live typing, sounds, large text and start at login. It also feeds the
    big status panel and STATUS_PATH (read by the big settings window)."""
    ICONS = {"ready": "audio-input-microphone-symbolic", "recording": "media-record-symbolic",
             "working": "content-loading-symbolic", "problem": "microphone-disabled-symbolic"}

    def __init__(self, ui: UiState):
        global NOTIFY_HOOK
        i18n.set_language(ui.ui_language)
        sys.path.insert(0, str(HERE))
        if LINUX:
            from tray import MenuItem, TrayIcon
        else:
            from tray_pystray import MenuItem, TrayIcon
        self.ui, self.MenuItem = ui, MenuItem
        self.lock = threading.Lock()
        self.state = {"loading": True, "recording": False, "busy": 0, "key_problem": None, "model_problem": None,
                      "detected": None, "preview": "", "model": None, "download": None, "key": None,
                      "working": None,  # working: {"since": time.time(), "expected": seconds or None}
                      "update": None,  # "checking", or the update.Check of a newer version
                      "unloaded": False,  # the model was freed while idle (it loads again with a dictation)
                      "recent": 0, "level": None}  # dictations remembered; the microphone's level (0-1) while recording
        self.level_sent = 0.0  # when the panel last got a level
        self.on_quit = lambda: None  # set by the daemon: ends the program cleanly
        self.switch: ModelSwitch | None = None  # set by the daemon: applies model and device choices
        # After the state above: pystray builds the menu right away (Linux's tray builds it on request).
        self.tray = TrayIcon("dictate", "Dictate", self.menu, self.clicked,
                             on_activate=self.open_settings if ui.big_settings else None)
        if WINDOWS:  # notifications come from the tray icon there
            NOTIFY_HOOK = self.tray.notify
        self.panel = PanelProcess(ui, self.popup_mode)
        self.panel_ongoing = False  # the panel shows "Listening" or "Transcribing" (no outcome yet)
        self.settings_window = None
        self.status_text = ""
        ui.listeners.append(self.changed)

    def open_settings(self) -> None:
        if self.settings_window is None or self.settings_window.poll() is not None:
            self.settings_window = open_settings_window()

    def popup_mode(self) -> str:
        """The status pop-up: "large" (the big panel), "small" or "off". Automatic means small while the
        model runs on the processor (also after a graphics card failed), where a long dictation can take
        a while to transcribe."""
        if self.ui.big_panel:
            return "large"
        if self.ui.popup == "auto":
            return "small" if self.switch is not None and self.switch.worker.transcriber.on_cpu else "off"
        return "small" if self.ui.popup == "on" else "off"

    def event(self, kind: str, text: str = "") -> None:
        """An outcome for the big panel: "typed" (text), "copied" (why), "muted", "nothing", "error"."""
        paste = "Cmd+V" if MACOS else "Ctrl+V"
        title, words, accent, seconds = {
            "typed": (t("Typed"), text, False, 3),
            "copied": (t("Not typed. It is on the clipboard: paste it with {keys}.", keys=paste),
                       t("It was not typed because {why}.", why=t(text)), True, 8),
            "muted": (t("Only silence was recorded: is the microphone muted?"), "", True, 8),
            "nothing": (t("Nothing was heard."), "", False, 3),
            "cancelled": (t("Cancelled: nothing is typed."), "", False, 2),
            "error": (t("Dictation failed: {problem}", problem=text), "", True, 8),
        }.get(kind, (text, "", False, 3))
        self.panel_ongoing = False
        self.panel.send({"show": True, "title": title, "mark": "tick" if kind == "typed" else None, "text": words,
                         "accent": accent, "hide_after": seconds})

    def start(self) -> None:
        self.tray.start()
        self.panel.send(None)
        self.push()

    def update(self, **changes) -> None:
        with self.lock:
            self.state.update(changes)
        if {"download", "model", "key", "recent"} & set(changes):  # the menu shows them
            self.tray.refresh_menu()
        if "model" in changes:  # it decides whether the automatic pop-up shows: started ahead of use
            self.panel.send(None)
        self.push()

    def busy(self, delta: int) -> None:
        with self.lock:
            self.state["busy"] += delta
        self.push()

    LEVEL_EVERY = 0.1  # seconds between level updates sent to the pop-up (it redraws for each)

    def show_level(self, level: float | None) -> None:
        """The microphone's level while recording (the controller's tick), for the pop-up or big panel
        only: at most every LEVEL_EVERY seconds, in steps of 5 %."""
        if level is not None:
            level = round(level * 20) / 20
            if time.monotonic() - self.level_sent < self.LEVEL_EVERY:
                return
        with self.lock:
            if self.state["level"] == level:
                return
            self.state["level"] = level
            s = dict(self.state)
        self.level_sent = time.monotonic()
        if self.ui.level and self.popup_mode() != "off":
            language = self.ui.language
            code = f"AUTO·{s['detected'].upper()}" if language == "auto" and s["detected"] else language.upper()
            self.push_panel(s, code)

    def changed(self) -> None:
        i18n.set_language(self.ui.ui_language)
        if (self.tray.on_activate is not None) != self.ui.big_settings:  # a click opens the window, or the menu
            self.tray.set_activate(self.open_settings if self.ui.big_settings else None)
        self.panel.send(None)  # started, or stopped, as the big panel was switched on or off
        self.tray.refresh_menu()
        self.push()

    MODEL_IDS = {name: 600 + i for i, name in enumerate(models.MODELS)}  # 699: a model of your own
    RETRY_IDS = {name: 700 + i for i, name in enumerate(models.MODELS)}  # Last dictation > Try it with
    MICROPHONE_IDS = 481  # 481-499: the microphones (480: the system's default)
    RECENT_IDS = 800  # 800-809: Recent dictations
    UNLOAD_LABELS = {0: "Never", 5: "After 5 minutes", 15: "After 15 minutes", 60: "After an hour"}

    def model_key(self) -> str:
        """The menu choice the model submenu changes: the GPU's model, or the CPU's."""
        return "gpu_model" if self.switch is None or self.switch.on_gpu() else "cpu_model"

    def transcriber(self):
        return self.switch.worker.transcriber if self.switch is not None else None

    def gpu_usable(self) -> bool:
        """Whether the menu offers the graphics card: one this install can use for the GPU's chosen model
        (its engine's: CUDA/ROCm for Whisper, Vulkan/Metal for Parakeet and Canary), or not known yet."""
        tr = self.transcriber()
        if tr is None:
            return True
        gpu_for = getattr(tr, "gpu_for", None)
        return (gpu_for(self.ui.gpu_model) if gpu_for else tr.gpu_available) is not False

    def esc_supported(self) -> bool:
        """Esc can cancel where dictation sees the keyboard: X11, Windows, macOS (not Wayland, where only
        the desktop does, and binding Esc there would take it from every app)."""
        return WINDOWS or MACOS or os.environ.get("XDG_SESSION_TYPE") != "wayland"

    def menu(self) -> list:
        M, ui = self.MenuItem, self.ui
        with self.lock:
            downloading = self.state["download"] or ""
        tr = self.transcriber()
        current = getattr(ui, self.model_key())
        model_items = []
        for name, item_id in self.MODEL_IDS.items():
            if downloading.startswith(name + " "):
                note = " – " + t("downloading {progress}", progress=downloading.split(" ", 1)[1])
            elif not models.installed(MODELS_DIR, name):
                note = " – " + t("download {size}", size=models.size_label(name))
            else:
                note = ""
            model_items.append(M(item_id, f"{name} ({t(models.MODELS[name][2])}){note}", "radio", name == current))
        if current not in self.MODEL_IDS:
            model_items.append(M(699, current, "radio", True))
        gpu = self.gpu_usable()
        on_gpu = self.model_key() == "gpu_model"
        run_on = [M(410, t("Graphics card (GPU)") if gpu else t("Graphics card (none usable)"), "radio", on_gpu,
                    enabled=gpu),
                  M(411, t("Processor (CPU)"), "radio", not on_gpu)]
        loaded = isinstance(tr, Transcriber) and tr.ready.is_set()  # (not a test's stand-in)
        can = tr.can_translate if loaded else set(AUTO_LANGUAGES)
        translate_title = {"off": t("Translate: off"), "en": t("Translate into English"),
                           "sk": t("Translate into Slovak")}[ui.translate]
        live_ok = not loaded or tr.types_live
        return [M(1, self.how_to(), enabled=False),
                M(2, kind="separator"),
                M(10, language_name("en"), "radio", ui.language == "en"),
                M(11, language_name("sk"), "radio", ui.language == "sk"),
                M(12, language_name("auto"), "radio", ui.language == "auto"),
                M(13, t("Auto-detect with the language detector (faster, more reliable)"), "check",
                  ui.detector == "voxlingua", enabled=not loaded or tr.kind == "whisper"),
                M(3, kind="separator"),
                M(20, t("Type while speaking") if live_ok else t("Type while speaking (not with Canary)"), "check",
                  ui.live, enabled=live_ok),
                M(23, t("Instantly, correcting itself as it goes"), "check", ui.instant, enabled=ui.live and live_ok),
                M(22, t("Tap to start and stop"), "check", ui.tap),
                M(26, t("Esc cancels a dictation") if self.esc_supported() else t("Esc cancels a dictation (not on Wayland)"),
                  "check", ui.esc and self.esc_supported(), enabled=self.esc_supported()),
                M(21, t("Sounds"), "check", ui.sounds),
                M(4, kind="separator"),
                M(40, t("Speech model: {model}", model=current), children=model_items),
                M(41, t("Run on: graphics card") if on_gpu else t("Run on: processor"), children=run_on),
                M(45, t("Transcription: classic") if ui.classic else t("Transcription: newer"), children=[
                    M(450, t("Classic: one language per dictation, faster"), "radio", ui.classic),
                    M(451, t("Newer: a dictation may switch between English and Slovak, slower"), "radio",
                      not ui.classic)]),
                M(46, translate_title, children=[
                    M(460, t("Off: type what was said"), "radio", ui.translate == "off"),
                    M(461, t("Into English (Canary, Whisper)"), "radio", ui.translate == "en",
                      enabled="en" in can or ui.translate == "en"),
                    M(462, t("Into Slovak (Canary)"), "radio", ui.translate == "sk",
                      enabled="sk" in can or ui.translate == "sk")]),
                M(48, t("Microphone: {name}", name=MICROPHONES.name(ui.microphone) if ui.microphone
                        else t("system default")), children=self.microphone_items()),
                M(43, t("Status pop-up while dictating"), children=[
                    M(430, t("Automatic: small, when the model runs on the processor"), "radio",
                      not ui.big_panel and ui.popup == "auto"),
                    M(431, t("Small"), "radio", not ui.big_panel and ui.popup == "on"),
                    M(432, t("Large, for low vision"), "radio", ui.big_panel),
                    M(433, t("Off"), "radio", not ui.big_panel and ui.popup == "off"),
                    M(435, kind="separator"),
                    M(434, t("Show the microphone level"), "check", ui.level)]),
                M(42, t("Large text"), children=[
                    *([] if MACOS else  # the menu bar item always opens its menu there
                      [M(421, t("Clicking the icon opens the big settings window"), "check", ui.big_settings)]),
                    M(422, t("Text size and colours…"))]),
                M(44, "Menu language · Jazyk ponúk", children=[  # (in both: whoever can't read one finds it)
                    M(440 + i, name, "radio", ui.ui_language == code) for i, (code, name) in enumerate(i18n.LANGUAGES.items())]),
                M(52, t("Free memory when not dictating: {when}", when=t(self.UNLOAD_LABELS[ui.unload_after]).lower()),
                  children=[M(520 + i, t(label), "radio", ui.unload_after == minutes)
                            for i, (minutes, label) in enumerate(self.UNLOAD_LABELS.items())]),
                M(24, t("Start at login"), "check", starts_at_login(APP_ID)),
                *self.update_items(),
                M(6, kind="separator"),
                *self.dictation_items(),
                M(5, kind="separator"),
                M(32, t("Settings window…")),
                M(33, t("Settings in the web browser (for screen readers)…")),
                M(30, t("Open settings file")),
                M(31, t("Stop dictation"))]

    def microphone_items(self) -> list:
        M, ui = self.MenuItem, self.ui
        found = MICROPHONES.get()[:19]
        items = [M(480, t("System default"), "radio", not ui.microphone)]
        items += [M(self.MICROPHONE_IDS + i, name, "radio", key == ui.microphone) for i, (key, name) in enumerate(found)]
        if ui.microphone and not any(key == ui.microphone for key, _ in found):  # chosen, but not connected now
            items.append(M(479, t("{name} (not connected: the default is used)", name=ui.microphone), "radio", True,
                           enabled=False))
        return items

    def dictation_items(self) -> list:
        """Last dictation (type or copy it again, try it with another model), Recent dictations, and the
        comparison of models on recordings of your voice."""
        M, ui = self.MenuItem, self.ui
        worker = self.switch.worker if self.switch is not None else None
        recent = list(getattr(worker, "recent", ()))
        last = getattr(worker, "last", None)
        running = getattr(getattr(worker, "transcriber", None), "name", None)
        retry = [M(item_id, t("Try it with {model}", model=name)) for name, item_id in self.RETRY_IDS.items()
                 if name != running and models.installed(MODELS_DIR, name)] if last is not None else []
        last_items = [M(490, t("Type it again")), M(491, t("Copy it"))]
        if retry:
            last_items += [M(492, kind="separator"), *retry]
        recent_items = [M(500, t("Remember recent dictations (in memory only, until dictation stops)"), "check", ui.recent)]
        if recent:
            recent_items.append(M(501, kind="separator"))
            for i, (when, text, model) in enumerate(recent):
                shown = text if len(text) <= 60 else text[:57] + "…"
                recent_items.append(M(self.RECENT_IDS + i, t("Copy: {time} {text}", time=time.strftime("%H:%M", time.localtime(when)),
                                                             text=shown)))
        count = len(list(RECORDINGS_DIR.glob("*.wav"))) if RECORDINGS_DIR.is_dir() else 0
        compare = [M(530, t("Keep my dictations as audio for the comparison"), "check", ui.keep),
                   M(531, t("Compare the models on {count} recordings…", count=count), enabled=count > 0),
                   M(532, t("Delete the kept recordings"), enabled=count > 0)]
        return [M(49, t("Last dictation"), children=last_items, enabled=bool(recent)),
                M(50, t("Recent dictations"), children=recent_items),
                M(53, t("Compare models on your voice"), children=compare)]

    def update_items(self) -> list:
        M = self.MenuItem
        with self.lock:
            found = self.state["update"]
        items = [M(35, t("Install the update from {date}…", date=found.date))] if isinstance(found, update.Check) else []
        return items + [M(34, t("Checking for updates…") if found == "checking" else t("Check for updates"),
                          enabled=found != "checking")]

    def check_update(self) -> None:
        with self.lock:
            if self.state["update"] == "checking":
                return
            self.state["update"] = "checking"
        self.tray.refresh_menu()
        threading.Thread(target=self._check_update, name="update-check", daemon=True).start()

    def _check_update(self) -> None:
        result = update.check()
        log.info("update check: %s %s %s", result.state, result.sha[:7], result.error)
        with self.lock:
            self.state["update"] = result if result.state == "available" else None
        self.tray.refresh_menu()
        if result.state == "current":
            notify(t("Dictation is up to date"), t("This is the newest version (from {date}).", date=result.date))
        elif result.state == "available":
            notify(t("An update is available"), t("The version from {date}: {summary}. Install it from the menu: Install the "
                                                  "update.", date=result.date, summary=result.summary.rstrip(".")))
        else:
            notify(t("Could not check for updates"), update.problem(result))

    def install_update(self) -> None:
        with self.lock:
            found = self.state["update"]
        if not isinstance(found, update.Check):
            return
        try:
            update.start(found.sha, found.date)
        except OSError as e:
            log.warning("the update could not start: %s", e)
            notify(t("The update could not start"), str(e))
            return
        log.info("updating to %s (%s)", found.sha[:7], found.date)
        notify(t("Updating dictation"), t("Dictation stops for about a minute while the new version is installed, and "
                                          "says when it is back."))

    def update_finished(self, result: dict) -> None:
        """How an update ended (update.py's result, seen by the StateWatcher)."""
        log.info("update result: %s", result)
        with self.lock:
            self.state["update"] = None
        self.tray.refresh_menu()
        if result.get("ok"):
            notify(t("Dictation is updated"), t("This is now the version from {date}.", date=result.get("date", "?")))
        else:
            notify(t("The update did not work"), t("The previous version is back. The reason: {error}. Details are in {log}.",
                                                   error=t(str(result.get("error", "?"))), log=update.LOG_PATH))

    def how_to(self) -> str:
        return (t("Hold {key} to dictate, or tap it to start and stop", key=self.key_label()) if self.ui.tap
                else t("Hold {key} to dictate", key=self.key_label()))

    def key_label(self) -> str:
        """The key as the desktop reported it when it bound the shortcut, else from the settings."""
        with self.lock:
            key = self.state["key"] or self.ui.trigger
        try:  # (GNOME describes the shortcut the user approved as "Press KP_Delete")
            return keys.label(keys.parse(key.removeprefix("Press ")), sys.platform)
        except ValueError:
            return key  # a description we can't read: as the desktop wrote it

    def clicked(self, item_id: int) -> None:
        if item_id in (10, 11, 12):
            self.ui.set(language=("en", "sk", "auto")[item_id - 10])
        elif item_id == 20:
            self.ui.set(live=not self.ui.live)
        elif item_id == 21:
            self.ui.set(sounds=not self.ui.sounds)
        elif item_id == 22:
            self.ui.set(tap=not self.ui.tap)
        elif item_id == 23:
            self.ui.set(instant=not self.ui.instant)
        elif item_id == 24:
            self.toggle_start_at_login()
        elif item_id == 13:
            self.ui.set(detector="whisper" if self.ui.detector == "voxlingua" else "voxlingua")
        elif item_id == 26:
            self.ui.set(esc=not self.ui.esc)
        elif item_id == 434:
            self.ui.set(level=not self.ui.level)
        elif item_id in (460, 461, 462):
            self.ui.set(translate=TRANSLATIONS[item_id - 460])
        elif item_id == 480:
            self.ui.set(microphone="")
        elif self.MICROPHONE_IDS <= item_id < self.MICROPHONE_IDS + 19:
            found = MICROPHONES.get()
            if item_id - self.MICROPHONE_IDS < len(found):
                self.ui.set(microphone=found[item_id - self.MICROPHONE_IDS][0])
        elif 520 <= item_id < 520 + len(self.UNLOAD_LABELS):
            self.ui.set(unload_after=list(self.UNLOAD_LABELS)[item_id - 520])
        elif item_id in (490, 491) or self.RECENT_IDS <= item_id < self.RECENT_IDS + 10:
            worker = self.switch.worker if self.switch is not None else None
            index = 0 if item_id in (490, 491) else item_id - self.RECENT_IDS
            if worker is not None and index < len(worker.recent):
                text = worker.recent[index][1]
                worker.type_again(text) if item_id == 490 else worker.copy(text)
        elif item_id in self.RETRY_IDS.values() and self.switch is not None:
            self.switch.worker.retry(next(n for n, i in self.RETRY_IDS.items() if i == item_id))
        elif item_id == 500:
            self.ui.set(recent=not self.ui.recent)
            if not self.ui.recent and self.switch is not None:
                self.switch.worker.forget()
        elif item_id == 530:
            self.ui.set(keep=not self.ui.keep)
        elif item_id == 531:
            start_comparison()
        elif item_id == 532:
            delete_recordings()
            self.tray.refresh_menu()
        elif item_id in self.MODEL_IDS.values():
            name = next(n for n, i in self.MODEL_IDS.items() if i == item_id)
            self.ui.set(**{self.model_key(): name})
        elif item_id in (410, 411):
            self.ui.set(device="gpu" if item_id == 410 else "cpu")
        elif item_id in (450, 451):
            self.ui.set(classic=item_id == 450)
        elif item_id in (430, 431, 433):
            self.ui.set(big_panel=False, popup={430: "auto", 431: "on", 433: "off"}[item_id])
        elif item_id == 432:
            self.ui.set(big_panel=True)
        elif item_id == 421:
            self.ui.set(big_settings=not self.ui.big_settings)
        elif item_id in (32, 422):
            self.open_settings()
        elif item_id == 33:
            open_web_settings()
        elif item_id == 34:
            self.check_update()
        elif item_id == 35:
            self.install_update()
        elif item_id in (440, 441):
            self.ui.set(ui_language=list(i18n.LANGUAGES)[item_id - 440])
        elif item_id == 30:
            open_text_file(CONFIG_PATH)
        elif item_id == 31:
            if "INVOCATION_ID" in os.environ:  # running as the systemd service
                subprocess.Popen(["systemctl", "--user", "stop", "dictate.service"])
            else:  # started directly (an autostart entry, Windows, macOS)
                self.on_quit()

    def toggle_start_at_login(self) -> None:
        on = not starts_at_login(APP_ID)
        try:
            set_start_at_login(on, APP_ID)
        except OSError as e:
            log.warning("start at login: %s", e)
            notify(t("Could not change starting at login"), str(e))
            return
        self.ui.set(autostart=on)  # (the installers keep this choice; it also refreshes the menu)

    def push(self) -> None:
        with self.lock:
            s = dict(self.state)
        language = self.ui.language
        if s["recording"]:  # a press while a model loads still records
            icon, tip = "recording", t("Listening…")
        elif s["model_problem"] or s["key_problem"]:  # (kept apart: one being solved doesn't hide the other)
            icon, tip = "problem", s["model_problem"] or s["key_problem"]
        elif s["loading"]:
            icon, tip = "working", t("Loading the speech model…")
        elif s["busy"]:
            icon, tip = "working", t("Transcribing…")
        elif s["unloaded"]:
            icon, tip = "ready", self.how_to() + "\n" + t("The speech model was freed from memory; it loads again "
                                                           "when you dictate.")
        else:
            icon, tip = "ready", self.how_to()
        code = language.upper()
        if s["recording"]:
            if language == "auto" and s["detected"]:
                code = f"AUTO·{s['detected'].upper()}"
            label = f"● {code}"
            preview = s["preview"]  # what it hears right now, before it's settled enough to type
            if preview:
                label += f"  {'…' if len(preview) > 30 else ''}{preview[-30:]}"
        else:
            label = code
        tooltip = f"{tip}\n" + t("Language: {language}", language=language_name(language))
        if s["model"]:
            tooltip += "\n" + t("Model: {model}", model=s["model"])
        if s["download"]:
            tooltip += "\n" + t("Downloading {model}", model=s["download"])
        self.tray.set(icon=self.ICONS[icon], label=label, tooltip=tooltip)
        self.push_panel(s, code)
        self.write_status({"pid": os.getpid(), "tip": tip, "model": s["model"], "download": s["download"],
                           "gpu_available": self.switch.worker.transcriber.gpu_available if self.switch else None,
                           "key": self.key_label()})

    def push_panel(self, s: dict, code: str) -> None:
        """The big panel shows what is going on; event() shows how it ended."""
        if s["recording"]:
            title = (t("Listening — {language} (the speech model is still loading)", language=code) if s["loading"]
                     else t("Listening — {language}", language=code))
            message = {"show": True, "title": title, "mark": "dot", "text": s["preview"],
                       "accent": True}
            if s["level"] is not None and self.ui.level:  # how loud the microphone hears you, as a bar
                message["bar"] = s["level"]
        elif s["busy"]:
            message = {"show": True, "title": t("Transcribing…"), "text": s["preview"]}
            if s["working"]:  # the pop-up counts the seconds, against the estimate if there is one
                message["working"] = s["working"]
        elif self.panel_ongoing:  # ended without an outcome (e.g. a recording too short to use)
            message = {"show": True, "title": t("Transcribing…"), "text": s["preview"], "hide_after": 2}
        else:
            return
        self.panel_ongoing = "hide_after" not in message
        if message != getattr(self, "panel_last", None):
            self.panel_last = message
            self.panel.send(message)

    def write_status(self, status: dict) -> None:
        """STATUS_PATH: what the big settings window shows about the running dictation."""
        text = json.dumps(status)
        if text == self.status_text:
            return
        self.status_text = text
        try:
            tmp = STATUS_PATH.with_suffix(".tmp")
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(STATUS_PATH)
        except OSError as e:
            log.debug("cannot write %s: %s", STATUS_PATH, e)


class Controller:
    """Push-to-talk state machine; runs on the main thread.

    Hold the key to dictate while it is down, or tap it to dictate until the next press.

    GNOME repeats Activated while the key is held and drops Deactivated if a modifier changes
    mid-hold, so a missing release is inferred once repeats stop (only after repeats have
    actually been observed, and not after we typed during the hold, which ends the repeat).
    """
    TAP = 0.4  # released this soon after the press: a tap

    def __init__(self, cfg, ui: UiState, cues: Cues, worker: Worker, topbar):
        self.cfg, self.ui, self.cues, self.worker, self.topbar = cfg, ui, cues, worker, topbar
        self.hotkey = None  # the key's thread: arm_escape() lets Esc cancel while dictating (X11, Windows, macOS)
        self.events: queue.Queue = queue.Queue()
        self.repeat_on, self.delay, self.interval = keyboard_repeat()
        self.gap = max(0.6, 10 * self.interval)  # no repeat for this long: the key is up
        # IDLE, HOLD, LATCHED (tapped: recording until the next press), TAIL (released, recording the
        # tail), WAIT_RELEASE
        self.state = "IDLE"
        self.session: Session | None = None
        self.ids = itertools.count(1)
        self.t_press = self.last = self.t_release = 0.0
        self.reps = 0
        self.repeats_seen = False
        self.stopping = False  # the press that ended a tapped dictation is still down
        self.last_injection = 0.0

    def emit(self, kind: str, value=None) -> None:
        self.events.put((kind, value))

    def mark_injection(self) -> None:
        self.last_injection = time.monotonic()

    def run(self) -> int:
        while True:
            try:
                kind, value = self.events.get(timeout=None if self.state == "IDLE" else 0.03)
            except queue.Empty:
                kind = value = None
            if kind is not None:
                code = self.handle(kind, value)
                if code is not None:
                    return code
            self.tick(time.monotonic())

    def handle(self, kind: str, value):
        if kind == "press":
            now = value
            if self.state == "IDLE":
                self._start(now)
            elif self.state == "LATCHED":  # the press after a tap stops the dictation
                self.state, self.t_release, self.last, self.stopping = "TAIL", now, now, True
                self.cues.play("stop")
            elif self.state == "TAIL":
                if self.stopping:  # that press is still down (repeating)
                    self.last = now
                elif now - self.t_release < 0.12:  # key bounce: keep the same recording
                    self.state, self.last = "HOLD", now
                    self.session.key_up_at = 0.0
                else:
                    self._finish()
                    self._start(now)
            elif self.state == "HOLD":
                limit = self.gap if self.reps else self.delay + 0.25
                if self.repeat_on and now - self.last > limit and self.last_injection < self.t_press:
                    log.info("key release was not reported; stopping")  # this is a new press
                    self._finish()
                    self.state = "WAIT_RELEASE"
                else:
                    self.reps += 1
                    self.repeats_seen = True
                self.last = now
            elif self.state == "WAIT_RELEASE":
                self.last = now
        elif kind == "release":
            if self.state == "HOLD" and self.session is not None:
                self.session.key_up_at = value
            if self.state == "HOLD" and not self.reps and value - self.t_press < self.TAP and self.ui.tap:
                self.state = "LATCHED"  # a tap: keep dictating until the next press
                log.info("tapped: dictating until the next press")
            elif self.state == "HOLD":
                self.state, self.t_release = "TAIL", value
                self.cues.play("stop")
            elif self.state == "TAIL":
                self.stopping = False
            elif self.state == "WAIT_RELEASE":
                self.state = "IDLE"
        elif kind == "first_audio":
            if self.state in ("HOLD", "LATCHED"):
                self.cues.play("start")
            log.debug("microphone live %.0f ms after the key press", (value - self.t_press) * 1000)
        elif kind == "key_ready":  # value: the key, as the desktop or the config names it
            self.topbar.update(key_problem=None, key=value)
        elif kind == "key_lost":
            if self.state in ("HOLD", "LATCHED", "TAIL"):
                self._finish()
            self.state = "IDLE"
            self.topbar.update(key_problem=t("Waiting for the keyboard shortcut…"))
        elif kind == "not_approved":
            notify(t("Dictation shortcut was not approved"),
                   t("Run 'systemctl --user restart dictate' to see GNOME's dialog again."))
            return 3
        elif kind == "no_shortcuts":  # Wayland without the GlobalShortcuts portal (Sway, Hyprland, ...)
            command = f"{sys.executable} {Path(__file__).resolve()} --toggle"
            log.info("no global shortcuts on this desktop: bind a key to %s (or --start / --stop)", command)
            self.topbar.update(key_problem=t("This desktop has no keyboard shortcuts for apps: bind a key to {command} "
                                             "in its settings.", command=command))
        elif kind == "fatal":
            notify(t("Dictation stopped"), str(value))
            return 1
        elif kind == "quit":
            if self.session:
                self._discard()
            return 0
        elif kind == "cancel":  # the key is a modifier (Right Ctrl) and was used in a shortcut
            if self.state == "HOLD":
                log.info("another key went down with the dictation key: cancelled")
                self._discard()
                self.state = "WAIT_RELEASE"
        elif kind == "escape":  # Esc (while dictating), or `dictate --cancel`
            if self.state in ("HOLD", "LATCHED", "TAIL"):
                log.info("Esc: the dictation is cancelled")
                held = self.state == "HOLD"
                self._discard()
                self.cues.play("stop")
                self.topbar.event("cancelled", "")
                self.state = "WAIT_RELEASE" if held else "IDLE"
        elif kind == "remote":  # `dictate --toggle/--start/--stop/--cancel`, e.g. a desktop's own shortcut
            now = time.monotonic()
            if value == "start" or (value == "toggle" and self.state in ("IDLE", "WAIT_RELEASE")):
                if self.state == "WAIT_RELEASE":
                    self.state = "IDLE"
                self.handle("press", now)
                if value == "toggle" and self.state == "HOLD":  # (a toggle starts what the next one stops)
                    self.state = "LATCHED"
            elif value == "stop":
                self.handle("release", now)
            elif value == "toggle":
                self.handle("press", now)  # stops a latched dictation
                self.handle("release", now)
            elif value == "cancel":
                self.handle("escape", now)
        return None

    def tick(self, now: float) -> None:
        if self.state in ("HOLD", "LATCHED") and self.session is not None and hasattr(self.session.rec, "level"):
            self.topbar.show_level(self.session.rec.level())
        if self.state in ("HOLD", "LATCHED", "TAIL") and sleep_offset() - self.session.sleep_offset > 2:
            log.info("the computer slept during a recording; discarding it")
            self._discard()
            self.state = "IDLE"
        elif self.state == "TAIL" and now - self.t_release >= self.cfg.tail_ms / 1000:
            self._finish()
            self.state, self.stopping = ("WAIT_RELEASE" if self.stopping else "IDLE"), False
        elif self.state == "LATCHED" and now - self.t_press > self.cfg.max_seconds:
            log.info("maximum recording length reached")
            self.t_release = now
            self.cues.play("stop")
            self._finish()
            self.state = "IDLE"
        elif self.state == "HOLD":
            silent = now - self.last
            typed_during_hold = self.last_injection > self.t_press
            if self.repeat_on and self.repeats_seen and not typed_during_hold and (
                    (self.reps and silent > self.gap) or (not self.reps and silent > self.delay + 0.4)):
                log.info("key release was not reported; stopping")
                self.t_release = self.last + (self.interval if self.reps else self.delay)
                self._finish(trim_at=self.t_release + self.cfg.tail_ms / 1000)
                self.state = "IDLE"
            elif now - self.t_press > self.cfg.max_seconds:
                log.info("maximum recording length reached")
                self.t_release = now
                self._finish()
                self.state = "WAIT_RELEASE"
        elif self.state == "WAIT_RELEASE" and now - self.last > max(self.gap, 1.0):
            self.state = "IDLE"

    def _escape(self, on: bool) -> None:
        """Esc cancels while a dictation records (the menu's switch; where the key's thread can see it)."""
        arm = getattr(self.hotkey, "arm_escape", None)
        if arm is not None:
            try:
                arm(on and self.ui.esc)
            except Exception as e:
                log.debug("Esc could not be %s: %s", "armed" if on else "released", e)

    def _start(self, t: float) -> None:
        rec = new_recorder(self.emit, MICROPHONES.usable(self.ui.microphone))
        try:
            rec.start()
        except Exception as e:  # e.g. no pw-record, or no microphone (PortAudio)
            log.error("cannot start recording: %s", e)
            self.cues.play("error")
            return
        mode = self.ui.language
        instant = self.ui.live and self.ui.instant and getattr(self.worker.paster, "can_correct", False)
        self.session = Session(next(self.ids), rec, mode, self.ui.live, sleep_offset(), t_press=t, instant=instant,
                               language=None if mode == "auto" else mode, text=LiveText(self.cfg))
        self.state, self.t_press, self.last, self.reps = "HOLD", t, t, 0
        self.worker.begin(self.session)
        self.topbar.update(recording=True, detected=None, preview="", level=None)
        self._escape(True)

    def _finish(self, trim_at: float | None = None) -> None:
        s, self.session = self.session, None
        if s is None:
            return
        self._escape(False)
        t_first = s.rec.t_first
        audio = s.rec.stop()
        if trim_at is not None and t_first is not None:
            audio = audio[: max(0, int((trim_at - t_first) * RATE))]
        self.topbar.update(recording=False, level=None)
        if len(audio) < 0.3 * RATE:
            log.info("ignored a %.2f s recording", len(audio) / RATE)
            self.worker.drop(s)
            return
        t_release = self.t_release if self.t_release >= self.t_press else time.monotonic()
        prepare = getattr(getattr(self.worker, "paster", None), "prepare", None)
        if prepare:
            prepare(s)  # (the clipboard is saved while the dictation is transcribed)
        self.worker.end(s, audio, t_release)

    def _discard(self) -> None:
        s, self.session = self.session, None
        if s is not None:
            self._escape(False)
            s.rec.stop()
            self.worker.drop(s)
            self.topbar.update(recording=False, level=None)


def backend(cfg) -> str:
    if WINDOWS:
        return "windows"
    if MACOS:
        return "macos"
    if cfg.backend in ("wayland", "x11"):
        return cfg.backend
    return "wayland" if os.environ.get("XDG_SESSION_TYPE") == "wayland" else "x11"


def make_io(cfg):
    """For this desktop: the clipboard owner, the keyboard that presses the paste keys (None, with
    the reason, if it can't be created) and the thread class that reports the push-to-talk key."""
    kind = backend(cfg)
    if kind in ("windows", "macos"):
        platform = __import__(kind)
        selection, make_keyboard, hotkey = platform.Clipboard(), platform.Keyboard, platform.Hotkey
    elif kind == "wayland":
        selection, make_keyboard, hotkey = SelectionOwner(bridged=True), VirtualKeyboard, PortalShortcut
    else:
        selection, make_keyboard, hotkey = SelectionOwner(bridged=False), XTestKeyboard, X11Hotkey
    selection.start()
    try:
        return selection, make_keyboard(), None, hotkey
    except OSError as e:
        return selection, None, str(e), hotkey


def run_daemon(cfg) -> int:
    lock = single_instance()  # noqa: F841 (held for the life of the process)
    if lock is None:  # started again from the app menu: show the settings instead
        print("dictate is already running; opening its settings window")
        open_settings_window()
        return 0
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)  # the status, the sounds, the settings window's commands
    ui = UiState(cfg)
    transcription_follows_menu(cfg, ui)
    topbar = TopBar(ui)
    topbar.start()
    cues = Cues(lambda: ui.sounds, cfg.sound_volume)
    trigger = ui.trigger  # the menu's choice wins over config.toml's starting value
    cfg.trigger, cfg.shortcut_id = trigger, shortcut_id(cfg, trigger)
    selection, keyboard, no_keyboard, Hotkey = make_io(cfg)
    if not LINUX:  # PortAudio lists the devices once, slowly on Windows: not on the first key press
        threading.Thread(target=PortAudioRecorder.warm_up, name="audio-devices", daemon=True).start()
    if keyboard is None:
        log.error("cannot create the virtual keyboard: %s", no_keyboard)
        notify(t("Dictation can't type"), t("{problem}; text will only be copied.", problem=no_keyboard))
    transcriber = Transcriber(cfg)
    paster = Paster(cfg, selection, keyboard, no_keyboard)
    paster.start()
    worker = Worker(cfg, transcriber, paster, cues, topbar)
    switch = ModelSwitch(ui, worker, topbar)
    switch.start()  # the first load (after the GPU hung while loading, on the CPU: see Watchdog)
    worker.start()
    Watchdog(worker).start()
    topbar.switch = switch
    ui.listeners.append(switch.changed)
    ctl = Controller(cfg, ui, cues, worker, topbar)
    paster.on_inject = ctl.mark_injection
    paster.on_done = topbar.event
    topbar.on_quit = lambda: ctl.emit("quit")
    MICROPHONES.on_change = topbar.tray.refresh_menu
    MICROPHONES.get()  # (read now, in the background: the menu and the first key press have it)
    ControlServer(ctl.emit).start()  # dictate.py --toggle/--start/--stop/--cancel

    def key_changed():  # chosen in the settings window: the key's thread is set up anew
        if ui.trigger != trigger:
            log.info("the dictation key is now %s: restarting", ui.trigger)
            restart_self()
    ui.listeners.append(key_changed)
    StateWatcher(ui, ctl.emit, topbar.update_finished).start()
    ctl.hotkey = Hotkey(cfg, ctl.emit)
    ctl.hotkey.start()
    if MACOS:  # ask for the microphone now, not on the first key press
        from macos import ask_for_microphone
        threading.Thread(target=ask_for_microphone, args=(PortAudioRecorder.lock,), name="microphone",
                         daemon=True).start()
    try:
        if not getattr(topbar.tray, "needs_main_thread", False):
            return ctl.run()
        # macOS: the menu bar item runs on the main thread, the controller on another one.
        result = {}

        def control():
            try:
                result["code"] = ctl.run()
            finally:
                topbar.tray.stop()
        try:  # SIGTERM (Dictate.app quitting) arrives while AppKit's loop has the main thread
            from PyObjCTools import MachSignals
            MachSignals.signal(signal.SIGTERM, lambda *_: ctl.emit("quit"))
        except Exception as e:
            log.debug("no SIGTERM handler: %s", e)
        threading.Thread(target=control, name="control", daemon=True).start()
        topbar.tray.run()
        return result.get("code", 0)
    finally:
        if ctl.session:
            ctl.session.rec.stop()
        if keyboard:
            keyboard.close()
        STATUS_PATH.unlink(missing_ok=True)


def run_check(cfg) -> int:
    ok = True

    def report(name, good, detail="", required=True):
        nonlocal ok
        ok = ok and (bool(good) or not required)
        print(f"{'ok  ' if good else 'FAIL' if required else 'info'} {name}: {detail}", flush=True)

    report("python", True, f"{sys.version.split()[0]} ({sys.executable})")
    report("config", True, f"{CONFIG_PATH} ({'found' if CONFIG_PATH.exists() else 'defaults'})")
    ui = UiState(cfg)
    report("menu choices", True, f"language={ui.language}, live typing={ui.live}, sounds={ui.sounds}")
    try:
        platform, libs = preload_gpu_libraries()
    except OSError as e:
        report("GPU libraries", False, str(e))
        return 1
    if platform == "rocm":
        report("ROCm libraries", True, ", ".join(Path(p).name for p in libs))
        if LINUX:  # (Windows: the GPU devices line below says whether it works)
            gpu, code = amd_gpu()
            override = os.environ.get("HSA_OVERRIDE_GFX_VERSION")
            report("AMD GPU", bool(gpu and code), f"{gpu or 'not found'}, ROCm device code for {code or '?'}"
                   + (f" (HSA_OVERRIDE_GFX_VERSION={override})" if override else ""))
            kfd = os.access("/dev/kfd", os.R_OK | os.W_OK)
            report("/dev/kfd", kfd, "accessible" if kfd else "no access (README: Troubleshooting, AMD)")
    elif platform == "cuda":
        report("cuBLAS", len(libs) == 2, ", ".join(Path(p).name for p in libs))
    else:
        report("GPU libraries", True, "none installed: the model runs on the CPU")
    import ctranslate2
    count = ctranslate2.get_cuda_device_count()
    report("GPU devices", count > 0, f"{count} ({platform}, ctranslate2 {ctranslate2.__version__})",
           required=platform != "cpu")
    on_gpu = ui.device != "cpu" and platform != "cpu" and count > 0
    for kind, name in (("GPU", ui.gpu_model), ("CPU", ui.cpu_model)):
        report(f"{kind} model {name}", models.installed(MODELS_DIR, name), str(MODELS_DIR / name),
               required=on_gpu == (kind == "GPU"))
    have = sorted(p.name for p in MODELS_DIR.glob("*") if models.installed(MODELS_DIR, p.name)) if MODELS_DIR.exists() else []
    report("downloaded models", bool(have), ", ".join(have) or "none", required=False)
    import cppmodels
    gguf = models.is_gguf(ui.gpu_model if on_gpu else ui.cpu_model)
    if cppmodels.available():
        tc = cppmodels.engine()
        report("transcribe.cpp", True, f"{tc.native_version()} (Parakeet, Canary, the language detector)")
        gpus = cppmodels.describe_gpus()
        report("its graphics devices", bool(gpus), gpus or "none (Vulkan or Metal): Parakeet and Canary run on the "
               "processor", required=False)
    else:
        report("transcribe.cpp", False, "not installed: Parakeet, Canary and the language detector can't run",
               required=gguf or ui.detector == "voxlingua")
    report("language detector", models.installed(MODELS_DIR, models.DETECTOR),
           str(MODELS_DIR / models.DETECTOR) if models.installed(MODELS_DIR, models.DETECTOR)
           else "not downloaded: dictation downloads it (45 MB), Whisper's own detection meanwhile", required=False)
    if LINUX:
        check_linux(cfg, report)
    else:
        __import__(backend(cfg)).check(cfg, report)
    return 0 if ok else 1


def check_linux(cfg, report) -> None:
    wayland = backend(cfg) == "wayland"
    report("backend", True, f"{backend(cfg)} (session type {os.environ.get('XDG_SESSION_TYPE', '?')})")
    recorder = shutil.which("pw-record") or shutil.which("parecord")
    report("recorder", recorder is not None, recorder or "install pipewire-bin or pulseaudio-utils")
    if wayland:
        report("/dev/uinput", os.access("/dev/uinput", os.W_OK), "writable" if os.access("/dev/uinput", os.W_OK) else "not writable")
    try:
        from Xlib import display
        d = display.Display()
        detail = f"{d.get_display_name()}, vendor {d.display.info.vendor}"
        if wayland:
            report("XWayland", True, detail)
        else:  # X11 types with XTEST
            report("X11", d.has_extension("XTEST"), detail + (", XTEST" if d.has_extension("XTEST") else ", no XTEST"))
        d.close()
    except Exception as e:
        report("XWayland" if wayland else "X11", False, repr(e))
    try:
        from jeepney import DBusAddress, Introspectable
        from jeepney.bus_messages import message_bus
        from jeepney.io.blocking import open_dbus_connection
        with open_dbus_connection("SESSION") as conn:
            tray_host = dbus_call(conn, message_bus.NameHasOwner("org.kde.StatusNotifierWatcher"))[0]
            if wayland:
                portal = DBusAddress("/org/freedesktop/portal/desktop", bus_name="org.freedesktop.portal.Desktop")
                xml = dbus_call(conn, Introspectable(portal.object_path, portal.bus_name).Introspect())[0]
                for iface in ("org.freedesktop.host.portal.Registry", "org.freedesktop.portal.GlobalShortcuts"):
                    report(f"portal {iface.rsplit('.', 1)[1]}", f'"{iface}"' in xml, "present" if f'"{iface}"' in xml else "missing")
        locked = not tray_host and screen_locked()  # GNOME pauses its extensions while locked
        report("top-bar icon host", tray_host, "present" if tray_host
               else "paused while the screen is locked; the icon comes back on unlock" if locked
               else "missing; on GNOME, enable the AppIndicator extension to get the menu", required=not locked)
    except Exception as e:
        report("D-Bus", False, repr(e))
    desktop = Path.home() / f".local/share/applications/{APP_ID}.desktop"
    report("desktop file", desktop.exists(), str(desktop))
    if wayland:  # on X11 the key's auto-repeat is switched off while dictate runs
        repeat_on, delay, interval = keyboard_repeat()
        report("key repeat", True, f"{'on' if repeat_on else 'off'}, delay {delay * 1000:.0f} ms, interval {interval * 1000:.0f} ms")


def run_selftest(cfg, seconds: float, language: str) -> int:
    rec = new_recorder(lambda kind, value=None: None)
    print(f"Recording for {seconds:.0f} s: speak now...", flush=True)
    t_start = time.monotonic()
    rec.start()
    time.sleep(seconds)
    audio = rec.stop()
    transcriber = Transcriber(cfg)
    ui = UiState(cfg)
    started = time.monotonic()
    transcriber.load(ui.device, ui.gpu_model, ui.cpu_model)
    load_time = time.monotonic() - started
    started = time.monotonic()
    if language == "auto":
        language = transcriber.detect(audio)[0]
    segments = transcriber.run(audio, language)
    text = clean_text(" ".join(s.text.strip() for s in segments), cfg, language)
    asr = time.monotonic() - started
    live = f"{(rec.t_first - t_start) * 1000:.0f} ms" if rec.t_first else "never"
    db = lambda x: f"{20 * np.log10(max(x, 1e-9)):.0f} dBFS"
    peak, rms = (float(np.abs(audio).max()), float(np.sqrt(np.mean(audio ** 2)))) if audio.size else (0.0, 0.0)
    print(f"model: {transcriber.desc} (loaded in {load_time:.1f} s); language: {language}")
    print(f"microphone live after {live}; {len(audio) / RATE:.1f} s recorded (peak {db(peak)}, rms {db(rms)}); "
          f"transcribed in {asr:.2f} s")
    print(f"text: {text!r}" if text else "problem: no speech heard")
    return 0 if text else 1


def run_paste_test(cfg, text: str) -> int:
    lock = lock_or_exit()  # noqa: F841
    selection, keyboard, no_keyboard, _ = make_io(cfg)
    if keyboard is None:
        print(f"cannot press the paste keys: {no_keyboard}")
        return 1
    paster = Paster(cfg, selection, keyboard, no_keyboard)
    for i in range(5, 0, -1):
        print(f"Pasting into the focused window in {i}...", flush=True)
        time.sleep(1)
    session = Session(0, None, "en", False, sleep_offset(), language="en", t_release=time.monotonic())
    paster.paste(PasteItem(clean_text(text, cfg), session, final=True))
    time.sleep(1.0)  # let mutter copy the restored clipboard before we exit
    keyboard.close()
    return 0


def run_portal_test(cfg, seconds: float) -> int:
    lock = lock_or_exit()  # noqa: F841
    events: queue.Queue = queue.Queue()
    PortalShortcut(cfg, lambda kind, value=None: events.put((kind, value, time.monotonic()))).start()
    print(f"Binding {cfg.trigger!r}; click Add if GNOME asks. Then press, hold and release the key "
          f"(listening for {seconds:.0f} s).", flush=True)
    end, last = time.monotonic() + seconds, None
    while time.monotonic() < end:
        try:
            kind, value, t = events.get(timeout=0.2)
        except queue.Empty:
            continue
        gap = f"+{(t - last) * 1000:.0f} ms" if last is not None else ""
        print(f"{kind:13} {gap:>10}  {value if kind in ('key_ready', 'not_approved') else ''}", flush=True)
        last = t
        if kind == "not_approved":
            return 3
    return 0


def read_line(prompt: str) -> str:
    """A line typed in the terminal; "" (the default) when input has ended, as it has at once when
    it comes from NUL on Windows, which counts as a terminal there."""
    try:
        return input(prompt).strip()
    except EOFError:
        print()
        return ""


def ask(question: str, options: list[tuple[str, str]], default: str, env: str | None = None,
        note: str = "recommended") -> str:
    """A multiple-choice question in the terminal; Enter takes the default (the recommendation, or
    the current choice when updating). The environment variable `env`, or having no terminal,
    answers it without asking."""
    keys = [key for key, _ in options]
    preset = os.environ.get(env or "", "").strip()
    if preset in keys:
        print(f"{question} {preset} ({env})")
        return preset
    if preset:
        print(t("{name}={value!r} is not one of: {choices}", name=env, value=preset, choices=", ".join(keys)))
    if not sys.stdin or not sys.stdin.isatty():
        print(f"{question} {default}")
        return default
    print(f"\n{question}")
    for i, (key, label) in enumerate(options, 1):
        print(f"  {i}) {label}" + (f"   <- {t(note)}" if key == default else ""))
    while True:
        answer = read_line(t("Type 1-{last} and Enter, or just Enter for {default}: ", last=len(options),
                             default=keys.index(default) + 1))
        if not answer:
            return default
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return keys[int(answer) - 1]
        if answer in keys:
            return answer
        print(t("Please type one of the numbers, or just press Enter."))


def ensure_config(cpu_only: bool) -> None:
    """Create config.toml from config.example.toml if there is none; keep an existing one."""
    if CONFIG_PATH.exists():
        print(t("Keeping your settings file {path}", path=CONFIG_PATH))
        return
    example = Path(__file__).resolve().parent / "config.example.toml"
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    text = example.read_text(encoding="utf-8") if example.exists() else ""
    if cpu_only:  # a CPU can't keep up with repeated live passes
        text += ("\n# No usable GPU found at install time: the model runs on the CPU and live typing "
                 "starts off.\nlive_typing = false\n")
    CONFIG_PATH.write_text(text, encoding="utf-8")
    print(t("Created the settings file {path}", path=CONFIG_PATH))


def previous_setup() -> bool:
    """Whether this computer was set up before, so an update keeps its choices. Installs from before
    the choosable models made only the settings file; state.json holds what the menu chose."""
    return CONFIG_PATH.exists() or STATE_PATH.exists()


def ask_key(hw, current: str | None = None) -> str:
    """The push-to-talk key: suggested for this keyboard (or the current one, when updating), or any
    key or combination typed in."""
    if MACOS:  # MacBooks have no numpad; Left Option still types @ # { } on Slovak layouts
        options = [("Alt_R", t("Right Option (⌥)")), ("Super_R", t("Right Command (⌘)")),
                   ("KP_Delete", t("numpad . (a keyboard with a numpad)"))]
        default = "Alt_R"
    elif LINUX and os.environ.get("XDG_SESSION_TYPE") == "wayland":  # the desktop's dialog can change it
        options, default = [("KP_Delete", t("numpad Del / .   (keyboards with a numpad)"))], "KP_Delete"
    else:
        options = [("KP_Delete", t("numpad Del / .   (keyboards with a numpad)")),
                   ("Control_R", t("Right Ctrl        (laptops; it still works in shortcuts)"))]
        default = "Control_R" if hw.laptop else "KP_Delete"
    if current and current not in [key for key, _ in options]:
        options.insert(0, (current, keys.label(keys.parse(current), sys.platform)))
    options.append(("other", t("another key or a combination, typed in (e.g. F13, Ctrl+Alt+D)")))
    question = (t("Which key do you hold to dictate? (On Wayland the desktop then shows its own dialog to approve or "
                  "change it.)") if LINUX else t("Which key do you hold to dictate?"))
    preset = os.environ.get("DICTATE_KEY", "").strip()
    if preset and valid_trigger(preset):
        print(f"{question} {keys.parse(preset)} (DICTATE_KEY)")
        return str(keys.parse(preset))
    default = current or default
    choice = ask(question, options, default, note="current" if current else "recommended")
    if choice != "other":
        return choice
    while True:
        text = read_line(t("Type the key or combination (Enter for the suggestion): "))
        if not text:
            return default
        try:
            return str(parse_trigger(text))
        except ValueError as e:
            print(f"  {e}")


def run_setup(cfg, gpu: str) -> int:
    """The installers' shared part: questions with suggestions for this computer, the model
    downloads, the settings file and the menu choices. Ends by loading the model once. Run again
    (an update), it keeps the current choices unless the user chooses again; an environment
    variable (DICTATE_LANGUAGE, DICTATE_MODEL, DICTATE_KEY, DICTATE_LARGE_UI) changes only its own."""
    if gpu == "auto":  # what the installed GPU libraries say
        gpu = {"cuda": "nvidia", "rocm": "amd"}.get(preload_gpu_libraries()[0], "none")
    ui = UiState(cfg)
    # The installer asked this first (before anything else, in its own words): menus and messages.
    ui_language = os.environ.get("DICTATE_UI_LANGUAGE", "").strip()
    ui_language = ui_language if ui_language in i18n.LANGUAGES else ui.ui_language
    i18n.set_language(ui_language)
    hw = models.probe(None if gpu == "none" else gpu)
    print(t("This computer: {hardware}", hardware=hw.describe()))
    previous = previous_setup()
    note = "current" if previous else "recommended"
    on_gpu = gpu != "none" and ui.device != "cpu"
    keep = previous and ask(
        t("Your current choices: language {language}, model {model}, key {key}.", language=language_name(ui.language),
          model=ui.gpu_model if on_gpu else ui.cpu_model, key=keys.label(keys.parse(ui.trigger), sys.platform)),
        [("keep", t("keep them")), ("change", t("choose again"))], "keep", "DICTATE_KEEP") == "keep"

    def asked(env: str) -> bool:  # not kept: asked, or answered by its environment variable
        return not keep or bool(os.environ.get(env, "").strip())

    language = ui.language
    if asked("DICTATE_LANGUAGE"):
        language = ask(t("Which language will you dictate?"),
                       [("en", t("English")), ("sk", t("Slovak (Slovenčina)")),
                        ("auto", t("Both: English or Slovak, detected each time"))],
                       ui.language if previous else "auto" if ui_language == "sk" else "en", "DICTATE_LANGUAGE", note)
    device, gpu_model, cpu_model = models.recommend(hw, language)
    suggested = gpu_model or cpu_model
    if previous:  # where it runs, and the model of the other device, stay as they are
        device, gpu_model, cpu_model = ("gpu" if on_gpu else "cpu"), (ui.gpu_model if gpu != "none" else None), ui.cpu_model
        # Once (2026-12): an install without a graphics card moves to Parakeet Ultra, 5x faster than
        # large-v3-turbo on a processor and better in Slovak too (where small and base had little); the
        # menu switches back. With a graphics card the model stays until it's tried on the user's voice.
        if (keep and gpu == "none" and not ui.parakeet_offered and cpu_model in models.MODELS
                and not models.is_gguf(cpu_model) and models.cpu_model_for(hw, language) == "parakeet-ultra"):
            print(t("This computer now uses the Parakeet Ultra model ({size}): faster and more accurate on a "
                    "processor than {model}. The menu's Speech model switches back.", size=models.size_label(
                        "parakeet-ultra"), model=cpu_model))
            cpu_model = "parakeet-ultra"
    if asked("DICTATE_MODEL"):
        current = gpu_model if device == "gpu" else cpu_model
        options = [(name, f"{name:<15}{models.size_label(name):>8}   {t(info)}"
                    + ("   " + t("(suggested for this computer)") if name == suggested != current else ""))
                   for name, (_, _, info) in models.MODELS.items()]
        if current not in models.MODELS:  # a model of your own
            options.insert(0, (current, f"{current:<15}{'':>8}   " + t("your own model")))
        question = (t("Which speech model? It runs on the graphics card; bigger models are more accurate but slower.")
                    if device == "gpu" else
                    t("Which speech model? It runs on the processor (no usable graphics card); bigger models are more "
                      "accurate but slower.") if gpu == "none" else
                    t("Which speech model? It runs on the processor; bigger models are more accurate but slower."))
        chosen = ask(question, options, current, "DICTATE_MODEL", note)
        if device == "gpu":
            gpu_model = chosen
        else:
            cpu_model = chosen
    trigger = ask_key(hw, ui.trigger if previous else None) if asked("DICTATE_KEY") else ui.trigger
    large_now = "both" if ui.big_settings else "panel" if ui.big_panel else "off"
    large = large_now
    if asked("DICTATE_LARGE_UI"):
        large = ask(t("Large text, for low vision? (Size and colours can be changed later in the settings window.)"),
                    [("off", t("no")), ("panel", t("a big status panel while dictating")),
                     ("both", t("the big panel, and a big settings window when you click the tray icon"))],
                    large_now if previous else "off", "DICTATE_LARGE_UI", note)
    ensure_config(cpu_only=device == "cpu")
    ui = UiState(load_config())
    changes = {"language": language, "cpu_model": cpu_model, "trigger": trigger, "ui_language": ui_language,
               "parakeet_offered": True}
    if gpu_model:
        changes["gpu_model"] = gpu_model
    if large != large_now:
        changes.update(big_panel=large != "off", big_settings=large == "both")
    if not previous and gpu != "none" and device == "cpu":  # a graphics card too small for the models
        changes["device"] = "cpu"
    ui.set(**changes)
    return finish_setup(gpu_model if device == "gpu" else None, cpu_model)


def finish_setup(gpu_model: str | None, cpu_model: str) -> int:
    # (the language detector too, 45 MB: auto-detect uses it, and Canary can't do without it)
    for name in dict.fromkeys([*(m for m in (gpu_model, cpu_model) if m), models.DETECTOR]):
        if models.installed(MODELS_DIR, name):
            print(t("The {model} model is already downloaded", model=name))
        elif name in models.MODELS or name == models.DETECTOR:
            print(t("Downloading the {model} model ({size})…", model=name, size=models.size_label(name)), flush=True)
            try:
                models.download(MODELS_DIR, name)
            except Exception as e:
                if name != models.DETECTOR:
                    raise
                print(f"  {e} (Whisper's own detection is used meanwhile; dictation downloads it later)")
    stopped = stop_for_check()
    print("\n" + t("Loading the model once to check it:"), flush=True)
    code = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--check-model"]).returncode
    if code and stopped:  # (the installer stops here, so the dictation that ran comes back)
        try:
            update.restart_dictation(lambda text: None)
        except (OSError, subprocess.SubprocessError):
            pass
    return code


def stop_for_check() -> bool:
    """Stop the dictation that runs, so the check has the graphics card (or a laptop's memory) to
    itself as dictation will; the installers start it again at the end. Left alone when they won't
    (DICTATE_NO_AUTOSTART)."""
    pid = update.running_pid()
    if not pid or os.environ.get("DICTATE_NO_AUTOSTART") == "1":
        return False
    print(t("Dictation stops while the model is checked; the installer starts it again."), flush=True)
    if LINUX and update.UNIT.is_file():  # (Restart=on-failure: a dictation that quits stays stopped too)
        try:
            subprocess.run(["systemctl", "--user", "stop", "dictate.service"], capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            pass
    for i in range(40):
        if not update.alive(pid):
            return True
        if i == 0:  # not the service's (or no systemd): asked the way the settings window's Stop button does
            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            COMMAND_PATH.write_text("quit\n", encoding="utf-8")
        time.sleep(0.5)
    COMMAND_PATH.unlink(missing_ok=True)  # (not read: the dictation started at the end mustn't quit at once)
    return True


def run_download(names: list[str]) -> int:
    for name in names:
        if name not in models.MODELS and name != models.DETECTOR:
            print(f"Unknown model {name!r}; available: {', '.join([*models.MODELS, models.DETECTOR])}")
            return 2
        if models.installed(MODELS_DIR, name):
            print(f"{name}: already downloaded")
            continue
        print(f"Downloading {name} ({models.size_label(name)})…", flush=True)
        models.download(MODELS_DIR, name)
    return 0


def run_check_model(cfg) -> int:
    """Load the chosen model the way dictation does and time one pass of a short dictation's size."""
    ui = UiState(cfg)
    tr = Transcriber(cfg)
    started = time.monotonic()
    try:
        tr.load(ui.device, ui.gpu_model, ui.cpu_model)
    except Exception as e:
        print(f"FAIL model: {e}")
        return 1
    loaded = time.monotonic() - started
    noise = np.random.default_rng(1).standard_normal(5 * RATE).astype(np.float32) * 0.01
    started = time.monotonic()
    if tr.engine is not None:  # Parakeet, Canary
        tr.engine.run(noise, "en")
    else:
        list(tr.model.transcribe(noise, language="en", vad_filter=False, without_timestamps=True, max_new_tokens=24,
                                 beam_size=cfg.cpu_beam_size if tr.on_cpu else cfg.beam_size)[0])
    print(f"ok   model: {tr.desc}, loaded in {loaded:.1f} s; a pass for a short dictation takes about "
          f"{time.monotonic() - started:.1f} s")
    if tr.on_cpu and ui.device != "cpu" and tr.gpu_available:
        print("note " + t("the GPU could not be used, so the model runs on the CPU (the log has the reason)"))
    return 0


def open_log():
    """dictate.log for appending (UTF-8, line by line); the previous one is kept once it passes 5 MB."""
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        if LOG_PATH.stat().st_size > 5_000_000:
            LOG_PATH.replace(LOG_PATH.with_name(LOG_PATH.name + ".1"))
    except OSError:
        pass
    return open(LOG_PATH, "a", encoding="utf-8", buffering=1)


def main() -> int:
    parser = argparse.ArgumentParser(description="Hold numpad Del to dictate (push-to-talk speech-to-text).")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="check GPU, models, microphone tools, X11, portal")
    mode.add_argument("--selftest", type=float, metavar="SECONDS", help="record and transcribe, print timings")
    mode.add_argument("--paste-test", metavar="TEXT", help="paste TEXT into the focused window after 5 s")
    mode.add_argument("--portal-test", type=float, nargs="?", const=30, metavar="SECONDS",
                      help="bind the key and print press/release events")
    mode.add_argument("--setup", action="store_true", help="choose language and model, download it (installers)")
    mode.add_argument("--download", nargs="+", metavar="MODEL", help=f"download models: {', '.join(models.MODELS)}")
    mode.add_argument("--check-model", action="store_true", help="load the chosen model and time one pass")
    mode.add_argument("--start-at-login", choices=("saved", "off"),
                      help="installers: start at login as last chosen in the menu (on at first), or not")
    for command, what in (("toggle", "start dictating, or stop (for your own keyboard shortcut)"),
                          ("start", "as the dictation key going down (bind to a key's press)"),
                          ("stop", "as the dictation key going up (bind to the same key's release)"),
                          ("cancel", "throw the running dictation away")):
        mode.add_argument(f"--{command}", action="store_true", help=f"to the running dictation: {what}")
    mode.add_argument("--compare", action="store_true",
                      help="run every downloaded model on the kept recordings and open a page comparing them")
    parser.add_argument("--gpu", choices=("auto", "nvidia", "amd", "none"), default="auto",
                        help="the GPU the installer found, for --setup")
    parser.add_argument("--language", choices=sorted(LANGUAGES), default="en", help="language for --selftest")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging (includes transcripts)")
    args = parser.parse_args()

    if sys.stderr is None:  # pythonw.exe on Windows has no console: log to a file
        sys.stdout = sys.stderr = open_log()
    if args.setup or args.download:  # set before anything imports huggingface_hub
        os.environ["HF_HUB_OFFLINE"] = "0"
        os.environ["HF_HUB_VERBOSITY"] = "error"  # not "unauthenticated requests" warnings
    under_systemd = "INVOCATION_ID" in os.environ
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(message)s" if under_systemd
                        else "%(asctime)s.%(msecs)03d %(levelname)s %(message)s", datefmt="%H:%M:%S")
    for noisy in ("faster_whisper", "httpx", "huggingface_hub"):
        logging.getLogger(noisy).setLevel(logging.ERROR if noisy == "huggingface_hub" else logging.WARNING)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    cfg = load_config()
    global APP_ID
    APP_ID = cfg.app_id
    if args.check:
        return run_check(cfg)
    if args.selftest is not None:
        return run_selftest(cfg, args.selftest, args.language)
    if args.paste_test is not None:
        return run_paste_test(cfg, args.paste_test)
    if args.portal_test is not None:
        return run_portal_test(cfg, args.portal_test)
    if args.setup:
        return run_setup(cfg, args.gpu)
    if args.download:
        return run_download(args.download)
    if args.check_model:
        return run_check_model(cfg)
    if args.start_at_login:
        ui = UiState(cfg)
        i18n.set_language(ui.ui_language)
        return run_start_at_login(cfg, args.start_at_login == "saved" and ui.autostart)
    for command in control.COMMANDS:  # (usually handled before the imports, at the top)
        if getattr(args, command):
            return control.main(command)
    if args.compare:
        import compare
        return compare.main(sys.modules[__name__], cfg)
    return run_daemon(cfg)


if __name__ == "__main__":
    sys.exit(main())
