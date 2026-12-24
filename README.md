# Studio Video Clipper & Hardware Cropper (Offline Mac Desktop App)

## clone repo, double click on launch clipper.command 
### i will try to make a video explaening it 

A 100% offline, native macOS desktop application for selecting local videos, visual aspect-ratio cropping (9:16 Shorts/Reels, 1:1, 4:5), subtitle burning, background music ducking, and 1-minute previews—powered by Apple Silicon Media Engine (`h264_videotoolbox`) hardware acceleration.

---

## 🖥️ How to Launch the Offline Desktop App

### Option A: Double-Click from Desktop (Easiest)
- **Launch App Window:** Double-click **`Launch_Clipper.command`** on your Desktop.
- **1-Click Folder Auto-Run:** Double-click **`1_CLICK_RUN_FOLDER.command`** on your Desktop, select your project folder, and it automatically clips all segments!

### Option B: From Terminal
```bash
cd /Users/hariomsingh/Desktop/mycliper
source .venv/bin/activate
python3 studio_app.py
```

---

## 📖 How to Use This Clipper (Step-by-Step)

### Workflow 1: Clip from YouTube (Single Video or Multi-Video Queue)
1. **Sign in to YouTube (if prompted or for reliable downloads):**
   - Click **`🔑 Login to YouTube`** in the YouTube section, sign in with your Google account in the dedicated browser window, and let it save `cookies.txt` automatically.
2. **Add YouTube URL(s) & Timestamps:**
   - Paste one or more YouTube links in the **YouTube Queue** (or single YouTube downloader).
   - Enter your timestamp ranges (e.g. `01:10 - 02:05 Clip Title | TOP: Hook text here`).
   - Optional: append category emojis (`🧘`, `🛡️`, `💡`) to organize clips or `| TOP: ...` to override the Top Title per Short.
3. **Adjust Framing, Titles & Captions:**
   - Use the live preview on the right to pan/zoom and check how Shorts (`9:16`) and Long Videos (`16:9`) look.
   - Toggle **Top Title Overlay** (`2B`) and **Subtitles** (`3`) as needed (auto-generated via Whisper if no `.srt` is provided).
4. **Run the Queue:**
   - Start the queue — the app downloads each video, extracts/generates subtitles, crops, burns titles & captions, mixes background music, and saves all finished clips automatically.

### Workflow 2: 1-Click Folder Auto-Run (Local Files)
1. Put your source video (`.mp4` / `.mov` / `.mkv`), optional subtitles (`.srt` / `.ass` / `.lrc` / `.vtt`), and timestamps `.txt` file inside one folder.
2. Either double-click **`1_CLICK_RUN_FOLDER.command`** or click **`📂 Choose Folder & Auto-Run Everything`** inside the app.
3. Select the folder — all segments are auto-detected, clipped, and exported in one pass.

### Workflow 3: Manual Single-Video Editing & Live Preview
1. **Load Media:** Choose your local video, subtitle file, and optional background music (`.mp3` / `.wav`).
2. **Frame & Crop:** Select an aspect ratio (`9:16`, `1:1`, `4:5`, or `16:9`), drag directly on the live preview to pan, scroll to zoom, and set top/bottom letterbox padding + bottom black fade.
3. **Style Overlays:** Configure **Top Title Overlay** (hook text, font, border, box width, Y position) and **Subtitles** (color, size, separate Shorts/Video vertical margins).
4. **Preview First:** Click **`🎬 1-Min Single Preview`** or **`🎞️ 3-Segment Test Preview`** to verify the exact output in QuickTime Player.
5. **Export:** Click **`⚡ Run Whole Video in Background`** (or **`📋 Copy Command`** to run `process_full.py` in Terminal).

---

## 🎨 What You Can Do in the App

1. **⚡ 1-Click Folder Auto-Run:**
   - Click **`📂 Choose Folder & Auto-Run Everything`** at the top of the app.
   - Select any folder that contains your video, subtitles/lyrics, and timestamps.
   - Everything is auto-detected and clipped in one single action!

2. **📁 Select Local Files Directly with Native Finder Dialogs:**
   - **Video:** Click `📁 Choose File` to browse any `.mp4`, `.mov`, `.mkv` on your Mac.
   - **Subtitles & Lyrics:** Click `📁 Choose File` to browse any `.srt`, `.ass`, `.lrc`, or `.vtt` file on your Mac.
   - **Background Music:** Click `📁 Choose Music` to browse your `.mp3` or `.wav`.

