"""Parakeet, Canary and the language detector (cppmodels.py, transcribe.cpp) without a model: stand-in
sessions check what a pass asks the engine for and how its result becomes faster-whisper's kind of
segments; a stand-in engine checks the Transcriber's dispatch (vocabulary, translation, long audio in
pieces) and the worker's paths: Parakeet decides no language (its text says which it was), Canary is
told the language and types only when the key is up. With transcribe-cpp installed and a Parakeet
model downloaded, a real pass on noise must write nothing.

    python3 tests/unit_engines.py        (the app's Python: numpy, faster-whisper)
"""
import os
import sys
import tempfile
import types
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp(prefix="dictate-test-"))
# The installed models (for the real pass at the end), found before the folders are moved to TMP.
REAL_MODELS = Path(os.environ.get("DICTATE_MODELS") or (
    Path(os.environ.get("LOCALAPPDATA", "")) / "dictate" if sys.platform == "win32"
    else Path.home() / "Library/Application Support/dictate" if sys.platform == "darwin"
    else Path.home() / ".local/share/dictate") / "models")
os.environ.update(XDG_STATE_HOME=str(TMP / "state"), XDG_CONFIG_HOME=str(TMP / "config"), XDG_RUNTIME_DIR=str(TMP),
                  LOCALAPPDATA=str(TMP), HOME=str(TMP), USERPROFILE=str(TMP))
import cppmodels  # noqa: E402
import dictate as d  # noqa: E402

RATE = d.RATE
checks = []


def check(name, got, want):
    checks.append((name, got == want, got, want))


NS = types.SimpleNamespace


# --- a transcribe.cpp result as segments ---
def result(words, tokens=(), text=None, t0=0, t1=0):
    """A stand-in Result: words [(text, t0_ms, t1_ms, first_token, n_tokens)], tokens [(id, p)]."""
    ws = [NS(text=w, t0_ms=a, t1_ms=b, first_token=ft, n_tokens=nt) for w, a, b, ft, nt in words]
    ts = [NS(id=i, p=p) for i, p in tokens]
    seg = NS(text=text if text is not None else " ".join(w[0] for w in words), t0_ms=t0, t1_ms=t1,
             first_word=0, n_words=len(ws), first_token=0, n_tokens=len(ts))
    return NS(segments=[seg], words=ws, tokens=ts)


parakeet = result([("Dobrý", 500, 900, 0, 2), ("deň.", 900, 1400, 2, 1)], [(1, 0.9), (2, 0.8), (3, 1.0)],
                  t0=500, t1=1400)
segs = cppmodels.segments_of(parakeet, offset=2.0, seconds=3.0)
check("Parakeet: one segment, its time moved by the offset", (len(segs), segs[0].start, segs[0].end), (1, 2.5, 3.4))
check("... words with their leading space and times (for live typing)",
      [(w.word, w.start, w.end) for w in segs[0].words], [(" Dobrý", 2.5, 2.9), (" deň.", 2.9, 3.4)])
check("... a word's probability is its tokens' mean", round(segs[0].words[0].probability, 3), 0.85)
check("... the confidence is the tokens' mean log-probability",
      round(segs[0].avg_logprob, 4), round(float(np.mean(np.log([0.9, 0.8, 1.0]))), 4))
canary = result([], text="Toto je test.")
segs = cppmodels.segments_of(canary, offset=0.0, seconds=4.0)
check("Canary (no word times, no token probabilities): the segment spans the piece, sure, one token per word",
      (segs[0].start, segs[0].end, segs[0].words, segs[0].avg_logprob, len(segs[0].tokens)), (0.0, 4.0, [], 0.0, 3))
check("an empty segment is left out", cppmodels.segments_of(result([], text="  "), 0.0, 1.0), [])


# --- what a pass asks the engine for ---
class Session:
    def __init__(self, res):
        self.res, self.calls = res, []

    def run(self, pcm, **options):
        self.calls.append(options)
        return self.res


def engine(detects, translates=False, vocabulary=True, timestamps="token"):
    e = cppmodels.Engine.__new__(cppmodels.Engine)
    e.session = Session(parakeet if detects else canary)
    e.detects, e.translates, e.vocabulary, e.timestamps = detects, translates, vocabulary, timestamps
    e.targets, e.languages, e.device = {"en", "sk", "cs"}, {"en", "sk"}, None
    return e


