#!/usr/bin/env python3
"""
sub_utils.py - Universal Subtitle & Lyric Format Handler

Supports:
  - SRT (.srt) - SubRip
  - ASS / SSA (.ass, .ssa) - Advanced SubStation Alpha
  - LRC (.lrc) - Lyrics format (with timestamps [mm:ss.xx])
  - VTT (.vtt) - WebVTT
"""

import os
import re
import tempfile
import subprocess
from pathlib import Path
from typing import Optional, List, Tuple

import pysrt


def parse_lrc_content(text: str) -> pysrt.SubRipFile:
    """Parses LRC lyrics text into a pysrt.SubRipFile object with computed durations."""
    # Pattern matches [mm:ss.xx] or [hh:mm:ss.xx]
    pattern = re.compile(r'\[(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:[.,](\d{2,3}))?\](.*)')
    entries = []

    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("[ti:", "[ar:", "[al:", "[by:", "[offset:")):
            continue

        match = pattern.match(line)
        if match:
            h = int(match.group(1)) if match.group(1) else 0
            m = int(match.group(2))
            s = int(match.group(3))
            ms_raw = match.group(4) or "0"
            ms = int(ms_raw) * 10 if len(ms_raw) == 2 else int(ms_raw)

            start_sec = h * 3600 + m * 60 + s + (ms / 1000.0)
            text_cue = match.group(5).strip()
            if text_cue:
                entries.append((start_sec, text_cue))

    entries.sort(key=lambda x: x[0])

    subs = pysrt.SubRipFile()
    for i, (t_start, text_cue) in enumerate(entries):
        # Determine end time: up to next line, or +4.0s for the last line
        if i + 1 < len(entries):
            next_start = entries[i + 1][0]
            t_end = min(next_start, t_start + 6.0)
            # If next line starts immediately, give at least 0.2s gap
            if t_end <= t_start:
                t_end = t_start + 1.0
        else:
            t_end = t_start + 4.0

        item = pysrt.SubRipItem(
            index=i + 1,
            start=pysrt.SubRipTime(milliseconds=int(round(t_start * 1000))),
            end=pysrt.SubRipTime(milliseconds=int(round(t_end * 1000))),
            text=text_cue
        )
        subs.append(item)

    return subs


def load_any_subtitles(file_path: str) -> pysrt.SubRipFile:
    """
    Loads subtitles or lyrics from .srt, .ass, .ssa, .lrc, or .vtt into pysrt.SubRipFile.
    """
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Subtitle file '{file_path}' does not exist.")

    ext = path.suffix.lower()

    # 1. Handle LRC format
    if ext == ".lrc":
        for enc in ["utf-8", "utf-8-sig", "latin-1", "cp1252"]:
            try:
                with open(file_path, "r", encoding=enc) as f:
                    content = f.read()
                return parse_lrc_content(content)
            except UnicodeDecodeError:
                continue
        raise ValueError(f"Could not decode LRC file '{file_path}'")

    # 2. Handle ASS / SSA format
    elif ext in [".ass", ".ssa", ".vtt"]:
        # Convert via ffmpeg to temporary srt
        with tempfile.NamedTemporaryFile(suffix=".srt", delete=False) as tmp:
            tmp_srt = tmp.name

        try:
            cmd = [
                "ffmpeg", "-y",
                "-err_detect", "ignore_err",
                "-max_error_rate", "1.0",
                "-i", file_path,
                tmp_srt
            ]
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode == 0 and os.path.exists(tmp_srt):
                subs = pysrt.open(tmp_srt, encoding="utf-8")
                return subs
            else:
                raise RuntimeError(f"FFmpeg failed converting {ext} file: {res.stderr}")
        finally:
            if os.path.exists(tmp_srt):
                os.remove(tmp_srt)

    # 3. Handle SRT format
    else:
        for enc in ["utf-8", "utf-8-sig", "latin-1", "cp1252"]:
            try:
                return pysrt.open(file_path, encoding=enc)
            except Exception:
                continue
        raise ValueError(f"Could not load SRT file '{file_path}' with common encodings.")


