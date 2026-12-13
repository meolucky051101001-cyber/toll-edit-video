"""Select the Chinese subtitle band without following text printed on products."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from statistics import median
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


DEFAULT_SUBTITLE_TOP = 0.75
DEFAULT_SUBTITLE_BOTTOM = 0.82


@dataclass(frozen=True)
class SubtitleBandSelection:
    top: float
    bottom: float
    mode: str
    support: int
    selected_by_segment: Mapping[int, Mapping[str, Any]]
    candidate_count: int
    selected_by_sample: Mapping[int, Sequence[Mapping[str, Any]]] = field(default_factory=dict)


@dataclass(frozen=True)
class _Candidate:
    block: Mapping[str, Any]
    sample_key: Any
    segment_id: Optional[int]
    normalized_text: str
    center_y: float
    geometry_score: float
    text_score: float
    strong_text_match: bool
    composite: bool = False

    @property
    def rank_score(self) -> float:
        return self.text_score * 2.5 + self.geometry_score + (
            1.0 if self.strong_text_match else 0.0
        ) + (0.25 if self.composite else 0.0)


def _value(block: Any, name: str, default: Any = None) -> Any:
    if isinstance(block, Mapping):
        return block.get(name, default)
    return getattr(block, name, default)


def _normalized_text(value: Any) -> str:
    return "".join(
        character.lower()
        for character in str(value or "")
        if character.isalnum() or "\u3400" <= character <= "\u9fff"
    )


def _chinese_text(value: Any) -> str:
    return "".join(
        character
        for character in str(value or "")
        if "\u3400" <= character <= "\u9fff"
    )


def _text_match(block_text: Any, speech_text: Any) -> Tuple[float, bool]:
    """Return a conservative substring score for an OCR line against ASR text."""

    block = _chinese_text(block_text)
    speech = _chinese_text(speech_text)
    if len(block) < 2 or len(speech) < 2:
        return 0.0, False

    matcher = SequenceMatcher(None, block, speech, autojunk=False)
    matching = [item for item in matcher.get_matching_blocks() if item.size]
    longest = max((item.size for item in matching), default=0)
    ordered = sum(item.size for item in matching)
    longest_coverage = longest / float(len(block))
    ordered_coverage = min(1.0, ordered / float(len(block)))
    ratio = matcher.ratio()
    contained = block in speech

    score = 0.65 * ratio + 0.35 * ordered_coverage

    norm_b = str(block_text or "").lower()
    norm_s = str(speech_text or "").lower()
    for src, dst in (("10000", "一万"), ("1000", "一千"), ("100", "一百"), ("10", "十"), ("5k", "五千"), ("1k", "一千"), ("两", "二"), ("0", "零"), ("1", "一"), ("2", "二"), ("3", "三"), ("4", "四"), ("5", "五"), ("6", "六"), ("7", "七"), ("8", "八"), ("9", "九")):
        norm_b = norm_b.replace(src, dst)
        norm_s = norm_s.replace(src, dst)
    nb_cjk = _chinese_text(norm_b)
    ns_cjk = _chinese_text(norm_s)
    if (nb_cjk != block or ns_cjk != speech) and len(nb_cjk) >= 2 and len(ns_cjk) >= 2:
        nm = SequenceMatcher(None, nb_cjk, ns_cjk, autojunk=False)
        n_matching = [item for item in nm.get_matching_blocks() if item.size]
        n_longest = max((item.size for item in n_matching), default=0)
        n_ordered = sum(item.size for item in n_matching)
        longest = max(longest, n_longest)
        ordered = max(ordered, n_ordered)
        longest_coverage = max(longest_coverage, n_longest / float(len(nb_cjk)))
        ordered_coverage = max(ordered_coverage, min(1.0, n_ordered / float(len(nb_cjk))))
        ratio = max(ratio, nm.ratio())
        contained = contained or (nb_cjk in ns_cjk)
        score = max(score, 0.65 * ratio + 0.35 * ordered_coverage)

    import re
    b_ascii = set(re.findall(r"[a-z]{2,}|\d{2,}", str(block_text or "").lower()))
    s_ascii = set(re.findall(r"[a-z]{2,}|\d{2,}", str(speech_text or "").lower()))
    shared_ascii = bool(b_ascii & s_ascii) and ordered >= 2
    short_homophone = len(block) == 3 and (longest >= 2 or (ordered >= 2 and block[0] in speech and block[-1] in speech))
    if shared_ascii or short_homophone:
        score = max(score, 0.56)

    strong = (len(block) == 2 and (block == speech or block in speech)) or short_homophone or shared_ascii or (len(block) >= 3 and (
        contained
        or (longest >= 3 and longest_coverage >= 0.45)
        or (ordered >= 4 and ordered_coverage >= 0.55 and ratio >= 0.20)
        or (ordered >= 4 and ratio >= 0.50)
    )
    )
    return min(1.0, score), strong


_ENGLISH_STOPWORDS = {
    "the", "and", "you", "for", "with", "that", "this", "are", "was", "were",
    "have", "has", "had", "not", "but", "from", "your", "can", "all", "now",
    "get", "got", "just", "then", "they", "them", "his", "her", "its", "our",
    "out", "one", "use", "how", "why", "what", "when", "who", "will", "would",
    "could", "should", "about", "into", "over", "some", "more", "very", "also",
    "like", "here", "there", "these", "those", "she", "him", "been", "being",
    "does", "did", "so", "if", "or", "of", "in", "on", "at", "to", "is", "it",
    "a", "an", "as", "be", "by", "do", "my", "me", "we", "us", "he", "i",
}


def _latin_words(value: Any) -> List[str]:
    import re

    return re.findall(r"[a-z]{2,}|\d{2,}", str(value or "").lower())


def _english_match(block_text: Any, speech_text: Any) -> Tuple[float, bool]:
    """Word-level match for Latin-script captions against a Latin transcript.

    Only content words (not stopwords) count, so a printed label such as
    "NEW ARRIVAL" cannot be authorised by a transcript that merely says "a".
    """
    block_words = _latin_words(block_text)
    content = [
        word for word in block_words
        if word not in _ENGLISH_STOPWORDS and (len(word) >= 3 or word.isdigit())
    ]
    content_letters = sum(len(word) for word in content)
    if content_letters < 3:
        return 0.0, False
    speech_words = set(_latin_words(speech_text))
    if not speech_words:
        return 0.0, False
    shared = [word for word in content if word in speech_words]
    shared_letters = sum(len(word) for word in shared)
    coverage = min(1.0, shared_letters / float(content_letters))
    strong = bool(shared) and shared_letters >= 3 and coverage >= 0.5
    return coverage, strong


def _geometry_score(
    block: Mapping[str, Any], frame_width: int, frame_height: int,
    max_height: float = 0.14,
) -> Optional[float]:
    try:
        left = float(_value(block, "x_pct", 0.0))
        right = float(_value(block, "max_x_pct", 0.0))
        top = float(_value(block, "y_pct", 0.0))
        bottom = float(_value(block, "max_y_pct", 0.0))
        probability = float(_value(block, "prob", 0.0) or 0.0)
    except (TypeError, ValueError):
        return None

    width = right - left
    height = bottom - top
    # Captions may touch either edge; do not silently reject the bottom 4%.
    if not (0.0 <= left < right <= 1.0 and 0.0 <= top < bottom <= 1.0):
        return None
    # Burned-in captions can legitimately run almost edge-to-edge (the source
    # may even crop the first/last glyph).  Rejecting boxes wider than 90%
    # drops their geometry and makes ASS fall back to text-only rendering with
    # no white cover.  Wide scene/package text is still protected by the
    # transcript-match and static-text checks below, so width alone must not
    # disqualify an otherwise valid ASR-matched subtitle.
    if width < 0.025 or height < 0.007 or height > max_height:
        return None

    cjk_count = len(_chinese_text(_value(block, "text", "")))
    min_aspect = 0.55 if cjk_count >= 4 else 0.75
    pixel_aspect = (width * max(frame_width, 1)) / (
        height * max(frame_height, 1)
    )
    if pixel_aspect < min_aspect:
        return None

    center_x = (left + right) * 0.5
    if cjk_count <= 2 and height > 0.085 and abs(center_x - 0.5) > 0.18:
        return None
    centered = max(0.0, 1.0 - abs(center_x - 0.5) / 0.5)
    horizontal = min(1.0, pixel_aspect / 6.0)
    useful_width = min(1.0, width / 0.45)
    confidence = max(0.0, min(1.0, probability))
    return 0.35 * centered + 0.30 * horizontal + 0.20 * useful_width + 0.15 * confidence


def _as_mapping(block: Any) -> Dict[str, Any]:
    return {
        "text": str(_value(block, "text", "")),
        "start": float(_value(block, "start", 0.0) or 0.0),
        "end": float(_value(block, "end", 0.0) or 0.0),
        "x_pct": float(_value(block, "x_pct", 0.0) or 0.0),
        "max_x_pct": float(_value(block, "max_x_pct", 0.0) or 0.0),
        "y_pct": float(_value(block, "y_pct", 0.0) or 0.0),
        "max_y_pct": float(_value(block, "max_y_pct", 0.0) or 0.0),
        "prob": float(_value(block, "prob", 0.0) or 0.0),
        "sample_segment_id": _value(block, "sample_segment_id"),
        "sample_time": float(_value(block, "sample_time", 0.0) or 0.0),
        "sample_in_cue": bool(_value(block, "sample_in_cue", True)),
        "bg_color_ass": _value(block, "bg_color_ass"),
        "text_contrast_color_ass": _value(block, "text_contrast_color_ass"),
    }


def _combined_block(first: _Candidate, second: _Candidate) -> Dict[str, Any]:
    a, b = first.block, second.block
    return {
        "text": "{} {}".format(a["text"], b["text"]),
        "start": min(float(a["start"]), float(b["start"])),
        "end": max(float(a["end"]), float(b["end"])),
        "x_pct": min(float(a["x_pct"]), float(b["x_pct"])),
        "max_x_pct": max(float(a["max_x_pct"]), float(b["max_x_pct"])),
        "y_pct": min(float(a["y_pct"]), float(b["y_pct"])),
        "max_y_pct": max(float(a["max_y_pct"]), float(b["max_y_pct"])),
        "prob": max(float(a["prob"]), float(b["prob"])),
        "sample_segment_id": a.get("sample_segment_id"),
        "sample_time": a.get("sample_time", 0.0),
        "bg_color_ass": a.get("bg_color_ass") or b.get("bg_color_ass"),
        "text_contrast_color_ass": a.get("text_contrast_color_ass") or b.get("text_contrast_color_ass"),
    }


def _cluster_candidates(
    candidates: Sequence[_Candidate], tolerance: float = 0.055
) -> List[List[_Candidate]]:
    clusters: List[List[_Candidate]] = []
    for candidate in sorted(candidates, key=lambda item: item.center_y):
        nearest = None
        nearest_distance = None
        for cluster in clusters:
            cluster_center = median(item.center_y for item in cluster)
            distance = abs(candidate.center_y - cluster_center)
            if distance <= tolerance and (
                nearest_distance is None or distance < nearest_distance
            ):
                nearest = cluster
                nearest_distance = distance
        if nearest is None:
            clusters.append([candidate])
        else:
            nearest.append(candidate)
    return clusters


def _best_per_sample(cluster: Sequence[_Candidate]) -> List[_Candidate]:
    best: Dict[Any, _Candidate] = {}
    for candidate in cluster:
        previous = best.get(candidate.sample_key)
        if previous is None or candidate.rank_score > previous.rank_score:
            best[candidate.sample_key] = candidate
    return list(best.values())


def _subtitle_zone_score(center_y: float) -> float:
    # In uncertain cases, prefer the normal title/subtitle zones over product text
    # in the middle of the image. This remains a weak signal; ASR matching wins.
    return min(1.0, abs(center_y - 0.5) / 0.25)


def _seed_cluster_rank(cluster: Sequence[_Candidate]) -> Tuple[float, ...]:
    chosen = _best_per_sample(cluster)
    center = median(item.center_y for item in chosen)
    return (
        float(len(chosen)),
        sum(item.text_score for item in chosen),
        sum(item.geometry_score for item in chosen) / len(chosen),
        _subtitle_zone_score(center),
    )


def _is_static_packaging_or_logo(cluster: Sequence[_Candidate]) -> bool:
    """Detect static packaging or logo text that repeats across samples without matching transcript."""
    chosen = _best_per_sample(cluster)
    if not chosen:
        return True

    # If any candidate has a strong text match to the ASR transcript, it's NOT packaging/logo
    if any(item.strong_text_match for item in chosen):
        return False

    best_text_score = max((item.text_score for item in chosen), default=0.0)
    if best_text_score >= 0.45:
        return False

    center = median(item.center_y for item in chosen)
    # Mid-screen zone (0.25 - 0.68) is product packaging/scene text zone unless strongly matched to ASR
    if 0.25 <= center <= 0.68 and best_text_score < 0.40:
        return True

    texts = Counter(item.normalized_text for item in chosen if item.normalized_text)
    unique_texts = len(texts)
    sample_count = len(chosen)

    # 1. Identical text repeating across >= 2 sampled segments with zero/low transcript match
    if sample_count >= 2 and unique_texts == 1 and best_text_score < 0.35:
        return True

    # 2. Static packaging text repeating across multiple segments with very low variability
    if sample_count >= 3 and (unique_texts / float(sample_count)) <= 0.5 and best_text_score < 0.35:
        return True

    return False


def _distinct_caption_count(samples: Sequence[_Candidate]) -> int:
    """Count visually distinct captions, tolerating OCR jitter on the same line."""
    distinct: List[str] = []
    for sample in samples:
        text = sample.normalized_text
        if not text:
            continue
        if any(
            SequenceMatcher(None, existing, text, autojunk=False).ratio() >= 0.72
            for existing in distinct
        ):
            continue
        distinct.append(text)
    return len(distinct)


def _has_watermark_tokens(text: Any) -> bool:
    raw = str(text or "")
    if raw.lstrip().startswith(("@", "＠")):
        return True
    return any(token in raw for token in ("抖音", "小红书", "快手", "关注", "点赞", "收藏"))


def _is_static_visual_cluster(cluster: Sequence[_Candidate], duration: float = 0.0) -> bool:
    """Reject banners, shop names and watermarks that never change content."""
    samples = _best_per_sample(cluster)
    if not samples:
        return True
    times = [float(item.block.get("sample_time", 0.0) or 0.0) for item in samples]
    span = max(times) - min(times) if times else 0.0
    distinct = _distinct_caption_count(samples)
    token_hits = sum(1 for item in samples if _has_watermark_tokens(item.block.get("text", "")))
    if token_hits >= max(2, int(len(samples) * 0.5)):
        return True
    if distinct <= 2:
        if span >= 8.5:
            return True
        if duration >= 15.0 and span >= duration * 0.32:
            return True
        if duration > 0 and len(samples) >= 8 and span >= duration * 0.55:
            return True
    return False


def _choose_visual_band(
    candidates: Sequence[_Candidate],
    duration: float = 0.0,
    visual_only_mode: bool = False,
    reliable: Optional[Any] = None,
) -> Tuple[Optional[List[_Candidate]], bool]:
    """Pick the dynamic caption row; visual-only mode ignores static packaging."""
    if not candidates:
        return None, False
    is_reliable = reliable or (lambda item: True)
    all_clusters = _cluster_candidates(
        [item for item in candidates if not item.composite and is_reliable(item)]
    )
    # Visual-only mode must not apply the ASR-oriented "low text variability"
    # packaging test: a real subtitle track repeats each caption across several
    # dense samples, so low variability is expected there.
    valid_clusters = [
        cluster for cluster in all_clusters
        if not (_is_static_visual_cluster(cluster, duration) if visual_only_mode
                else _is_static_packaging_or_logo(cluster))
    ]
    ranked: List[Tuple[Tuple[float, ...], List[_Candidate]]] = []
    for cluster in valid_clusters:
        samples = _best_per_sample(cluster)
        if len(samples) < 2:
            continue
        med_cx = median((c.block["x_pct"] + c.block["max_x_pct"]) * 0.5 for c in samples)
        if abs(med_cx - 0.5) > (0.25 if visual_only_mode else 0.12):
            continue
        med_h = median(c.block["max_y_pct"] - c.block["y_pct"] for c in samples)
        if not (0.02 <= med_h <= 0.10):
            continue
        if visual_only_mode:
            if _distinct_caption_count(samples) < 2:
                continue
            med_cy = median(item.center_y for item in samples)
            if not (0.30 <= med_cy <= 0.95):
                continue
            if _is_static_visual_cluster(cluster, duration):
                continue
            zone = 1.0 if 0.42 <= med_cy <= 0.92 else 0.0
            centered = max(0.0, 1.0 - abs(med_cx - 0.5) / 0.25)
            rank: Tuple[float, ...] = (
                zone,
                float(_distinct_caption_count(samples)),
                float(len(samples)),
                centered,
            )
        else:
            unique_texts = {c.normalized_text for c in samples}
            if len(unique_texts) < 2:
                continue
            rank = (float(len(samples)),)
        ranked.append((rank, cluster))
    if not ranked:
        return None, False
    ranked.sort(key=lambda item: item[0], reverse=True)
    return ranked[0][1], True


def _choose_english_band(
    candidates: Sequence[_Candidate],
    duration: float = 0.0,
    reliable: Optional[Any] = None,
) -> Optional[List[_Candidate]]:
    """Pick a dynamic Latin-script caption row that the transcript confirms.

    English subtitles are only covered when a Chinese track was not found, so a
    bilingual video always keeps the Chinese row as the masking priority.
    """
    if not candidates:
        return None
    is_reliable = reliable or (lambda item: True)
    clusters = _cluster_candidates(
        [item for item in candidates if not item.composite and is_reliable(item)]
    )
    ranked: List[Tuple[Tuple[float, ...], List[_Candidate]]] = []
    for cluster in clusters:
        samples = _best_per_sample(cluster)
        if len(samples) < 2:
            continue
        distinct = _distinct_caption_count(samples)
        if distinct < 2:
            continue
        med_cx = median((c.block["x_pct"] + c.block["max_x_pct"]) * 0.5 for c in samples)
        if abs(med_cx - 0.5) > 0.25:
            continue
        med_h = median(c.block["max_y_pct"] - c.block["y_pct"] for c in samples)
        if not (0.015 <= med_h <= 0.12):
            continue
        med_cy = median(item.center_y for item in samples)
        if not (0.30 <= med_cy <= 0.95):
            continue
        if _is_static_visual_cluster(cluster, duration):
            continue
        centered = sum(
            1 for c in samples
            if abs((c.block["x_pct"] + c.block["max_x_pct"]) * 0.5 - 0.5) <= 0.18
        )
        if centered < max(2, int(len(samples) * 0.6)):
            continue
        ranked.append((
            (
                float(distinct),
                float(len(samples)),
                sum(c.text_score for c in samples) / len(samples),
            ),
            cluster,
        ))
    if not ranked:
        return None
    ranked.sort(key=lambda item: item[0], reverse=True)
    return ranked[0][1]


def select_chinese_subtitle_band(
    blocks: Iterable[Any],
    segment_texts: Mapping[int, str],
    frame_width: int,
    frame_height: int,
    default_top: float = DEFAULT_SUBTITLE_TOP,
    default_bottom: float = DEFAULT_SUBTITLE_BOTTOM,
    allow_visual_only: bool = False,
    duration: Optional[float] = None,
) -> SubtitleBandSelection:
    """Find one spatial subtitle track and ignore unrelated Chinese scene text."""

    grouped: Dict[Any, List[_Candidate]] = {}
    candidates: List[_Candidate] = []
    english_candidates: List[_Candidate] = []
    speech_ids = list(segment_texts)
    speech_positions = {sid: index for index, sid in enumerate(speech_ids)}
    context_texts = {
        sid: ''.join(segment_texts[key] for key in speech_ids[max(0, i-1):i+2])
        for i, sid in enumerate(speech_ids)
    }

    def speech_match(text, sid):
        score, strong = _text_match(text, segment_texts.get(sid, ''))
        if not strong:
            # A burnt-in caption often spans two ASR cues; only borrow neighbour
            # speech when this cue already shares a meaningful Chinese phrase.
            own = SequenceMatcher(None, _chinese_text(text),
                                  _chinese_text(segment_texts.get(sid, '')), autojunk=False)
            matches = own.get_matching_blocks()
            if max((m.size for m in matches), default=0) >= 3 and sum(m.size for m in matches) >= 4:
                context_score, context_strong = _text_match(text, context_texts.get(sid, ''))
                if context_strong and context_score >= .65:
                    return max(score, context_score*.9), True
        return score, strong

    for ordinal, source in enumerate(blocks):
        # Respect explicit classification before mapping drops optional fields.
        if (_value(source, "is_subtitle") is False
                or _value(source, "is_packaging") is True
                or _value(source, "is_static") is True
                or _value(source, "in_subtitle_band") is False
                or str(_value(source, "type", "")).lower() in
                ("packaging", "background", "logo", "watermark")):
            continue
        block = _as_mapping(source)
        if block["text"].lstrip().startswith(("@", "＠")):
            continue
        geometry_score = _geometry_score(block, frame_width, frame_height, max_height=.24)
        if geometry_score is None:
            continue
        raw_segment_id = block.get("sample_segment_id")
        segment_id = int(raw_segment_id) if raw_segment_id is not None else None
        sample_key = (
            ("segment", segment_id, round(float(block.get("sample_time", 0.0)), 4))
            if segment_id is not None
            else ("time", round(float(block.get("sample_time", ordinal)), 3))
        )
        if len(_chinese_text(block["text"])) < 2:
            # A Latin-script caption is only a fallback: it may cover the row
            # only when no Chinese track exists, and only if the transcript
            # confirms the printed words.
            english_score, english_strong = _english_match(
                block["text"], segment_texts.get(segment_id, "")
            )
            if english_strong and block['max_y_pct'] - block['y_pct'] <= .14:
                english_candidates.append(_Candidate(
                    block=block,
                    sample_key=sample_key,
                    segment_id=segment_id,
                    normalized_text=_normalized_text(block["text"]),
                    center_y=(block["y_pct"] + block["max_y_pct"]) * 0.5,
                    geometry_score=geometry_score,
                    text_score=english_score,
                    strong_text_match=True,
                ))
            continue
        text_score, strong = speech_match(block["text"], segment_id)
        if block['max_y_pct'] - block['y_pct'] > .14 and not strong:
            continue
        candidate = _Candidate(
            block=block,
            sample_key=sample_key,
            segment_id=segment_id,
            normalized_text=_normalized_text(block["text"]),
            center_y=(block["y_pct"] + block["max_y_pct"]) * 0.5,
            geometry_score=geometry_score,
            text_score=text_score,
            strong_text_match=strong,
        )
        grouped.setdefault(sample_key, []).append(candidate)
        candidates.append(candidate)

    # Build two-line candidates only when the combined text strongly matches the
    # sampled speech. This covers real two-line subtitles without joining labels.
    composites: List[_Candidate] = []
    for sample_candidates in grouped.values():
        ordered = sorted(sample_candidates, key=lambda item: item.block["y_pct"])
        for index, first in enumerate(ordered):
            for second in ordered[index + 1 :]:
                vertical_gap = second.block["y_pct"] - first.block["max_y_pct"]
                same_line = abs(first.center_y - second.center_y) <= 0.012
                horizontal_gap = max(0.0,
                    second.block["x_pct"] - first.block["max_x_pct"],
                    first.block["x_pct"] - second.block["max_x_pct"])
                if not same_line and (vertical_gap < -0.035 or vertical_gap > 0.040):
                    continue
                if same_line and horizontal_gap > 0.04:
                    continue
                ordered_pair = sorted((first, second), key=lambda c: c.block["x_pct"]) if same_line else (first, second)
                combined = _combined_block(*ordered_pair)
                if combined["max_y_pct"] - combined["y_pct"] > 0.30:
                    continue
                horizontal_overlap = not (
                    first.block["max_x_pct"] < second.block["x_pct"]
                    or second.block["max_x_pct"] < first.block["x_pct"]
                )
                first_center = (first.block["x_pct"] + first.block["max_x_pct"]) * 0.5
                second_center = (second.block["x_pct"] + second.block["max_x_pct"]) * 0.5
                if not same_line and not horizontal_overlap and abs(first_center - second_center) > 0.18:
                    continue
                segment_id = first.segment_id
                text_score, strong = _text_match(
                    combined["text"], segment_texts.get(segment_id, "")
                )
                speech = _chinese_text(segment_texts.get(segment_id, ""))
                combined_ratio = SequenceMatcher(None, _chinese_text(combined["text"]), speech, autojunk=False).ratio()
                single_ratio = max(SequenceMatcher(None, _chinese_text(c.block["text"]), speech,
                                    autojunk=False).ratio() for c in (first, second))
                if combined_ratio <= single_ratio or not strong or text_score + 0.04 < max(
                    first.text_score, second.text_score
                ):
                    continue
                geometry_score = _geometry_score(combined, frame_width, frame_height, max_height=0.30)
                if geometry_score is None:
                    continue
                composites.append(
                    _Candidate(
                        block=combined,
                        sample_key=first.sample_key,
                        segment_id=segment_id,
                        normalized_text=_normalized_text(combined["text"]),
                        center_y=(combined["y_pct"] + combined["max_y_pct"]) * 0.5,
                        geometry_score=geometry_score,
                        text_score=text_score,
                        strong_text_match=True,
                        composite=True,
                    )
                )
    candidates.extend(composites)

    if not candidates and not english_candidates:
        return SubtitleBandSelection(
            default_top, default_bottom, "default", 0, {}, 0
        )

    reliability_cache = {}
    def reliable(item):
        cached = reliability_cache.get(id(item))
        if cached is not None:
            return cached
        related = [
            other for other in candidates if not other.composite
            and other.block.get('sample_in_cue', True)
            and abs(other.center_y - item.center_y) <= 0.035
            and abs((other.block["x_pct"] + other.block["max_x_pct"]) -
                    (item.block["x_pct"] + item.block["max_x_pct"])) <= 0.10
            and SequenceMatcher(None, other.normalized_text, item.normalized_text,
                                autojunk=False).ratio() >= 0.72
        ]
        seen_segments = {other.segment_id for other in related}
        matching_segments = {other.segment_id for other in related if other.strong_text_match}
        result = not ((len(seen_segments) >= 2 and not matching_segments) or
                      (len(seen_segments) >= 3 and
                       len(matching_segments) / len(seen_segments) < 0.6))
        if not result and item.strong_text_match:
            # Imported observations may lack cue bounds. A caption bracketed
            # by two different matched rows is a transition, not a static label.
            times = [other.block['sample_time'] for other in related]
            before = [other for other in candidates if not other.composite
                      and other.strong_text_match and other.segment_id not in matching_segments
                      and abs(other.center_y-item.center_y) <= .035
                      and 0 < min(times)-other.block['sample_time'] <= 1.5
                      and other.normalized_text != item.normalized_text]
            after = [other for other in candidates if not other.composite
                     and other.strong_text_match and other.segment_id not in matching_segments
                     and abs(other.center_y-item.center_y) <= .035
                     and 0 < other.block['sample_time']-max(times) <= 1.5
                     and other.normalized_text != item.normalized_text]
            result = any(a.segment_id != b.segment_id and
                         a.normalized_text != b.normalized_text for a in before for b in after)
        elif (not result and len(seen_segments) == 2 and not matching_segments
              and item.segment_id in seen_segments and seen_segments.issubset(speech_positions)
              and max(map(speech_positions.get, seen_segments)) - min(map(speech_positions.get, seen_segments)) == 1
              and len({other.normalized_text for other in related}) > 1):
            # Similar but changing captions may be translations of adjacent English
            # cues. Matching neighbours alone cannot distinguish a fixed label.
            item_cx = (item.block["x_pct"] + item.block["max_x_pct"]) * 0.5
            times = [other.block["sample_time"] for other in related]
            if times and (max(times) - min(times)) <= 10.0 and abs(item_cx - 0.5) <= 0.15:
                before = [
                    other for other in candidates if not other.composite
                    and other.strong_text_match and other.segment_id not in seen_segments
                    and abs(other.center_y - item.center_y) <= 0.035
                    and abs((other.block["x_pct"] + other.block["max_x_pct"]) * 0.5 - 0.5) <= 0.18
                    and 0 < min(times) - other.block["sample_time"] <= 1.5
                    and other.normalized_text != item.normalized_text
                ]
                after = [
                    other for other in candidates if not other.composite
                    and other.strong_text_match and other.segment_id not in seen_segments
                    and abs(other.center_y - item.center_y) <= 0.035
                    and abs((other.block["x_pct"] + other.block["max_x_pct"]) * 0.5 - 0.5) <= 0.18
                    and 0 < other.block["sample_time"] - max(times) <= 1.5
                    and other.normalized_text != item.normalized_text
                ]
                result = any(
                    a.segment_id != b.segment_id and a.normalized_text != b.normalized_text
                    for a in before for b in after
                )
        reliability_cache[id(item)] = result
        return result

    strong_candidates = [item for item in candidates if item.strong_text_match and reliable(item)]
    chosen_cluster: Optional[List[_Candidate]] = None
    mode = "asr_match"
    if strong_candidates:
        seed_clusters = _cluster_candidates(strong_candidates)
        valid_seeds = [c for c in seed_clusters if not _is_static_packaging_or_logo(c)]
        if valid_seeds:
            best_seed = max(valid_seeds, key=_seed_cluster_rank)
            seed_support = len(_best_per_sample(best_seed))
            sample_count = len({item.sample_key for item in candidates})
            best_text_score = max(item.text_score for item in best_seed)
            if seed_support >= 2 or sample_count <= 2 or best_text_score >= 0.85:
                chosen_cluster = best_seed

    # Spatial variation alone must not seed a subtitle band unless a transcript
    # exists (or the opt-in visual-only mode is active) and dynamic, centered
    # Chinese subtitles are visually detected across segments.  A non-Chinese
    # transcript (e.g. English ASR over burnt-in Chinese captions) still proves
    # the video has speech, so the band must be found visually.
    visual_only_mode = False
    if not chosen_cluster:
        has_real_speech = any(
            len(_chinese_text(s)) >= 2 and s.strip().lower() != "speech unavailable"
            for s in segment_texts.values()
        )
        has_any_speech = has_real_speech or any(
            str(s).strip() and str(s).strip().lower() != "speech unavailable"
            for s in segment_texts.values()
        )
        if (has_any_speech or allow_visual_only) and candidates:
            effective_duration = duration
            if effective_duration is None:
                effective_duration = max(
                    (
                        float(c.block.get("sample_time", 0.0) or 0.0)
                        for c in candidates
                    ),
                    default=0.0,
                ) + 0.5
            chosen_cluster, visual_selected = _choose_visual_band(
                candidates,
                effective_duration,
                visual_only_mode=not has_real_speech,
                reliable=reliable,
            )
            if chosen_cluster and visual_selected:
                mode = "visual_match"
                visual_only_mode = not has_real_speech

    # Chinese always wins: the Latin-script track is only considered when the
    # video has no coverable Chinese subtitle row at all.
    if not chosen_cluster and english_candidates:
        effective_duration = duration
        if effective_duration is None:
            effective_duration = max(
                (
                    float(c.block.get("sample_time", 0.0) or 0.0)
                    for c in english_candidates
                ),
                default=0.0,
            ) + 0.5
        english_cluster = _choose_english_band(
            english_candidates, effective_duration, reliable
        )
        if english_cluster:
            chosen_cluster = english_cluster
            mode = "english_match"

    if not chosen_cluster:
        return SubtitleBandSelection(
            default_top,
            default_bottom,
            "default",
            0,
            {},
            len(candidates) + len(english_candidates),
        )

    chosen = _best_per_sample(chosen_cluster)
    center = median(item.center_y for item in chosen)
    # The selected cluster has already excluded unrelated scene text. Use its
    # outer bounds so glyph outlines and small vertical subtitle motion are not
    # left visible in segments away from the median frame.
    top = min(float(item.block["y_pct"]) for item in chosen)
    bottom = max(float(item.block["max_y_pct"]) for item in chosen)
    height = bottom - top
    if height < 0.025:
        top, bottom = center - 0.0125, center + 0.0125
    elif height > 0.14:
        top, bottom = center - 0.07, center + 0.07
    top = max(0.0, top)
    bottom = min(1.0, bottom)

    selected_by_segment: Dict[int, Mapping[str, Any]] = {}
    selected_by_sample: Dict[int, List[Mapping[str, Any]]] = {}
    strong_by_segment = {}
    if mode in ("visual_match", "english_match") and chosen_cluster:
        for item in chosen_cluster:
            if item.segment_id is not None:
                strong_by_segment.setdefault(item.segment_id, []).append(item)
    else:
        for item in strong_candidates:
            strong_by_segment.setdefault(item.segment_id, []).append(item)
    if mode == "asr_match":
        # A corrupt recognition may still locate a row precisely. Rescue short or
        # homophone-corrupted cues inside the confirmed subtitle band using neighbouring anchors.
        def _rescue_segment(position, segment_id):
            existing = list(strong_by_segment.get(segment_id, []))
            previous = strong_by_segment.get(speech_ids[position - 1], []) if position > 0 else []
            following = strong_by_segment.get(speech_ids[position + 1], []) if position + 1 < len(speech_ids) else []
            # On long videos with silent/interjection/English cues that have no
            # subtitle on screen, the immediate neighbour may be empty even though
            # a rock-solid global subtitle track is established (>= 3 matched cues).
            if not existing and not previous and not following and len(strong_by_segment) >= 3:
                for p_idx in range(position - 2, -1, -1):
                    cand = strong_by_segment.get(speech_ids[p_idx], [])
                    if cand:
                        previous = cand
                        break
                for f_idx in range(position + 2, len(speech_ids)):
                    cand = strong_by_segment.get(speech_ids[f_idx], [])
                    if cand:
                        following = cand
                        break
            if not existing and not previous and not following:
                return
            if not existing and (not previous or not following) and len(strong_by_segment) < 2:
                return
            anchors = [
                item for item in existing
                if abs((item.block["x_pct"] + item.block["max_x_pct"]) * 0.5 - 0.5) <= 0.18
            ] + previous + following
            if not anchors:
                return
            anchor_center = median(item.center_y for item in anchors)
            anchor_centers = [anchor_center]
            if previous:
                anchor_centers.append(median(item.center_y for item in previous))
            if following:
                anchor_centers.append(median(item.center_y for item in following))
            anchor_height = median(item.block["max_y_pct"] - item.block["y_pct"] for item in anchors)
            existing_times = {round(float(item.block.get("sample_time", -1.0)), 3) for item in existing}
            observed = []
            for item in candidates:
                if item.composite or item.segment_id != segment_id:
                    continue
                if round(float(item.block.get("sample_time", -1.0)), 3) in existing_times:
                    continue
                if item.block.get("sample_in_cue") is False:
                    continue
                cjk = _chinese_text(item.block["text"])
                prob = float(item.block.get("prob", 0.0) or 0.0)
                min_len = 1 if prob >= 0.90 else 2
                if len(cjk) < min_len:
                    continue
                if not reliable(item):
                    # Neighbouring captions locate the band; they cannot redeem
                    # a repeated label that failed the scene-text classifier.
                    continue
                w = item.block["max_x_pct"] - item.block["x_pct"]
                h = item.block["max_y_pct"] - item.block["y_pct"]
                cx = (item.block["x_pct"] + item.block["max_x_pct"]) * 0.5
                if (
                    w >= 0.05
                    and abs(cx - 0.5) <= 0.15
                    and min(abs(item.center_y - ac) for ac in anchor_centers) <= 0.030
                    and (abs(item.center_y - center) <= 0.042 or (top - 0.010 <= item.center_y <= bottom + 0.010))
                    and 0.65 * anchor_height <= h <= 1.6 * anchor_height
                ):
                    observed.append(item)
            combined = existing + observed
            if any(abs((item.block["x_pct"] + item.block["max_x_pct"]) * 0.5 - 0.5) <= 0.18 for item in combined):
                combined = [
                    item for item in combined
                    if item.strong_text_match
                    or abs((item.block["x_pct"] + item.block["max_x_pct"]) * 0.5 - 0.5) <= 0.20
                ]
            if any(item.block.get("sample_in_cue") is not False for item in combined):
                combined = [
                    item for item in combined
                    if item.block.get("sample_in_cue") is not False
                ]
            if combined:
                strong_by_segment[segment_id] = combined

        for position, segment_id in enumerate(speech_ids):
            _rescue_segment(position, segment_id)
        for position in range(len(speech_ids) - 1, -1, -1):
            _rescue_segment(position, speech_ids[position])
    for segment_id in segment_texts:
        # Use only validated matches, including genuine vertical motion.
        local = strong_by_segment.get(segment_id, [])
        selected = sorted(_best_per_sample(local), key=lambda item: item.block["sample_time"])
        if not selected:
            continue
        # An ASR cue may describe only part of one long on-screen sentence.
        # Match text to establish the anchor, then cover the complete co-linear
        # row at THAT sample (never union different timestamps or nearby rows).
        expanded = []
        for anchor in selected:
            merged = dict(anchor.block)
            anchor_cx = (float(anchor.block['x_pct']) + float(anchor.block['max_x_pct'])) * 0.5
            members = [anchor]
            pool = [item for item in grouped.get(anchor.sample_key, [])
                    if reliable(item)]
            changed = True
            while changed:
                changed = False
                for item in pool:
                    if item in members:
                        continue
                    a, b = merged, item.block
                    height_a = float(anchor.block['max_y_pct']) - float(anchor.block['y_pct'])
                    height_b = float(b['max_y_pct']) - float(b['y_pct'])
                    same_baseline = abs(anchor.center_y - item.center_y) <= min(.012, max(height_a, height_b) * .3)
                    gap = max(0.0, float(b['x_pct']) - float(a['max_x_pct']),
                              float(a['x_pct']) - float(b['max_x_pct']))
                    overlap = min(float(a['max_x_pct']), float(b['max_x_pct'])) - max(float(a['x_pct']), float(b['x_pct']))
                    if not same_baseline or gap > .045 or max(height_a, height_b) > min(height_a, height_b) * 1.8:
                        continue
                    # OCR glyph margins intentionally overlap at word seams.
                    # Reject deep containment, not a few padded pixels.
                    if overlap > .06 and not item.strong_text_match:
                        continue
                    merged_cx = (min(float(a['x_pct']), float(b['x_pct'])) + max(float(a['max_x_pct']), float(b['max_x_pct']))) * 0.5
                    if abs(anchor_cx - 0.5) <= 0.10 and abs(merged_cx - 0.5) > max(0.10, abs(anchor_cx - 0.5) + 0.03):
                        continue
                    members.append(item)
                    merged.update(x_pct=min(a['x_pct'], b['x_pct']),
                                  max_x_pct=max(a['max_x_pct'], b['max_x_pct']),
                                  y_pct=min(a['y_pct'], b['y_pct']),
                                  max_y_pct=max(a['max_y_pct'], b['max_y_pct']))
                    changed = True
            merged['text'] = ' '.join(item.block['text'] for item in sorted(members, key=lambda c:c.block['x_pct']))
            expanded.append(merged)
        selected_by_sample[int(segment_id)] = expanded
        best = max(selected, key=lambda item: item.rank_score)
        selected_by_segment[int(segment_id)] = expanded[selected.index(best)]

    if visual_only_mode and chosen_cluster:
        # No transcript exists to anchor rows to cues. Expose the selected
        # surface captions by sample so OCR can build tracking blocks for the
        # single synthetic visual cue.
        visual_samples: Dict[int, List[Mapping[str, Any]]] = {}
        for item in chosen_cluster:
            sample_id = int(item.segment_id) if item.segment_id is not None else 0
            visual_samples.setdefault(sample_id, []).append(dict(item.block))
        for sample_blocks in visual_samples.values():
            sample_blocks.sort(key=lambda block: float(block.get("sample_time", 0.0) or 0.0))
        selected_by_sample = visual_samples

    return SubtitleBandSelection(
        top=top,
        bottom=bottom,
        mode=mode,
        support=len(chosen),
        selected_by_segment=selected_by_segment,
        candidate_count=len(candidates),
        selected_by_sample=selected_by_sample,
    )


def detect_static_watermarks(
    blocks: Sequence[Any],
    duration: float = 0.0,
    subtitle_top: Optional[float] = None,
    subtitle_bottom: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Phát hiện các cụm chữ tĩnh/logo ở rìa khung hình để delogo thông minh thay vì xóa mù 4 góc."""
    if not blocks:
        return []

    parsed: List[Dict[str, Any]] = []
    for blk in blocks:
        try:
            x1 = float(_value(blk, "x_pct", 0.0))
            x2 = float(_value(blk, "max_x_pct", 0.0))
            y1 = float(_value(blk, "y_pct", 0.0))
            y2 = float(_value(blk, "max_y_pct", 0.0))
            t = float(_value(blk, "sample_time", 0.0) or 0.0)
            txt = str(_value(blk, "text", "") or "").strip()
            prob = float(_value(blk, "prob", 0.0) or 0.0)
        except (TypeError, ValueError):
            continue
        if not txt or not (0.0 <= x1 < x2 <= 1.0) or not (0.0 <= y1 < y2 <= 1.0):
            continue
        w_pct = x2 - x1
        h_pct = y2 - y1
        if w_pct > 0.50 or h_pct > 0.20 or w_pct < 0.02 or h_pct < 0.012:
            continue
        cx = (x1 + x2) * 0.5
        cy = (y1 + y2) * 0.5
        in_edge = (cy <= 0.24) or (cy >= 0.78) or (cx <= 0.24) or (cx >= 0.76)
        if not in_edge:
            continue
        # Tuyệt đối không gắn cờ nhầm dải phụ đề chính giữa màn hình
        if subtitle_top is not None and subtitle_bottom is not None:
            overlaps_sub_y = not (y2 < float(subtitle_top) - 0.02 or y1 > float(subtitle_bottom) + 0.02)
            if overlaps_sub_y and 0.24 <= cx <= 0.76 and not _has_watermark_tokens(txt):
                continue
        parsed.append({
            "x1": x1, "x2": x2, "y1": y1, "y2": y2,
            "cx": cx, "cy": cy, "t": t,
            "text": txt, "norm": _normalized_text(txt), "prob": prob,
        })

    if not parsed:
        return []

    clusters: List[List[Dict[str, Any]]] = []
    for item in parsed:
        matched_cluster = None
        for cl in clusters:
            ref_cx = median(p["cx"] for p in cl)
            ref_cy = median(p["cy"] for p in cl)
            if abs(item["cx"] - ref_cx) <= 0.06 and abs(item["cy"] - ref_cy) <= 0.035:
                matched_cluster = cl
                break
        if matched_cluster is not None:
            matched_cluster.append(item)
        else:
            clusters.append([item])

    results: List[Dict[str, Any]] = []
    for cl in clusters:
        distinct_times = {round(p["t"], 1) for p in cl}
        token_hits = sum(1 for p in cl if _has_watermark_tokens(p["text"]))
        if len(distinct_times) < 2 and token_hits == 0:
            continue
        texts: List[str] = []
        for p in cl:
            nt = p["norm"]
            if nt and not any(SequenceMatcher(None, ex, nt, autojunk=False).ratio() >= 0.72 for ex in texts):
                texts.append(nt)
        if len(texts) > 2 and token_hits == 0:
            continue
        span = max(p["t"] for p in cl) - min(p["t"] for p in cl)
        if token_hits == 0 and duration >= 12.0 and span < max(4.0, duration * 0.20) and len(distinct_times) < 3:
            continue

        x_pct = max(0.0, min(p["x1"] for p in cl) - 0.008)
        max_x_pct = min(1.0, max(p["x2"] for p in cl) + 0.008)
        y_pct = max(0.0, min(p["y1"] for p in cl) - 0.005)
        max_y_pct = min(1.0, max(p["y2"] for p in cl) + 0.005)
        if (max_x_pct - x_pct) > 0.48 or (max_y_pct - y_pct) > 0.18:
            continue

        top_text = Counter(p["text"] for p in cl).most_common(1)[0][0]
        results.append({
            "x_pct": round(x_pct, 4),
            "max_x_pct": round(max_x_pct, 4),
            "y_pct": round(y_pct, 4),
            "max_y_pct": round(max_y_pct, 4),
            "text": top_text,
            "hits": len(cl),
            "token_match": token_hits > 0,
        })

    results.sort(key=lambda r: (-int(r["token_match"]), -int(r["hits"])))
    return results[:4]


