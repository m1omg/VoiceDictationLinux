"""Compare the downloaded speech models on your own voice (dictate.py --compare, or the menu's Compare
models on your voice).

Every kept recording (keep_recordings, or the menu's "Keep my dictations as audio for the comparison")
goes through every downloaded model, one model at a time, the way a dictation is transcribed: in the
language the dictation was in when it was a fixed one, else in the one the model's own way of detecting
picks (Parakeet needs none). The texts go side by side on a page in the web browser, each recording
playable, where you click the best text of each row and the page counts the winners. It runs at low
priority, beside a running dictation. Nothing leaves this computer; the page is deleted with the
recordings (the menu's Delete the kept recordings).
"""
from __future__ import annotations

import html
import json
import logging
import os
import sys
import time
import wave
import webbrowser
from pathlib import Path

import numpy as np

from i18n import set_language, t

log = logging.getLogger("dictate")


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768


def label_of(path: Path) -> tuple[str, str, str]:
    """(when, mode, language) from a kept recording's name: 2026-12-01_17-05-03_auto-sk-12.3s.wav."""
    date, clock, rest = (path.stem.split("_", 2) + ["", ""])[:3]
    mode, language = (rest.split("-") + ["", ""])[:2]
    return f"{date} {clock.replace('-', ':')}", mode, language


def lower_priority() -> None:
    try:
        if sys.platform == "win32":
            import psutil
            psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
        else:
            os.nice(10)
    except Exception as e:
        log.debug("could not lower the priority: %s", e)


def run(d, cfg, recordings: list[Path], names: list[str], device: str) -> dict:
    """{model: [(text, seconds, language) per recording]}; a model that can't load gets None."""
    results: dict[str, list | None] = {}
    audio = {path: read_wav(path) for path in recordings}
    for name in names:
        tr = d.Transcriber(cfg)
        try:
            tr.load(device, name, name)
            if tr.name != name:
                raise RuntimeError(f"{name} did not load")
        except Exception as e:
            log.warning("compare: %s can't be loaded: %s", name, e)
            results[name] = None
            tr.unload()
            continue
        print(f"{tr.desc}:", flush=True)
        rows = []
        for path in recordings:
            _when, mode, _language = label_of(path)
            pcm = audio[path]
            started = time.monotonic()
            try:
                language = None if tr.writes_language else mode if mode in d.AUTO_LANGUAGES else tr.detect(pcm)[0]
                text = " ".join(seg.text.strip() for seg in tr.run(pcm, language))
                language = language or ("sk" if d.looks_slovak(text) else "en")
                text = d.clean_text(text, cfg, tr.translation(language) or language).strip()
            except Exception as e:
                text, language = f"({e})", "?"
            rows.append((text, time.monotonic() - started, language))
            print(f"  {path.name}: {rows[-1][1]:.2f} s", flush=True)
        results[name] = rows
        tr.unload()
    return results


PAGE = """<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><title>{title}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root {{ --fg: {fg}; --bg: {bg}; --line: {line}; --pick: {pick}; }}
body {{ font: {px}px/1.45 system-ui, sans-serif; color: var(--fg); background: var(--bg); margin: 1em; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ border: 1px solid var(--line); padding: .45em .6em; vertical-align: top; text-align: left; }}
td.text {{ cursor: pointer; }}
td.text:hover {{ outline: 2px solid var(--line); }}
td.picked {{ background: var(--pick); color: var(--bg); }}
.small {{ font-size: .8em; opacity: .8; }}
audio {{ width: 100%; min-width: 12em; }}
#tally {{ font-size: 1.1em; margin: .6em 0 1em; }}
</style></head><body>
<h1>{title}</h1>
<p>{intro}</p>
<p id="tally"></p>
<table><thead><tr><th>{recording}</th>{heads}</tr></thead><tbody>
{rows}
</tbody></table>
<script>
const models = {models};
const picks = {{}};
function tally() {{
  const count = Object.fromEntries(models.map(m => [m, 0]));
  Object.values(picks).forEach(m => count[m]++);
  document.getElementById("tally").textContent = {tally_label} + " " +
    models.map(m => m + ": " + count[m]).join(", ");
}}
document.querySelectorAll("td.text").forEach(td => td.addEventListener("click", () => {{
  const row = td.dataset.row;
  document.querySelectorAll(`td.text[data-row="${{row}}"]`).forEach(c => c.classList.remove("picked"));
  td.classList.add("picked");
  picks[row] = td.dataset.model;
  tally();
}}));
tally();
</script></body></html>
"""


