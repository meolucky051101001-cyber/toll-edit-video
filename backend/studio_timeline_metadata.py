"""Retiming helpers for source-time ASS and ToolV1 blur metadata."""
from __future__ import annotations

import json
import math
import re

_BLUR_MARKER = "; ToolV1BlurData: "
_ASS_TIME = re.compile(r"^(\d+):(\d{2}):(\d{2})\.(\d{1,3})$")
_XFADE = frozenset("fade fadeblack fadewhite fadegrays dissolve pixelize wipeleft wiperight wipeup wipedown wipetl wipetr wipebl wipebr slideleft slideright slideup slidedown smoothleft smoothright smoothup smoothdown circleopen circleclose circlecrop rectcrop vertopen vertclose horzopen horzclose radial distance diagtl diagtr diagbl diagbr hlslice hrslice vuslice vdslice hblur squeezeh squeezev zoomin".split())


def _seconds(value: str) -> float:
    match = _ASS_TIME.fullmatch(value.strip())
    if not match:
        raise ValueError(f"Invalid ASS time: {value!r}")
    hours, minutes, seconds, fraction = match.groups()
    result = int(hours) * 3600 + int(minutes) * 60 + int(seconds) + int(fraction) / (10 ** len(fraction))
    if not math.isfinite(result):
        raise ValueError("ASS timestamp is not finite")
    return result


def _ass_time(value: float) -> str:
    ticks = max(0, int(round(value * 100)))
    hours, rem = divmod(ticks, 360000)
    minutes, rem = divmod(rem, 6000)
    seconds, centiseconds = divmod(rem, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centiseconds:02d}"


def _timeline_segments(clips):
    if not isinstance(clips, list) or not clips:
        raise ValueError("Timeline clips are required")
    rows, durations = [], []
    for clip in clips:
        if not isinstance(clip, dict):
            raise ValueError("Timeline clip must be an object")
        try:
            start, end = float(clip["start"]), float(clip["end"])
            speed = float(1.0 if clip.get("speed") is None else clip["speed"])
            freeze = float(0.0 if clip.get("freeze") is None else clip["freeze"])
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Timeline clip has invalid bounds/effects") from exc
        if not all(math.isfinite(v) for v in (start, end, speed, freeze)) or end <= start:
            raise ValueError("Timeline clip bounds/effects must be finite and ordered")
        start = max(0.0, start)
        if end <= start:
            raise ValueError("Timeline clip is empty after source clipping")
        speed = min(4.0, max(0.25, speed))
        freeze = min(10.0, max(0.0, freeze))
        duration = (end - start) / speed + freeze
        rows.append({"start": start, "end": end, "speed": speed, "freeze": freeze,
                     "reverse": bool(clip.get("reverse")), "trans": clip.get("trans")})
        durations.append(duration)

    transitions = {}
    for index, row in enumerate(rows[:-1]):
        trans = row["trans"] if isinstance(row["trans"], dict) else {}
        kind = str(trans.get("type") or "").strip().lower()
        if kind not in _XFADE:
            continue
        raw_duration = trans.get("dur", 0.5)
        try:
            duration = float(0.5 if raw_duration is None or raw_duration == "" else raw_duration)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Transition duration is invalid") from exc
        if not math.isfinite(duration):
            raise ValueError("Transition duration must be finite")
        duration = min(1.0, max(0.0, duration), 0.9 * min(durations[index], durations[index + 1]))
        if duration >= 0.05:
            transitions[index] = duration

    cursor, result = 0.0, []
    for index, (row, duration) in enumerate(zip(rows, durations)):
        base = cursor - sum(value for prior, value in transitions.items() if prior < index)
        result.append({**row, "base": max(0.0, base)})
        cursor += duration
    return result


