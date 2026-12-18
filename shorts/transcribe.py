"""Transcription. Uses faster-whisper if installed; also accepts a sidecar transcript for sources that ship one."""
import json
import re
from pathlib import Path


def _srt_time(s):
    h, m, rest = s.replace(",", ".").split(":")
    return int(h) * 3600 + int(m) * 60 + float(rest)


def parse_srt(text):
    out = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [l for l in block.splitlines() if l.strip()]
        for i, l in enumerate(lines):
            m = re.match(r"(\d+:\d+:\d+[,.]\d+)\s*-->\s*(\d+:\d+:\d+[,.]\d+)", l)
            if m:
                out.append({"start": _srt_time(m.group(1)), "end": _srt_time(m.group(2)),
                            "text": " ".join(lines[i + 1:]).strip()})
                break
    return out


def transcribe(media_path, model_size="small"):
    p = Path(media_path)
    side_json, side_srt = p.with_suffix(".transcript.json"), p.with_suffix(".srt")
    if side_json.exists():
        return json.loads(side_json.read_text())
    if side_srt.exists():
        return parse_srt(side_srt.read_text())
    try:
        from faster_whisper import WhisperModel
    except ImportError as e:
        raise RuntimeError("faster-whisper is not installed (pip install faster-whisper) "
                           "and no sidecar .srt/.transcript.json was found") from e
    model = WhisperModel(model_size, compute_type="int8")
    segs, _ = model.transcribe(str(p), vad_filter=True)
    return [{"start": s.start, "end": s.end, "text": s.text.strip()} for s in segs]