def clean_and_deoverlap_subtitles(
    subs: pysrt.SubRipFile,
    overflow: bool = False
) -> pysrt.SubRipFile:
    """
    Cleans subtitle cues:
    1. Eliminates overlapping timestamps (common in YouTube ASR & rolling captions).
       Clamps previous cue's end time to the next cue's start time so cues NEVER collide,
       preventing subsequent captions from jumping below/above earlier ones.
    2. De-duplicates rolling caption text prefixes.
    3. Handles overflow vs wordwrap:
       - overflow=True: Strips all internal line breaks, keeping text strictly single-line.
       - overflow=False: Normalizes line breaks for clean multi-line word wrapping.
    4. Ensures positive, non-zero durations.
    """
    raw_items = [s for s in subs if s.text and s.text.strip()]
    if not raw_items:
        return pysrt.SubRipFile()

    raw_items.sort(key=lambda s: (s.start.ordinal, s.end.ordinal))
    res = pysrt.SubRipFile()

    for i in range(len(raw_items)):
        cur = raw_items[i]
        next_item = raw_items[i + 1] if i + 1 < len(raw_items) else None

        # Text flow formatting
        if overflow:
            # Single line mode: replace all newlines with a single space
            cur.text = " ".join(line.strip() for line in cur.text.splitlines() if line.strip())
        else:
            # Multi-line wordwrap mode: normalize lines
            lines = [l.strip() for l in cur.text.replace("\r\n", "\n").replace("\r", "\n").splitlines() if l.strip()]
            cur.text = "\n".join(lines)

        if not cur.text.strip():
            continue

        if next_item is not None:
            # Overlap resolution: clamp cur.end so it never exceeds next_item.start
            if cur.end.ordinal > next_item.start.ordinal:
                if next_item.start.ordinal > cur.start.ordinal:
                    cur.end = pysrt.SubRipTime(milliseconds=next_item.start.ordinal)
                else:
                    # Both cues start at the exact same millisecond
                    if cur.text.strip() == next_item.text.strip():
                        continue
                    next_item.start = pysrt.SubRipTime(milliseconds=cur.start.ordinal + 500)
                    cur.end = pysrt.SubRipTime(milliseconds=cur.start.ordinal + 500)

            # Deduplicate rolling caption prefixes
            cur_t = cur.text.strip()
            next_t = next_item.text.strip()
            if next_t.startswith(cur_t) and len(next_t) > len(cur_t):
                rem = next_t[len(cur_t):].strip()
                if rem:
                    next_item.text = rem

        # Guard against zero/negative duration
        if cur.end.ordinal <= cur.start.ordinal:
            max_dur = (next_item.start.ordinal - cur.start.ordinal) if next_item and next_item.start.ordinal > cur.start.ordinal else 1500
            cur.end = pysrt.SubRipTime(milliseconds=cur.start.ordinal + min(1500, max(500, max_dur)))

        cur.index = len(res) + 1
        res.append(cur)

    return res


