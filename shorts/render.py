"""FFmpeg rendering: cut, 9:16 reframe (blurred-background fit), burned-in captions + hook, fades."""
import re
import subprocess
from pathlib import Path

W, H = 1080, 1920


def run(cmd):
    return subprocess.run(cmd, check=True, capture_output=True, text=True)


def _ts(t):
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02}:{s:02}.{cs:02}"


def caption_chunks(transcript, start, end, max_words=4):
    """Split transcript segments into short on-screen chunks, timing proportional to character length."""
    out = []
    for seg in transcript:
        if seg["end"] <= start or seg["start"] >= end:
            continue
        ws = seg["text"].split()
        if not ws:
            continue
        groups = [ws[i:i + max_words] for i in range(0, len(ws), max_words)]
        total = sum(len(" ".join(g)) for g in groups) or 1
        t = max(seg["start"], start)
        span_end = min(seg["end"], end)
        span = span_end - t
        for g in groups:
            d = span * len(" ".join(g)) / total
            out.append((t - start, t - start + d, " ".join(g)))
            t += d
    return out


def build_ass(chunks, hook, duration):
    esc = lambda s: re.sub(r"[{}\\]", "", s).replace("\n", " ")
    head = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: %d\nPlayResY: %d\n\n"
        "[V4+ Styles]\nFormat: Name,Fontname,Fontsize,PrimaryColour,OutlineColour,BackColour,Bold,Italic,"
        "Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
        "Style: Cap,DejaVu Sans,78,&H00FFFFFF,&H00000000,&H64000000,1,0,0,0,100,100,0,0,1,6,2,2,80,80,520,1\n"
        "Style: Hook,DejaVu Sans,62,&H0000E5FF,&H00000000,&H64000000,1,0,0,0,100,100,0,0,1,6,2,8,70,70,260,1\n\n"
        "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n" % (W, H))
    ev = [f"Dialogue: 0,{_ts(0)},{_ts(min(3.0, duration))},Hook,,0,0,0,,{esc(hook)}"]
    for a, b, text in chunks:
        ev.append(f"Dialogue: 0,{_ts(a)},{_ts(max(b, a + 0.2))},Cap,,0,0,0,,{esc(text.upper())}")
    return head + "\n".join(ev) + "\n"


def render_clip(src, start, end, transcript, hook, out_path, work_dir):
    out_path, work_dir = Path(out_path), Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    dur = end - start
    ass = work_dir / (out_path.stem + ".ass")
    ass.write_text(build_ass(caption_chunks(transcript, start, end), hook, dur), encoding="utf-8")
    vf = (f"split[a][b];[a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=8:2,scale={W}:{H}[bg];"
          f"[b]scale={W}:-2:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,"
          f"subtitles={ass.name},fade=t=in:d=0.3,fade=t=out:st={max(0, dur - 0.3):.2f}:d=0.3,format=yuv420p")
    af = f"afade=t=in:d=0.2,afade=t=out:st={max(0, dur - 0.3):.2f}:d=0.3"
    subprocess.run(
        ["ffmpeg", "-y", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(Path(src).resolve()),
         "-vf", vf, "-af", af, "-r", "30", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
         "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out_path.resolve())],
        check=True, capture_output=True, text=True, cwd=str(work_dir))
    return out_path
