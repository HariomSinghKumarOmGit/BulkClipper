#!/usr/bin/env python3
"""
headless_queue.py - Headless Channel-Routed Clipper Runner for Studio Video Clipper

Runs the full YouTube download -> Whisper/SRT captions -> Crop/Top-Title/Fade/Music
FFmpeg pipeline headlessly (no GUI window required) using your saved clipper_config.json
and a channel queue from yt-studio-bot/channel_queues.json (or queue_state.json).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent
venv_python = BASE_DIR / ".venv" / "bin" / "python3"
if venv_python.exists() and sys.executable != str(venv_python) and not os.environ.get("_INSIDE_MYCLIPER_VENV"):
    os.environ["_INSIDE_MYCLIPER_VENV"] = "1"
    os.execv(str(venv_python), [str(venv_python)] + sys.argv)

if hasattr(signal, "SIGHUP"):
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

from clip_tester import extract_thumbnail
from config_manager import load_saved_config
from process_full import compute_crop_filter, probe_video, run_pipeline
from sub_utils import (
    find_matching_subtitles,
    generate_speech_timed_srt,
    parse_timestamp_entries,
    sanitize_filename,
)
from yt_downloader import DEFAULT_EXPIRY_DAYS, DOWNLOADS_DIR, YouTubeDownloader
from yt_queue import (
    CHANNEL_QUEUES_PATH,
    QUEUE_STATE_PATH,
    cleanup_downloaded_video_assets,
    is_network_error,
)


def _parse_font_pt(raw: Any, default_pt: int = 22) -> int:
    s = str(raw or "")
    digits = "".join(c for c in s if c.isdigit())
    return int(digits) if digits else default_pt


def _resolve_top_title_kwargs(cfg: Dict[str, Any], override_text: Optional[str], is_long: bool) -> Dict[str, Any]:
    top_cfg = cfg.get("top_title", {})
    if is_long or not top_cfg.get("enabled", True):
        return {"top_title_text": None}
    txt = (override_text or "").strip()
    if not txt:
        return {"top_title_text": None}
    return {
        "top_title_text": txt,
        "top_title_style": top_cfg.get("style", "✨ Soothe White Light (Soft Clean Glow)"),
        "top_title_font": top_cfg.get("font", "Kohinoor Devanagari"),
        "top_title_size": _parse_font_pt(top_cfg.get("size", "24pt"), 24),
        "top_title_border": top_cfg.get("border", "Auto (Preset Default)"),
        "top_title_pos_y": float(top_cfg.get("pos_y", 0.06)),
        "top_title_overflow": bool(top_cfg.get("overflow", False)),
        "top_title_align": top_cfg.get("align", "center"),
        "top_title_box_width": float(top_cfg.get("box_width", 0.90)),
    }


def _load_channel_queue_doc(channel_id: Optional[str]) -> tuple[Dict[str, Any], Dict[str, Any]]:
    if channel_id and CHANNEL_QUEUES_PATH.exists():
        with CHANNEL_QUEUES_PATH.open("r", encoding="utf-8") as f:
            doc = json.load(f)
        q = doc.get("queues", {}).get(channel_id)
        if not q:
            raise ValueError(f"Channel queue '{channel_id}' not found in {CHANNEL_QUEUES_PATH}")
        return doc, q
    if QUEUE_STATE_PATH.exists():
        with QUEUE_STATE_PATH.open("r", encoding="utf-8") as f:
            st = json.load(f)
        return {}, st
    raise FileNotFoundError("Neither channel_queues.json nor queue_state.json found.")


def _mark_channel_item_status(channel_id: Optional[str], url: str, status: str) -> None:
    if not channel_id or not CHANNEL_QUEUES_PATH.exists():
        return
    try:
        with CHANNEL_QUEUES_PATH.open("r", encoding="utf-8") as f:
            doc = json.load(f)
        q = doc.get("queues", {}).get(channel_id)
        if not q:
            return
        for it in q.get("items", []):
            if str(it.get("url", "")).strip() == url.strip():
                it["status"] = status
        tmp = CHANNEL_QUEUES_PATH.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, ensure_ascii=False)
        os.replace(tmp, CHANNEL_QUEUES_PATH)
    except Exception as exc:
        print(f"[HeadlessQueue] Status update warning: {exc}", flush=True)


def _resolve_portable_asset(raw_path: Any) -> str:
    """Resolve absolute or BASE_DIR-relative asset paths (e.g. cloud_assets/bg_music.mp3)."""
    p_str = str(raw_path or "").strip()
    if not p_str:
        return ""
    p = Path(p_str).expanduser()
    if p.exists():
        return str(p)
    if not p.is_absolute():
        rel = BASE_DIR / p
        if rel.exists():
            return str(rel)
    return ""


def run_headless_queue(
    channel_id: Optional[str] = None,
    output_override: Optional[str] = None,
    force: bool = False,
    no_whisper: bool = False,
    max_height: int = 1080,
) -> int:
    in_gh_actions = str(os.environ.get("GITHUB_ACTIONS", "")).lower() == "true"
    if in_gh_actions and not no_whisper:
        no_whisper = True

    cfg = load_saved_config()
    _, q = _load_channel_queue_doc(channel_id)

    items = [
        it
        for it in q.get("items", [])
        if str(it.get("url", "")).strip() and str(it.get("timestamps", "")).strip()
        and (force or str(it.get("status", "ready")).lower() != "clipped")
    ]
    if not items:
        print(f"[HeadlessQueue] No pending items to clip for channel '{channel_id or 'default'}'.", flush=True)
        return 0

    s_cfg = cfg["shorts_config"]
    v_cfg = cfg["videos_config"]
    sub_cfg = cfg.get("subtitles", {})
    music_cfg = cfg.get("music", {})
    audio_cfg = cfg.get("audio", {})
    yt_cfg = cfg.get("youtube_config", {})

    auto_cap = bool(yt_cfg.get("auto_captions", True))
    use_noise = bool(yt_cfg.get("enabled", False) and yt_cfg.get("noise_removal", False))
    noise_int = str(yt_cfg.get("noise_intensity", "Medium"))
    auto_delete_days = float(yt_cfg.get("auto_delete_after_days", DEFAULT_EXPIRY_DAYS))

    music_path = _resolve_portable_asset(music_cfg.get("path", ""))
    use_music = bool(music_cfg.get("enabled", True) and music_path and os.path.exists(music_path))
    music_vol = float(music_cfg.get("volume", 0.12))

    audio_path = _resolve_portable_asset(audio_cfg.get("path", ""))
    use_audio = bool(audio_cfg.get("enabled", True) and audio_path and os.path.exists(audio_path))
    video_vol = float(audio_cfg.get("video_volume", 1.0))
    video_speed = float(audio_cfg.get("video_speed", 1.0))

    use_sub_enabled = bool(sub_cfg.get("enabled", True))
    cap_style = str(sub_cfg.get("style", "✨ Soothe White Light (Soft Clean Glow)"))
    font_nm = str(sub_cfg.get("font", "Kohinoor Devanagari"))
    font_sz = _parse_font_pt(sub_cfg.get("size", "Medium (22pt)"), 22)
    cap_border = str(sub_cfg.get("border", "Auto (Preset Default)"))
    sub_shorts_px = int(sub_cfg.get("pos_y_shorts_px", 43))
    sub_video_px = int(sub_cfg.get("pos_y_video_px", 25))
    cap_overflow = bool(sub_cfg.get("overflow", False))
    skip_done = bool(cfg.get("skip_existing", True))

    subfolder_mode = bool(q.get("subfolder_per_video", False))
    base_out = Path(output_override or q.get("output_folder") or (BASE_DIR / "approved_clips")).expanduser()
    base_out.mkdir(parents=True, exist_ok=True)

    print(f"[HeadlessQueue] Starting {len(items)} video(s) -> {base_out}", flush=True)
    completed = 0
    failed = 0

    for idx_vid, it in enumerate(items, 1):
        url = str(it.get("url", "")).strip()
        entries = parse_timestamp_entries(str(it.get("timestamps", "")))
        if not entries:
            print(f"[HeadlessQueue] Skipping Q{idx_vid} ({url}): no valid timestamps.", flush=True)
            failed += 1
            continue

        _mark_channel_item_status(channel_id, url, "clipping")
        print(f"[HeadlessQueue] [{idx_vid}/{len(items)}] Downloading {url} ({len(entries)} clips)...", flush=True)

        video_path: Optional[str] = None
        caption_path: Optional[str] = None
        thumb_path: Optional[str] = None
        video_title = str(it.get("title") or f"video_{idx_vid}")
        last_err = ""

        dl_quality = "720p" if (0 < max_height <= 720) else ("1080p" if max_height > 0 else "best")
        max_dl_attempts = 3 if in_gh_actions else 10
        for attempt in range(1, max_dl_attempts + 1):
            dl_err = {"msg": ""}

            def _on_err(msg: str) -> None:
                dl_err["msg"] = msg

            downloader = YouTubeDownloader(
                output_dir=DOWNLOADS_DIR,
                error_callback=_on_err,
                auto_cleanup_days=(-1 if in_gh_actions else auto_delete_days),
            )
            video_path = downloader.download(url, quality=dl_quality, extract_captions=auto_cap)
            if video_path and os.path.exists(video_path):
                video_title = downloader.video_title or Path(video_path).stem
                caption_path = downloader.caption_filepath
                thumb_path = downloader.thumbnail_filepath
                break
            last_err = dl_err["msg"] or "Download failed"
            if is_network_error(last_err) and attempt < max_dl_attempts:
                wait_s = 10 if in_gh_actions else 25
                print(f"[HeadlessQueue] Network error ({last_err[:80]}), retrying in {wait_s}s ({attempt}/{max_dl_attempts})...", flush=True)
                time.sleep(wait_s)
                continue
            break

        if not video_path or not os.path.exists(video_path):
            print(f"[HeadlessQueue] ERROR downloading {url}: {last_err}", flush=True)
            _mark_channel_item_status(channel_id, url, "error")
            failed += 1
            continue

        try:
            v_info = probe_video(video_path)
            in_w = v_info.get("width", 1920)
            in_h = v_info.get("height", 1080)
            in_aspect = (in_w / in_h) if in_h else (16.0 / 9.0)

            srt_for_video: Optional[str] = None
            if auto_cap:
                matched_srt = (
                    caption_path
                    if (caption_path and os.path.exists(caption_path))
                    else find_matching_subtitles(video_path)
                )
                if matched_srt and os.path.exists(matched_srt):
                    srt_for_video = matched_srt
                elif no_whisper:
                    print(f"[HeadlessQueue] No Hindi/English YouTube SRT found for {Path(video_path).name}; skipping Whisper (--no-whisper).", flush=True)
                else:
                    auto_srt = str(Path(video_path).with_suffix(".srt"))
                    print(f"[HeadlessQueue] Generating Whisper captions for {Path(video_path).name}...", flush=True)
                    if generate_speech_timed_srt(video_path, auto_srt) and os.path.exists(auto_srt):
                        srt_for_video = auto_srt
                        caption_path = auto_srt

            use_srt = bool(use_sub_enabled and srt_for_video and os.path.exists(srt_for_video))

            shorts_crop_filter, _, _, _, _ = compute_crop_filter(
                in_w=in_w,
                in_h=in_h,
                ratio=s_cfg["ratio_val"],
                pos_x=s_cfg["pos_x"],
                pos_y=s_cfg["pos_y"],
                scale=s_cfg["scale"],
                pad_top=s_cfg["pad_top"],
                pad_bottom=s_cfg["pad_bottom"],
                pad_mode=s_cfg.get("pad_mode", "move_out"),
            )
            v_ratio = v_cfg["ratio_val"]
            if (
                (v_ratio in ["16:9", "original"])
                and abs(in_aspect - (16.0 / 9.0)) < 0.02
                and v_cfg["scale"] == 1.0
                and v_cfg["pad_top"] == 0.0
                and v_cfg["pad_bottom"] == 0.0
                and v_cfg["pos_x"] == 0.5
                and v_cfg["pos_y"] == 0.5
            ):
                videos_crop_filter = None
            else:
                videos_crop_filter, _, _, _, _ = compute_crop_filter(
                    in_w=in_w,
                    in_h=in_h,
                    ratio=v_ratio,
                    pos_x=v_cfg["pos_x"],
                    pos_y=v_cfg["pos_y"],
                    scale=v_cfg["scale"],
                    pad_top=v_cfg["pad_top"],
                    pad_bottom=v_cfg["pad_bottom"],
                    pad_mode=v_cfg.get("pad_mode", "move_out"),
                )

            out_dir = (base_out / sanitize_filename(video_title)) if subfolder_mode else base_out
            out_dir.mkdir(parents=True, exist_ok=True)
            thumb_dir = out_dir / "thumbnails"
            thumb_dir.mkdir(parents=True, exist_ok=True)

            for c_idx, entry in enumerate(entries, 1):
                clean_t = entry["clean_title"]
                out_vid = out_dir / f"{clean_t}.mp4"
                out_thumb = thumb_dir / f"{clean_t}.png"

                if skip_done and out_vid.exists() and out_vid.stat().st_size > 100000:
                    print(f"[HeadlessQueue] Skipped existing clip {c_idx}/{len(entries)}: {clean_t}", flush=True)
                    continue

                dur = entry["duration"]
                clip_type = entry.get("clip_type")
                is_long = True if clip_type == "long" else (False if clip_type == "short" else dur > 180.0)
                active_style_cfg = v_cfg if is_long else s_cfg
                chosen_crop = videos_crop_filter if is_long else shorts_crop_filter

                print(f"[HeadlessQueue] Clip {c_idx}/{len(entries)}: {entry['title']}", flush=True)
                run_pipeline(
                    video_path=video_path,
                    output_path=str(out_vid),
                    crop_filter=chosen_crop,
                    srt_path=srt_for_video if use_srt else None,
                    music_path=music_path if use_music else None,
                    music_volume=music_vol,
                    start_sec=entry["start_sec"],
                    duration_sec=dur,
                    use_hw_accel=True,
                    caption_style=cap_style,
                    font_name=font_nm,
                    font_size=font_sz,
                    caption_border=cap_border,
                    bottom_fade=active_style_cfg["bottom_fade"],
                    fade_height=active_style_cfg.get("fade_height", 0.40),
                    fade_opacity=active_style_cfg.get("fade_opacity", 0.95),
                    fade_intensity=active_style_cfg.get("fade_intensity", 1.3),
                    fade_pos_y=active_style_cfg.get("fade_pos_y", 0.0),
                    sub_margin_v=(sub_video_px if is_long else sub_shorts_px),
                    audio_path=audio_path if use_audio else None,
                    sub_pos_y=None,
                    noise_removal=use_noise,
                    noise_intensity=noise_int,
                    video_volume=video_vol,
                    video_speed=video_speed,
                    caption_overflow=cap_overflow,
                    **_resolve_top_title_kwargs(cfg, entry.get("top_text"), is_long),
                )
                try:
                    extract_thumbnail(str(out_vid), str(out_thumb), offset_sec=min(5.0, max(0.5, dur / 2.0)))
                except Exception:
                    pass

            deleted_cnt = cleanup_downloaded_video_assets(
                video_path=video_path,
                caption_path=caption_path,
                thumb_path=thumb_path,
            )
            _mark_channel_item_status(channel_id, url, "clipped")
            completed += 1
            print(f"[HeadlessQueue] Done '{video_title}' ({len(entries)} clips, {deleted_cnt} temp deleted).", flush=True)
        except Exception as exc:
            print(f"[HeadlessQueue] ERROR clipping '{video_title}': {exc}", flush=True)
            _mark_channel_item_status(channel_id, url, "error")
            failed += 1

    print(f"[HeadlessQueue] Finished: {completed} succeeded, {failed} failed.", flush=True)
    return 0 if (failed == 0 or completed > 0) else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Run MyCliper queue headlessly for a channel.")
    parser.add_argument("--channel", type=str, default="", help="Channel ID in channel_queues.json")
    parser.add_argument("--output", type=str, default="", help="Optional output folder override")
    parser.add_argument("--force", action="store_true", help="Re-clip items even if already marked clipped")
    parser.add_argument("--no-whisper", action="store_true", help="Use only YouTube Hindi/English SRT captions (skip Whisper)")
    parser.add_argument("--max-height", type=int, default=1080, help="Max download resolution height (e.g. 1080, 720, or 0 for best)")
    args = parser.parse_args()
    rc = run_headless_queue(
        channel_id=args.channel or None,
        output_override=args.output or None,
        force=args.force,
        no_whisper=args.no_whisper,
        max_height=args.max_height,
    )
    sys.exit(rc)


if __name__ == "__main__":
    main()
