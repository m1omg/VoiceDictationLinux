"""Parakeet and Canary speech models, and a spoken-language detector, on transcribe.cpp.

transcribe.cpp (github.com/handy-computer/transcribe.cpp, MIT) is the engine Handy runs every model
on: GGUF files on the processor, on graphics cards through Vulkan (Linux and Windows: NVIDIA, AMD and
Intel alike, without CUDA or ROCm) and through Metal on Apple silicon. The models are the same files
Handy downloads (models.GGUF). The Whisper models stay on faster-whisper (dictate.Transcriber).

A pass returns what dictate's worker gets from faster-whisper: segments with .text, .start, .end,
.words (each with .start, .end, .word with its leading space, .probability), .tokens and .avg_logprob.
- Parakeet (TDT: NVIDIA's v3 and Moondream's Parakeet Ultra) needs no language: it writes what it
  hears in any of its 25 languages, a dictation that switches between them included, and it can't
  translate. Word times come with it, so it can type while you speak. The vocabulary becomes phrase
  boosting: a term the model has started writing gets a bonus, so it changes which word is written,
  never whether one is.
- Canary 1B v2 must be told the language (told the wrong one, it translates) and gives no word times
  here, so it types when you let go. It also translates between English and its other 24 languages.
- The language detector (VoxLingua107 ECAPA-TDNN, 21 M parameters) says which of the allowed languages
  a clip of speech is in, in a few hundredths of a second on a processor.
Measured on a 4-core Xeon (tests/bench_asr.py's FLEURS sentences): Parakeet Ultra 1.3 % / 4.5 % of
the words wrong in English / Slovak at 0.7-0.8 s per sentence, Parakeet v3 1.6 % / 6.2 %, Canary 1B v2
3.2 % / 2.8 % at 1.3 s; large-v3-turbo 3.9 % / 7.0 % at 4.3-4.5 s.
"""
from __future__ import annotations

import logging
import math
import os
from types import SimpleNamespace

import numpy as np

log = logging.getLogger("dictate")
RATE = 16000

_engine = None


def engine():
    """The transcribe_cpp module, its native messages sent to our log (imported on first use: it
    loads the native library and looks for graphics devices)."""
    global _engine
    if _engine is None:
        import transcribe_cpp
        transcribe_cpp.set_log_callback(_native_log)
        _engine = transcribe_cpp
    return _engine


def _native_log(level: int, message: str) -> None:
    """transcribe.cpp's levels: 1 info, 2 warning, 3 error, 4 debug. It reports every pass's steps at
    info level, which is too much for dictate's log."""
    message = message.rstrip()
    if message:
        log.log(logging.WARNING if level == 3 else logging.DEBUG, "transcribe.cpp: %s", message)


def available() -> bool:
    """Whether transcribe-cpp is installed and its native library loads on this computer."""
    try:
        engine()
        return True
    except Exception as e:  # ImportError, or a native library that can't load
        log.debug("transcribe.cpp is not available: %s", e)
        return False


_gpus = None


def gpus() -> list:
    """The graphics devices transcribe.cpp can run on (Vulkan, Metal, CUDA), the one to use first:
    a discrete card before an integrated one, the bigger one first. Software renderers (Mesa's
    llvmpipe) don't count. Asked once."""
    global _gpus
    if _gpus is None:
        try:
            found = [d for d in engine().backends() if d.kind != "cpu" and d.device_type in ("gpu", "igpu")
                     and "llvmpipe" not in d.name.lower()]
        except Exception as e:
            log.debug("no graphics devices for transcribe.cpp: %s", e)
            found = []
        _gpus = sorted(found, key=lambda d: (d.device_type != "gpu", -d.memory_total))
    return _gpus


def describe_gpus() -> str:
    """For --check and the log: "vulkan NVIDIA GeForce RTX 3060 (12.0 GB)", or ""."""
    return ", ".join(f"{d.kind} {d.description or d.name}" + (f" ({d.memory_total / 2**30:.1f} GB)" if d.memory_total else "")
                     for d in gpus())


def _word(w, tokens, offset: float) -> SimpleNamespace:
    probs = [t.p for t in tokens[w.first_token:w.first_token + w.n_tokens]] if tokens else []
    return SimpleNamespace(start=offset + w.t0_ms / 1000, end=offset + w.t1_ms / 1000, word=" " + w.text.strip(),
                           probability=float(np.mean(probs)) if probs else 1.0)


