"""The newer menu features without a desktop, a microphone or a model: recent dictations (copy, type
again, try the last one with another model), freeing the model's memory when idle, the microphone list
and level, Esc and dictate.py --toggle/--start/--stop/--cancel reaching the controller (through the
control socket on Linux and macOS, the command file on Windows), and the comparison page.

    python3 tests/unit_comfort.py        (the app's Python: numpy)
"""
import os
import sys
import tempfile
import time
import types
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp(prefix="dictate-test-"))
os.environ.update(XDG_STATE_HOME=str(TMP / "state"), XDG_CONFIG_HOME=str(TMP / "config"), XDG_RUNTIME_DIR=str(TMP),
                  LOCALAPPDATA=str(TMP), HOME=str(TMP), USERPROFILE=str(TMP))
import compare  # noqa: E402
import control  # noqa: E402
import dictate as d  # noqa: E402

RATE = d.RATE
NS = types.SimpleNamespace
checks, notes = [], []
d.notify = lambda summary, body="": notes.append((summary, body))


def check(name, got, want):
    checks.append((name, got == want, got, want))


def wait_for(condition, seconds=5.0):
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(0.02)
    return condition()


class Collect:
    def __init__(self):
        self.items = []

    def put(self, item):
        self.items.append(item)


class Top(d.Quiet):
    def __init__(self):
        self.updates = []

    def update(self, **changes):
        self.updates.append(changes)


cfg = d.load_config()
cfg.trailing_space = True
tr = d.Transcriber(cfg)
tr.name = "large-v3-turbo"
paster, top = Collect(), Top()
worker = d.Worker(cfg, tr, paster, d.Cues(lambda: False, 0.5), top)

# --- recent dictations: in memory only, the newest first, at most five ---
for i in range(7):
    s = d.Session(i, None, "en", False, 0.0, language="en")
    s.audio = np.full(RATE, i / 10, np.float32)
    worker.remember(f"Dictation {i}. ", s)
check("the last five dictations are kept, newest first", [r[1] for r in worker.recent],
      [f"Dictation {i}." for i in (6, 5, 4, 3, 2)])
check("... with the model that wrote them", worker.recent[0][2], "large-v3-turbo")
check("... and the last one's audio, to try another model on", round(float(worker.last.audio[0]), 3), 0.6)
check("... the menu hears of it", top.updates[-1], {"recent": 5})
worker.copy(worker.recent[0][1])
check("Copy: onto the clipboard, and left there", (paster.items[-1].text, paster.items[-1].copy_only),
      ("Dictation 6.", True))
worker.type_again("Dictation 6.")
check("Type it again: typed after the menu has closed (half a second)",
      wait_for(lambda: len(paster.items) == 2, 2.0) and (paster.items[-1].text, paster.items[-1].final), ("Dictation 6. ", True))
cfg.recent_dictations = False
worker.remember("Not kept.", s)
check("switched off: nothing more is kept", worker.recent[0][1], "Dictation 6.")
worker.forget()
check("... and the menu's switch forgets them", (list(worker.recent), worker.last), ([], None))
cfg.recent_dictations = True


# --- try the last dictation with another model ---
class Other:
    """Stands in for a second Transcriber that _retry loads beside the running one."""
    loaded = []

    def __init__(self, cfg):
        self.name, self.desc, self.writes_language = None, "stand-in", False

    def load(self, device, gpu_model, cpu_model):
        self.name = gpu_model
        Other.loaded.append((device, gpu_model))

    def detect(self, audio, allowed=d.AUTO_LANGUAGES):
        return "sk", 0.9

    def run(self, audio, language, **kw):
        return [NS(text=" Ahoj, toto je test.")]

    def translation(self, language):
        return None

    def unload(self):
        Other.loaded.append("unloaded")


real_transcriber = d.Transcriber
d.Transcriber = Other
s = d.Session(9, None, "auto", False, 0.0)
s.audio = np.zeros(2 * RATE, np.float32)
worker.remember("Ahoj, toto je test.", s)
worker.choice = ("gpu", "large-v3-turbo", "parakeet-ultra")
worker._retry("canary-1b-v2")
d.Transcriber = real_transcriber
check("Try it with Canary: loaded beside the running model, on the menu's device, then freed",
      Other.loaded, [("gpu", "canary-1b-v2"), "unloaded"])
check("... its text goes on the clipboard and into the recent dictations, with its model",
      (paster.items[-1].text, paster.items[-1].copy_only, worker.recent[0][1:]),
      ("Ahoj, toto je test.", True, ("Ahoj, toto je test.", "canary-1b-v2")))