2. **📐 Interactive Aspect Ratio, Scale (Zoom In/Out), & Frame Padding (Shift Clip Up):**
   - Choose **9:16 (Shorts/Reels)**, **1:1 (Square)**, **4:5 (Portrait)**, or **16:9 (Original)**.
   - **Scale / Zoom Slider:** Scale up (>1.0x) to zoom in on speaker faces, or scale down (<1.0x) to fit widescreen video. Includes quick `Reset 1.0x` button.
   - **Horizontal (X) & Vertical (Y) Framing Sliders:** Position the crop box freely in both axes with nudge `-` / `+` buttons and quick `Center` buttons.
   - **🎬 Frame Padding (Top & Bottom Letterbox / Shift Upward):**
     - **Quick Presets:** `🎬 Shift Up (8% / 14%)` (instantly matches modern viral Reels with top 8% and bottom 14% letterbox, shifting the clip upward), `↕️ Centered (10% / 10%)`, and `Full (0%)`.
     - **Top & Bottom Padding Sliders:** Fine-tune top padding (0% - 30%) and bottom padding (0% - 40%) with `-` / `+` nudge buttons.
   - **📱 Dual-Mode Live Preview:**
     - Toggle between **`📱 Final Reel View (9:16)`** (shows the exact phone-framed Reel with padding, video, bottom fade, and caption preview) and **`📐 16:9 Source Cutout`** (shows raw footage with crop cutout box).
     - **Interactive 2D Drag & Zoom:** Drag directly on the preview to pan the video (X & Y), and scroll mouse wheel to Zoom in/out.
   - **🖤 Bottom Black Fade (Caption Contrast):** Toggleable cinematic bottom shadow/gradient (38% height, smooth ease curve) positioned below subtitles that seamlessly dissolves into the bottom black letterbox with zero seam!

3. **💬 Subtitles & Captions / Lyrics Styling:**
   - Choose subtitle text color: White with Black Border or Yellow with Black Border.
   - Choose font size: Compact (18pt), Medium (22pt), Large (26pt), Extra Large (30pt).
   - **Caption Placement:** Choose `Caption: On Video Fade (Above Padding)` (recommended modern Reel look) or `Caption: Inside Black Bottom Bar`.

4. **🎵 Background Music Ducking Slider:**
   - Adjust volume between 0% and 50% (default 12%).
   - Speech dialogue remains 100% crisp and clear using `amix` with `normalize=0`.

5. **🎬 1-Minute & 3-Segment Combined Test Previews:**
   - **🎬 1-Min Single Preview:** Click to render 1 minute starting from your offset.
   - **🎞️ 3-Segment Test Preview (0%, 45%, 75% Combined):** Automatically extracts 1 minute from the **start (0%)**, 1 minute from the **middle (45%)**, and 1 minute from the **end (75%)**, combines all 3 into a single 3-minute video with your exact crop, padding, subtitles, and music, and opens in QuickTime Player!

6. **🚀 Run on Whole Video (Even 10+ Hours Long) Without UI:**
   - The app automatically generates the exact terminal command.
   - Click **"📋 Copy Command"** to paste into your terminal, or click **"⚡ Run Whole Video in Background"** to encode directly with live speed reporting.

---

## 🔑 YouTube Login & Anti-Bot Cookies

When downloading YouTube videos or running the **YouTube Queue**, YouTube may occasionally prompt for bot verification. The app includes built-in authentication support:

1. **Direct In-App Login (`🔑 Login to YouTube`):**
   - Click **`🔑 Login to YouTube`** in the YouTube section of the app.
   - A dedicated, isolated Chromium browser window (stored in `.yt_chrome_profile/`, separate from your personal browser) opens directly to YouTube Sign-In.
   - Sign in with your Google/YouTube account. Once signed in, the app automatically extracts decrypted session cookies via Chrome DevTools Protocol (CDP) and saves them to `cookies.txt` (gitignored).