@dataclass(frozen=True)
class CueCaptionRow:
    top: float
    bottom: float
    x1: float
    x2: float
    source: str          # "asr_match" | "visual" | "visual_weak"
    support: int         # distinct samples in the cue containing this row
    text_score: float


def locate_cue_caption_rows(
    blocks: Iterable[Any],
    segment_texts: Mapping[int, str],
    frame_width: int,
    frame_height: int,
) -> Dict[int, "CueCaptionRow"]:
    """Locate the burnt-in caption row for each cue independently.

    The global subtitle band follows wherever the recognizer happened to read
    text; per-cue rows follow the detector geometry, so captions that move per
    scene still get covered. Recognition confidence is ignored on purpose:
    white-on-outline subtitles are read as garbage yet still get boxes.
    """

    # (a) Centered Chinese caption lines, grouped per sample.
    samples: Dict[Any, List[Dict[str, Any]]] = {}
    for source in blocks:
        if (_value(source, "is_subtitle") is False
                or _value(source, "is_packaging") is True
                or _value(source, "is_static") is True
                or _value(source, "in_subtitle_band") is False
                or str(_value(source, "type", "")).lower() in
                ("packaging", "background", "logo", "watermark")):
            continue
        text = str(_value(source, "text", "") or "").strip()
        if not text or text.startswith(("@", "＠")) or len(_chinese_text(text)) < 2:
            continue
        x1 = float(_value(source, "x_pct", 0.0) or 0.0)
        x2 = float(_value(source, "max_x_pct", 0.0) or 0.0)
        y1 = float(_value(source, "y_pct", 0.0) or 0.0)
        y2 = float(_value(source, "max_y_pct", 0.0) or 0.0)
        if abs((x1 + x2) * 0.5 - 0.5) > 0.12:
            continue
        if x2 - x1 < 0.18 or not 0.018 <= y2 - y1 <= 0.09:
            continue
        raw_sid = _value(source, "sample_segment_id")
        if raw_sid is None:
            continue
        sample_time = float(_value(source, "sample_time", 0.0) or 0.0)
        samples.setdefault((int(raw_sid), round(sample_time, 4)), []).append(
            {"text": text, "x1": x1, "x2": x2, "y1": y1, "y2": y2,
             "sample_time": sample_time}
        )

    # (b) Merge vertically-adjacent centered lines inside one sample into a row.
    cue_sample_rows: Dict[int, List[Dict[str, Any]]] = {}
    for (sid, _st), lines in samples.items():
        lines.sort(key=lambda line: line["y1"])
        rows: List[Dict[str, Any]] = []
        for line in lines:
            row = rows[-1] if rows else None
            gap = line["y1"] - (row["y2"] if row else -9.0)
            overlap_x = row is not None and min(line["x2"], row["x2"]) > max(line["x1"], row["x1"])
            if row is not None and gap <= 0.02 and overlap_x:
                row["x1"] = min(row["x1"], line["x1"])
                row["x2"] = max(row["x2"], line["x2"])
                row["y2"] = max(row["y2"], line["y2"])
                row["text"] += line["text"]
            else:
                rows.append(dict(line))
        cue_sample_rows.setdefault(sid, []).extend(rows)

    # (c) Cluster a cue's rows across samples by vertical overlap.
    cue_clusters: Dict[int, List[Dict[str, Any]]] = {}
    for sid, rows in cue_sample_rows.items():
        rows.sort(key=lambda r: (r["y1"] + r["y2"]) * 0.5)
        clusters: List[Dict[str, Any]] = []
        for row in rows:
            cy = (row["y1"] + row["y2"]) * 0.5
            cluster = clusters[-1] if clusters else None
            row_h = row["y2"] - row["y1"]
            cluster_h = cluster["y2"] - cluster["y1"] if cluster else 0.0
            overlap = (min(row["y2"], cluster["y2"]) - max(row["y1"], cluster["y1"])
                       if cluster else 0.0)
            if cluster is not None and overlap >= 0.5 * min(row_h, cluster_h):
                cluster["y1"] = min(cluster["y1"], row["y1"])
                cluster["y2"] = max(cluster["y2"], row["y2"])
                cluster["x1"] = min(cluster["x1"], row["x1"])
                cluster["x2"] = max(cluster["x2"], row["x2"])
                cluster["cy"] = (cluster["y1"] + cluster["y2"]) * 0.5
                cluster["rows"].append(row)
            else:
                clusters.append({"y1": row["y1"], "y2": row["y2"], "x1": row["x1"],
                                 "x2": row["x2"], "cy": cy, "rows": [row]})
        cue_clusters[sid] = clusters

    # (d) A row that keeps the same text at the same position across many cues is
    # a static label, not a moving caption.
    every_row = [(sid, row) for sid, rows in cue_sample_rows.items() for row in rows]

    def _is_static_label(row: Dict[str, Any]) -> bool:
        if len(_chinese_text(row["text"])) < 2:
            return False
        norm = _normalized_text(row["text"])
        cy = (row["y1"] + row["y2"]) * 0.5
        seen: set = set()
        for sid, other in every_row:
            if len(_chinese_text(other["text"])) < 2:
                continue
            if abs((other["y1"] + other["y2"]) * 0.5 - cy) > 0.015:
                continue
            if SequenceMatcher(None, _normalized_text(other["text"]), norm,
                               autojunk=False).ratio() >= 0.8:
                seen.add(sid)
        return len(seen) >= 3

    # (e) Eligible clusters carry repeated evidence inside their cue. Clusters
    # seen only once are weak evidence: still usable when the cue has nothing
    # stronger, so the coverage gate can see them.
    eligible_map: Dict[int, List[Dict[str, Any]]] = {}
    for sid, clusters in cue_clusters.items():
        cue_samples = len({row["sample_time"] for row in cue_sample_rows[sid]})
        eligible: List[Dict[str, Any]] = []
        weak: List[Dict[str, Any]] = []
        for cluster in clusters:
            if any(_is_static_label(row) for row in cluster["rows"]):
                continue
            support = len({row["sample_time"] for row in cluster["rows"]})
            scores = [_text_match(row["text"], segment_texts.get(sid, ""))
                      for row in cluster["rows"]]
            cluster["support"] = support
            cluster["text_score"] = max((score for score, _strong in scores), default=0.0)
            cluster["strong"] = any(strong for _score, strong in scores)
            if support >= min(2, cue_samples):
                cluster["weak"] = False
                eligible.append(cluster)
            else:
                cluster["weak"] = True
                weak.append(cluster)
        chosen = eligible if eligible else weak
        if chosen:
            eligible_map[sid] = chosen

    ordered_sids = sorted(segment_texts)
    decided: Dict[int, Tuple[Dict[str, Any], str]] = {}

    # Pass 1: evidence that needs no neighbours.
    for sid in ordered_sids:
        clusters = eligible_map.get(sid, [])
        strong = [cluster for cluster in clusters if cluster["strong"]]
        if strong:
            decided[sid] = (max(strong, key=lambda c: c["text_score"]), "asr_match")
        elif len(clusters) == 1:
            decided[sid] = (clusters[0], "visual_weak" if clusters[0]["weak"] else "visual")

    # Pass 2: ambiguous cues inherit the nearest decided row position.
    for sid in ordered_sids:
        if sid in decided or sid not in eligible_map:
            continue
        clusters = eligible_map[sid]
        index = ordered_sids.index(sid)
        prev_decided = [d for d in ordered_sids[:index] if d in decided]
        next_decided = [d for d in ordered_sids[index + 1:] if d in decided]
        ref_sid = None
        if prev_decided and next_decided:
            prev_gap = index - ordered_sids.index(prev_decided[-1])
            next_gap = ordered_sids.index(next_decided[0]) - index
            ref_sid = prev_decided[-1] if prev_gap <= next_gap else next_decided[0]
        elif prev_decided or next_decided:
            ref_sid = prev_decided[-1] if prev_decided else next_decided[0]
        if ref_sid is not None:
            ref_cy = decided[ref_sid][0]["cy"]
            chosen = min(clusters, key=lambda c: abs(c["cy"] - ref_cy))
        else:
            chosen = max(
                clusters,
                key=lambda c: (c["cy"] >= 0.5, c["support"],
                               (c["x2"] - c["x1"]) * (c["y2"] - c["y1"])),
            )
        source = ("asr_match" if chosen["strong"]
                  else "visual_weak" if chosen["weak"] else "visual")
        decided[sid] = (chosen, source)

    return {
        sid: CueCaptionRow(
            top=cluster["y1"], bottom=cluster["y2"],
            x1=cluster["x1"], x2=cluster["x2"],
            source=source, support=int(cluster["support"]),
            text_score=float(cluster["text_score"]),
        )
        for sid, (cluster, source) in decided.items()
    }


def per_cue_caption_mode_needed(
    cue_rows: Mapping[int, Any],
    band_top: Optional[float],
    band_bottom: Optional[float],
    *,
    anchored: bool,
    cue_count: int,
) -> Tuple[bool, List[int]]:
    """Decide whether cue rows escape the single global band.

    A cue row is outside the global band when the band is not anchored or its
    vertical overlap with [band_top, band_bottom] covers less than 45% of the
    row height. Per-cue mode needs >= 2 outside rows or >= 20% of all cues.
    """
    outside: List[int] = []
    for sid in sorted(cue_rows):
        row = cue_rows[sid]
        if hasattr(row, "top"):
            top, bottom = float(row.top), float(row.bottom)
        else:
            top, bottom = float(row[0]), float(row[1])
        height = bottom - top
        if not anchored or band_top is None or band_bottom is None or height <= 0:
            outside.append(sid)
            continue
        overlap = min(bottom, float(band_bottom)) - max(top, float(band_top))
        if overlap < 0.45 * height:
            outside.append(sid)
    enabled = len(outside) >= 2 or (cue_count > 0 and len(outside) >= 0.2 * cue_count)
    return enabled, outside