check("... and a notification shows it", notes[-1], ("canary-1b-v2 heard this (it is on the clipboard):",
                                                    "Ahoj, toto je test."))


# --- freeing the model's memory when dictation isn't used ---
tr.ready.set()
cfg.unload_after_minutes = 5
worker.used_at = time.monotonic() - 299
check("not before the minutes have passed", worker._unload_due(), False)
worker.used_at = time.monotonic() - 301
check("after them it is due", worker._unload_due(), True)
worker.active = NS()
check("... not during a dictation", worker._unload_due(), False)
worker.active = None
cfg.unload_after_minutes = 0
check("... never when switched off (the default)", worker._unload_due(), False)
cfg.unload_after_minutes = 5
freed = []
tr.unload = lambda: freed.append(True) or tr.ready.clear()
worker._unload()
check("freed: the model's memory goes, the tray says so", (freed, worker.unloaded, top.updates[-1]),
      ([True], True, {"model": None, "unloaded": True}))
worker.choice = ("auto", "large-v3-turbo", "parakeet-ultra")
worker.begin(d.Session(10, None, "en", False, 0.0))
check("the next key press loads it again (the recording goes on meanwhile)", (worker.wanted, worker.unloaded),
      (("auto", "large-v3-turbo", "parakeet-ultra"), False))


# --- the microphones ---
PW_DUMP = """[
 {"id": 30, "type": "PipeWire:Interface:Node", "info": {"props": {"media.class": "Audio/Source",
   "node.name": "alsa_input.usb-Blue_Yeti", "node.description": "Yeti Stereo Microphone"}}},
 {"id": 31, "type": "PipeWire:Interface:Node", "info": {"props": {"media.class": "Audio/Sink",
   "node.name": "alsa_output.pci", "node.description": "Speakers"}}},
 {"id": 32, "type": "PipeWire:Interface:Node", "info": {"props": {"media.class": "Audio/Source",
   "node.name": "alsa_input.pci-0000_00_1f.3.analog-stereo", "node.nick": "Built-in"}}},
 {"id": 33, "type": "PipeWire:Interface:Link", "info": {}}
]"""
real_which, real_run, real_linux = d.shutil.which, d.subprocess.run, d.LINUX
d.LINUX = True
d.shutil.which = lambda name: f"/usr/bin/{name}"
d.subprocess.run = lambda command, **kw: NS(stdout=PW_DUMP if command == ["pw-dump"] else "")
check("PipeWire: the sources, by node name, as their descriptions name them", d.Microphones.query(),
      [("alsa_input.usb-Blue_Yeti", "Yeti Stereo Microphone"), ("alsa_input.pci-0000_00_1f.3.analog-stereo", "Built-in")])
d.shutil.which = lambda name: None if name.startswith("pw-") else f"/usr/bin/{name}"
d.subprocess.run = lambda command, **kw: NS(stdout="0\talsa_output.pci.monitor\tmodule\ts16le\tIDLE\n"
                                                   "1\talsa_input.usb-mic\tmodule\ts16le\tRUNNING\n")
check("PulseAudio: the sources but the monitors", d.Microphones.query(), [("alsa_input.usb-mic", "alsa_input.usb-mic")])
d.shutil.which, d.subprocess.run, d.LINUX = real_which, real_run, real_linux
mics = d.Microphones()
mics.items, mics.read_at = [("usb", "USB microphone")], time.monotonic()
check("a chosen microphone that is connected is used", mics.usable("usb"), "usb")
check("... one that isn't: the default", mics.usable("headset"), "")
check("... the default when none is chosen", mics.usable(""), "")
check("its name for the menu", (mics.name("usb"), mics.name("gone")), ("USB microphone", "gone"))
rec = d.Recorder(lambda *a: None, "usb")
check("the recorder asks for it", rec.device, "usb")
rec.buf = bytearray(np.zeros(RATE, "<f4").tobytes())
check("level: silence is an empty bar", rec.level(), 0.0)
tone = (0.1 * np.sqrt(2) * np.sin(np.arange(RATE) * 2 * np.pi * 440 / RATE)).astype("<f4")  # -20 dBFS
rec.buf = bytearray(tone.tobytes())
check("... a voice at -20 dBFS fills about two thirds", round(rec.level(), 2), round(35 / 55, 2))
rec.buf = bytearray(tone.tobytes()[:-2])  # (a block still arriving)
check("... an unfinished sample is left out", round(rec.level(), 2), round(35 / 55, 2))