def page(recordings: list[Path], results: dict, ui_language: str, scale: float, colors: str) -> str:
    set_language(ui_language)
    fg, bg = {"yellow-on-black": ("#ffff00", "#000000"), "white-on-black": ("#ffffff", "#000000"),
              "black-on-white": ("#000000", "#ffffff"), "black-on-yellow": ("#000000", "#ffff00")}.get(
        colors, ("#000000", "#ffffff"))
    names = [name for name, rows in results.items() if rows is not None]
    totals = {name: sum(row[1] for row in results[name]) for name in names}
    heads = "".join(f"<th>{html.escape(name)}<div class=small>{html.escape(t('{seconds} s in all', seconds=f'{totals[name]:.1f}'))}"
                    "</div></th>" for name in names)
    rows = []
    for i, path in enumerate(recordings):
        when, mode, language = (html.escape(x) for x in label_of(path))
        cells = [f'<td><audio controls preload="none" src="{html.escape(path.as_uri())}"></audio>'
                 f'<div class=small>{when} · {mode} · {language}</div></td>']
        for name in names:
            text, seconds, said = results[name][i]
            cells.append(f'<td class=text data-row="{i}" data-model="{html.escape(name)}">{html.escape(text) or "—"}'
                         f'<div class=small>{seconds:.2f} s · {html.escape(said)}</div></td>')
        rows.append("<tr>" + "".join(cells) + "</tr>")
    return PAGE.format(
        lang=ui_language, title=html.escape(t("Speech models on your voice")),
        intro=html.escape(t("Each row is one of your dictations, as each model writes it. Play it, then click the text "
                            "that is closest to what you said; the counts above add them up. Nothing here leaves "
                            "this computer.")),
        recording=html.escape(t("Recording")), heads=heads, rows="\n".join(rows), models=json.dumps(names),
        tally_label=json.dumps(t("Best texts so far:")), px=round(16 * min(3.0, max(1.0, scale))),
        fg=fg, bg=bg, line=fg, pick=fg)


def main(d, cfg) -> int:
    """dictate.py --compare: d is the dictate module (dictate.py runs as __main__)."""
    lower_priority()
    ui = d.UiState(cfg)
    recordings = sorted(d.RECORDINGS_DIR.glob("*.wav")) if d.RECORDINGS_DIR.is_dir() else []
    if not recordings:
        print("No kept recordings: switch on the menu's Compare models on your voice > Keep my dictations as audio, "
              "dictate for a while, then compare.")
        return 1
    names = [name for name in d.models.MODELS if d.models.installed(d.MODELS_DIR, name)]
    print(f"Comparing {len(names)} models on {len(recordings)} recordings: {', '.join(names)}", flush=True)
    results = run(d, cfg, recordings, names, ui.device)
    out = d.APP_DIR / "comparison.html"
    out.write_text(page(recordings, results, ui.ui_language, ui.ui_scale, ui.ui_colors), encoding="utf-8")
    try:
        os.chmod(out, 0o600)
    except OSError:
        pass
    print(f"The comparison: {out}", flush=True)
    d.notify(t("The comparison of the models is ready"), t("It opens in the web browser: {path}", path=out))
    webbrowser.open(out.as_uri())
    return 0
