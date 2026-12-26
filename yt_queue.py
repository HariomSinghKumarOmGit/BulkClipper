#!/usr/bin/env python3
"""
yt_queue.py - Multi-Video YouTube Queue UI & Resilient Runner for Studio Video Clipper

Features:
  - Q1, Q2, Q3... queue cards with YouTube URL + Timestamps & Titles per video
  - Pre-flight validation with tick marks & reminder for missing timestamps
  - Optional "Create Subfolder per Video" toggle (OFF by default)
  - Resilient network retry (every 30s up to 10 attempts, then move to end of queue & resume)
  - Uses saved Shorts/Videos presets, universal Subtitles, and preselected Background Music
  - Automatically deletes downloaded source video & related temp/subtitle files after clipping
"""

import os
import json
import time
import threading
import subprocess
from collections import deque
from pathlib import Path
from typing import Optional, Dict, Any, List
from tkinter import filedialog, messagebox

import customtkinter as ctk

from config_manager import get_clips_output_dir, load_saved_config, save_saved_config
from process_full import probe_video, compute_crop_filter, run_pipeline
from sub_utils import (
    parse_timestamp_entries, auto_fix_timestamp_text,
    generate_speech_timed_srt, find_matching_subtitles, sanitize_filename
)
from clip_tester import extract_thumbnail
from yt_downloader import YouTubeDownloader, DOWNLOADS_DIR, DEFAULT_EXPIRY_DAYS


BASE_DIR = Path(__file__).resolve().parent
QUEUE_STATE_PATH = BASE_DIR / "queue_state.json"
CHANNEL_QUEUES_PATH = BASE_DIR.parent / "costome thumbnial" / "yt-studio-bot" / "channel_queues.json"


def get_queue_state_path() -> Path:
    """Return active queue_state.json path (supports MYCLIPER_QUEUE_STATE_PATH for multi-instance isolation)."""
    override = str(os.environ.get("MYCLIPER_QUEUE_STATE_PATH") or "").strip()
    if override:
        return Path(override).expanduser()
    return QUEUE_STATE_PATH

NETWORK_ERROR_KEYWORDS = (
    "timed out", "timeout", "read operation", "connection reset",
    "connection refused", "connection aborted", "broken pipe",
    "remote disconnected", "temporary failure", "network is unreachable",
    "name or service not known", "nodename nor servname", "getaddrinfo",
    "urlopen error", "ssl", "eof occurred", "incomplete read",
    "http error 5", "502", "503", "504", "chunkedencodingerror",
    "unable to download", "socket", "transport", "dns"
)


def is_network_error(err_msg: str) -> bool:
    """Returns True if the error message indicates a transient/resumable network issue."""
    lower = (err_msg or "").lower()
    return any(kw in lower for kw in NETWORK_ERROR_KEYWORDS)


def cleanup_downloaded_video_assets(
    video_path: Optional[str],
    caption_path: Optional[str] = None,
    thumb_path: Optional[str] = None,
    downloads_dir: Path = DOWNLOADS_DIR,
) -> int:
    """
    Deletes the downloaded source video and any related downloaded subtitle/thumbnail/part
    files inside `downloads_dir` to free disk space after clipping completes.
    Returns count of deleted files.
    """
    deleted = 0
    resolved_dl = downloads_dir.resolve()
    candidates: List[Path] = []

    if video_path:
        vp = Path(video_path)
        candidates.append(vp)
        stem = vp.stem
        if downloads_dir.exists():
            for item in downloads_dir.iterdir():
                if item.is_file() and (
                    item.name == f"{stem}_thumb.jpg"
                    or item.stem == stem
                    or item.name.startswith(f"{stem}.")
                ):
                    candidates.append(item)

    if caption_path:
        candidates.append(Path(caption_path))
    if thumb_path:
        candidates.append(Path(thumb_path))

    seen = set()
    for p in candidates:
        try:
            rp = p.resolve()
        except Exception:
            rp = p
        if rp in seen:
            continue
        seen.add(rp)
        # Safety: only delete files inside downloads_dir
        if resolved_dl not in rp.parents and rp.parent != resolved_dl:
            continue
        if rp.exists() and rp.is_file():
            try:
                rp.unlink()
                deleted += 1
            except Exception as e:
                print(f"[QueueCleanup] Could not delete {rp}: {e}")
    return deleted