# --- Esc and the command-line commands reaching the controller ---
class Recorder:
    def __init__(self, emit, device=""):
        self.t_first = 0.0

    def start(self):
        pass

    def stop(self):
        return np.ones(3 * RATE, np.float32) * 0.1

    def seconds(self):
        return 3.0

    def level(self):
        return 0.5


class Worker:
    paster = None

    def __init__(self):
        self.ended, self.dropped = [], []

    def begin(self, session):
        pass

    def end(self, session, audio, t_release):
        self.ended.append(session.id)

    def drop(self, session):
        self.dropped.append(session.id)


class Hotkey:
    def __init__(self):
        self.armed = []

    def arm_escape(self, on):
        self.armed.append(on)


d.new_recorder = Recorder
ui = d.UiState(d.load_config())
w, keyhook = Worker(), Hotkey()
c = d.Controller(d.load_config(), ui, d.Cues(lambda: False, 0.5), w, d.Quiet())
c.hotkey = keyhook
c.handle("remote", "toggle")
check("--toggle starts a dictation that lasts until the next one (as a tap does)", c.state, "LATCHED")
check("... Esc is armed while it records", keyhook.armed, [True])
c.handle("remote", "toggle")
c.tick(time.monotonic() + 1.0)
check("--toggle again stops it and it is transcribed", (c.state, w.ended), ("IDLE", [1]))
check("... and Esc is let go", keyhook.armed, [True, False])
c.handle("remote", "start")
check("--start: as the key going down", c.state, "HOLD")
c.t_press -= 1.0  # (held a second)
c.handle("remote", "stop")
c.tick(time.monotonic() + 1.0)
check("--stop: as the key going up", (c.state, w.ended), ("IDLE", [1, 2]))
c.handle("remote", "toggle")
c.handle("escape", time.monotonic())
check("Esc while dictating throws it away", (c.state, w.dropped, w.ended), ("IDLE", [3], [1, 2]))
c.handle("remote", "start")
c.handle("remote", "cancel")
check("--cancel too (the key is still down: it waits for its release)", (c.state, w.dropped), ("WAIT_RELEASE", [3, 4]))
ui.set(esc=False)
c.state = "IDLE"
c.handle("remote", "toggle")
check("with Esc switched off in the menu, it isn't armed", keyhook.armed[-1], False)
c.handle("escape", time.monotonic())

check("control.py's runtime folder is dictate's", control.runtime_dir(), d.RUNTIME_DIR)
if not d.WINDOWS:
    events = []
    server = d.ControlServer(lambda kind, value=None: events.append((kind, value)))
    server.start()
    wait_for(lambda: control.socket_path().exists(), 3.0)
    sent = [control.send(cmd) for cmd in ("toggle", "start", "stop", "cancel")]
    check("dictate.py --toggle/--start/--stop/--cancel reach the running dictation through its socket",
          (sent, wait_for(lambda: len(events) == 4) and events),
          ([True] * 4, [("remote", "toggle"), ("remote", "start"), ("remote", "stop"), ("remote", "cancel")]))
    check("... which only this user can use", oct(control.socket_path().stat().st_mode & 0o777), "0o600")
control.socket_path().unlink(missing_ok=True)
check("with no dictation running, a command says so", control.main("toggle"), 0 if d.WINDOWS else 1)


# --- the comparison page ---
rec_dir = TMP / "recordings"
rec_dir.mkdir()
path = rec_dir / "2026-12-01_17-05-03_auto-sk-2.5s.wav"
d.keep_recording(NS(keep_recordings=5), np.zeros(RATE, np.float32), "auto-sk-1.0s", folder=rec_dir)
kept = sorted(rec_dir.glob("*.wav"))
check("a kept recording's name says when, the mode and the language", compare.label_of(path),
      ("2026-12-01 17:05:03", "auto", "sk"))
check("... and reads back as the audio it was", (len(kept), len(compare.read_wav(kept[0]))), (1, RATE))
results = {"large-v3-turbo": [("Toto je <test>.", 0.42, "sk")], "parakeet-ultra": [("Toto je test.", 0.08, "sk")],
           "broken": None}
page = compare.page([path], results, "sk", 2.0, "black-on-white")
check("the page: a column per model that ran, the text escaped, its time and language",
      ("Toto je &lt;test&gt;." in page, "parakeet-ultra" in page, "broken" not in page, "0.08 s · sk" in page), (True,) * 4)
check("... in the interface's language, at the chosen text size", ('lang="sk"' in page, "font: 32px" in page),
      (True, True))

for name, good, got, want in checks:
    print(f"{'ok  ' if good else 'FAIL'} {name}" + ("" if good else f": got {got!r}, want {want!r}"))
sys.exit(0 if all(c[1] for c in checks) else 1)