def _map_interval(start: float, end: float, segments):
    mapped = []
    for segment in segments:
        src_start = max(start, segment["start"])
        src_end = min(end, segment["end"])
        if src_end <= src_start:
            continue
        base, freeze, speed = segment["base"], segment["freeze"], segment["speed"]
        if segment["reverse"]:
            out_start = base + freeze + (segment["end"] - src_end) / speed
            out_end = base + freeze + (segment["end"] - src_start) / speed
            active_at_head = src_end >= segment["end"] - 1e-9
        else:
            out_start = base + freeze + (src_start - segment["start"]) / speed
            out_end = base + freeze + (src_end - segment["start"]) / speed
            active_at_head = src_start <= segment["start"] + 1e-9
        if freeze > 0 and active_at_head:
            out_start = base
        if out_end > out_start:
            mapped.append((out_start, out_end))
    return mapped


def retime_blur_metadata(content: str, clips) -> str:
    """Retiming only time intervals in ToolV1BlurData; geometry/settings stay intact."""
    segments = _timeline_segments(clips)
    output = []
    for raw_line in content.splitlines(keepends=True):
        body = raw_line.rstrip("\r\n")
        ending = raw_line[len(body):]
        if not body.startswith(_BLUR_MARKER):
            output.append(raw_line)
            continue
        try:
            data = json.loads(body[len(_BLUR_MARKER):])
            for key in ("boxes", "text_boxes"):
                if key not in data:
                    continue
                boxes = data[key]
                if not isinstance(boxes, list):
                    raise ValueError(f"ToolV1BlurData {key} must be a list")
                remapped = []
                for box in boxes:
                    start, end = float(box["start"]), float(box["end"])
                    if not math.isfinite(start) or not math.isfinite(end) or end <= start:
                        raise ValueError("ToolV1BlurData interval is invalid")
                    for out_start, out_end in _map_interval(start, end, segments):
                        remapped.append({**box, "start": round(out_start, 6), "end": round(out_end, 6)})
                data[key] = remapped
            output.append(_BLUR_MARKER + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + ending)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError("Invalid ToolV1BlurData marker") from exc
    return "".join(output)


def retime_ass_dialogues(content: str, clips, style_filter=None, remap_blur: bool = True) -> str:
    """Map source ASS Dialogue events through timeline clips; preserve non-time fields."""
    segments = _timeline_segments(clips)
    if style_filter is None:
        selected = None
    elif isinstance(style_filter, str):
        selected = {style_filter.casefold()}
    else:
        selected = {str(style).casefold() for style in style_filter}
    output = []
    for raw_line in content.splitlines(keepends=True):
        body = raw_line.rstrip("\r\n")
        ending = raw_line[len(body):]
        if not body.startswith("Dialogue:"):
            output.append(raw_line)
            continue
        prefix, separator, fields_text = body.partition(":")
        if not separator:
            output.append(raw_line)
            continue
        whitespace = fields_text[:len(fields_text) - len(fields_text.lstrip())]
        fields = fields_text.lstrip().split(",", 9)
        if len(fields) != 10:
            raise ValueError("ASS Dialogue must contain all 10 fields")
        style = fields[3].strip().casefold()
        if selected is not None and style not in selected:
            output.append(raw_line)
            continue
        start, end = _seconds(fields[1]), _seconds(fields[2])
        if end <= start:
            raise ValueError("ASS Dialogue end must be after start")
        intervals = _map_interval(start, end, segments)
        if not intervals:
            continue
        replacement = []
        for out_start, out_end in intervals:
            out_fields = list(fields)
            out_fields[1], out_fields[2] = _ass_time(out_start), _ass_time(out_end)
            if _seconds(out_fields[2]) <= _seconds(out_fields[1]):
                out_fields[2] = _ass_time(_seconds(out_fields[1]) + 0.01)
            replacement.append(prefix + ":" + whitespace + ",".join(out_fields))
        newline = ending or "\n"
        for index, line in enumerate(replacement):
            output.append(line + (newline if index < len(replacement) - 1 or ending else ""))
    result = "".join(output)
    return retime_blur_metadata(result, clips) if remap_blur else result