audio = np.zeros(RATE, np.float32)
p = engine(detects=True)
p.run(audio, "sk", vocabulary=["CachyOS"], target="en")
check("Parakeet is told no language, gets the vocabulary (phrase boosting), translates nothing; token times",
      p.session.calls[-1], {"timestamps": "token", "vocabulary": ["CachyOS"]})
c = engine(detects=False, translates=True, vocabulary=False, timestamps="none")
c.run(audio, "sk")
check("Canary is told the language, no times, no vocabulary (it can't take one)", c.session.calls[-1],
      {"timestamps": "none", "language": "sk"})
c.run(audio, None)
check("... English when none is known", c.session.calls[-1]["language"], "en")
c.run(audio, "sk", target="en")
check("... translating: Slovak into English", c.session.calls[-1],
      {"timestamps": "none", "language": "sk", "task": "translate", "target_language": "en"})
c.run(audio, "en", target="en")
check("... not into the language it already is in", "task" in c.session.calls[-1], False)
check("Parakeet types live (word times), Canary doesn't", (p.words, c.words), (True, False))
check("an empty recording is no pass", (p.run(np.zeros(0, np.float32)), len(p.session.calls)), ([], 1))


# --- the language detector ---
detector = cppmodels.LanguageDetector.__new__(cppmodels.LanguageDetector)
detector.min_samples, detector.max_samples = RATE // 2, 30 * RATE
detector.session = NS(run=lambda pcm, allowed: NS(candidates=[NS(code="sk", p=0.8), NS(code="en", p=0.2)],
                                                  seen=len(pcm)))
check("the detector's shares of the allowed languages", detector.shares(np.zeros(2 * RATE, np.float32)),
      {"sk": 0.8, "en": 0.2})
