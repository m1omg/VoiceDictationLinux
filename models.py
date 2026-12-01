"""Speech models for dictate: the ones on offer, which suits this computer, and downloading one.

recommend() is pure logic (tests/unit_models.py feeds it made-up computers). probe() asks psutil and
the GPU tools; download() needs huggingface_hub with HF_HUB_OFFLINE=0 when it is first imported.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from i18n import t

# name: (Hugging Face repository, download size in MB, what it is like). All multilingual.
MODELS = {
    "tiny": ("Systran/faster-whisper-tiny", 76, "fastest; rough English, no Slovak"),
    "base": ("Systran/faster-whisper-base", 145, "fast; good English, no Slovak"),
    "small": ("Systran/faster-whisper-small", 484, "very good English, poor Slovak"),
    "medium": ("Systran/faster-whisper-medium", 1528, "excellent English, fair Slovak; slow without a GPU"),
    "large-v3-turbo": ("dropbox-dash/faster-whisper-large-v3-turbo", 1620, "best, also for Slovak; slow without a GPU"),
    # Bigger and slower (32 decoder layers instead of 4); measured on an RTX 3060, FLEURS:
    # (Long Slovak dictations of 3-4 FLEURS sentences: 12-20 % of the words wrong, several sentences left
    # out or made up, against 6 % for large-v3-turbo; tests/bench_long.py.)
    "large-v3": ("Systran/faster-whisper-large-v3", 3090, "as good in single sentences, skips some in long Slovak dictations; 1.5x slower; graphics card only"),
    "large-v2": ("Systran/faster-whisper-large-v2", 3090, "slightly better English, worse Slovak, 1.5x slower; graphics card only"),
    # Handy's models on transcribe.cpp (cppmodels.py), Q8_0. Measured on a 4-core processor, FLEURS
    # (tests/bench_asr.py's sentences; large-v3-turbo there: English 3.9 %, Slovak 7.0 %, 4.3 s):
    # Ultra 1.3 % / 4.5 % at 0.7-0.8 s; v3 1.6 % / 6.2 %, the same speed; Canary 3.2 % / 2.8 % at 1.3 s.
    "parakeet-ultra": ("handy-computer/parakeet-ultra-gguf", 740,
                       "fast, excellent English, very good Slovak, also mixed in one dictation"),
    "parakeet-v3": ("handy-computer/parakeet-tdt-0.6b-v3-gguf", 740,
                    "fast, excellent English, good Slovak (NVIDIA's original of Parakeet Ultra)"),
    "canary-1b-v2": ("handy-computer/canary-1b-v2-gguf", 1144,
                     "the best Slovak; types when you let go, not while you speak; can translate"),
}
FILES = ["config.json", "preprocessor_config.json", "model.bin", "tokenizer.json", "vocabulary.*"]

# The GGUF models: (revision, file, bytes, sha256), pinned as in Handy's catalog (2026-11-27). They
# live in models/NAME/FILE like the Whisper models' folders.
GGUF = {
    "parakeet-ultra": ("39eeb55181f0d354fd934f06e92fd8d5037fed8e", "parakeet-ultra-Q8_0.gguf", 740363168,
                       "007a59761e9258779f189df396b50d12b83bb5b79e66df4b955c230d2f2a0a59"),
    "parakeet-v3": ("85ac09ea12fc4b1112fa76810059364bc6adc9de", "parakeet-tdt-0.6b-v3-Q8_0.gguf", 739508576,
                    "5859f77944efcd8eafa23a6350731960b2b55b2203df51f319665c807d802cc7"),
    "canary-1b-v2": ("58d13c2c0102229aad45f7e19a77ddc42b41dd9a", "canary-1b-v2-Q8_0.gguf", 1144290016,
                     "224f83d1bc487b3303b495a7d6874912fdece93de19d1a04b550829c30a5d289"),
}
# The spoken-language detector (VoxLingua107, 45 MB): English or Slovak, for Canary and for auto-detect.
DETECTOR = "language-detector"
DETECTOR_SOURCE = ("handy-computer/lang-id-voxlingua107-ecapa-gguf", "41cf26039e317c6b8883bf0a61b0785dc663fc26",
                   "lang-id-voxlingua107-ecapa-F16.gguf", 45299872,
                   "1f4f1a8279a3bf6eef63ff1fe2b6e5328adb184d43cacab55557592b6197530e")


def is_gguf(name: str | None) -> bool:
    """A model that runs on transcribe.cpp (Parakeet, Canary), not on faster-whisper."""
    return name in GGUF


def needs_language(name: str | None) -> bool:
    """Canary must be told the language; Parakeet writes the one it hears; Whisper detects it."""
    return name == "canary-1b-v2"


def source(name: str) -> tuple[str, str, str, int, str]:
    """A GGUF file's (repository, revision, file, bytes, sha256), the detector's too."""
    if name == DETECTOR:
        return DETECTOR_SOURCE
    revision, file, size, sha = GGUF[name]
    return MODELS[name][0], revision, file, size, sha


def model_file(models_dir: Path, name: str) -> Path:
    """Where a GGUF model's file is."""
    return models_dir / name / source(name)[2]