def segments_of(result, offset: float, seconds: float) -> list:
    """A transcribe.cpp Result as faster-whisper-like segments, times moved by `offset` seconds.
    Without word times (Canary) a segment spans the whole piece. Without token probabilities its
    confidence is unknown: avg_logprob 0 (sure), one stand-in token per word, so the text counts as
    heard."""
    tokens = list(result.tokens)
    out = []
    for seg in result.segments:
        text = seg.text.strip()
        if not text:
            continue
        words = [_word(w, tokens, offset) for w in result.words[seg.first_word:seg.first_word + seg.n_words]]
        seg_tokens = tokens[seg.first_token:seg.first_token + seg.n_tokens] if tokens else []
        if seg_tokens:
            ids = [t.id for t in seg_tokens]
            avg = float(np.mean([math.log(max(t.p, 1e-12)) for t in seg_tokens]))
        else:
            ids, avg = [0] * max(1, len(text.split())), 0.0
        timed = seg.t1_ms > seg.t0_ms
        out.append(SimpleNamespace(text=" " + text, start=offset + (seg.t0_ms / 1000 if timed else 0.0),
                                   end=offset + (seg.t1_ms / 1000 if timed else seconds), words=words, tokens=ids,
                                   avg_logprob=avg, no_speech_prob=0.0))
    return out


class Engine:
    """One loaded Parakeet or Canary model and its session. gpu: on the first graphics device of gpus(),
    else on the processor with `threads` threads."""

    def __init__(self, path: str | os.PathLike, gpu: bool, threads: int):
        tc = engine()
        if gpu:
            if not gpus():
                raise RuntimeError("no graphics device that transcribe.cpp can use")
            self.device = gpus()[0]
            self.model = tc.Model(os.fspath(path), device=self.device)
        else:
            self.device = None
            self.model = tc.Model(os.fspath(path), backend="cpu")
        try:
            self.session = self.model.session(n_threads=0 if gpu else threads)
            caps = self.model.capabilities
            self.detects = caps.supports_language_detect  # Parakeet: writes the language it hears
            self.timestamps = caps.max_timestamp_kind  # "token" (Parakeet) or "none" (Canary)
            self.translates = caps.supports_translate
            self.targets = set(caps.translate_target_languages)
            self.languages = set(caps.languages)
            self.vocabulary = self.model.supports("vocabulary")
        except Exception:
            self.close()
            raise

    @property
    def where(self) -> str:
        """For the log and the menu: "vulkan (NVIDIA GeForce RTX 3060)" or "cpu"."""
        return f"{self.device.kind} ({self.device.description or self.device.name})" if self.device else "cpu"

    @property
    def words(self) -> bool:
        """Whether a pass gives word times (needed to type while speaking)."""
        return self.timestamps in ("token", "word")

    def run(self, audio: np.ndarray, language: str | None = None, vocabulary=None, target: str | None = None,
            offset: float = 0.0) -> list:
        """One pass over 16 kHz audio. language: needed when the model doesn't detect it (Canary; "en"
        if none is given), ignored when it does. target: translate into this language (Canary), when
        it differs from `language`."""
        options = {"timestamps": "token" if self.timestamps == "token" else "word" if self.timestamps == "word"
                   else "none"}
        if not self.detects:
            options["language"] = language or "en"
            if target and target != options["language"] and self.translates and target in self.targets:
                options.update(task="translate", target_language=target)
        if vocabulary and self.vocabulary:
            options["vocabulary"] = list(vocabulary)
        pcm = np.ascontiguousarray(audio, dtype=np.float32)
        if not pcm.size:
            return []
        result = self.session.run(pcm, **options)
        return segments_of(result, offset, len(pcm) / RATE)

    def close(self) -> None:
        for thing in ("session", "model"):
            obj = self.__dict__.pop(thing, None)
            if obj is not None:
                try:
                    obj.close()
                except Exception as e:
                    log.debug("closing the %s failed: %s", thing, e)


class LanguageDetector:
    """Which of the allowed languages a clip of speech is in (VoxLingua107), on the processor."""

    def __init__(self, path: str | os.PathLike, threads: int = 2):
        tc = engine()
        self.model = tc.Model(os.fspath(path), backend="cpu")
        try:
            self.session = self.model.langid_session(n_threads=threads)
            info = self.model.langid_info
            self.min_samples = info.min_audio_ms * RATE // 1000
            self.max_samples = info.max_audio_ms * RATE // 1000
        except Exception:
            self.close()
            raise

    def shares(self, speech: np.ndarray, allowed=("en", "sk")) -> dict[str, float] | None:
        """Each allowed language's share of their combined probability for this speech (its first
        30 s), or None when it is too short to tell (under half a second)."""
        pcm = np.ascontiguousarray(speech[:self.max_samples], dtype=np.float32)
        if len(pcm) < self.min_samples:
            return None
        result = self.session.run(pcm, allowed=list(allowed))
        return {c.code: float(c.p) for c in result.candidates}

    def close(self) -> None:
        for thing in ("session", "model"):
            obj = self.__dict__.pop(thing, None)
            if obj is not None:
                try:
                    obj.close()
                except Exception as e:
                    log.debug("closing the language detector's %s failed: %s", thing, e)