def prepare_shifted_subtitles(
    sub_path: str,
    output_srt_path: str,
    start_sec: float = 0.0,
    end_sec: Optional[float] = None,
    overflow: bool = False
) -> bool:
    """
    Reads .srt, .ass, or .lrc, shifts timestamps relative to 00:00:00,
    filters cues within [start_sec, end_sec], eliminates overlaps,
    applies overflow/wordwrap text formatting, and saves as clean .srt.
    Returns True if cues exist, False if empty.
    """
    subs = load_any_subtitles(sub_path)
    start_ms = int(round(start_sec * 1000))
    end_ms = int(round(end_sec * 1000)) if end_sec is not None else None

    shifted = pysrt.SubRipFile()
    index = 1

    for item in subs:
        item_start_ms = item.start.ordinal
        item_end_ms = item.end.ordinal

        if end_ms is not None and (item_end_ms <= start_ms or item_start_ms >= end_ms):
            continue
        elif end_ms is None and item_end_ms <= start_ms:
            continue

        rel_start_ms = max(0, item_start_ms - start_ms)
        if end_ms is not None:
            rel_end_ms = min(end_ms - start_ms, item_end_ms - start_ms)
        else:
            rel_end_ms = item_end_ms - start_ms

        if rel_end_ms <= rel_start_ms:
            continue

        item.start = pysrt.SubRipTime(milliseconds=rel_start_ms)
        item.end = pysrt.SubRipTime(milliseconds=rel_end_ms)
        item.index = index
        index += 1
        shifted.append(item)

    # De-overlap and format for overflow / wordwrap
    clean_subs = clean_and_deoverlap_subtitles(shifted, overflow=overflow)

    if len(clean_subs) == 0:
        clean_subs.save(output_srt_path, encoding="utf-8")
        return False

    clean_subs.save(output_srt_path, encoding="utf-8")
    return True


def timestamp_to_seconds(ts: str) -> float:
    """Converts HH:MM:SS.mmm, HH:MM:SS, MM:SS, or SS to float seconds."""
    ts = ts.strip().replace(",", ".")
    parts = ts.split(":")
    if len(parts) == 3:
        h, m, s = parts
        return float(h) * 3600 + float(m) * 60 + float(s)
    elif len(parts) == 2:
        m, s = parts
        return float(m) * 60 + float(s)
    elif len(parts) == 1:
        return float(parts[0])
    raise ValueError(f"Invalid timestamp format: '{ts}'")


def sanitize_filename(name: str) -> str:
    """Sanitizes title for safe file naming while preserving Hindi Unicode characters."""
    s = re.sub(r'\[cite:\s*\d+\]', '', name, flags=re.IGNORECASE)
    s = re.sub(r'\[\d+\]', '', s)
    s = re.sub(r'[:|]+', ' - ', s)
    # Remove quotes (single, double, backtick, curly), brackets, and invalid filesystem characters
    s = re.sub(r"""['"`‘’“”\\/*?<>|\[\]{}\x00-\x1f]""", '', s)
    s = re.sub(r'\s+', ' ', s).strip('. -')
    return s if s else "untitled_clip"


def auto_fix_timestamp_text(text: str) -> Tuple[str, int]:
    """
    Detects and fixes common LLM timestamp hallucination errors in raw text.
    For example, when an LLM outputs '01:01:30 - 02:02:30' thinking it is a 1-minute clip,
    it mistakenly incremented both the hour and minute digits, creating a 3660s (1 hour) clip.
    Rewrites erroneous end timestamps to match the start hour.
    """
    ts_pattern = re.compile(
        r'(?P<start>(?:\d{1,2}:)?\d{1,2}:\d{2}(?:[.,]\d+)?)\s*(?P<dash>[-–—])\s*(?P<end>(?:\d{1,2}:)?\d{1,2}:\d{2}(?:[.,]\d+)?)'
    )
    lines = text.splitlines()
    fixed_lines = []
    fix_count = 0

    for line in lines:
        m = ts_pattern.search(line)
        if not m:
            fixed_lines.append(line)
            continue
        start_raw = m.group('start')
        end_raw = m.group('end')
        dash = m.group('dash')
        s_parts = start_raw.split(':')
        e_parts = end_raw.split(':')

        if len(s_parts) == 3 and len(e_parts) == 3:
            try:
                s_sec = timestamp_to_seconds(start_raw)
                e_sec = timestamp_to_seconds(end_raw)
                dur = e_sec - s_sec
                h_diff = int(e_parts[0]) - int(s_parts[0])
                m_diff = abs(int(e_parts[1]) - int(s_parts[1]))
                if dur >= 3500 and h_diff > 0 and m_diff <= 3:
                    cand_dur = (e_sec - h_diff * 3600) - s_sec
                    if 10 <= cand_dur <= 180:
                        new_end = f"{s_parts[0]}:{e_parts[1]}:{e_parts[2]}"
                        line = line[:m.start()] + f"{start_raw} {dash} {new_end}" + line[m.end():]
                        fix_count += 1
            except Exception:
                pass
        fixed_lines.append(line)

    return "\n".join(fixed_lines), fix_count