2. **Manual Fallback (`🍪 Import cookies.txt`):**
   - You can also export `cookies.txt` using a browser extension (e.g., *Get cookies.txt LOCALLY*) and click **`🍪 Import cookies.txt`** to load it into the project folder.

---

## 📝 Recent Updates (Dec 24, 2026)

### ☁️ GitHub Actions Fast-Internet Download & Auto-Unzip Route (`c2caa3f` → `dbbb9eb`)
- **Zero UI changes:** `studio_app.py` stays completely unchanged. Every YouTube download across `mycliper` (`download()`, `download_audio()`, and `download_subtitles()` in `yt_downloader.py`) transparently routes through GitHub Actions (`.github/workflows/cloud_download.yml`) when `use_cloud_backend: true` is set in the gitignored `.github_cloud_config.json`.
- **Flow:** Local `mycliper` / `yt_queue.py` / `headless_queue.py` / `download_videos.py` / AutoHub Bot → auto-syncs `cookies.txt` to GitHub secret `YT_COOKIES_TXT` (via `PyNaCl` + SHA-256 change check) → runs `cloud_download.yml` on GitHub's fast internet → downloads `mycliper-download` ZIP → **auto-unzips** straight into `downloaded_videos/` (or `downloaded_videos/audio/`) and continues normally.
- **Full cloud clipping option:** `.github/workflows/cloud_clipper.yml` + `cloud_runner.py` + `Run Cloud Clipper (Fast GitHub).command` run the whole clipping pipeline on GitHub and auto-unzip finished clips into your output folder.
- **Commit range (`BulkClipper`):** `c2caa3f` (pre-cloud baseline) → `d98d670` (initial workflows, `cloud_runner.py`, auto cookie sync, video hook) → `dbbb9eb` (SSL `certifi` fix + `audio` & `subtitles` cloud modes).
- **Local fallback:** Automatically falls back to normal local `yt-dlp` if disabled, offline, or inside `GITHUB_ACTIONS=true` (no loops).

### Previous Updates (Nov 30, 2026)

- **🔑 Direct YouTube Login (`yt_downloader.py`, `studio_app.py`):** Added `🔑 Login to YouTube` using an isolated browser profile (`.yt_chrome_profile/`) and CDP cookie extraction (`Storage.getCookies`) to save `cookies.txt` seamlessly without touching your main browser.
- **🏷️ Top Title Overlay (`2B. Top Title Overlay`):** Burn customizable hook titles onto Shorts with style presets, fonts (default `Kohinoor Devanagari`), border/size controls, alignment, box width (bottom-anchored upward wrapping), and per-clip `| TOP:` batch overrides.
- **💬 Separate Subtitle Vertical Positioning:** Independent pixel vertical margin controls for Shorts (`43px` default) and Long Videos (`25px` default) across live preview, folder batching, and YouTube queue.
- **📋 Queue & Timestamp Improvements (`sub_utils.py`, `yt_queue.py`, `run_folder.py`):** Added `clip_type` routing (`short` / `long`), `HH:MM:SS` normalization, and trailing category emoji extraction (`🧘`, `🛡️`, `💡`) in timestamp entries.
- **⏸️🔄 Per-Item Queue Pause/Refresh & App Restart (`yt_queue.py`, `studio_app.py`):** Added per-card **`⏸` Pause/Resume** and **`🔄` Refresh/Re-run** buttons in the YouTube Queue, smarter queue scroll behavior (scrolls the main list unless a timestamps box is focused), and a top-right **`🔄 Restart`** button to save state, stop active tasks, and cleanly relaunch the app.

---

## 💻 Standalone Headless Command Reference

### Generate 3-Segment (0%, 45%, 75%) Combined Test Preview:
```bash
python3 process_full.py \
  -v "/path/to/video.mp4" \
  -o "preview_3segment_combined.mp4" \
  -r 9:16 \
  --multi-preview
```

### Full-Length Processing:
```bash
python3 process_full.py \
  -v "/path/to/video.mp4" \
  -o "output_916.mp4" \
  -r 9:16 \
  --scale 1.00 \
  --pos-x 0.5 \
  --pos-y 0.5 \
  --pad-top 8.0 \
  --pad-bottom 14.0 \
  --bottom-fade \
  -s "/path/to/master.srt" \
  --font-size 22 \
  -m "/path/to/music.mp3" \
  --volume 0.12
```
