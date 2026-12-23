"""
config_manager.py - Persistent Configuration Manager for Studio Video Clipper

Automatically saves and restores user preferences across app sessions:
- Shorts & Videos aspect ratios, zoom/scale, X/Y pan, frame padding
- Bottom black fade settings (enabled, height spread %, darkness opacity %)
- Subtitle styling presets (Soothe White Light, Viral Yellow, Frosted Pill Box, etc.)
- Audio ducking volume levels
- Batch clipping preferences
"""

import os
import json
import copy
from pathlib import Path
from typing import Dict, Any

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "clipper_config.json"


def get_config_path() -> Path:
    """Return active clipper_config.json path (supports MYCLIPER_CONFIG_PATH for multi-instance isolation)."""
    override = str(os.environ.get("MYCLIPER_CONFIG_PATH") or "").strip()
    if override:
        return Path(override).expanduser()
    return CONFIG_PATH

DEFAULT_CONFIG: Dict[str, Any] = {
    "active_mode": "shorts",
    "shorts_config": {
        "video_path": "",
        "ratio_str": "9:16 (Shorts/Reels)",
        "ratio_val": "9:16",
        "scale": 1.0,
        "pos_x": 0.5,
        "pos_y": 0.5,
        "pad_top": 8.0,
        "pad_bottom": 14.0,
        "pad_mode": "move_out",
        "bottom_fade": True,
        "fade_height": 0.40,
        "fade_opacity": 0.95,
        "fade_intensity": 1.3,
        "fade_pos_y": 0.0,
    },
    "videos_config": {
        "video_path": "",
        "ratio_str": "16:9 (Original)",
        "ratio_val": "16:9",
        "scale": 1.0,
        "pos_x": 0.5,
        "pos_y": 0.5,
        "pad_top": 0.0,
        "pad_bottom": 0.0,
        "pad_mode": "move_out",
        "bottom_fade": False,
        "fade_height": 0.40,
        "fade_opacity": 0.95,
        "fade_intensity": 1.3,
        "fade_pos_y": 0.0,
    },
    "audio": {
        "enabled": True,
        "path": "",
        "video_volume": 1.0,
        "video_speed": 1.0
    },
    "top_title": {
        "enabled": True,
        "text": "",
        "style": "✨ Soothe White Light (Soft Clean Glow)",
        "font": "Kohinoor Devanagari",
        "size": "24pt (Medium+)",
        "border": "Bold Border (Thick 3.2px)",
        "position": "🔝 Top Padding (6%)",
        "pos_y": 0.06,
        "overflow": False,
        "align": "center",
        "box_width": 0.90
    },
    "subtitles": {
        "enabled": True,
        "path": "",
        "style": "✨ Soothe White Light (Soft Clean Glow)",
        "font": "Kohinoor Devanagari",
        "size": "Medium (22pt)",
        "border": "Auto (Preset Default)",
        "position": "Caption: On Video Fade (Above Padding)",
        "pos_y": 0.15,
        "pos_y_shorts_px": 43,
        "pos_y_video_px": 25,
        "overflow": False
    },
    "music": {
        "enabled": True,
        "path": "",
        "volume": 0.12
    },
    "skip_existing": True,
    "collapsed_sections": {},
    "youtube_config": {
        "enabled": False,
        "auto_captions": True,
        "noise_removal": True,
        "noise_intensity": "Medium",
        "auto_delete_after_days": 2,
        "cookies_file": "",
    },
    "storage": {
        "clips_output_dir": "",
        "downloads_dir": "",
    },
}


def load_saved_config() -> Dict[str, Any]:
    """Loads configuration from clipper_config.json, deep-merging with defaults."""
    cfg_path = get_config_path()
    if not cfg_path.exists():
        return copy.deepcopy(DEFAULT_CONFIG)
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        merged = copy.deepcopy(DEFAULT_CONFIG)
        for k, v in data.items():
            if isinstance(v, dict) and k in merged and isinstance(merged[k], dict):
                merged[k].update(v)
            else:
                merged[k] = v
        # Backwards compatibility: migrate legacy vol in shorts_config/videos_config to universal music.volume
        if "volume" not in merged["music"]:
            legacy_vol = data.get("shorts_config", {}).get("vol", 0.12)
            merged["music"]["volume"] = legacy_vol

        return merged
    except Exception as e:
        print(f"Notice: Using default settings ({e})")
        return copy.deepcopy(DEFAULT_CONFIG)


def save_saved_config(config: Dict[str, Any]) -> bool:
    """Atomically saves configuration to clipper_config.json."""
    cfg_path = get_config_path()
    try:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = cfg_path.with_suffix(".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, cfg_path)
        return True
    except Exception as e:
        print(f"Warning: Could not save config to {cfg_path}: {e}")
        return False


def get_clips_output_dir(config: Dict[str, Any] | None = None) -> Path:
    """Return configured clip storage folder (or default mycliper/approved_clips)."""
    cfg = config if config is not None else load_saved_config()
    raw = str(cfg.get("storage", {}).get("clips_output_dir") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return BASE_DIR / "approved_clips"