CATEGORY_EMOJI_MAP = {
    "🧘": "beginner_sadhana",
    "🛡️": "negativity_ilaaj",
    "🛡": "negativity_ilaaj",
    "💡": "facts_learning",
}


def _normalize_hms(ts_str: str) -> str:
    """Normalizes MM:SS or HH:MM:SS (with optional fractional part) to HH:MM:SS."""
    core = re.split(r'[.,]', ts_str.strip())[0]
    parts = core.split(':')
    if len(parts) == 2:
        return f"00:{int(parts[0]):02d}:{int(parts[1]):02d}"
    if len(parts) == 3:
        return f"{int(parts[0]):02d}:{int(parts[1]):02d}:{int(parts[2]):02d}"
    return core


def _extract_category_and_clean_title(title_text: str) -> Tuple[Optional[str], str]:
    """Extracts trailing category emoji (🧘, 🛡️, 💡) and returns (category_tag, title_without_emoji)."""
    s = title_text.strip()
    for emoji, cat_tag in CATEGORY_EMOJI_MAP.items():
        if s.endswith(emoji):
            stripped = s[:-len(emoji)].strip()
            return cat_tag, stripped
    # Also check if emoji appears anywhere near the end with trailing variation selector/whitespace
    m = re.search(r'(🧘|🛡️|🛡|💡)\s*$', s)
    if m:
        em = m.group(1)
        cat_tag = CATEGORY_EMOJI_MAP.get(em)
        stripped = s[:m.start()].strip()
        return cat_tag, stripped
    return None, s


