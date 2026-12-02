"""Windows code that can be checked anywhere: the Win32 structure sizes (a wrong INPUT size makes
SendInput fail silently) and the keyboard hook's decisions for made-up key events: numpad Del with
NumLock on and off, the Delete key, repeats, combinations, Right Ctrl used in a shortcut, keys sent by
programs (ours pass, others count), modifiers whose release the hook missed (Win+L), a missed release
of our own key, and Alt combinations that must not open menus.

    python3 tests/unit_windows.py        (any 64-bit Python 3.11+)
"""
import ctypes
import re
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import windows as w  # noqa: E402

checks = []


def check(name, got, want):
    checks.append((name, got == want, got, want))


check("sizeof(INPUT) (SendInput needs 40)", ctypes.sizeof(w.INPUT), 40)
check("sizeof(KEYBDINPUT)", ctypes.sizeof(w.KEYBDINPUT), 24)
check("sizeof(KBDLLHOOKSTRUCT)", ctypes.sizeof(w.KBDLLHOOKSTRUCT), 24)
check("sizeof(MSG)", ctypes.sizeof(w.MSG), 48)
check("ki at offset 8 in INPUT", w.INPUT.u.offset, 8)

sent = []
w.send = lambda inputs: sent.append([(i.u.ki.wVk, bool(i.u.ki.dwFlags & w.KEYEVENTF_KEYUP)) for i in inputs]) or len(inputs)


def hook(trigger):
    events = []
    h = w.Hotkey(SimpleNamespace(trigger=trigger), lambda kind, value=None: events.append(kind))
    h.modifiers = lambda: set(h.mods)  # as if Windows agreed with what the hook saw
    return h, events


def key(vk, scan, extended=False):
    return SimpleNamespace(vkCode=vk, scanCode=scan, flags=w.LLKHF_EXTENDED if extended else 0)


h, events = hook("KP_Delete")
NUMPAD_DEL, NUMPAD_DOT, DELETE = key(0x2E, 0x53), key(0x6E, 0x53), key(0x2E, 0x53, extended=True)
check("numpad Del (NumLock off) taken", h._key(NUMPAD_DEL, True), True)
check("repeat taken, reported once", (h._key(NUMPAD_DEL, True), events), (True, ["press"]))
check("the Delete key passes", h._key(DELETE, True), False)
check("release taken", (h._key(NUMPAD_DEL, False), events), (True, ["press", "release"]))
check("numpad . (NumLock on) is the same key", (h._key(NUMPAD_DOT, True), h._key(NUMPAD_DOT, False)), (True, True))
check("with Shift held it passes (Shift+numpad Del)", (h._key(key(0xA0, 0x2A), True), h._key(NUMPAD_DEL, True)),
      (False, False))

h, events = hook("Ctrl+Alt+D")
LCTRL, LALT, LSHIFT, D = key(0xA2, 0x1D), key(0xA4, 0x38), key(0xA0, 0x2A), key(0x44, 0x20)
h._key(LCTRL, True)
h._key(LALT, True)
check("Ctrl+Alt+D taken", (h._key(D, True), events), (True, ["press"]))
check("released with D", (h._key(D, False), events), (True, ["press", "release"]))
h._key(LSHIFT, True)
check("Ctrl+Alt+Shift+D is not it", h._key(D, True), False)

h, events = hook("Control_R")
RCTRL, C = key(0xA3, 0x1D, extended=True), key(0x43, 0x2E)
check("Right Ctrl alone taken", (h._key(RCTRL, True), events), (True, ["press"]))
check("Right Ctrl+C: cancelled, Ctrl and C replayed", (h._key(C, True), events, sent[-1]),
      (True, ["press", "cancel"], [(0xA3, False), (0x43, False)]))
check("C's release passes", h._key(C, False), False)
check("Right Ctrl's release passes (the system saw its press)", (h._key(RCTRL, False), events[-1]), (False, "release"))
check("next time it is taken again", h._key(RCTRL, True), True)

h, events = hook("KP_Delete")  # Win+L: Win went up on the lock screen, where the hook can't see
h._key(key(0x5B, 0x5B, extended=True), True)
h.modifiers = lambda: set()  # but Windows knows it is up
check("after Win+L, numpad Del still works", (h._key(NUMPAD_DEL, True), events), (True, ["press"]))
t = h.last_seen
h.tick(t + 1.0)
check("a held key that repeats stays down", events, ["press"])
h.tick(t + 2.0)
check("one that stopped repeating went up unseen: released", (events, h.down), (["press", "release"], False))
h._key(SimpleNamespace(vkCode=0x2E, scanCode=0x53, flags=0x10), True)  # sent by a program: no repeats
h.tick(h.last_seen + 5)
check("a press sent by a program is not released early", h.down, True)

h, events = hook("Alt+F12")
h._key(LALT, True)
check("Alt+F12 taken, with a key that keeps Alt from opening a menu",
      (h._key(key(0x7B, 0x58), True), sent[-1]), (True, [(0xE8, False), (0xE8, True)]))

# The hook itself: our own key events (marked) go on untouched; a key another program sends (a key
# remapper, an on-screen keyboard) counts like a real one.
w.user32 = lambda: SimpleNamespace(CallNextHookEx=lambda *args: 0)
h, events = hook("KP_Delete")
INJECTED = 0x10
ours = w.KBDLLHOOKSTRUCT(vkCode=0x2E, scanCode=0x53, flags=INJECTED, dwExtraInfo=w.MARK)
theirs = w.KBDLLHOOKSTRUCT(vkCode=0x2E, scanCode=0x53, flags=INJECTED, dwExtraInfo=0)
check("our own numpad Del passes", (h._callback(0, w.WM_KEYDOWN, ctypes.addressof(ours)), events), (0, []))
check("one sent by another program is taken", (h._callback(0, w.WM_KEYDOWN, ctypes.addressof(theirs)), events),
      (1, ["press"]))

# install.ps1's pins for the Windows ARM64 build of CTranslate2 (packaging/windows-arm64): a release
# for the version requirements.txt asks for, a real checksum, and the build script knows that version.
ROOT = Path(__file__).resolve().parent.parent
ps1 = (ROOT / "install.ps1").read_text(encoding="ascii")
version = re.search(r"^ctranslate2==([0-9.]+)", (ROOT / "requirements.txt").read_text(), re.M)[1]
release = re.search(r'^\$Ct2Arm64Release = "([^"]+)"', ps1, re.M)[1]
sha256 = re.search(r'^\$Ct2Arm64Sha256 = "([^"]+)"', ps1, re.M)[1]
check("install.ps1: the ARM64 release is for requirements.txt's ctranslate2",
      release.rsplit("/", 1)[-1].startswith(f"ctranslate2-{version}-"), True)
check("install.ps1: the ARM64 wheel's SHA-256 is set", bool(re.fullmatch("[0-9a-f]{64}", sha256)) and set(sha256) != {"0"}, True)
check("build-ctranslate2.ps1 has the commit of that version",
      f'"{version}" = "' in (ROOT / "packaging/windows-arm64/build-ctranslate2.ps1").read_text(encoding="ascii"), True)

for name, good, got, want in checks:
    print(f"{'ok  ' if good else 'FAIL'} {name}" + ("" if good else f": got {got!r}, want {want!r}"))
sys.exit(0 if all(c[1] for c in checks) else 1)