def size_label(name: str) -> str:
    mb = MODELS[name][1] if name in MODELS else round(DETECTOR_SOURCE[3] / 1e6) if name == DETECTOR else 0
    return f"{mb / 1000:.1f} GB" if mb >= 1000 else f"{mb} MB"


def complete(path: Path, name: str) -> bool:
    """Every file a model from the list needs (large-v3 models also need 128 mel bins). A GGUF file
    must have its full size (its checksum is checked when it is downloaded)."""
    if name in GGUF or name == DETECTOR:
        file = path / source(name)[2]
        return file.is_file() and file.stat().st_size == source(name)[3]
    needed = ["model.bin", "config.json", "tokenizer.json"] + (["preprocessor_config.json"]
                                                                if name.startswith("large-v3") else [])
    return all((path / f).is_file() for f in needed) and any(path.glob("vocabulary.*"))


def installed(models_dir: Path, name: str) -> bool:
    """On disk and complete? Without tokenizer.json faster-whisper would try to download one; a model
    of your own (a folder name not in MODELS) needs at least model.bin."""
    if name not in MODELS and name != DETECTOR:
        return (models_dir / name / "model.bin").is_file()
    return complete(models_dir / name, name)


def sha256(path: Path) -> str:
    import hashlib
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


def download(models_dir: Path, name: str) -> Path:
    """Download into models/.partial-NAME (an interrupted download resumes there), check it, then
    move it into place, so a half-downloaded model is never used. A GGUF file must have the checksum
    pinned for it."""
    final, partial = models_dir / name, models_dir / f".partial-{name}"
    models_dir.mkdir(parents=True, exist_ok=True)
    if name in GGUF or name == DETECTOR:
        from huggingface_hub import hf_hub_download
        repo, revision, file, size, sha = source(name)
        hf_hub_download(repo, file, revision=revision, local_dir=partial)
        if (partial / file).stat().st_size != size or sha256(partial / file) != sha:
            (partial / file).unlink(missing_ok=True)  # (a broken file mustn't be resumed)
            raise RuntimeError(f"the download of {name} is damaged (its checksum doesn't match)")
        shutil.rmtree(partial / ".cache", ignore_errors=True)  # huggingface_hub's bookkeeping
    else:
        from huggingface_hub import snapshot_download
        snapshot_download(MODELS[name][0], local_dir=partial, allow_patterns=FILES)
    if not complete(partial, name):
        raise RuntimeError(f"the download of {name} is incomplete")
    if final.exists():
        shutil.rmtree(final)
    partial.rename(final)
    return final


def partial_bytes(models_dir: Path, name: str) -> int:
    """How much of a running download is on disk (for a progress percentage)."""
    total = 0
    for path in (models_dir / f".partial-{name}").rglob("*"):
        try:
            total += path.stat().st_size if path.is_file() else 0
        except OSError:
            pass
    return total