def parse_timestamp_entries(text: str) -> List[dict]:
    """
    Parses timestamp segments and titles from Markdown (.md) timelines, raw text, or lists.
    Supports:
      - Shorts:    `- `HH:MM:SS - HH:MM:SS` | TITLE: <youtube_title> <emoji> | TOP: <short_overlay_text>`
      - Long-Form: `- `HH:MM:SS - HH:MM:SS` | TITLE: <youtube_title> <emoji>`
      - Legacy:    `* `00:00:00 - 00:00:21` — Title` or `00:00:00 - 00:00:21 : Title`
    Handles extra spaces around `|` or missing backticks gracefully.
    Auto-corrects accidental LLM hour-jump hallucinations (e.g. 01:01:30 - 02:02:30).
    """
    ts_pattern = re.compile(
        r'`?(?P<start>(?:\d{1,2}:)?\d{1,2}:\d{2}(?:[.,]\d+)?)\s*[-–—]\s*(?P<end>(?:\d{1,2}:)?\d{1,2}:\d{2}(?:[.,]\d+)?)`?'
    )
    md_pipe_pattern = re.compile(
        r'^\s*\|\s*(?:TITLE\s*:\s*)?(?P<title>.+?)(?:\s*\|\s*TOP\s*:\s*(?P<top>.+?))?\s*$',
        re.IGNORECASE
    )
    trailing_top_pattern = re.compile(
        r'\s*\|\s*TOP\s*:\s*(?P<top>.+?)\s*$',
        re.IGNORECASE
    )

    entries = []
    current_section_type: Optional[str] = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        # Detect Markdown section headers (e.g. ## Shorts, ### Long-Form Videos)
        if line.startswith('#'):
            hdr_lower = line.lower()
            if 'short' in hdr_lower and 'long' not in hdr_lower:
                current_section_type = "short"
            elif 'long' in hdr_lower:
                current_section_type = "long"
            continue

        # Strip leading bullet/list markers: -, *, +, •, numbers like 1., 1)
        line = re.sub(r'^(?:[-*+•]|\d+[.)])\s*', '', line)
        m = ts_pattern.search(line)
        if not m:
            continue

        start_raw = m.group('start')
        end_raw = m.group('end')
        rest = line[m.end():].strip()

        # Strip AI citations like [cite: 1] or [1]
        rest = re.sub(r'\[cite:\s*\d+\]', '', rest, flags=re.IGNORECASE)
        rest = re.sub(r'\[\d+\]', '', rest).strip()

        top_text: Optional[str] = None
        has_top_field = False

        pipe_match = md_pipe_pattern.match(rest)
        if pipe_match:
            title_raw = pipe_match.group('title').strip()
            if pipe_match.group('top') is not None:
                top_text = pipe_match.group('top').strip()
                has_top_field = True
        else:
            top_match = trailing_top_pattern.search(rest)
            if top_match:
                top_text = top_match.group('top').strip()
                has_top_field = True
                rest = rest[:top_match.start()].strip()
            # Fallback for legacy format: clean leading separator after timestamps
            title_raw = re.sub(r'^[\s\-–—:|`]+', '', rest)
            title_raw = re.sub(r'[\s`]+$', '', title_raw).strip()

        try:
            start_sec = timestamp_to_seconds(start_raw)
            end_sec = timestamp_to_seconds(end_raw)
            if end_sec <= start_sec:
                continue

            duration = end_sec - start_sec

            # Auto-correct LLM hour-jump bug (e.g. 01:01:30 - 02:02:30 -> duration was 3660s)
            s_parts = start_raw.split(':')
            e_parts = end_raw.split(':')
            if len(s_parts) == 3 and len(e_parts) == 3 and duration >= 3500:
                try:
                    h_diff = int(e_parts[0]) - int(s_parts[0])
                    m_diff = abs(int(e_parts[1]) - int(s_parts[1]))
                    if h_diff > 0 and m_diff <= 3:
                        cand_dur = (end_sec - h_diff * 3600) - start_sec
                        if 10 <= cand_dur <= 180:
                            end_sec = end_sec - (h_diff * 3600)
                            end_raw = f"{s_parts[0]}:{e_parts[1]}:{e_parts[2]}"
                            duration = cand_dur
                except Exception:
                    pass

            if has_top_field:
                clip_type = "short"
            elif current_section_type is not None:
                clip_type = current_section_type
            else:
                clip_type = "long" if duration > 180.0 else "short"

            if clip_type != "short":
                top_text = None

            category, title_no_emoji = _extract_category_and_clean_title(title_raw)
            clean_title = sanitize_filename(title_no_emoji if title_no_emoji else title_raw)
            start_hms = _normalize_hms(start_raw)
            end_hms = _normalize_hms(end_raw)

            entries.append({
                "clip_type": clip_type,
                "start": start_hms,
                "end": end_hms,
                "start_str": start_raw,
                "end_str": end_raw,
                "start_sec": start_sec,
                "end_sec": end_sec,
                "duration": duration,
                "title": title_raw,
                "clean_title": clean_title,
                "category": category,
                "top_text": top_text,
            })
        except Exception:
            continue
    return entries


def reflow_subtitles(
    input_path: str,
    output_path: str,
    max_words_per_line: int = 6,
    timing_offset: float = 0.0
) -> bool:
    """
    Reflows subtitles with max words per line and optional timing offset.
    Supports .srt, .vtt, .lrc, .ass.
    """
    try:
        subs = load_any_subtitles(input_path)
        new_subs = pysrt.SubRipFile()
        idx = 1
        for item in subs:
            if timing_offset != 0.0:
                item.shift(seconds=timing_offset)

            # Check for non-negative timestamps
            if item.start.ordinal < 0:
                item.start.ordinal = 0
            if item.end.ordinal <= item.start.ordinal:
                item.end.ordinal = item.start.ordinal + 1000

            text = item.text.replace('\r\n', '\n').replace('\r', '\n')
            if max_words_per_line > 0:
                raw_words = text.split()
                if len(raw_words) > max_words_per_line:
                    lines = [
                        " ".join(raw_words[i:i + max_words_per_line])
                        for i in range(0, len(raw_words), max_words_per_line)
                    ]
                    item.text = "\n".join(lines)

            item.index = idx
            idx += 1
            new_subs.append(item)

        new_subs.save(output_path, encoding="utf-8")
        return True
    except Exception as e:
        print(f"[sub_utils] Error reflowing subtitles: {e}")
        return False


