"""📝 Whisper worker for audiobook transcripts (run by audiobooks.py with a Python that has mlx-whisper).

usage: python transcribe_worker.py MODEL LANG
Reads one JSON request per line on stdin: {"audio": path, "start": seconds, "dur": seconds}
Writes JSON lines on stdout: {"p": 0..1} while it works, then {"segments": [{"s", "e", "t"}]} (times relative to
`start`) or {"error": "..."}. The model is loaded once and kept for every request.
"""
import json
import subprocess
import sys

import numpy as np


def out(d):
    sys.stdout.write(json.dumps(d, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def load(path, start, dur):
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-ss", str(start), "-t", str(dur), "-i", path,
           "-f", "s16le", "-ac", "1", "-ar", "16000", "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.int16).flatten().astype(np.float32) / 32768.0


def main():
    model, lang = sys.argv[1], sys.argv[2]
    import mlx_whisper
    T = sys.modules["mlx_whisper.transcribe"]   # the module (mlx_whisper.transcribe is also the function)

    class Bar:            # mlx_whisper's tqdm progress bar → {"p": …} lines
        def __init__(self, total=None, **_k):
            self.total, self.n = total or 1, 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def update(self, k):
            self.n += k
            out({"p": round(min(1.0, self.n / self.total), 3)})

    T.tqdm.tqdm = Bar
    for line in sys.stdin:
        try:
            req = json.loads(line)
            audio = load(req["audio"], float(req.get("start") or 0), float(req.get("dur") or 600))
            if len(audio) < 1600:
                out({"segments": []})
                continue
            r = mlx_whisper.transcribe(audio, path_or_hf_repo=model, language=lang or None, verbose=False,
                                       condition_on_previous_text=False, no_speech_threshold=0.6,
                                       compression_ratio_threshold=2.4)
            segs = [{"s": round(s["start"], 2), "e": round(s["end"], 2), "t": s["text"].strip()}
                    for s in r["segments"] if s["text"].strip() and s.get("no_speech_prob", 0) < 0.85]
            out({"segments": segs})
        except Exception as ex:  # noqa: BLE001
            out({"error": str(ex)[:300]})


if __name__ == "__main__":
    main()
