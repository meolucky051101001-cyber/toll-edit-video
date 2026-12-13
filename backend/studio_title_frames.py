"""Fixed title frames and output-time caption hiding for the Studio renderer."""
from __future__ import annotations

import json
import math
import os
import re
from functools import lru_cache

_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")


def _number(value, default, low, high):
    try:
        number = float(default if value is None or value == "" else value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError("Thông số title phải là số hữu hạn.") from exc
    if not math.isfinite(number):
        raise ValueError("Thông số title phải là số hữu hạn.")
    return min(high, max(low, number))


def _color(value, default):
    return value.upper() if isinstance(value, str) and _COLOR.fullmatch(value) else default


def normalize_title_clip(clip):
    """Normalize only the explicit titleFrame contract; generic text is untouched."""
    frame = clip.get("titleFrame")
    if not isinstance(frame, dict):
        raise ValueError("Title thiếu thông số khung.")
    style = clip.get("style") if isinstance(clip.get("style"), dict) else {}
    pos = clip.get("pos") if isinstance(clip.get("pos"), dict) else {}
    text = str(clip.get("text") or "").replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(ch for ch in text if ch == "\n" or ord(ch) >= 32)
    if len(text) > 4000:
        raise ValueError("Title tối đa 4000 ký tự.")
    return {
        **clip, "text": text, "kind": "title",
        "at": _number(clip.get("at"), 0, 0, 864000),
        "dur": _number(clip.get("dur"), 4, 0.1, 86400),
        "boxWidthPct": _number(clip.get("boxWidthPct"), 0.9, 0.2, 1),
        "boxWidthLocked": True,
        "pos": {"x": _number(pos.get("x"), 0.5, 0, 1),
                "y": _number(pos.get("y"), 0.5, 0, 1)},
        "style": {"fontSize": _number(style.get("fontSize"), 64, 12, 240),
                  "color": _color(style.get("color"), "#FFFFFF"),
                  "outlineColor": _color(style.get("outlineColor"), "#000000"),
                  "outlineWidth": _number(style.get("outlineWidth"), 0, 0, 12),
                  "bgOpacity": 0, "bold": style.get("bold", True) is not False},
        "animIn": "none", "animOut": "none",
        "titleFrame": {"background": _color(frame.get("background"), "#000000"),
                       "heightPct": _number(frame.get("heightPct"), 0.14, 0.04, 0.6),
                       "hideSubtitles": frame.get("hideSubtitles", True) is not False},
    }


def frame_geometry(clip, width, height):
    """Integer bounds in the actual video canvas; position is the frame center."""
    width, height = max(2, int(width)), max(2, int(height))
    fw = max(1, min(width, int(math.floor(width * clip["boxWidthPct"] + 0.5))))
    fh = max(1, min(height, int(math.floor(height * clip["titleFrame"]["heightPct"] + 0.5))))
    left = int(math.floor(min(width - fw, max(0, clip["pos"]["x"] * width - fw / 2)) + 0.5))
    top = int(math.floor(min(height - fh, max(0, clip["pos"]["y"] * height - fh / 2)) + 0.5))
    return left, top, left + fw, top + fh


@lru_cache(maxsize=2)
def _reference_font(bold):
    try:
        from PIL import ImageFont
        names = [os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts", "arialbd.ttf" if bold else "arial.ttf"),
                 "Arial Bold.ttf" if bold else "Arial.ttf",
                 "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf" if bold else
                 "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"]
        for name in names:
            try:
                return ImageFont.truetype(name, 1024)
            except OSError:
                continue
    except ImportError:
        pass
    return None


def _text_width(text, size, bold):
    font = _reference_font(bold)
    if font is not None:
        return font.getlength(text) * size / 1024
    # Conservative fallback when the optional preview font library is unavailable.
    return len(text) * size


def _wrap(text, inner_width, size, bold):
    lines = []
    for paragraph in text.split("\n"):
        words = paragraph.split()
        if not words:
            lines.append("")
            continue
        current = ""
        for word in words:
            candidate = f"{current} {word}" if current else word
            if current and _text_width(candidate, size, bold) > inner_width:
                lines.append(current)
                current = ""
            if _text_width(word, size, bold) > inner_width:
                for char in word:
                    if current and _text_width(current + char, size, bold) > inner_width:
                        lines.append(current)
                        current = ""
                    current += char
            else:
                current = f"{current} {word}" if current else word
        lines.append(current)
    return lines or [""]


def fit_title_text(clip, width, height):
    left, top, right, bottom = frame_geometry(clip, width, height)
    fw, fh = right - left, bottom - top
    inner_width = max(1, fw - 2 * max(2, fw * 0.04))
    inner_height = max(1, fh - 2 * max(2, fh * 0.08))
    size = clip["style"]["fontSize"] * height / 1920
    bold = clip["style"]["bold"]
    # Reflow after shrinking: a smaller font can fit fewer lines at a larger size
    # than simply scaling the first wrapped layout.
    for _ in range(80):
        lines = _wrap(clip["text"], inner_width, size, bold)
        widest = max((_text_width(line, size, bold) for line in lines), default=0)
        if widest <= inner_width and len(lines) * size * 1.2 <= inner_height:
            return size, lines
        ratio = min(inner_width / max(1, widest), inner_height / max(1, len(lines) * size * 1.2))
        size = max(0.1, size * min(0.95, ratio))
    return size, _wrap(clip["text"], inner_width, size, bold)


def _ass_color(value):
    return "&H00" + value[5:7] + value[3:5] + value[1:3]


def _ass_time(value):
    ticks = max(0, int(round(value * 100)))
    hours, rem = divmod(ticks, 360000)
    minutes, rem = divmod(rem, 6000)
    seconds, centiseconds = divmod(rem, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centiseconds:02d}"


def _literal_ass(text):
    # ASS has no dependable escape for a literal backslash before N/n/h.
    # WORD JOINER is invisible but prevents libass interpreting user text as tags.
    return text.replace("\\", "\\\u2060").replace("{", "（").replace("}", "）")


def title_ass_parts(clip, index, width, height):
    clip = normalize_title_clip(clip)
    left, top, right, bottom = frame_geometry(clip, width, height)
    size, wrapped = fit_title_text(clip, width, height)
    fg = _ass_color(clip["style"]["color"])
    bg = _ass_color(clip["titleFrame"]["background"])
    outline = _ass_color(clip["style"]["outlineColor"])
    ow = clip["style"]["outlineWidth"] * height / 1920
    bold = -1 if clip["style"]["bold"] else 0
    styles = [
        f"Style: TF{index},Arial,1,{bg},{bg},{bg},{bg},0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1",
        f"Style: TT{index},Arial,{size:.3f},{fg},{fg},{outline},&HFF000000,{bold},0,0,0,100,100,0,0,1,{ow:.3f},0,5,0,0,0,1",
    ]
    times = f"{_ass_time(clip['at'])},{_ass_time(clip['at'] + clip['dur'])}"
    rectangle = f"m 0 0 l {right-left} 0 {right-left} {bottom-top} 0 {bottom-top}"
    drawing = f"{{\\an7\\pos({left},{top})\\bord0\\shad0\\p1}}{rectangle}{{\\p0}}"
    tags = f"{{\\an5\\pos({(left+right)/2:.1f},{(top+bottom)/2:.1f})\\clip({left},{top},{right},{bottom})\\q2}}"
    text = "\\N".join(_literal_ass(line) for line in wrapped) or " "
    events = [f"Dialogue: 0,{times},TF{index},,0,0,0,,{drawing}",
              f"Dialogue: 1,{times},TT{index},,0,0,0,,{tags}{text}"]
    return styles, events


def normalize_intervals(intervals):
    result = []
    for item in intervals or []:
        if isinstance(item, dict):
            start, end = item.get("start"), item.get("end")
        else:
            start, end = item
        start = _number(start, 0, 0, 864000)
        end = _number(end, 0, 0, 864000)
        if end > start:
            result.append((start, end))
    merged = []
    for start, end in sorted(result):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return [{"start": start, "end": end} for start, end in merged]


def title_hidden_intervals(mapped_clips):
    return normalize_intervals([
        {"start": clip["at"], "end": clip["at"] + clip["dur"]}
        for raw in mapped_clips if isinstance(raw.get("titleFrame"), dict)
        for clip in [normalize_title_clip(raw)] if clip["titleFrame"]["hideSubtitles"]
    ])


def subtract_intervals(start, end, hidden):
    pieces = [(start, end)]
    for interval in hidden:
        lo, hi = interval["start"], interval["end"]
        pieces = [(a, min(b, lo)) for a, b in pieces if a < lo and min(b, lo) > a] + [
            (max(a, hi), b) for a, b in pieces if b > hi and b > max(a, hi)]
    return sorted(pieces)


def hide_srt_captions(cues, intervals):
    hidden = normalize_intervals(intervals)
    return [{**cue, "start": start, "end": end} for cue in cues
            for start, end in subtract_intervals(float(cue["start"]), float(cue["end"]), hidden)]


def _seconds(value):
    hours, minutes, seconds = value.strip().split(":")
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def hide_ass_captions(content, intervals):
    """Subtract OUTPUT-file intervals after source covers have been retimed once."""
    hidden = normalize_intervals(intervals)
    if not hidden:
        return content
    output, columns, in_events = [], [], False
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_events = stripped.lower() == "[events]"
        if in_events and stripped.lower().startswith("format:"):
            columns = [part.strip().lower() for part in stripped.split(":", 1)[1].split(",")]
        if line.startswith("; ToolV1BlurData: "):
            metadata = json.loads(line.split(": ", 1)[1])
            for key in ("boxes", "text_boxes"):
                if isinstance(metadata.get(key), list):
                    metadata[key] = hide_srt_captions(metadata[key], hidden)
            output.append("; ToolV1BlurData: " + json.dumps(metadata, ensure_ascii=False, separators=(",", ":")))
        elif in_events and stripped.lower().startswith("dialogue:"):
            cols = columns or ["layer", "start", "end", "style", "name", "marginl", "marginr", "marginv", "effect", "text"]
            parts = line.split(":", 1)[1].lstrip().split(",", len(cols) - 1)
            if len(parts) != len(cols) or not all(key in cols for key in ("style", "start", "end")):
                raise ValueError("ASS caption event không hợp lệ.")
            if parts[cols.index("style")].strip() not in {"TextStyle", "BgStyle"}:
                output.append(line)
                continue
            si, ei = cols.index("start"), cols.index("end")
            for start, end in subtract_intervals(_seconds(parts[si]), _seconds(parts[ei]), hidden):
                row = list(parts)
                row[si], row[ei] = _ass_time(start), _ass_time(end)
                if row[si] != row[ei]:
                    output.append("Dialogue: " + ",".join(row))
        else:
            output.append(line)
    return "\n".join(output) + "\n"