def _detect_subtitle_lang_rank(path: Path) -> Optional[int]:
    """
    Return preference rank for a subtitle file, strictly allowing ONLY:
      - Hindi (Devanagari): rank 0 (hi-orig), 1 (hi / hi-in / Devanagari text)
      - English (Roman):    rank 2 (en-orig), 3 (en / en-in / en-us / en-gb)
      - Untagged / unknown: rank 4 ONLY if content looks Hindi (Devanagari) or English/Latin
    Returns None for any other language tag (e.g. .es-orig, .fr, .de, .ar, .ru, .ja, etc.)
    or non-Hindi/non-English script content.
    """
    parts = path.name.lower().split(".")
    # Match language tag immediately before the subtitle extension (e.g. video.hi-orig.srt)
    lang_tag = ""
    if len(parts) >= 3:
        cand = parts[-2].strip()
        if re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{2,8})*", cand):
            lang_tag = cand

    if lang_tag:
        if lang_tag == "hi-orig":
            return 0
        if lang_tag == "hi" or lang_tag.startswith("hi-"):
            return 1
        if lang_tag == "en-orig":
            return 2
        if lang_tag == "en" or lang_tag.startswith("en-"):
            return 3
        return None

    # Untagged subtitle (e.g. video.srt): inspect sample text script
    try:
        sample = path.read_text(encoding="utf-8", errors="ignore")[:4000]
    except Exception:
        return 4
    deva_count = sum(1 for ch in sample if "\u0900" <= ch <= "\u097f")
    if deva_count >= 5:
        return 1
    alpha_chars = [ch for ch in sample if ch.isalpha()]
    if not alpha_chars:
        return 4
    ascii_alpha = sum(1 for ch in alpha_chars if ("a" <= ch.lower() <= "z"))
    if (ascii_alpha / max(1, len(alpha_chars))) >= 0.70:
        return 3
    return None


def find_matching_subtitles(video_path: str) -> Optional[str]:
    """
    Finds matching subtitle files (.srt, .vtt, etc.) for the video stem.
    Strictly prefers Hindi (Devanagari) first, then English (Roman), and skips all other languages.
    """
    vp = Path(video_path)
    parent = vp.parent
    stem = vp.stem

    candidates: List[Tuple[int, int, float, Path]] = []
    seen: set[Path] = set()

    def _consider(f: Path) -> None:
        if f == vp or f in seen or not f.exists():
            return
        ext = f.suffix.lower()
        if ext not in (".srt", ".vtt", ".ass", ".ssa", ".lrc"):
            return
        try:
            if f.stat().st_size <= 50:
                return
            mtime = f.stat().st_mtime
        except OSError:
            return
        seen.add(f)
        rank = _detect_subtitle_lang_rank(f)
        if rank is None:
            return
        ext_rank = 0 if ext == ".srt" else 1
        candidates.append((rank, ext_rank, -mtime, f))

    for ext in (".srt", ".vtt"):
        _consider(vp.with_suffix(ext))

    try:
        from yt_downloader import glob_escape
        pattern = f"{glob_escape(stem)}*"
    except Exception:
        pattern = f"{stem}*"

    for f in parent.glob(pattern):
        _consider(f)

    if not candidates:
        return None

    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    chosen = candidates[0][3]
    if chosen.suffix.lower() == ".srt":
        return str(chosen)

    conv_srt = vp.with_suffix(".srt")
    try:
        subs = load_any_subtitles(str(chosen))
        if subs and len(subs) > 0:
            subs.save(str(conv_srt), encoding="utf-8")
            return str(conv_srt)
    except Exception:
        pass

    return None