check("... none under half a second of speech", detector.shares(np.zeros(RATE // 4, np.float32)), None)


# --- the Transcriber with a stand-in engine ---
class Engine:
    """Writes "word" per second of audio it hears; records each call."""
    words, detects, translates, targets = True, True, False, set()

    def __init__(self, detects=True, translates=False):
        self.detects, self.translates = detects, translates
        self.targets = {"en", "sk"} if translates else set()
        self.words = detects
        self.calls = []

    def run(self, audio, language=None, vocabulary=None, target=None, offset=0.0):
        self.calls.append((round(len(audio) / RATE, 1), language, vocabulary, target, offset))
        text = "Dobrý deň, ako sa máte?" if self.detects else "Hello there."
        return [NS(text=" " + text, start=offset, end=offset + len(audio) / RATE, words=[], tokens=[1, 2],
                   avg_logprob=-0.1, no_speech_prob=0.0)]


cfg = d.load_config()
cfg.trailing_space = False


def transcriber(detects=True, translates=False):
    tr = d.Transcriber(cfg)
    tr.engine = Engine(detects, translates)
    tr.kind = "parakeet" if detects else "canary"
    tr.name, tr.on_cpu = ("parakeet-ultra" if detects else "canary-1b-v2"), True
    tr.ready.set()
    return tr


tr = transcriber()
check("Parakeet: writes the language, types live, translates nothing",
      (tr.writes_language, tr.types_live, tr.can_translate), (True, True, set()))
tr.run(np.zeros(5 * RATE, np.float32), "sk")
check("... the vocabulary goes to every pass", tr.engine.calls[-1][2], cfg.vocabulary)
speech = np.sin(np.arange(70 * RATE) * 2 * np.pi * 200 / RATE).astype(np.float32) * 0.3
speech[30 * RATE:31 * RATE] = 0.0  # a pause to cut at
tr.run(speech, None)
pieces = tr.engine.calls[1:]
check("... 70 s are transcribed in pieces of at most 30 s, each with its offset",
      (len(pieces) >= 3, all(c[0] <= 30.5 for c in pieces), [c[4] for c in pieces] == sorted({c[4] for c in pieces})),
      (True, True, True))
check("sound-alikes aren't scored on these engines (no text scoring there)", tr.prefer_alikes(audio, ["x"]), ["x"])
canary_tr = transcriber(detects=False, translates=True)
check("Canary: must be told the language, types when the key is up, translates both ways",
      (canary_tr.writes_language, canary_tr.types_live, canary_tr.can_translate), (False, False, {"en", "sk"}))
cfg.translate = "en"
canary_tr.run(np.zeros(2 * RATE, np.float32), "sk")
check("... the menu's Translate into English reaches the pass", canary_tr.engine.calls[-1][3], "en")
canary_tr.run(np.zeros(2 * RATE, np.float32), "en")
check("... and not when the dictation is in English already", canary_tr.engine.calls[-1][3], None)
cfg.translate = "off"
check("detection asks the detector for Canary, whatever the menu says",
      (cfg.__dict__.get("language_detector"), canary_tr.uses_detector()), ("voxlingua", True))
canary_tr.detector = NS(shares=lambda speech, allowed: {"sk": 0.7, "en": 0.3})
canary_tr.detector_failed = False
check("... the detector's choice and its share", canary_tr.detect(np.ones(3 * RATE, np.float32) * 0.1), ("sk", 0.7))
canary_tr.detector, canary_tr.detector_failed = None, True
check("... without a detector (and no Whisper to ask): English, unsure", canary_tr.detect(np.ones(RATE, np.float32)),
      ("en", 0.0))


# --- the worker's paths ---
class Collect:
    def __init__(self):
        self.items = []

    def put(self, item):
        self.items.append(item)


def final(tr, mode, classic=True):
    cfg.classic_transcription = classic
    out = Collect()
    worker = d.Worker(cfg, tr, out, d.Cues(lambda: False, 0.5), d.Quiet())
    s = d.Session(1, None, mode, False, 0.0, text=d.LiveText(cfg), language=None if mode == "auto" else mode)
    s.audio, s.t_release = np.ones(3 * RATE, np.float32) * 0.1, 1.0
    worker._final(s)
    return "".join(item.text for item in out.items), s.language, worker


tr = transcriber()


def no_detection(*args, **kwargs):
    raise AssertionError("Parakeet needs no detection")


tr.detect = tr.shares = tr.language_parts = no_detection
text, language, worker = final(tr, "auto")
check("Parakeet in auto mode: one pass, no detection, the text says Slovak", (text, language),
      ("Dobrý deň, ako sa máte?", "sk"))
check("... the pass was told no language", tr.engine.calls[-1][1], None)
check("... and the dictation is remembered for the menu (in memory)", [r[1] for r in worker.recent],
      ["Dobrý deň, ako sa máte?"])
text, language, _ = final(tr, "auto", classic=False)
check("... the same in the newer transcription (no parts: it writes each language as it hears it)", language, "sk")
tr = transcriber(detects=False)
tr.detect = lambda audio, allowed=d.AUTO_LANGUAGES: ("en", 0.9)
text, language, _ = final(tr, "auto")
check("Canary in auto mode (classic): detected, then told", (text, language, tr.engine.calls[-1][1]),
      ("Hello there.", "en", "en"))
worker = d.Worker(cfg, tr, Collect(), d.Cues(lambda: False, 0.5), d.Quiet())
worker.active = d.Session(2, NS(seconds=lambda: 5.0), "en", True, 0.0)
check("... no live passes for Canary (no word times), even with Type while speaking on", worker._live_due(), False)
tr = transcriber(detects=False)
tr.language_parts = lambda audio, known=None: [(0, RATE, "sk"), (RATE, 2 * RATE, "en"), (2 * RATE, 3 * RATE, "en")]
text, language, _ = final(tr, "auto", classic=False)
check("Canary in the newer transcription: each part in the detector's language, neighbours in one pass",
      [c[1] for c in tr.engine.calls], ["sk", "en"])


# --- a real pass, when transcribe-cpp and a Parakeet model are here ---
real = next((name for name in ("parakeet-ultra", "parakeet-v3") if d.models.installed(REAL_MODELS, name)), None)
if real and cppmodels.available():
    e = cppmodels.Engine(d.models.model_file(REAL_MODELS, real), gpu=False, threads=2)
    noise = np.random.default_rng(0).standard_normal(3 * RATE).astype(np.float32) * 0.01
    check(f"a real {real} pass on noise writes nothing", e.run(noise), [])
    e.close()
else:
    print("info: no transcribe-cpp or no Parakeet model downloaded: the real pass is skipped")

for name, good, got, want in checks:
    print(f"{'ok  ' if good else 'FAIL'} {name}" + ("" if good else f": got {got!r}, want {want!r}"))
sys.exit(0 if all(c[1] for c in checks) else 1)
