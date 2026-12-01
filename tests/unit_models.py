"""Model recommendations for made-up computers, model completeness checks, and the menu choices in
state.json (old files, bad values). No downloads, no model, no user.

    python3 tests/unit_models.py        (any Python 3.11+ with numpy; or the app's own Python)
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp(prefix="dictate-test-"))
# Settings and state in TMP on every OS (Linux: XDG folders, Windows: LOCALAPPDATA, macOS: HOME);
# DICTATE_DIR: this checkout's dictate.py, not the installed one.
os.environ.update(XDG_STATE_HOME=str(TMP / "state"), XDG_CONFIG_HOME=str(TMP / "config"), XDG_RUNTIME_DIR=str(TMP),
                  LOCALAPPDATA=str(TMP), HOME=str(TMP), DICTATE_DIR=str(ROOT))
import models  # noqa: E402
from _common import load_dictate  # noqa: E402

checks = []


def check(name, got, want):
    checks.append((name, got == want, got, want))


H = models.Hardware
check("RTX 3060: turbo on the GPU (until tried on the user's voice), Parakeet Ultra on the CPU",
      models.recommend(H("nvidia", vram_gb=12, cores=6), "en"), ("gpu", "large-v3-turbo", "parakeet-ultra"))
check("GPU of unknown size (AMD on Windows): turbo", models.recommend(H("amd", cores=8), "sk")[:2],
      ("gpu", "large-v3-turbo"))
check("1.5 GB GPU: CPU", models.recommend(H("nvidia", vram_gb=1.5, cores=8), "en")[:2], ("cpu", None))
check("MacBook Air 2017, English: Parakeet Ultra", models.recommend(H(None, cores=2, ram_gb=8), "en"),
      ("cpu", None, "parakeet-ultra"))
check("MacBook Air 2017, Slovak: Parakeet Ultra", models.recommend(H(None, cores=2, ram_gb=8), "sk")[2], "parakeet-ultra")
check("2 cores, auto-detect: Parakeet Ultra", models.recommend(H(None, cores=2), "auto")[2], "parakeet-ultra")
check("2 GB of memory: base (Parakeet needs about 1 GB)", models.recommend(H(None, cores=2, ram_gb=2), "en")[2], "base")
check("1 GB of memory: tiny", models.recommend(H(None, cores=2, ram_gb=1), "en")[2], "tiny")


def power_supply(**supplies):  # name -> (type, scope), as in /sys/class/power_supply
    folder = Path(tempfile.mkdtemp(dir=TMP))
    for name, (kind, scope) in supplies.items():
        (folder / name).mkdir()
        (folder / name / "type").write_text(kind + "\n")
        if scope:
            (folder / name / "scope").write_text(scope + "\n")
    return folder


check("desktop with a wireless mouse: no laptop", models.has_system_battery(power_supply(
    hidpp_battery_0=("Battery", "Device"), AC=("Mains", None))), False)
check("laptop battery: laptop", models.has_system_battery(power_supply(BAT0=("Battery", "System"), AC=("Mains", None))),
      True)
check("battery without a scope: laptop", models.has_system_battery(power_supply(BAT1=("Battery", None))), True)
check("4-core laptop, English: Parakeet Ultra", models.recommend(H(None, cores=4, laptop=True), "en")[2],
      "parakeet-ultra")
check("4-core desktop, Slovak: Parakeet Ultra on the CPU", models.recommend(H(None, cores=4, ram_gb=16), "sk"),
      ("cpu", None, "parakeet-ultra"))
check("4 cores and 4 GB, Slovak: Parakeet Ultra", models.recommend(H(None, cores=4, ram_gb=4), "sk")[2], "parakeet-ultra")
check("GPU, Slovak: turbo on the GPU, Parakeet Ultra in case it can't be used",
      models.recommend(H("nvidia", vram_gb=8, cores=8, ram_gb=32), "sk"), ("gpu", "large-v3-turbo", "parakeet-ultra"))

# The models that run on transcribe.cpp: a single GGUF file each, pinned and checked.
check("Parakeet and Canary are GGUF models", [models.is_gguf(n) for n in ("parakeet-ultra", "parakeet-v3", "canary-1b-v2",
                                                                          "large-v3-turbo")], [True, True, True, False])
check("only Canary must be told the language", [models.needs_language(n) for n in ("parakeet-ultra", "canary-1b-v2",
                                                                                   "small")], [False, True, False])
gguf_dir = TMP / "gguf-models"
(gguf_dir / "parakeet-ultra").mkdir(parents=True)
file = models.model_file(gguf_dir, "parakeet-ultra")
file.write_bytes(b"\0" * 1000)
check("a GGUF file of the wrong size is not installed", models.installed(gguf_dir, "parakeet-ultra"), False)
with open(file, "r+b") as f:
    f.truncate(models.GGUF["parakeet-ultra"][2])
check("... of the pinned size it is", models.installed(gguf_dir, "parakeet-ultra"), True)
file.unlink()  # (sparse, but not left behind)
check("the language detector's size label", models.size_label(models.DETECTOR), "45 MB")
check("every GGUF entry has a 64-digit checksum and a 40-digit revision",
      all(len(sha) == 64 and len(rev) == 40 for rev, _file, _size, sha in models.GGUF.values()), True)
check("2 GB RAM: base", models.recommend(H(None, cores=4, ram_gb=2), "sk")[2], "base")
check("1 GB RAM: tiny", models.recommend(H(None, cores=4, ram_gb=1), "en")[2], "tiny")
check("medium is never recommended", any("medium" in str(models.recommend(H(g, vram_gb=v, cores=c), lang))
                                          for g in (None, "nvidia") for v in (0, 2, 24) for c in (1, 2, 4, 16)
                                          for lang in ("en", "sk", "auto")), False)
check("size label", (models.size_label("tiny"), models.size_label("large-v3-turbo")), ("76 MB", "1.6 GB"))

md = TMP / "models"
(md / "small").mkdir(parents=True)
(md / "small" / "model.bin").write_bytes(b"x")
check("model.bin alone is incomplete", models.installed(md, "small"), False)
for f in ("config.json", "tokenizer.json", "vocabulary.txt"):
    (md / "small" / f).write_text("{}")
check("all files: complete", models.installed(md, "small"), True)
(md / "large-v3-turbo").mkdir()
for f in ("model.bin", "config.json", "tokenizer.json", "vocabulary.json"):
    (md / "large-v3-turbo" / f).write_text("{}")
check("large-v3 needs preprocessor_config.json", models.installed(md, "large-v3-turbo"), False)
(md / "mine").mkdir()
(md / "mine" / "model.bin").write_bytes(b"x")
check("a model of your own needs model.bin", models.installed(md, "mine"), True)

d = load_dictate()
cfg = d.load_config()
state = d.STATE_PATH
assert state.is_relative_to(TMP), state
state.parent.mkdir(parents=True)
state.write_text(json.dumps({"language": "sk", "live": False, "sounds": True}))  # written before models were choosable
ui = d.UiState(cfg)
check("old state.json: its choices kept", (ui.language, ui.live), ("sk", False))
check("old state.json: new choices from config", (ui.device, ui.gpu_model, ui.cpu_model),
      ("auto", "large-v3-turbo", "small"))
state.write_text(json.dumps({"device": "npu", "gpu_model": "../../etc", "cpu_model": "base", "language": "xx"}))
ui = d.UiState(cfg)
check("bad values ignored", (ui.device, ui.gpu_model, ui.cpu_model, ui.language), ("auto", "large-v3-turbo", "base", "en"))
ui.set(device="cpu")
check("a choice is saved", json.loads(state.read_text())["device"], "cpu")
check("and read back", d.UiState(cfg).device, "cpu")

for name, good, got, want in checks:
    print(f"{'ok  ' if good else 'FAIL'} {name}" + ("" if good else f": got {got!r}, want {want!r}"))
sys.exit(0 if all(c[1] for c in checks) else 1)