def generate_speech_timed_srt(media_path: str, output_srt_path: str) -> bool:
    """
    Transcribes spoken dialogue into an accurate timestamped SRT file using Whisper AI.
    Preserves spoken language & script: English in Roman, Hindi in Devanagari,
    and mixed Hinglish with Hindi words in Devanagari and English words in Roman.
    Falls back to speech utterance silence detection if Whisper is unavailable.
    """
    # 1. Real Speech-to-Text with faster-whisper
    try:
        from faster_whisper import WhisperModel
        model = WhisperModel("tiny", device="cpu", compute_type="int8")
        segments, info = model.transcribe(
            media_path,
            task="transcribe",
            language=None,
            multilingual=True,
            initial_prompt=(
                "Transcribe as spoken: English in Roman script, Hindi in Devanagari (हिंदी), "
                "and Hinglish with Hindi words in Devanagari and English words in Roman. "
                "उदाहरण: ध्यान और त्राटक में सही Visualization कैसे करें?"
            ),
            beam_size=5,
            vad_filter=True,
            vad_parameters=dict(min_silence_duration_ms=400)
        )
        subs = pysrt.SubRipFile()
        idx = 1
        for s in segments:
            text = s.text.strip()
            if not text:
                continue
            item = pysrt.SubRipItem(
                index=idx,
                start=pysrt.SubRipTime(milliseconds=int(round(s.start * 1000))),
                end=pysrt.SubRipTime(milliseconds=int(round(s.end * 1000))),
                text=text
            )
            subs.append(item)
            idx += 1

        if len(subs) > 0:
            subs.save(output_srt_path, encoding="utf-8")
            return True
    except Exception as e:
        print(f"[sub_utils] Whisper transcription fallback due to: {e}")

    # 2. Silence detection fallback
    try:
        cmd = [
            "ffmpeg", "-y",
            "-err_detect", "ignore_err",
            "-i", media_path,
            "-af", "silencedetect=noise=-28dB:d=0.35",
            "-f", "null", "-"
        ]
        p = subprocess.run(cmd, capture_output=True, text=True)
        out = p.stderr

        silence_starts = [float(x) for x in re.findall(r"silence_start:\s*([\d\.]+)", out)]
        silence_ends = [float(x) for x in re.findall(r"silence_end:\s*([\d\.]+)", out)]

        subs = pysrt.SubRipFile()
        cur_start = 0.4
        idx = 1

        for s_start, s_end in zip(silence_starts, silence_ends):
            if s_start > cur_start + 0.6:
                t_end = min(s_start, cur_start + 6.0)
                item = pysrt.SubRipItem(
                    index=idx,
                    start=pysrt.SubRipTime(milliseconds=int(round(cur_start * 1000))),
                    end=pysrt.SubRipTime(milliseconds=int(round(t_end * 1000))),
                    text=f"[Speech Dialogue {idx}]"
                )
                subs.append(item)
                idx += 1
            cur_start = s_end

        if len(subs) == 0:
            # If continuous speech or no silence detected, generate 4-second blocks
            probe_cmd = [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", media_path
            ]
            res = subprocess.run(probe_cmd, capture_output=True, text=True)
            try:
                tot_dur = float(res.stdout.strip())
            except Exception:
                tot_dur = 30.0

            t = 0.5
            while t < tot_dur:
                t_next = min(tot_dur, t + 4.0)
                item = pysrt.SubRipItem(
                    index=idx,
                    start=pysrt.SubRipTime(milliseconds=int(round(t * 1000))),
                    end=pysrt.SubRipTime(milliseconds=int(round(t_next * 1000))),
                    text=f"[Speech Dialogue {idx}]"
                )
                subs.append(item)
                idx += 1
                t = t_next

        subs.save(output_srt_path, encoding="utf-8")
        return True
    except Exception as e:
        print(f"[sub_utils] Error generating speech timed srt: {e}")
        return False