def load_channel_queues_map() -> Dict[str, Dict[str, Any]]:
    """Reads channel-routed queues exported by yt-studio-bot."""
    if not CHANNEL_QUEUES_PATH.exists():
        return {}
    try:
        with open(CHANNEL_QUEUES_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        queues = data.get("queues", {})
        return queues if isinstance(queues, dict) else {}
    except Exception:
        return {}


def load_queue_state() -> Dict[str, Any]:
    """Loads saved queue items and options from queue_state.json."""
    default_state = {
        "subfolder_per_video": False,
        "active_channel_id": "",
        "channel_name": "",
        "output_folder": "",
        "items": [
            {"url": "", "timestamps": ""},
            {"url": "", "timestamps": ""},
        ],
    }
    state_path = get_queue_state_path()
    if not state_path.exists():
        return default_state
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        items = data.get("items", [])
        if not isinstance(items, list) or not items:
            items = default_state["items"]
        return {
            "subfolder_per_video": bool(data.get("subfolder_per_video", False)),
            "active_channel_id": str(data.get("active_channel_id", "")),
            "channel_name": str(data.get("channel_name", "")),
            "output_folder": str(data.get("output_folder", "")),
            "items": [
                {
                    "url": str(it.get("url", "")),
                    "timestamps": str(it.get("timestamps", "")),
                }
                for it in items
            ],
        }
    except Exception:
        return default_state


def save_queue_state(
    subfolder_per_video: bool,
    items: List[Dict[str, str]],
    active_channel_id: str = "",
    channel_name: str = "",
    output_folder: str = "",
) -> None:
    """Atomically persists queue items and options to queue_state.json."""
    try:
        payload = {
            "subfolder_per_video": bool(subfolder_per_video),
            "active_channel_id": str(active_channel_id or ""),
            "channel_name": str(channel_name or ""),
            "output_folder": str(output_folder or ""),
            "items": [
                {"url": it.get("url", ""), "timestamps": it.get("timestamps", "")}
                for it in items
            ],
        }
        state_path = get_queue_state_path()
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        os.replace(tmp, state_path)
    except Exception as e:
        print(f"[QueueState] Save warning: {e}")


class QueueItemCard(ctk.CTkFrame):
    """Single Queue Item Card (Q1, Q2, ...) with YouTube URL + Timestamps box."""

    def __init__(self, parent, index: int, url: str = "", timestamps: str = "",
                 on_change=None, on_remove=None, on_pause_toggle=None,
                 on_refresh=None, scroll_target=None):
        super().__init__(
            parent,
            fg_color="#161b28",
            border_width=1,
            border_color="#2d3748",
            corner_radius=10,
        )
        self.index = index
        self.on_change = on_change
        self.on_remove = on_remove
        self.on_pause_toggle = on_pause_toggle
        self.on_refresh = on_refresh
        self.scroll_target = scroll_target
        self.status_state = "pending"
        self.is_paused: bool = False
        self.refresh_requested: bool = False
        self.is_completed: bool = False

        # Header row
        hdr = ctk.CTkFrame(self, fg_color="transparent")
        hdr.pack(fill="x", padx=10, pady=(8, 4))

        self.lbl_title = ctk.CTkLabel(
            hdr,
            text=f"Q{index + 1}",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color="#e2e8f0",
            width=30,
            anchor="w",
        )
        self.lbl_title.pack(side="left")

        self.lbl_status = ctk.CTkLabel(
            hdr,
            text="⏳ Pending",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color="#94a3b8",
        )
        self.lbl_status.pack(side="left", padx=(6, 8))

        self.btn_remove = ctk.CTkButton(
            hdr,
            text="🗑️",
            width=28,
            height=24,
            font=ctk.CTkFont(size=11),
            fg_color="#374151",
            hover_color="#dc2626",
            command=self._handle_remove,
        )
        self.btn_remove.pack(side="right")

        self.btn_refresh = ctk.CTkButton(
            hdr,
            text="🔄",
            width=28,
            height=24,
            font=ctk.CTkFont(size=11),
            fg_color="#1d4ed8",
            hover_color="#1e40af",
            command=self._handle_refresh,
        )
        self.btn_refresh.pack(side="right", padx=(0, 4))

        self.btn_pause = ctk.CTkButton(
            hdr,
            text="⏸",
            width=28,
            height=24,
            font=ctk.CTkFont(size=11, weight="bold"),
            fg_color="#b45309",
            hover_color="#d97706",
            command=self._toggle_pause,
        )
        self.btn_pause.pack(side="right", padx=(0, 4))

        self.btn_fix_hours = ctk.CTkButton(
            hdr,
            text="🪄 Fix Hours",
            width=76,
            height=24,
            font=ctk.CTkFont(size=11),
            fg_color="#059669",
            hover_color="#047857",
            command=self._fix_hours,
        )
        self.btn_fix_hours.pack(side="right", padx=(0, 4))

        self.btn_paste_url = ctk.CTkButton(
            hdr,
            text="📋 Paste URL",
            width=76,
            height=24,
            font=ctk.CTkFont(size=11),
            fg_color="#334155",
            hover_color="#475569",
            command=self._paste_url,
        )
        self.btn_paste_url.pack(side="right", padx=(0, 4))

        # URL Entry
        self.url_entry = ctk.CTkEntry(
            self,
            placeholder_text="Paste YouTube Video URL (https://youtube.com/watch?v=...)",
            font=ctk.CTkFont(size=12),
            height=30,
        )
        self.url_entry.pack(fill="x", padx=10, pady=(0, 6))
        if url:
            self.url_entry.insert(0, url)
        self.url_entry.bind("<KeyRelease>", lambda _e: self._notify_change())

        # Timestamps Textbox
        ts_hdr = ctk.CTkFrame(self, fg_color="transparent")
        ts_hdr.pack(fill="x", padx=10, pady=(0, 2))

        lbl_ts_title = ctk.CTkLabel(
            ts_hdr,
            text="Timestamps & Titles (Required):",
            font=ctk.CTkFont(size=11),
            text_color="#94a3b8",
        )
        lbl_ts_title.pack(side="left")

        self.lbl_clip_count = ctk.CTkLabel(
            ts_hdr,
            text="0 clips",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color="#818cf8",
        )
        self.lbl_clip_count.pack(side="right")

        self.ts_textbox = ctk.CTkTextbox(self, height=84, font=ctk.CTkFont(size=11))
        self.ts_textbox.pack(fill="x", padx=10, pady=(0, 8))
        if timestamps:
            self.ts_textbox.insert("1.0", timestamps)
        self.ts_textbox.bind("<KeyRelease>", lambda _e: self._notify_change())

        # Only scroll ts_textbox when it is explicitly clicked/focused; otherwise scroll main queue
        def _on_ts_mousewheel(event):
            try:
                is_focused = (self.ts_textbox._textbox.focus_get() == self.ts_textbox._textbox)
            except Exception:
                is_focused = False
            if not is_focused:
                if self.scroll_target is not None:
                    self.scroll_target._mouse_wheel_all(event)
                return "break"
            return None

        self.ts_textbox._textbox.bind("<MouseWheel>", _on_ts_mousewheel)

        # Clicking anywhere outside ts_textbox unfocuses it so main queue scroll takes over
        def _unfocus_ts(_event):
            if self.scroll_target is not None:
                self.scroll_target.focus_set()
            else:
                self.focus_set()

        for w in (self, hdr, self.lbl_title, self.lbl_status, ts_hdr, lbl_ts_title, self.lbl_clip_count):
            w.bind("<Button-1>", _unfocus_ts)

        self.refresh_validation_badge()

    def set_index(self, index: int):
        self.index = index
        self.lbl_title.configure(text=f"Q{index + 1}")

    def get_url(self) -> str:
        return self.url_entry.get().strip()

    def get_timestamps_text(self) -> str:
        return self.ts_textbox.get("1.0", "end").strip()

    def get_entries(self):
        return parse_timestamp_entries(self.get_timestamps_text())

    def set_status(self, text: str, color: str = "#94a3b8", border_color: Optional[str] = None):
        self.lbl_status.configure(text=text, text_color=color)
        if border_color:
            self.configure(border_color=border_color)

    def refresh_validation_badge(self) -> bool:
        url = self.get_url()
        entries = self.get_entries()
        self.lbl_clip_count.configure(
            text=f"{len(entries)} clip{'s' if len(entries) != 1 else ''}",
            text_color="#4ade80" if entries else "#f59e0b",
        )
        if not url and not self.get_timestamps_text():
            self.set_status("⏳ Empty", "#64748b", "#2d3748")
            return False
        if not (url.startswith("http://") or url.startswith("https://")):
            self.set_status("⚠️ Missing/Invalid URL", "#f59e0b", "#b45309")
            return False
        if not entries:
            self.set_status("⚠️ Missing Timestamps", "#f59e0b", "#b45309")
            return False
        self.set_status(f"✅ Ready ({len(entries)} clips)", "#4ade80", "#166534")
        return True

    def set_locked(self, locked: bool):
        state = "disabled" if locked else "normal"
        self.url_entry.configure(state=state)
        self.ts_textbox.configure(state=state)
        self.btn_remove.configure(state=state)
        self.btn_fix_hours.configure(state=state)
        self.btn_paste_url.configure(state=state)
        # Keep individual pause/resume and refresh controls always active
        self.btn_pause.configure(state="normal")
        self.btn_refresh.configure(state="normal")

    def set_paused(self, paused: bool):
        self.is_paused = paused
        if paused:
            self.btn_pause.configure(text="▶", fg_color="#059669", hover_color="#047857")
        else:
            self.btn_pause.configure(text="⏸", fg_color="#b45309", hover_color="#d97706")

    def _toggle_pause(self):
        self.set_paused(not self.is_paused)
        if self.on_pause_toggle:
            self.on_pause_toggle(self)

    def _handle_refresh(self):
        if self.on_refresh:
            self.on_refresh(self)
        else:
            self.set_paused(False)
            self.refresh_requested = False
            self.is_completed = False
            self.refresh_validation_badge()

    def _paste_url(self):
        try:
            clip = self.clipboard_get().strip()
        except Exception:
            clip = ""
        if clip:
            self.url_entry.delete(0, "end")
            self.url_entry.insert(0, clip)
            self._notify_change()

    def _fix_hours(self):
        raw = self.get_timestamps_text()
        if not raw:
            return
        fixed = auto_fix_timestamp_text(raw)
        self.ts_textbox.delete("1.0", "end")
        self.ts_textbox.insert("1.0", fixed)
        self._notify_change()

    def _handle_remove(self):
        if self.on_remove:
            self.on_remove(self)

    def _notify_change(self):
        self.refresh_validation_badge()
        if self.on_change:
            self.on_change()


class YouTubeQueuePanel(ctk.CTkFrame):
    """Full Queue Tab UI & Background Execution Engine."""

    def __init__(self, parent, app):
        super().__init__(parent, fg_color="transparent")
        self.app = app
        self.cards: List[QueueItemCard] = []
        self.is_running: bool = False
        self.is_cancelled: bool = False
        self.active_downloader: Optional[YouTubeDownloader] = None
        self.current_card: Optional[QueueItemCard] = None
        self._dynamic_jobs: Optional[deque] = None

        state = load_queue_state()
        self.subfolder_var = ctk.BooleanVar(value=state.get("subfolder_per_video", False))
        self.active_channel_id: str = str(state.get("active_channel_id", ""))
        self.active_channel_name: str = str(state.get("channel_name", ""))
        saved_storage_dir = str(load_saved_config().get("storage", {}).get("clips_output_dir") or "").strip()
        self.routed_output_folder: str = str(state.get("output_folder", "")) or saved_storage_dir
        self._channel_option_to_id: Dict[str, str] = {}
        self._run_pipeline_after: bool = False
        self._install_schedule_after: bool = False

        self._build_ui(state.get("items", []))

    def _build_ui(self, initial_items: List[Dict[str, str]]):
        # Top header
        hdr = ctk.CTkFrame(self, fg_color="transparent")
        hdr.pack(fill="x", padx=10, pady=(6, 4))

        ctk.CTkLabel(
            hdr,
            text="📋 YouTube Batch Queue (Q1, Q2, Q3...)",
            font=ctk.CTkFont(size=14, weight="bold"),
        ).pack(side="left")

        self.switch_subfolder = ctk.CTkSwitch(
            hdr,
            text="📁 Subfolder per Video",
            variable=self.subfolder_var,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._save_state,
        )
        self.switch_subfolder.pack(side="right")

        # Channel-Routed Queue Bridge Bar
        route_bar = ctk.CTkFrame(self, fg_color="#161d2f", corner_radius=8, border_width=1, border_color="#2a354d")
        route_bar.pack(fill="x", padx=10, pady=(0, 6))

        ctk.CTkLabel(
            route_bar,
            text="📡 Channel Queue:",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color="#cbd5e1",
        ).pack(side="left", padx=(10, 6), pady=6)

        self.channel_menu = ctk.CTkOptionMenu(
            route_bar,
            values=["Manual / Custom"],
            width=210,
            height=28,
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self._on_channel_selected,
        )
        self.channel_menu.pack(side="left", padx=(0, 6), pady=6)

        self.btn_sync_channel = ctk.CTkButton(
            route_bar,
            text="🔄 Load / Refresh",
            width=112,
            height=28,
            font=ctk.CTkFont(size=11, weight="bold"),
            fg_color="#1d4ed8",
            hover_color="#1e40af",
            command=self._reload_selected_channel,
        )
        self.btn_sync_channel.pack(side="left", padx=(0, 8), pady=6)

        self.lbl_routed_folder = ctk.CTkLabel(
            route_bar,
            text="📂 Ask on Start",
            font=ctk.CTkFont(size=11),
            text_color="#94a3b8",
        )
        self.lbl_routed_folder.pack(side="right", padx=(4, 10), pady=6)

        self.btn_open_storage = ctk.CTkButton(
            route_bar,
            text="📁 Open",
            width=64,
            height=26,
            font=ctk.CTkFont(size=11),
            fg_color="#334155",
            hover_color="#475569",
            command=self._open_storage_folder,
        )
        self.btn_open_storage.pack(side="right", padx=(0, 4), pady=6)

        self.btn_change_storage = ctk.CTkButton(
            route_bar,
            text="💾 Storage",
            width=82,
            height=26,
            font=ctk.CTkFont(size=11, weight="bold"),
            fg_color="#0f766e",
            hover_color="#0d9488",
            command=self._choose_storage_folder,
        )
        self.btn_change_storage.pack(side="right", padx=(0, 4), pady=6)
        self._refresh_channel_menu(select_active=True)

        # Preset summary banner
        self.lbl_preset_summary = ctk.CTkLabel(
            self,
            text="Uses your saved Shorts/Videos framing, Subtitles, & preselected Background Music • Auto-deletes downloaded video after clipping",
            font=ctk.CTkFont(size=11),
            text_color="#94a3b8",
            wraplength=540,
            justify="left",
        )
        self.lbl_preset_summary.pack(anchor="w", padx=10, pady=(0, 6))

        # Action bar
        act = ctk.CTkFrame(self, fg_color="transparent")
        act.pack(fill="x", padx=10, pady=(0, 6))

        self.btn_add_item = ctk.CTkButton(
            act,
            text="➕ Add Video",
            width=105,
            height=32,
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color="#2563eb",
            hover_color="#1d4ed8",
            command=lambda: self.add_card("", ""),
        )
        self.btn_add_item.pack(side="left", padx=(0, 6))

        self.btn_check_all = ctk.CTkButton(
            act,
            text="✅ Check All",
            width=95,
            height=32,
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color="#334155",
            hover_color="#475569",
            command=self._check_all_clicked,
        )
        self.btn_check_all.pack(side="left", padx=(0, 6))

        self.btn_clear_all = ctk.CTkButton(
            act,
            text="🧹 Clear All",
            width=88,
            height=32,
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color="#475569",
            hover_color="#64748b",
            command=self.clear_all_cards,
        )
        self.btn_clear_all.pack(side="left", padx=(0, 6))

        self.btn_start_queue = ctk.CTkButton(
            act,
            text="🚀 Start Queue",
            height=32,
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color="#10b981",
            hover_color="#059669",
            command=lambda: self.start_queue(run_pipeline_after=False),
        )
        self.btn_start_queue.pack(side="left", fill="x", expand=True, padx=(0, 6))

        self.btn_run_pipeline = ctk.CTkButton(
            act,
            text="⚡ Run Whole Pipeline",
            height=32,
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color="#7c3aed",
            hover_color="#6d28d9",
            command=lambda: self.start_queue(run_pipeline_after=True),
        )
        self.btn_run_pipeline.pack(side="left", fill="x", expand=True, padx=(0, 6))

        self.btn_stop_queue = ctk.CTkButton(
            act,
            text="🛑 Stop",
            width=75,
            height=32,
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color="#ef4444",
            hover_color="#dc2626",
            command=self.stop_queue,
        )
        self.btn_stop_queue.pack(side="left", padx=(0, 6))

        self.btn_open_clips = ctk.CTkButton(
            act,
            text="📁 Clips",
            width=72,
            height=32,
            font=ctk.CTkFont(size=12),
            command=self.app._open_approved_folder,
        )
        self.btn_open_clips.pack(side="right")

        # Overall progress
        self.queue_progress_bar = ctk.CTkProgressBar(self)
        self.queue_progress_bar.set(0.0)
        self.queue_progress_bar.pack(fill="x", padx=10, pady=(2, 4))

        self.queue_status_label = ctk.CTkLabel(
            self,
            text="Queue Ready — Add YouTube links & timestamps below",
            font=ctk.CTkFont(size=12),
            text_color="#94a3b8",
        )
        self.queue_status_label.pack(anchor="w", padx=10, pady=(0, 4))

        # In-app Main Video Speed notification banner
        self.speed_notify_frame = ctk.CTkFrame(self, fg_color="#1e293b", corner_radius=6, border_width=1, border_color="#334155")
        self.speed_notify_frame.pack(fill="x", padx=10, pady=(0, 6))
        self.speed_notify_label = ctk.CTkLabel(
            self.speed_notify_frame,
            text="",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color="#cbd5e1",
        )
        self.speed_notify_label.pack(anchor="w", padx=10, pady=5)
        self.refresh_speed_banner()

        # Scrollable queue cards container
        self.scroll_frame = ctk.CTkScrollableFrame(self, fg_color="#0f131d", corner_radius=8)
        self.scroll_frame.pack(fill="both", expand=True, padx=10, pady=(0, 8))

        def _queue_check_scroll(widget):
            if widget == self.scroll_frame._parent_canvas:
                return True
            if widget == self.scroll_frame._scrollbar or getattr(widget, "master", None) == self.scroll_frame._scrollbar:
                return False
            curr = widget
            while curr is not None:
                if isinstance(curr, ctk.CTkTextbox):
                    try:
                        return self.focus_get() != curr._textbox
                    except Exception:
                        return True
                if isinstance(curr, ctk.CTkScrollableFrame):
                    return curr._parent_canvas == self.scroll_frame._parent_canvas
                curr = curr.master
            return False

        self.scroll_frame._check_if_valid_scroll = _queue_check_scroll
        self.scroll_frame._parent_canvas.bind("<Button-1>", lambda _e: self.scroll_frame.focus_set())

        for it in initial_items:
            self.add_card(it.get("url", ""), it.get("timestamps", ""), save=False)
        if not self.cards:
            self.add_card("", "", save=False)

    def add_card(self, url: str = "", timestamps: str = "", save: bool = True):
        card = QueueItemCard(
            self.scroll_frame,
            index=len(self.cards),
            url=url,
            timestamps=timestamps,
            on_change=self._save_state,
            on_remove=self.remove_card,
            on_pause_toggle=self._on_card_pause_toggle,
            on_refresh=self._on_card_refresh,
            scroll_target=self.scroll_frame,
        )
        card.pack(fill="x", padx=6, pady=6)
        self.cards.append(card)
        if save:
            self._save_state()

    def _on_card_pause_toggle(self, card: QueueItemCard):
        if card.is_paused:
            if self.is_running and self.current_card is card:
                if self.active_downloader:
                    try:
                        self.active_downloader.cancel()
                    except Exception:
                        pass
                card.set_status("⏸️ Pausing...", "#f59e0b", "#b45309")
            else:
                card.set_status("⏸️ Paused", "#f59e0b", "#b45309")
        else:
            if not self.is_running:
                card.refresh_validation_badge()
            else:
                card.set_status("⏳ Resumed — Waiting in queue", "#38bdf8", "#0284c7")

    def _on_card_refresh(self, card: QueueItemCard):
        card.set_paused(False)
        card.is_completed = False
        if self.is_running:
            if self.current_card is card:
                card.refresh_requested = True
                if self.active_downloader:
                    try:
                        self.active_downloader.cancel()
                    except Exception:
                        pass
                if getattr(self.app, "current_proc", None):
                    try:
                        self.app.current_proc.kill()
                    except Exception:
                        pass
                card.set_status("🔄 Restarting...", "#38bdf8", "#0284c7")
            else:
                url = card.get_url()
                entries = card.get_entries()
                if (url.startswith("http://") or url.startswith("https://")) and entries:
                    if self._dynamic_jobs is not None and not any(j["card"] is card for j in self._dynamic_jobs):
                        self._dynamic_jobs.append({
                            "card": card,
                            "url": url,
                            "entries": entries,
                            "requeued": False,
                        })
                    card.set_status("🔄 Re-queued", "#38bdf8", "#0284c7")
                else:
                    card.refresh_validation_badge()
        else:
            card.refresh_requested = False
            card.set_locked(False)
            card.refresh_validation_badge()

    def remove_card(self, card: QueueItemCard):
        if self.is_running:
            return
        if len(self.cards) <= 1:
            card.url_entry.delete(0, "end")
            card.ts_textbox.delete("1.0", "end")
            card.refresh_validation_badge()
            self._save_state()
            return
        self.cards.remove(card)
        card.destroy()
        for i, c in enumerate(self.cards):
            c.set_index(i)
        self._save_state()

    def clear_all_cards(self):
        if self.is_running:
            messagebox.showwarning("Busy", "Cannot clear the queue while it is running.")
            return
        has_data = any(c.get_url() or c.get_timestamps_text() for c in self.cards)
        if has_data:
            ok = messagebox.askyesno(
                "Clear All Queue Data",
                "This will clear all YouTube links and timestamps in the queue.\n\nAre you sure?"
            )
            if not ok:
                return
        for c in self.cards:
            c.destroy()
        self.cards.clear()
        self.add_card("", "", save=False)
        self._save_state()
        self.queue_progress_bar.set(0.0)
        self.refresh_speed_banner()
        self.queue_status_label.configure(
            text="🧹 Queue cleared — Add YouTube links & timestamps below",
            text_color="#94a3b8",
        )

    def _refresh_channel_menu(self, select_active: bool = False):
        queues = load_channel_queues_map()
        options = ["Manual / Custom"]
        mapping: Dict[str, str] = {"Manual / Custom": ""}
        selected_label = "Manual / Custom"
        for pid, q in queues.items():
            cnt = len(q.get("items", []))
            label = f"{q.get('name', pid)} ({cnt})"
            options.append(label)
            mapping[label] = pid
            if select_active and pid == self.active_channel_id:
                selected_label = label
        self._channel_option_to_id = mapping
        self.channel_menu.configure(values=options)
        if select_active:
            self.channel_menu.set(selected_label)
            self._update_routed_folder_label()

    def _update_routed_folder_label(self):
        if self.routed_output_folder:
            folder_name = Path(self.routed_output_folder).name or self.routed_output_folder
            self.lbl_routed_folder.configure(text=f"📂 → {folder_name}", text_color="#4ade80")
        else:
            self.lbl_routed_folder.configure(text="📂 Ask on Start", text_color="#94a3b8")

    def _open_storage_folder(self):
        target = Path(self.routed_output_folder).expanduser() if self.routed_output_folder else get_clips_output_dir()
        target.mkdir(parents=True, exist_ok=True)
        subprocess.run(["open", str(target)], check=False)

    def _choose_storage_folder(self):
        if self.is_running:
            messagebox.showwarning("Busy", "Stop the running queue before changing clip storage.")
            return
        initial = (
            self.routed_output_folder
            if self.routed_output_folder and Path(self.routed_output_folder).expanduser().exists()
            else str(get_clips_output_dir().parent)
        )
        chosen = filedialog.askdirectory(
            parent=self,
            title="Select Clip Storage Folder",
            initialdir=initial,
        )
        if not chosen:
            return
        chosen_path = Path(chosen).expanduser()
        chosen_path.mkdir(parents=True, exist_ok=True)
        self.routed_output_folder = str(chosen_path)
        self.app._last_export_dir = chosen_path
        if hasattr(self.app, "storage_config"):
            self.app.storage_config["clips_output_dir"] = str(chosen_path)
            self.app._save_persistent_config()
        else:
            cfg = load_saved_config()
            cfg.setdefault("storage", {})["clips_output_dir"] = str(chosen_path)
            save_saved_config(cfg)
        self._update_routed_folder_label()
        self._save_state()
        if self.active_channel_id and CHANNEL_QUEUES_PATH.exists():
            try:
                with CHANNEL_QUEUES_PATH.open("r", encoding="utf-8") as f:
                    doc = json.load(f)
                if self.active_channel_id in doc.get("queues", {}):
                    doc["queues"][self.active_channel_id]["output_folder"] = str(chosen_path)
                    tmp = CHANNEL_QUEUES_PATH.with_suffix(".tmp")
                    with tmp.open("w", encoding="utf-8") as f:
                        json.dump(doc, f, indent=2, ensure_ascii=False)
                    os.replace(tmp, CHANNEL_QUEUES_PATH)
            except Exception as exc:
                print(f"[StorageSync] Warning: {exc}")
        self.queue_status_label.configure(text=f"💾 Clip storage set to: {chosen_path}", text_color="#4ade80")

    def _on_channel_selected(self, label: str):
        pid = self._channel_option_to_id.get(label, "")
        self.active_channel_id = pid
        if not pid:
            self.active_channel_name = ""
            self.routed_output_folder = ""
            self._update_routed_folder_label()
            self._save_state()
            return
        self._load_channel_into_cards(pid)

    def _reload_selected_channel(self):
        self._refresh_channel_menu(select_active=False)
        cur_label = self.channel_menu.get()
        pid = self._channel_option_to_id.get(cur_label, "") or self.active_channel_id
        if pid:
            self._load_channel_into_cards(pid)
        else:
            # Reload directly from queue_state.json (e.g. pushed from Web UI)
            state = load_queue_state()
            self.active_channel_id = str(state.get("active_channel_id", ""))
            self.active_channel_name = str(state.get("channel_name", ""))
            self.routed_output_folder = str(state.get("output_folder", ""))
            self.subfolder_var.set(bool(state.get("subfolder_per_video", False)))
            self._replace_cards(state.get("items", []))
            self._refresh_channel_menu(select_active=True)
            self.queue_status_label.configure(text="🔄 Reloaded queue from queue_state.json", text_color="#38bdf8")

    def _load_channel_into_cards(self, pid: str):
        if self.is_running:
            messagebox.showwarning("Busy", "Stop the running queue before switching channels.")
            return
        queues = load_channel_queues_map()
        q = queues.get(pid)
        if not q:
            messagebox.showwarning("Not Found", f"Channel queue '{pid}' not found.")
            return
        self.active_channel_id = pid
        self.active_channel_name = str(q.get("name", pid))
        self.routed_output_folder = str(q.get("output_folder", ""))
        self.subfolder_var.set(bool(q.get("subfolder_per_video", False)))
        items = [
            {"url": it.get("url", ""), "timestamps": it.get("timestamps", "")}
            for it in q.get("items", [])
        ]
        self._replace_cards(items)
        self._refresh_channel_menu(select_active=True)
        self._save_state()
        self.queue_status_label.configure(
            text=f"📡 Loaded {len([i for i in items if i.get('url')])} video(s) for '{self.active_channel_name}'",
            text_color="#4ade80",
        )

    def _replace_cards(self, items: List[Dict[str, str]]):
        for c in self.cards:
            c.destroy()
        self.cards.clear()
        for it in items:
            self.add_card(it.get("url", ""), it.get("timestamps", ""), save=False)
        if not self.cards:
            self.add_card("", "", save=False)

    def _save_state(self):
        items = [
            {"url": c.get_url(), "timestamps": c.get_timestamps_text()}
            for c in self.cards
        ]
        save_queue_state(
            self.subfolder_var.get(),
            items,
            active_channel_id=self.active_channel_id,
            channel_name=self.active_channel_name,
            output_folder=self.routed_output_folder,
        )

    def _check_all_clicked(self):
        ready = 0
        missing_ts = []
        invalid_url = []
        for c in self.cards:
            url = c.get_url()
            ts_text = c.get_timestamps_text()
            if not url and not ts_text:
                c.refresh_validation_badge()
                continue
            ok = c.refresh_validation_badge()
            if ok:
                ready += 1
            elif not (url.startswith("http://") or url.startswith("https://")):
                invalid_url.append(f"Q{c.index + 1}")
            else:
                missing_ts.append(f"Q{c.index + 1}")

        msg_parts = [f"✅ Ready: {ready} video(s)"]
        if missing_ts:
            msg_parts.append(f"⚠️ Missing timestamps: {', '.join(missing_ts)}")
        if invalid_url:
            msg_parts.append(f"⚠️ Invalid/missing URL: {', '.join(invalid_url)}")
        self.queue_status_label.configure(
            text=" | ".join(msg_parts),
            text_color="#4ade80" if not (missing_ts or invalid_url) and ready > 0 else "#f59e0b",
        )

    def _start_queue(self):
        self.start_queue(run_pipeline_after=False)

    def start_queue(self, run_pipeline_after: bool = False, install_schedule: bool = False, auto_confirm: bool = False):
        if self.is_running or self.app.is_rendering:
            messagebox.showwarning("Busy", "A render or queue job is already running.")
            return

        self._run_pipeline_after = bool(run_pipeline_after)
        self._install_schedule_after = bool(install_schedule)

        non_empty = [c for c in self.cards if c.get_url() or c.get_timestamps_text()]
        if not non_empty:
            messagebox.showwarning("Empty Queue", "Please add at least one YouTube link and timestamps.")
            return

        valid_cards: List[QueueItemCard] = []
        missing_ts_cards: List[QueueItemCard] = []
        invalid_url_cards: List[QueueItemCard] = []

        for c in non_empty:
            url = c.get_url()
            entries = c.get_entries()
            c.refresh_validation_badge()
            if not (url.startswith("http://") or url.startswith("https://")):
                invalid_url_cards.append(c)
            elif not entries:
                missing_ts_cards.append(c)
            else:
                valid_cards.append(c)

        if invalid_url_cards:
            names = ", ".join(f"Q{c.index + 1}" for c in invalid_url_cards)
            messagebox.showwarning("Invalid YouTube URL", f"Please fix the YouTube URL for: {names}")
            return

        if missing_ts_cards:
            names = ", ".join(f"Q{c.index + 1}" for c in missing_ts_cards)
            if not valid_cards:
                messagebox.showwarning(
                    "Timestamps Required",
                    f"Timestamps are required for: {names}\n\nPlease paste timestamps & titles before starting the queue."
                )
                return
            proceed = messagebox.askyesno(
                "Missing Timestamps",
                f"Timestamps are missing for: {names}\n\n"
                "• Click 'Yes' to SKIP those and run the ready videos.\n"
                "• Click 'No' to go back and add timestamps."
            )
            if not proceed:
                return

        if not valid_cards:
            return

        if self.routed_output_folder:
            chosen_dir = Path(self.routed_output_folder).expanduser()
            chosen_dir.mkdir(parents=True, exist_ok=True)
            self.app._last_export_dir = chosen_dir
        elif auto_confirm:
            chosen_dir = get_clips_output_dir()
            chosen_dir.mkdir(parents=True, exist_ok=True)
            self.app._last_export_dir = chosen_dir
        else:
            chosen_dir = self.app.ask_export_folder("YouTube Queue")
            if chosen_dir is None:
                return
        self._current_export_dir = Path(chosen_dir)

        self._save_state()
        self.app._sync_to_active_config()

        self.is_running = True
        self.is_cancelled = False
        self.app.is_rendering = True
        self.app.is_cancelled = False
        self.btn_start_queue.configure(state="disabled", text="⏳ Running Queue...")
        if hasattr(self, "btn_run_pipeline"):
            self.btn_run_pipeline.configure(state="disabled", text="⏳ Running Pipeline...")
        self.btn_add_item.configure(state="disabled")
        self.btn_check_all.configure(state="disabled")
        self.btn_clear_all.configure(state="disabled")
        for c in self.cards:
            c.set_locked(True)

        self.queue_progress_bar.set(0.01)
        self._notify_speed_in_app()
        self.queue_status_label.configure(
            text=f"🚀 Starting Queue ({len(valid_cards)} video(s)) → {self._current_export_dir.name}...",
            text_color="#38bdf8",
        )

        threading.Thread(
            target=self._run_queue_thread,
            args=(valid_cards, self._current_export_dir),
            daemon=True,
        ).start()

    def stop_queue(self):
        """Stops the active queue download/render cleanly."""
        self.is_cancelled = True
        if self.active_downloader:
            try:
                self.active_downloader.cancel()
            except Exception:
                pass
        if self.is_running:
            self.queue_status_label.configure(
                text="⏹️ Stopping queue...",
                text_color="#f87171",
            )

    def _run_queue_thread(self, cards: List[QueueItemCard], base_out_dir: Optional[Path] = None):
        # Build deque of job dicts so failed items (>10 retries) can be moved to end once
        jobs = deque([
            {
                "card": c,
                "url": c.get_url(),
                "entries": c.get_entries(),
                "requeued": False,
            }
            for c in cards
        ])

        total_videos = len(jobs)
        completed_videos = 0
        failed_videos = 0
        subfolder_mode = self.subfolder_var.get()

        # Snapshot user presets (max video quality capped at 1080p)
        q_sel = self.app.yt_quality_menu.get() if hasattr(self.app, "yt_quality_menu") else "1080p"
        quality = "720p" if "720p" in q_sel else "1080p"
        auto_cap = self.app.yt_auto_captions_var.get() if hasattr(self.app, "yt_auto_captions_var") else True
        use_noise = (
            self.app.yt_noise_removal_var.get()
            if hasattr(self.app, "yt_noise_removal_var") and getattr(self.app, "yt_enabled", False)
            else False
        )
        noise_int = getattr(self.app, "yt_noise_intensity", "Medium")

        music = self.app.music_entry.get().strip() if hasattr(self.app, "music_entry") else ""
        use_music = bool(
            hasattr(self.app, "music_switch_var")
            and self.app.music_switch_var.get()
            and music
            and os.path.exists(music)
        )
        audio = self.app.audio_entry.get().strip() if hasattr(self.app, "audio_entry") else ""
        use_audio = bool(
            hasattr(self.app, "audio_switch_var")
            and self.app.audio_switch_var.get()
            and audio
            and os.path.exists(audio)
        )
        cap_style = self.app.caption_style_menu.get() if hasattr(self.app, "caption_style_menu") else "✨ Soothe White Light (Soft Clean Glow)"
        font_nm = self.app._get_selected_font_name()
        font_sz = self.app._get_selected_font_size()
        cap_border = self.app._get_selected_caption_border()
        sub_shorts_px = int(getattr(self.app, "sub_pos_shorts_px", 43))
        sub_video_px = int(getattr(self.app, "sub_pos_video_px", 25))
        cap_overflow = bool(self.app.caption_overflow_var.get()) if hasattr(self.app, "caption_overflow_var") else False
        skip_done = bool(self.app.skip_existing_var.get()) if hasattr(self.app, "skip_existing_var") else False
        s_cfg = self.app.shorts_config
        v_cfg = self.app.videos_config

        self._dynamic_jobs = jobs
        paused_jobs: List[Dict[str, Any]] = []
        waiting_banner_shown = False

        try:
            while not (self.is_cancelled or self.app.is_cancelled):
                # Move any resumed jobs back into active deque
                if paused_jobs:
                    still_paused = []
                    for pj in paused_jobs:
                        if not pj["card"].is_paused:
                            jobs.appendleft(pj)
                        else:
                            still_paused.append(pj)
                    paused_jobs = still_paused

                if not jobs:
                    if paused_jobs:
                        if not waiting_banner_shown:
                            waiting_banner_shown = True
                            self.after(0, lambda: self._set_global_status(
                                "⏸️ Waiting on paused queue item(s)... Click ▶ to resume or 🛑 Stop", "#f59e0b"
                            ))
                        time.sleep(0.3)
                        continue
                    break

                waiting_banner_shown = False
                job = jobs.popleft()
                card: QueueItemCard = job["card"]
                if card.is_paused:
                    self.after(0, lambda c=card: c.set_status("⏸️ Paused", "#f59e0b", "#b45309"))
                    paused_jobs.append(job)
                    continue

                self.current_card = card
                card.refresh_requested = False
                url: str = card.get_url()
                entries = card.get_entries()
                q_label = f"Q{card.index + 1}"

                # ---------------------------------------------------------
                # STEP 1: Download video with 30s retry (up to 10 attempts)
                # ---------------------------------------------------------
                video_path: Optional[str] = None
                caption_path: Optional[str] = None
                thumb_path: Optional[str] = None
                video_title: str = q_label
                last_err: str = ""
                attempt = 0
                moved_to_end = False

                while not (self.is_cancelled or self.app.is_cancelled or card.is_paused or card.refresh_requested):
                    attempt += 1
                    dl_error_box = {"msg": ""}

                    def on_dl_progress(d, card=card, ql=q_label, att=attempt):
                        pct = d.get("percent", 0.0)
                        st = d.get("status", "")
                        if st == "downloading":
                            eta = str(d.get("eta", "") or "").strip()
                            detail = f" ({eta})" if ("MB" in eta and "/" in eta) else ""
                            txt = f"⬇️ Downloading {pct:.0f}%{detail}" + (f" (Try {att})" if att > 1 else "")
                            self.after(0, lambda c=card, t=txt: c.set_status(t, "#38bdf8", "#0284c7"))
                            self.after(0, lambda s=f"[{ql}] {d.get('message') or txt}": self._set_global_status(s, "#38bdf8"))
                        elif st in ("processing", "merging"):
                            self.after(0, lambda c=card: c.set_status("⚡ Merging...", "#f59e0b", "#d97706"))

                    def on_dl_error(err_msg):
                        dl_error_box["msg"] = err_msg

                    self.after(0, lambda c=card, att=attempt: c.set_status(
                        f"⬇️ Starting download..." if att == 1 else f"🔄 Retrying (Attempt {att}/10)...",
                        "#38bdf8", "#0284c7"
                    ))
                    self.after(0, lambda ql=q_label, cv=completed_videos, tv=total_videos: self._set_global_status(
                        f"Video {cv + 1}/{tv} ({ql}): Downloading from YouTube...", "#38bdf8"
                    ))

                    downloader = YouTubeDownloader(
                        output_dir=DOWNLOADS_DIR,
                        progress_callback=on_dl_progress,
                        error_callback=on_dl_error,
                        auto_cleanup_days=getattr(self.app, "yt_auto_delete_days", DEFAULT_EXPIRY_DAYS),
                    )
                    self.active_downloader = downloader
                    video_path = downloader.download(url, quality=quality, extract_captions=auto_cap)
                    self.active_downloader = None

                    if self.is_cancelled or self.app.is_cancelled or card.is_paused or card.refresh_requested:
                        break

                    if video_path and os.path.exists(video_path):
                        video_title = downloader.video_title or Path(video_path).stem
                        caption_path = downloader.caption_filepath
                        thumb_path = downloader.thumbnail_filepath
                        break

                    last_err = dl_error_box["msg"] or "Download failed"
                    # Check if retryable network error (or transient error)
                    if is_network_error(last_err):
                        if attempt >= 10:
                            if not job["requeued"]:
                                job["requeued"] = True
                                jobs.append(job)
                                moved_to_end = True
                                self.after(0, lambda c=card: c.set_status(
                                    "🔁 Moved to end of queue (10+ network retries)",
                                    "#f59e0b", "#b45309"
                                ))
                                self.after(0, lambda ql=q_label: self._set_global_status(
                                    f"[{ql}] Network failed >10 times. Moved to end of queue; continuing...", "#f59e0b"
                                ))
                            break

                        # Wait 30 seconds before retrying & resuming
                        for sec in range(30, 0, -1):
                            if self.is_cancelled or self.app.is_cancelled or card.is_paused or card.refresh_requested:
                                break
                            self.after(0, lambda c=card, s=sec, att=attempt: c.set_status(
                                f"⏳ Network lost — retrying in {s}s ({att}/10)",
                                "#f59e0b", "#b45309"
                            ))
                            self.after(0, lambda ql=q_label, s=sec, att=attempt: self._set_global_status(
                                f"[{ql}] Network issue — waiting for internet, retrying in {s}s (Attempt {att}/10)...",
                                "#f59e0b"
                            ))
                            time.sleep(1)
                        continue
                    else:
                        # Non-network error (e.g. private video, bot check, invalid URL)
                        break

                if self.is_cancelled or self.app.is_cancelled:
                    break

                if card.refresh_requested:
                    card.refresh_requested = False
                    jobs.appendleft(job)
                    self.current_card = None
                    continue

                if card.is_paused:
                    self.after(0, lambda c=card: c.set_status("⏸️ Paused (Download)", "#f59e0b", "#b45309"))
                    paused_jobs.append(job)
                    self.current_card = None
                    continue

                if moved_to_end:
                    self.current_card = None
                    continue

                if not video_path or not os.path.exists(video_path):
                    failed_videos += 1
                    short_err = (last_err or "Download failed").splitlines()[0][:55]
                    self.after(0, lambda c=card, se=short_err: c.set_status(f"❌ Failed: {se}", "#ef4444", "#991b1b"))
                    self.current_card = None
                    continue

                # ---------------------------------------------------------
                # STEP 2: Probe video & resolve subtitles
                # ---------------------------------------------------------
                self.after(0, lambda c=card: c.set_status("🔍 Analyzing & loading subtitles...", "#a78bfa", "#7c3aed"))
                v_info = probe_video(video_path)
                in_w = v_info.get("width", 1920)
                in_h = v_info.get("height", 1080)
                in_aspect = (in_w / in_h) if in_h else (16.0 / 9.0)

                srt_for_video: Optional[str] = None
                if auto_cap:
                    matched_srt = caption_path if (caption_path and os.path.exists(caption_path)) else find_matching_subtitles(video_path)
                    if matched_srt and os.path.exists(matched_srt):
                        srt_for_video = matched_srt
                    else:
                        auto_srt = str(Path(video_path).with_suffix(".srt"))
                        self.after(0, lambda c=card: c.set_status("🎙️ Whisper AI captions...", "#38bdf8", "#0284c7"))
                        if generate_speech_timed_srt(video_path, auto_srt) and os.path.exists(auto_srt):
                            srt_for_video = auto_srt
                            caption_path = auto_srt

                use_srt = bool(
                    hasattr(self.app, "sub_switch_var")
                    and self.app.sub_switch_var.get()
                    and srt_for_video
                    and os.path.exists(srt_for_video)
                )

                # Compute Shorts & Videos crop filters for this video's dimensions
                shorts_crop_filter, _, _, _, _ = compute_crop_filter(
                    in_w=in_w, in_h=in_h,
                    ratio=s_cfg["ratio_val"], pos_x=s_cfg["pos_x"], pos_y=s_cfg["pos_y"],
                    scale=s_cfg["scale"], pad_top=s_cfg["pad_top"], pad_bottom=s_cfg["pad_bottom"],
                    pad_mode=s_cfg.get("pad_mode", "move_out"),
                )
                v_ratio = v_cfg["ratio_val"]
                if (v_ratio in ["16:9", "original"]) and abs(in_aspect - (16.0 / 9.0)) < 0.02 and v_cfg["scale"] == 1.0 and v_cfg["pad_top"] == 0.0 and v_cfg["pad_bottom"] == 0.0 and v_cfg["pos_x"] == 0.5 and v_cfg["pos_y"] == 0.5:
                    videos_crop_filter = None
                else:
                    videos_crop_filter, _, _, _, _ = compute_crop_filter(
                        in_w=in_w, in_h=in_h,
                        ratio=v_ratio, pos_x=v_cfg["pos_x"], pos_y=v_cfg["pos_y"],
                        scale=v_cfg["scale"], pad_top=v_cfg["pad_top"], pad_bottom=v_cfg["pad_bottom"],
                        pad_mode=v_cfg.get("pad_mode", "move_out"),
                    )

                # Output folder
                base_out = Path(base_out_dir) if base_out_dir else (BASE_DIR / "approved_clips")
                if subfolder_mode:
                    out_dir = base_out / sanitize_filename(video_title)
                else:
                    out_dir = base_out
                out_dir.mkdir(parents=True, exist_ok=True)
                thumb_dir = out_dir / "thumbnails"
                thumb_dir.mkdir(parents=True, exist_ok=True)

                # ---------------------------------------------------------
                # STEP 3: Clip all timestamps for this video
                # ---------------------------------------------------------
                total_clips = len(entries)
                for idx, entry in enumerate(entries, 1):
                    if self.is_cancelled or self.app.is_cancelled or card.refresh_requested:
                        break

                    if card.is_paused:
                        self.after(0, lambda c=card, i=idx, tc=total_clips: c.set_status(
                            f"⏸️ Paused (at clip {i}/{tc})", "#f59e0b", "#b45309"
                        ))
                        self.after(0, lambda ql=q_label, i=idx, tc=total_clips: self._set_global_status(
                            f"[{ql}] Paused at clip {i}/{tc} — Click ▶ to resume", "#f59e0b"
                        ))
                        while card.is_paused and not (self.is_cancelled or self.app.is_cancelled or card.refresh_requested):
                            time.sleep(0.25)

                    if self.is_cancelled or self.app.is_cancelled or card.refresh_requested:
                        break

                    clean_t = entry["clean_title"]
                    out_vid = out_dir / f"{clean_t}.mp4"
                    out_thumb = thumb_dir / f"{clean_t}.png"

                    overall_prog = (completed_videos + (idx - 1) / max(1, total_clips)) / max(1, total_videos)
                    self.after(0, lambda p=overall_prog: self.queue_progress_bar.set(p))

                    if skip_done and out_vid.exists() and out_vid.stat().st_size > 100000:
                        self.after(0, lambda c=card, i=idx, tc=total_clips: c.set_status(
                            f"⏩ Skipped {i}/{tc}", "#4ade80", "#166534"
                        ))
                        if not out_thumb.exists():
                            try:
                                extract_thumbnail(str(out_vid), str(out_thumb))
                            except Exception:
                                pass
                        continue

                    dur = entry["duration"]
                    clip_type = entry.get("clip_type")
                    if clip_type == "long":
                        is_long = True
                    elif clip_type == "short":
                        is_long = False
                    else:
                        is_long = dur > 180.0
                    if is_long:
                        chosen_crop = videos_crop_filter
                        clip_fade = v_cfg["bottom_fade"]
                        clip_fade_h = v_cfg.get("fade_height", 0.40)
                        clip_fade_o = v_cfg.get("fade_opacity", 0.95)
                        clip_fade_i = v_cfg.get("fade_intensity", 1.3)
                        clip_fade_y = v_cfg.get("fade_pos_y", 0.0)
                    else:
                        chosen_crop = shorts_crop_filter
                        clip_fade = s_cfg["bottom_fade"]
                        clip_fade_h = s_cfg.get("fade_height", 0.40)
                        clip_fade_o = s_cfg.get("fade_opacity", 0.95)
                        clip_fade_i = s_cfg.get("fade_intensity", 1.3)
                        clip_fade_y = s_cfg.get("fade_pos_y", 0.0)

                    self.after(0, lambda c=card, i=idx, tc=total_clips, t=entry["title"]: c.set_status(
                        f"🎬 Clipping {i}/{tc}: {t[:24]}", "#818cf8", "#4f46e5"
                    ))
                    self.after(0, lambda ql=q_label, i=idx, tc=total_clips, cv=completed_videos, tv=total_videos, t=entry["title"]: self._set_global_status(
                        f"Video {cv + 1}/{tv} ({ql}) — Clip {i}/{tc}: {t}", "#818cf8"
                    ))

                    def check_cancel():
                        return self.is_cancelled or self.app.is_cancelled or card.refresh_requested

                    def set_proc(p):
                        self.app.current_proc = p

                    run_pipeline(
                        video_path=video_path,
                        output_path=str(out_vid),
                        crop_filter=chosen_crop,
                        srt_path=srt_for_video if use_srt else None,
                        music_path=music if use_music else None,
                        music_volume=self.app.current_vol,
                        start_sec=entry["start_sec"],
                        duration_sec=dur,
                        use_hw_accel=True,
                        caption_style=cap_style,
                        font_name=font_nm,
                        font_size=font_sz,
                        caption_border=cap_border,
                        bottom_fade=clip_fade,
                        fade_height=clip_fade_h,
                        fade_opacity=clip_fade_o,
                        fade_intensity=clip_fade_i,
                        fade_pos_y=clip_fade_y,
                        sub_margin_v=(sub_video_px if is_long else sub_shorts_px),
                        cancel_check=check_cancel,
                        proc_callback=set_proc,
                        audio_path=audio if use_audio else None,
                        sub_pos_y=None,
                        noise_removal=use_noise,
                        noise_intensity=noise_int,
                        video_volume=getattr(self.app, "current_video_vol", 1.0),
                        video_speed=getattr(self.app, "current_video_speed", 1.0),
                        caption_overflow=cap_overflow,
                        **self.app._get_top_title_kwargs(override_text=entry.get("top_text"), is_long=is_long, require_explicit=True),
                    )

                    if self.is_cancelled or self.app.is_cancelled:
                        break

                    try:
                        extract_thumbnail(str(out_vid), str(out_thumb), offset_sec=min(5.0, max(0.5, dur / 2.0)))
                    except Exception:
                        pass

                if self.is_cancelled or self.app.is_cancelled:
                    break

                if card.refresh_requested:
                    card.refresh_requested = False
                    jobs.appendleft(job)
                    self.current_card = None
                    continue

                # ---------------------------------------------------------
                # STEP 4: Auto-delete downloaded source video & related files
                # ---------------------------------------------------------
                deleted_cnt = cleanup_downloaded_video_assets(
                    video_path=video_path,
                    caption_path=caption_path,
                    thumb_path=thumb_path,
                )
                completed_videos += 1
                card.is_completed = True
                self.current_card = None
                self.after(0, lambda p=completed_videos / max(1, total_videos): self.queue_progress_bar.set(p))
                self.after(0, lambda c=card, tc=total_clips, dc=deleted_cnt: c.set_status(
                    f"✅ Done ({tc} clips, {dc} temp file{'s' if dc != 1 else ''} deleted)",
                    "#4ade80", "#166534"
                ))

            self.current_card = None
            self._dynamic_jobs = None
            self.app.current_proc = None
            if self.is_cancelled or self.app.is_cancelled:
                self.after(0, self._on_queue_cancelled)
            else:
                self.after(0, lambda cv=completed_videos, fv=failed_videos: self._on_queue_finished(cv, fv))

        except Exception as e:
            if not (self.is_cancelled or self.app.is_cancelled):
                err = str(e)
                self.after(0, lambda msg=err: self._on_queue_error(msg))

    def refresh_speed_banner(self):
        spd = float(getattr(self.app, "current_video_speed", 1.0))
        if abs(spd - 1.0) < 0.005:
            tag = "Normal"
            fg, border, txt_col = "#1e293b", "#334155", "#cbd5e1"
        elif spd < 1.0:
            tag = "Slow-Mo"
            fg, border, txt_col = "#1e1b4b", "#6366f1", "#c7d2fe"
        elif spd >= 2.0:
            tag = "High Speed"
            fg, border, txt_col = "#3b1d1d", "#f59e0b", "#fde68a"
        else:
            tag = "Fast"
            fg, border, txt_col = "#064e3b", "#10b981", "#a7f3d0"
        self.speed_notify_frame.configure(fg_color=fg, border_color=border)
        self.speed_notify_label.configure(
            text=f"⚡ Main Video Speed: {spd:.2f}x ({tag}) — applies to all queued clips",
            text_color=txt_col,
        )

    def _notify_speed_in_app(self):
        spd = float(getattr(self.app, "current_video_speed", 1.0))
        tag = "Normal" if abs(spd - 1.0) < 0.005 else ("Slow-Mo" if spd < 1.0 else ("High Speed" if spd >= 2.0 else "Fast"))
        msg = f"🔔 Queued! Main Video Speed is {spd:.2f}x ({tag}) — applying to all clips."
        self.speed_notify_frame.configure(fg_color="#1d4ed8", border_color="#60a5fa")
        self.speed_notify_label.configure(text=msg, text_color="#ffffff")
        if hasattr(self.app, "status_label"):
            self.app.status_label.configure(text=msg)

    def _set_global_status(self, text: str, color: str = "#94a3b8"):
        self.queue_status_label.configure(text=text, text_color=color)

    def _unlock_ui(self):
        self.is_running = False
        self.app.is_rendering = False
        self.active_downloader = None
        self.current_card = None
        self._dynamic_jobs = None
        self.btn_start_queue.configure(state="normal", text="🚀 Start Queue")
        if hasattr(self, "btn_run_pipeline"):
            self.btn_run_pipeline.configure(state="normal", text="⚡ Run Whole Pipeline")
        self.btn_add_item.configure(state="normal")
        self.btn_check_all.configure(state="normal")
        self.btn_clear_all.configure(state="normal")
        for c in self.cards:
            c.set_locked(False)

    def _on_queue_cancelled(self):
        self._unlock_ui()
        self.queue_progress_bar.set(0.0)
        self.queue_status_label.configure(text="⏹️ Queue stopped. Ready to resume.", text_color="#f87171")

    def _on_queue_finished(self, completed: int, failed: int):
        run_pipe = getattr(self, "_run_pipeline_after", False)
        inst_sched = getattr(self, "_install_schedule_after", False)
        self._run_pipeline_after = False
        self._install_schedule_after = False
        self._unlock_ui()
        self.queue_progress_bar.set(1.0)
        out_dir = getattr(self, "_current_export_dir", None) or get_clips_output_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        summary = f"🎉 Queue Complete! {completed} video(s) clipped & cleaned up."
        if failed > 0:
            summary += f" ({failed} failed)"
        self.queue_status_label.configure(text=summary, text_color="#4ade80")
        subprocess.run(["open", str(out_dir)], check=False)

        if run_pipe and completed > 0 and self.active_channel_id:
            self._run_channel_uploaders_async(self.active_channel_id, inst_sched, summary)
            return
        if run_pipe and completed > 0 and not self.active_channel_id:
            messagebox.showinfo(
                "Queue Complete",
                summary + f"\n\nClips saved to {out_dir}.\nSelect a Channel Queue to auto-publish to YouTube/Instagram.",
            )
            return
        messagebox.showinfo("YouTube Queue Complete", summary + f"\n\nOpened {out_dir.name} folder in Finder.")

    def _run_channel_uploaders_async(self, channel_id: str, install_schedule: bool, clip_summary: str):
        """Run mapped YouTube/Instagram uploaders via pipeline_runner.py --upload-only after clipping."""
        runner_script = BASE_DIR.parent / "costome thumbnial" / "yt-studio-bot" / "pipeline_runner.py"
        if not runner_script.exists():
            messagebox.showinfo("YouTube Queue Complete", clip_summary + "\n\n(pipeline_runner.py not found for upload.)")
            return

        self.queue_status_label.configure(
            text=f"📤 Publishing clips for '{self.active_channel_name or channel_id}'...",
            text_color="#38bdf8",
        )
        if hasattr(self, "btn_run_pipeline"):
            self.btn_run_pipeline.configure(state="disabled", text="📤 Publishing...")

        def _worker():
            bot_venv_py = runner_script.parent / ".venv" / "bin" / "python3"
            py_bin = str(bot_venv_py) if bot_venv_py.exists() else "python3"
            cmd = [py_bin, str(runner_script), "--profile", channel_id, "--upload-only"]
            if install_schedule:
                cmd.append("--install-schedule")
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(runner_script.parent),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                assert proc.stdout is not None
                last_line = ""
                for line in proc.stdout:
                    clean = line.strip()
                    if clean:
                        last_line = clean
                        self.after(0, lambda m=clean[:75]: self.queue_status_label.configure(text=f"📤 {m}", text_color="#38bdf8"))
                rc = proc.wait()
                self.after(0, lambda: self._on_uploaders_finished(rc, clip_summary, last_line))
            except Exception as exc:
                self.after(0, lambda: self._on_uploaders_finished(1, clip_summary, str(exc)))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_uploaders_finished(self, rc: int, clip_summary: str, last_line: str):
        if hasattr(self, "btn_run_pipeline"):
            self.btn_run_pipeline.configure(state="normal", text="⚡ Run Whole Pipeline")
        if rc == 0:
            self.queue_status_label.configure(text="✅ Full Pipeline Complete (Clipped & Published)!", text_color="#4ade80")
            messagebox.showinfo("Full Pipeline Complete", f"{clip_summary}\n\n✅ Channel uploaders finished!")
        else:
            self.queue_status_label.configure(text=f"⚠️ Upload finished with warnings: {last_line[:60]}", text_color="#f59e0b")
            messagebox.showwarning("Pipeline Upload Warning", f"{clip_summary}\n\nUploader exited with code {rc}:\n{last_line}")

    def _on_queue_error(self, err: str):
        self._unlock_ui()
        self.queue_progress_bar.set(0.0)
        self.queue_status_label.configure(text=f"❌ Queue Error: {err[:70]}", text_color="#ef4444")
        messagebox.showerror("Queue Error", err)
