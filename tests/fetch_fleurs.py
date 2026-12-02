"""Download real English and Slovak test sentences (Google FLEURS: read speech + reference text).

Plain python3 is enough:  python3 tests/fetch_fleurs.py      (~27 MB into tests/fleurs/)
"""
import json
import time
import urllib.error
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parent / "fleurs"
API = "https://datasets-server.huggingface.co/rows?dataset=WueNLP/belebele-fleurs&config={}&split=test&offset={}&length=10"


def get(url: str, attempts: int = 5):
    """The response, tried again after a pause when the server is busy for a moment (its 503s)."""
    for attempt in range(attempts):
        try:
            return urllib.request.urlopen(url, timeout=60)
        except (urllib.error.URLError, TimeoutError) as e:
            busy = not isinstance(e, urllib.error.HTTPError) or e.code in (429, 500, 502, 503, 504)
            if not busy or attempt == attempts - 1:
                raise
            print(f"  ({e}; again in {5 * 2 ** attempt} s)", flush=True)
            time.sleep(5 * 2 ** attempt)


def fetch(config: str, want: int) -> None:
    items, offset = [], 0
    while len(items) < want:
        rows = json.load(get(API.format(config, offset)))["rows"]
        if not rows:
            break
        for row in rows:
            for sentence in row["row"]["sentence_data"]:
                if len(items) >= want or not sentence["audio"]:
                    continue
                name = f"{config}_{len(items):02d}.wav"
                (OUT / name).write_bytes(get(sentence["audio"][0][0]["src"]).read())
                items.append({"file": name, "text": sentence["raw_transcription"]})
        offset += 10
    (OUT / f"{config}.json").write_text(json.dumps(items, ensure_ascii=False, indent=1))
    print(f"{config}: {len(items)} sentences")


OUT.mkdir(exist_ok=True)
fetch("slk_Latn", 30)
fetch("eng_Latn", 15)