@dataclass
class Hardware:
    gpu: str | None  # "nvidia" or "amd" when this install can use that GPU, else None
    gpu_name: str = ""
    vram_gb: float = 0.0  # 0 = unknown
    cores: int = 2  # physical CPU cores
    ram_gb: float = 8.0
    laptop: bool = False  # has a battery: probably no numpad

    def describe(self) -> str:
        gpu = (f"{self.gpu_name or self.gpu.upper() + ' GPU'}" + (f" ({self.vram_gb:.0f} GB)" if self.vram_gb else "")
               if self.gpu else t("no usable GPU"))
        return (t("{gpu}; {cores}-core CPU; {ram} GB RAM", gpu=gpu, cores=self.cores, ram=f"{self.ram_gb:.0f}")
                + ("; " + t("laptop") if self.laptop else ""))


def has_system_battery(power_supply: Path = Path("/sys/class/power_supply")) -> bool:
    """Linux: a battery that powers the computer. psutil also counts a wireless mouse's or headset's
    ("hidpp_battery_0"), which the kernel marks with scope "Device"."""
    def read(path: Path) -> str:
        try:
            return path.read_text().strip()
        except OSError:
            return ""
    return any(read(p / "type") == "Battery" and read(p / "scope") != "Device" for p in power_supply.iterdir())


def probe(gpu: str | None) -> Hardware:
    """This computer. `gpu` is what the installer found ("nvidia", "amd" or None)."""
    try:
        import psutil
        cores = psutil.cpu_count(logical=False) or 0
        ram = psutil.virtual_memory().total / 2**30
        laptop = has_system_battery() if Path("/sys/class/power_supply").is_dir() else psutil.sensors_battery() is not None
    except Exception:
        cores, ram, laptop = 0, 8.0, False
    hw = Hardware(gpu, cores=cores or max(1, (os.cpu_count() or 2) // 2), ram_gb=ram, laptop=laptop)
    if gpu == "nvidia":
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                                 capture_output=True, text=True, timeout=10).stdout.splitlines()
            name, mib = out[0].rsplit(",", 1)
            hw.gpu_name, hw.vram_gb = name.strip(), int(mib) / 1024
        except Exception:
            pass
    elif gpu == "amd":
        for vram in sorted(Path("/sys/class/drm").glob("card*/device/mem_info_vram_total")):
            try:
                hw.vram_gb = max(hw.vram_gb, int(vram.read_text()) / 2**30)
            except (OSError, ValueError):
                pass
    return hw


def cpu_model_for(hw: Hardware, language: str) -> str:
    """Parakeet Ultra (transcribe.cpp), in any language: on 4 cores (FLEURS) 0.7-0.8 s per sentence with
    1.3 % of the English and 4.5 % of the Slovak words wrong, both in one dictation too. Whisper on the
    processor: base 0.7 s but no Slovak, small ~2 s and a third of Slovak wrong, large-v3-turbo ~4 s and
    7 %. With under 3 GB of memory (Parakeet needs about 1 GB): base or tiny, English only."""
    if hw.ram_gb < 3:
        return "base" if hw.ram_gb >= 1.5 else "tiny"
    return "parakeet-ultra"


def recommend(hw: Hardware, language: str) -> tuple[str, str | None, str]:
    """(device, model for the GPU or None, model for the CPU). A graphics card keeps large-v3-turbo
    until the new models are tried on the user's own voice (medium is never suggested: turbo is as fast
    on a processor, faster on a GPU, and much better in Slovak); the processor gets Parakeet Ultra."""
    cpu = cpu_model_for(hw, language)
    if hw.gpu and (hw.vram_gb == 0 or hw.vram_gb >= 2):  # 2-4 GB still fits turbo in int8_float16
        return "gpu", "large-v3-turbo", cpu
    return "cpu", None, cpu


def cpu_threads() -> int:
    """Physical cores, at most 8: hyper-threads and more threads than cores only slow int8 matrix maths."""
    try:
        import psutil
        cores = psutil.cpu_count(logical=False)
    except Exception:
        cores = None
    return max(1, min(8, cores or (os.cpu_count() or 2) // 2))
