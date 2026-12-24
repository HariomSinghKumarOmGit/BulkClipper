#!/usr/bin/env python3
"""
cloud_runner.py - One-Click GitHub Actions Cloud Clipper + Auto-Download & Unzip

Triggers `.github/workflows/cloud_clipper.yml` on GitHub's fast internet,
monitors the run, automatically downloads the `mycliper-clips` ZIP artifact,
and extracts the clips straight into MyCliper's output folder so your local
clipper works as usual without touching or breaking the local pipeline.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import io
import json
import os
import shutil
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / ".github_cloud_config.json"
DEFAULT_REPO = "HariomSinghKumarOmGit/BulkClipper"
DEFAULT_WORKFLOW = "cloud_clipper.yml"
DEFAULT_REF = "main"
ARTIFACT_NAME = "mycliper-clips"


def load_cloud_config() -> Dict[str, Any]:
    if CONFIG_FILE.exists():
        try:
            with CONFIG_FILE.open("r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "repo": DEFAULT_REPO,
        "workflow": DEFAULT_WORKFLOW,
        "ref": DEFAULT_REF,
        "github_token": "",
        "output_dir": "",
    }


def save_cloud_config(cfg: Dict[str, Any]) -> None:
    tmp = CONFIG_FILE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG_FILE)


def resolve_local_output_dir(cfg: Dict[str, Any], override: Optional[str] = None) -> Path:
    if override:
        p = Path(override).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        return p

    if cfg.get("output_dir"):
        p = Path(cfg["output_dir"]).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        return p

    # Match MyCliper's configured output folder (queue_state.json -> clipper_config.json -> approved_clips)
    queue_state = BASE_DIR / "queue_state.json"
    if queue_state.exists():
        try:
            with queue_state.open("r", encoding="utf-8") as f:
                st = json.load(f)
            out = str(st.get("output_folder", "") or "").strip()
            if out:
                p = Path(out).expanduser()
                p.mkdir(parents=True, exist_ok=True)
                return p
        except Exception:
            pass

    clipper_cfg = BASE_DIR / "clipper_config.json"
    if clipper_cfg.exists():
        try:
            with clipper_cfg.open("r", encoding="utf-8") as f:
                cc = json.load(f)
            out = str(cc.get("storage", {}).get("clips_output_dir", "") or "").strip()
            if out:
                p = Path(out).expanduser()
                p.mkdir(parents=True, exist_ok=True)
                return p
        except Exception:
            pass

    p = BASE_DIR / "approved_clips"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _gh_request(
    url: str,
    token: str,
    method: str = "GET",
    body: Optional[Dict[str, Any]] = None,
    follow_redirect_no_auth: bool = False,
) -> bytes:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "MyCliper-CloudRunner/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    data = json.dumps(body).encode("utf-8") if body is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"

    if follow_redirect_no_auth:
        dl_url = _resolve_redirect_url(url, token)
        with urllib.request.urlopen(dl_url, timeout=60, context=_ssl_context()) as dl_resp:
            return dl_resp.read()

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=60, context=_ssl_context()) as resp:
        return resp.read()


def _resolve_redirect_url(url: str, token: str) -> str:
    """Resolve GitHub's 302 artifact download redirect and close the API socket immediately."""
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "MyCliper-CloudRunner/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            return None

    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=_ssl_context()),
        _NoRedirect,
    )
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with opener.open(req, timeout=60) as resp:
            return resp.geturl() or url
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location") if e.code in (301, 302, 303, 307, 308) else None
        try:
            e.close()
        except Exception:
            pass
        if loc:
            return loc
        raise


def _format_eta(seconds: float) -> str:
    if seconds <= 0 or seconds > 86400 * 7:
        return "..."
    secs = int(round(seconds))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m}m"
    if m > 0:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def _format_speed(bps: float) -> str:
    if bps >= 1024 * 1024:
        return f"{bps / (1024 * 1024):.2f} MB/s"
    return f"{bps / 1024:.0f} KB/s"


def _download_artifact_zip_to_disk(
    api_download_url: str,
    token: str,
    dest_zip: Path,
    expected_size: int = 0,
    on_progress: Optional[Callable[[int, int, float, str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    max_retries: int = 8,
    chunk_size: int = 256 * 1024,
) -> bool:
    """
    Stream a GitHub Actions artifact ZIP directly to `dest_zip` on disk with:
    - Low constant RAM usage (never buffers multi-GB ZIPs in memory)
    - HTTP Range resume & fresh redirect URL resolution on transient drops
    - Per-read timeout (60s) instead of a single silent blocking read
    - Responsive cancel_check() and throttled progress callbacks
    Returns True if completed, False if cancelled.
    """
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_zip.with_suffix(dest_zip.suffix + ".part")
    ctx = _ssl_context()
    last_err: Optional[Exception] = None
    downloaded = part_path.stat().st_size if part_path.exists() else 0
    total_size = expected_size
    start_ts = time.monotonic()
    last_report_ts = 0.0
    start_bytes = downloaded
    ema_bps = 0.0
    last_sample_ts = start_ts
    last_sample_bytes = downloaded

    for attempt in range(1, max_retries + 1):
        if cancel_check and cancel_check():
            return False

        try:
            dl_url = _resolve_redirect_url(api_download_url, token)
            req_headers = {"User-Agent": "MyCliper-CloudRunner/1.0"}
            resume_from = downloaded if downloaded > 0 else 0
            if resume_from > 0:
                req_headers["Range"] = f"bytes={resume_from}-"

            req = urllib.request.Request(dl_url, headers=req_headers, method="GET")
            try:
                resp = urllib.request.urlopen(req, timeout=60, context=ctx)
            except urllib.error.HTTPError as e:
                if e.code == 416 and resume_from > 0:
                    # Range not satisfiable: either complete or stale partial file.
                    try:
                        e.close()
                    except Exception:
                        pass
                    if total_size > 0 and resume_from >= total_size:
                        os.replace(part_path, dest_zip)
                        return True
                    downloaded = 0
                    start_bytes = 0
                    part_path.unlink(missing_ok=True)
                    continue
                raise

            with resp:
                status = getattr(resp, "status", resp.getcode())
                if resume_from > 0 and status == 206:
                    mode = "ab"
                    cr = resp.headers.get("Content-Range", "")
                    if "/" in cr:
                        try:
                            total_str = cr.split("/", 1)[1].strip()
                            if total_str.isdigit():
                                total_size = int(total_str)
                        except Exception:
                            pass
                else:
                    # Server returned 200 OK (ignored Range or fresh download)
                    downloaded = 0
                    start_bytes = 0
                    last_sample_bytes = 0
                    last_sample_ts = time.monotonic()
                    mode = "wb"
                    cl = resp.headers.get("Content-Length", "")
                    if cl.isdigit():
                        total_size = int(cl)

                if total_size <= 0 and expected_size > 0:
                    total_size = expected_size

                with part_path.open(mode) as out_f:
                    while True:
                        if cancel_check and cancel_check():
                            return False
                        chunk = resp.read(chunk_size)
                        if not chunk:
                            break
                        out_f.write(chunk)
                        downloaded += len(chunk)

                        now = time.monotonic()
                        if now - last_report_ts >= 0.5:
                            dt = max(now - last_sample_ts, 0.001)
                            inst_bps = max(downloaded - last_sample_bytes, 0) / dt
                            ema_bps = inst_bps if ema_bps <= 0 else (0.35 * inst_bps + 0.65 * ema_bps)
                            last_sample_ts = now
                            last_sample_bytes = downloaded
                            last_report_ts = now
                            if on_progress:
                                eta_s = ((total_size - downloaded) / ema_bps) if (total_size > downloaded and ema_bps > 0) else 0.0
                                on_progress(downloaded, total_size, ema_bps, _format_eta(eta_s))

            if total_size > 0 and downloaded < total_size:
                raise urllib.error.ContentTooShortError(
                    f"Download ended early ({downloaded}/{total_size} bytes)",
                    None,
                )

            if on_progress:
                elapsed = max(time.monotonic() - start_ts, 0.001)
                avg_bps = max(downloaded - start_bytes, 0) / elapsed
                on_progress(downloaded, max(total_size, downloaded), avg_bps or ema_bps, "0s")

            os.replace(part_path, dest_zip)
            return True

        except (urllib.error.URLError, TimeoutError, OSError, io.BlockingIOError) as exc:
            last_err = exc
            # Keep partial bytes on disk so the next attempt resumes with Range
            if part_path.exists():
                downloaded = part_path.stat().st_size
            if attempt >= max_retries:
                break
            wait_s = min(3 * attempt, 15)
            if on_progress:
                dl_mb = downloaded / (1024 * 1024)
                tot_mb = (total_size / (1024 * 1024)) if total_size > 0 else 0.0
                on_progress(
                    downloaded,
                    total_size,
                    0.0,
                    f"retrying in {wait_s}s ({attempt}/{max_retries}, {dl_mb:.1f}/{tot_mb:.1f} MB)",
                )
            for _ in range(wait_s * 2):
                if cancel_check and cancel_check():
                    return False
                time.sleep(0.5)

    if last_err is not None:
        raise RuntimeError(f"Artifact download failed after {max_retries} attempts: {last_err}") from last_err
    raise RuntimeError(f"Artifact download failed after {max_retries} attempts.")


def _extract_zip_from_disk(
    zip_path: Path,
    dest_dir: Path,
    skip_names: Optional[Set[str]] = None,
    on_meta: Optional[Callable[[Dict[str, Any]], None]] = None,
    verbose: bool = False,
) -> int:
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted = 0
    skip_names = skip_names or set()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            if member.is_dir():
                continue
            rel = Path(member.filename)
            if rel.is_absolute() or ".." in rel.parts:
                continue
            if rel.name in skip_names:
                if on_meta:
                    with zf.open(member) as src:
                        on_meta(json.loads(src.read().decode("utf-8")))
                continue
            out_path = dest_dir / rel
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member) as src, out_path.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
            extracted += 1
            if verbose:
                print(f"  -> {out_path}")
    return extracted


_RUN_CLAIMS_PATH = Path(tempfile.gettempdir()) / "mycliper_gh_run_claims.json"


def _list_recent_runs(repo: str, workflow: str, token: str, per_page: int = 15) -> list[Dict[str, Any]]:
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/runs?event=workflow_dispatch&per_page={per_page}"
    raw = _gh_request(url, token)
    return json.loads(raw.decode("utf-8")).get("workflow_runs", [])


def _claim_run_id(repo: str, workflow: str, run_id: int) -> bool:
    """Atomically claim a GitHub Actions run_id across concurrent local clipper processes."""
    lock_path = _RUN_CLAIMS_PATH.with_suffix(".lock")
    now = time.time()
    ttl = 7200.0
    key = f"{repo}:{workflow}:{run_id}"
    try:
        with lock_path.open("a+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                claims: Dict[str, float] = {}
                if _RUN_CLAIMS_PATH.exists():
                    try:
                        loaded = json.loads(_RUN_CLAIMS_PATH.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict):
                            claims = {
                                str(k): float(v)
                                for k, v in loaded.items()
                                if isinstance(v, (int, float)) and (now - float(v)) < ttl
                            }
                    except Exception:
                        claims = {}
                if key in claims:
                    return False
                claims[key] = now
                tmp = _RUN_CLAIMS_PATH.with_suffix(".tmp")
                tmp.write_text(json.dumps(claims), encoding="utf-8")
                os.replace(tmp, _RUN_CLAIMS_PATH)
                return True
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    except Exception:
        return True


def trigger_workflow(
    repo: str,
    workflow: str,
    ref: str,
    token: str,
    video_url: str = "",
    timestamps: str = "",
    force: bool = False,
) -> None:
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches"
    payload = {
        "ref": ref,
        "inputs": {
            "video_url": video_url,
            "timestamps": timestamps,
            "force": bool(force),
        },
    }
    _gh_request(url, token, method="POST", body=payload)


def find_latest_run(
    repo: str,
    workflow: str,
    token: str,
    after_ts: float,
    exclude_ids: Optional[Set[int]] = None,
    claim: bool = False,
) -> Optional[Dict[str, Any]]:
    runs = _list_recent_runs(repo, workflow, token, per_page=15)
    excluded = exclude_ids or set()
    # Prefer oldest matching unclaimed run created after dispatch (reduces cross-clipper collisions)
    candidates = []
    for run in runs:
        rid = int(run.get("id", 0) or 0)
        if rid <= 0 or rid in excluded:
            continue
        if after_ts <= 0:
            candidates.append(run)
            continue
        created = str(run.get("created_at", ""))
        try:
            from datetime import datetime
            dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
            if dt.timestamp() >= after_ts - 5:
                candidates.append(run)
        except Exception:
            candidates.append(run)
    if after_ts > 0:
        candidates.sort(key=lambda r: int(r.get("id", 0) or 0))
    for run in candidates:
        rid = int(run["id"])
        if not claim or _claim_run_id(repo, workflow, rid):
            return run
    return None


def get_run(repo: str, run_id: int, token: str) -> Dict[str, Any]:
    url = f"https://api.github.com/repos/{repo}/actions/runs/{run_id}"
    return json.loads(_gh_request(url, token).decode("utf-8"))


def _delete_artifact(repo: str, artifact_id: int, token: str) -> bool:
    """Delete a GitHub Actions artifact after download+unzip to clear cloud storage."""
    if not artifact_id:
        return False
    url = f"https://api.github.com/repos/{repo}/actions/artifacts/{artifact_id}"
    try:
        _gh_request(url, token, method="DELETE")
        print(f"[CloudRunner] Deleted GitHub artifact #{artifact_id} (cloud storage cleared).", flush=True)
        return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return True
        print(f"[CloudRunner] Artifact cleanup warning (HTTP {e.code}) for #{artifact_id}.", flush=True)
        return False
    except Exception as exc:
        print(f"[CloudRunner] Artifact cleanup warning for #{artifact_id}: {exc}", flush=True)
        return False


def _normalize_quality_max_1080(quality: str) -> str:
    q = (quality or "1080p").strip().lower()
    return "720p" if "720" in q else "1080p"


def download_and_extract_artifact(repo: str, run_id: int, token: str, dest_dir: Path) -> int:
    url = f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/artifacts"
    data = json.loads(_gh_request(url, token).decode("utf-8"))
    artifacts = data.get("artifacts", [])
    target = next((a for a in artifacts if a.get("name") == ARTIFACT_NAME and not a.get("expired")), None)
    if not target:
        print(f"[CloudRunner] No '{ARTIFACT_NAME}' artifact found for run #{run_id}.")
        return 0

    dl_url = target["archive_download_url"]
    expected_bytes = int(target.get("size_in_bytes", 0) or 0)
    size_mb = expected_bytes / (1024 * 1024)
    print(f"[CloudRunner] Downloading '{ARTIFACT_NAME}' ({size_mb:.1f} MB)...")

    tmp_zip = dest_dir / f".cloud_clips_{run_id}.zip"
    last_print = 0.0

    def _cli_prog(done: int, total: int, bps: float, eta: str) -> None:
        nonlocal last_print
        now = time.monotonic()
        if done < total and (now - last_print) < 2.0:
            return
        last_print = now
        tot_s = f"{total / (1024 * 1024):.1f} MB" if total > 0 else "?"
        pct_s = f"{(done / total) * 100:.1f}%" if total > 0 else ""
        print(
            f"[CloudRunner]   {pct_s} ({done / (1024 * 1024):.1f} / {tot_s}) "
            f"@ {_format_speed(bps)} | ETA {eta}",
            flush=True,
        )

    try:
        ok = _download_artifact_zip_to_disk(
            dl_url,
            token,
            tmp_zip,
            expected_size=expected_bytes,
            on_progress=_cli_prog,
        )
        if not ok:
            return 0
        extracted = _extract_zip_from_disk(tmp_zip, dest_dir, verbose=True)
    finally:
        tmp_zip.unlink(missing_ok=True)
        tmp_zip.with_suffix(".zip.part").unlink(missing_ok=True)

    print(f"[CloudRunner] Auto-unzipped {extracted} file(s) into: {dest_dir}")
    if extracted > 0 and target.get("id"):
        _delete_artifact(repo, int(target["id"]), token)
    return extracted


def ensure_token(cfg: Dict[str, Any]) -> str:
    token = os.environ.get("GITHUB_TOKEN", "").strip() or str(cfg.get("github_token", "")).strip()
    if token:
        return token

    print("\n[CloudRunner] No GitHub token saved yet.")
    print("To let this script trigger GitHub Actions & auto-download/unzip clips:")
    print("  1. Create a Fine-grained or Classic Personal Access Token with 'actions' read/write + 'repo' scope.")
    print("     https://github.com/settings/tokens")
    print("  2. Paste it below (saved locally in .github_cloud_config.json, which is gitignored).")
    entered = input("\nPaste GitHub Token (or press Enter to open GitHub Actions in browser): ").strip()
    if entered:
        cfg["github_token"] = entered
        save_cloud_config(cfg)
        return entered

    webbrowser.open(f"https://github.com/{cfg['repo']}/actions/workflows/{cfg['workflow']}")
    return ""


def _has_youtube_login_info(cookies_path: Path) -> bool:
    try:
        for line in cookies_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line or line.startswith("#") or "\t" not in line:
                continue
            parts = line.split("\t")
            if len(parts) >= 7 and "youtube.com" in parts[0] and parts[5] == "LOGIN_INFO":
                return True
    except Exception:
        pass
    return False


def sync_cookies_to_github(
    cfg: Optional[Dict[str, Any]] = None,
    force: bool = False,
    secret_name: str = "YT_COOKIES_TXT",
) -> bool:
    """
    Automatically encrypts local `cookies.txt` and updates the GitHub Actions
    repository secret via the official GitHub Secrets API whenever the file changes.
    If `cookies.txt` is missing YouTube `LOGIN_INFO` (e.g. stripped by yt-dlp),
    automatically re-exports full authenticated cookies from `.yt_chrome_profile` first.
    Returns True if synced (or already up-to-date), False if skipped/failed.
    """
    if os.environ.get("GITHUB_ACTIONS"):
        return False

    cookies_path = BASE_DIR / "cookies.txt"
    if (not cookies_path.exists() or cookies_path.stat().st_size == 0 or not _has_youtube_login_info(cookies_path)):
        try:
            from yt_downloader import YT_CHROME_PROFILE_DIR, export_youtube_cookies_from_profile
            if YT_CHROME_PROFILE_DIR.exists():
                ok, cnt, _ = export_youtube_cookies_from_profile(dest_file=cookies_path)
                if ok and cnt > 0:
                    print(f"[CloudRunner] Restored full YouTube cookies ({cnt}) from Chrome profile.", flush=True)
        except Exception as exc:
            print(f"[CloudRunner] Chrome cookie restore warning: {exc}", flush=True)

    if not cookies_path.exists() or cookies_path.stat().st_size == 0:
        return False

    cfg = cfg if cfg is not None else load_cloud_config()
    token = os.environ.get("GITHUB_TOKEN", "").strip() or str(cfg.get("github_token", "")).strip()
    if not token:
        return False

    raw_cookies = cookies_path.read_text(encoding="utf-8", errors="ignore")
    if not raw_cookies.strip():
        return False

    cookies_hash = hashlib.sha256(raw_cookies.encode("utf-8")).hexdigest()
    if not force and cfg.get("last_cookies_hash") == cookies_hash:
        return True

    try:
        from nacl import encoding, public
    except ImportError:
        print(
            "[CloudRunner] PyNaCl is required for auto cookie sync. "
            "Install with: .venv/bin/python3 -m pip install pynacl",
            flush=True,
        )
        return False

    repo = str(cfg.get("repo", DEFAULT_REPO))
    key_url = f"https://api.github.com/repos/{repo}/actions/secrets/public-key"
    try:
        key_data = json.loads(_gh_request(key_url, token).decode("utf-8"))
        pub_key = public.PublicKey(key_data["key"].encode("utf-8"), encoding.Base64Encoder())
        sealed_box = public.SealedBox(pub_key)
        encrypted_b64 = base64.b64encode(sealed_box.encrypt(raw_cookies.encode("utf-8"))).decode("utf-8")

        put_url = f"https://api.github.com/repos/{repo}/actions/secrets/{secret_name}"
        _gh_request(
            put_url,
            token,
            method="PUT",
            body={
                "encrypted_value": encrypted_b64,
                "key_id": key_data["key_id"],
            },
        )
        cfg["last_cookies_hash"] = cookies_hash
        save_cloud_config(cfg)
        print(f"[CloudRunner] Auto-synced updated cookies.txt -> GitHub secret '{secret_name}'.", flush=True)
        return True
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        print(f"[CloudRunner] Cookie sync warning (HTTP {e.code}): {err_body}", flush=True)
        return False
    except Exception as exc:
        print(f"[CloudRunner] Cookie sync warning: {exc}", flush=True)
        return False


def is_cloud_backend_enabled() -> bool:
    if os.environ.get("GITHUB_ACTIONS"):
        return False
    cfg = load_cloud_config()
    token = os.environ.get("GITHUB_TOKEN", "").strip() or str(cfg.get("github_token", "")).strip()
    return bool(cfg.get("use_cloud_backend", False) and token)


def is_strict_cloud_only() -> bool:
    if os.environ.get("GITHUB_ACTIONS"):
        return False
    cfg = load_cloud_config()
    return bool(cfg.get("strict_cloud_only", False))


def download_via_github(
    url: str,
    dest_dir: Path,
    quality: str = "1080p",
    extract_captions: bool = True,
    mode: str = "video",
    sub_lang: str = "en",
    as_txt: bool = False,
    progress_callback: Optional[Any] = None,
    cancel_check: Optional[Any] = None,
) -> Optional[Dict[str, str]]:
    """
    Transparent backend downloader for YouTubeDownloader (video, audio, subtitles).
    Runs `cloud_download.yml` on GitHub's fast internet (capped at 1080p max),
    streams the `mycliper-download` artifact to disk, unzips it into `dest_dir`,
    clears the temporary ZIP and deletes the GitHub artifact afterward, and
    returns metadata dict: {video_path, caption_path, thumbnail_path, video_title}.
    """
    cfg = load_cloud_config()
    repo = str(cfg.get("repo", DEFAULT_REPO))
    ref = str(cfg.get("ref", DEFAULT_REF))
    token = os.environ.get("GITHUB_TOKEN", "").strip() or str(cfg.get("github_token", "")).strip()
    if not token:
        return None

    mode_clean = (mode or "video").strip().lower()
    quality_clean = _normalize_quality_max_1080(quality)

    def _report(status: str, pct: float = 0.0, msg: str = "", speed: str = "GitHub Cloud", eta: str = "") -> None:
        if progress_callback:
            try:
                progress_callback({
                    "phase": "download",
                    "status": status,
                    "percent": pct,
                    "speed": speed,
                    "eta": eta or msg,
                    "message": msg,
                })
            except Exception:
                pass

    wf = "cloud_download.yml"
    # Auto-sync local cookies.txt -> GitHub secret whenever it changes
    sync_cookies_to_github(cfg)
    existing_ids: Set[int] = set()
    try:
        existing_ids = {int(r.get("id", 0) or 0) for r in _list_recent_runs(repo, wf, token, per_page=15)}
    except Exception:
        pass
    started_at = time.time()
    _report("downloading", 5.0, f"Starting GitHub Actions ({mode_clean})...")
    _gh_request(
        f"https://api.github.com/repos/{repo}/actions/workflows/{wf}/dispatches",
        token,
        method="POST",
        body={
            "ref": ref,
            "inputs": {
                "video_url": url,
                "mode": mode_clean,
                "quality": quality_clean,
                "extract_captions": bool(extract_captions),
                "sub_lang": sub_lang,
                "as_txt": bool(as_txt),
            },
        },
    )

    run = None
    for _ in range(25):
        if cancel_check and cancel_check():
            return None
        time.sleep(3)
        run = find_latest_run(
            repo,
            wf,
            token,
            after_ts=started_at,
            exclude_ids=existing_ids,
            claim=True,
        )
        if run:
            break
    if not run:
        raise RuntimeError("Could not find triggered GitHub Actions download run.")

    run_id = int(run["id"])
    while True:
        if cancel_check and cancel_check():
            return None
        info = get_run(repo, run_id, token)
        status = info.get("status", "")
        conclusion = info.get("conclusion", "")
        if status == "queued":
            _report("downloading", 15.0, "Queued on GitHub Actions...")
        elif status == "in_progress":
            _report("downloading", 45.0, "Downloading video on GitHub internet...")
        if status == "completed":
            if conclusion != "success":
                raise RuntimeError(f"GitHub Actions download failed ({conclusion}). Check run #{run_id}.")
            break
        time.sleep(8)

    _report("downloading", 80.0, "Fetching ZIP from GitHub...")
    art_data = json.loads(
        _gh_request(f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/artifacts", token).decode("utf-8")
    )
    target = next((a for a in art_data.get("artifacts", []) if a.get("name") == "mycliper-download" and not a.get("expired")), None)
    if not target:
        raise RuntimeError(f"No 'mycliper-download' artifact found for run #{run_id}.")

    expected_bytes = int(target.get("size_in_bytes", 0) or 0)
    tmp_zip = dest_dir / f".cloud_dl_{run_id}.zip"

    def _on_zip_progress(done: int, total: int, bps: float, eta: str) -> None:
        done_mb = done / (1024 * 1024)
        if total > 0:
            frac = min(max(done / total, 0.0), 1.0)
            pct = 80.0 + frac * 15.0
            tot_mb = total / (1024 * 1024)
            msg = f"Fetching ZIP: {done_mb:.1f}/{tot_mb:.1f} MB ({_format_speed(bps)}, ETA {eta})"
            short_eta = f"{done_mb:.0f}/{tot_mb:.0f} MB"
        else:
            pct = 82.0
            msg = f"Fetching ZIP: {done_mb:.1f} MB ({_format_speed(bps)})"
            short_eta = f"{done_mb:.0f} MB"
        _report("downloading", pct, msg, speed=_format_speed(bps), eta=short_eta)

    meta: Dict[str, Any] = {}
    try:
        completed = _download_artifact_zip_to_disk(
            target["archive_download_url"],
            token,
            tmp_zip,
            expected_size=expected_bytes,
            on_progress=_on_zip_progress,
            cancel_check=cancel_check,
        )
        if not completed:
            return None
        _report("downloading", 96.0, "Auto-unzipping into downloaded_videos...")
        _extract_zip_from_disk(
            tmp_zip,
            dest_dir,
            skip_names={"_cloud_meta.json"},
            on_meta=lambda m: meta.update(m),
        )
    finally:
        tmp_zip.unlink(missing_ok=True)
        tmp_zip.with_suffix(".zip.part").unlink(missing_ok=True)

    v_name = str(meta.get("video_file", "") or "")
    v_path = dest_dir / v_name if v_name else None
    if not v_path or not v_path.exists():
        raise RuntimeError("Cloud artifact did not contain the downloaded video file.")

    # Clear the GitHub Actions artifact right after verifying local extraction
    if target.get("id"):
        _delete_artifact(repo, int(target["id"]), token)

    c_name = str(meta.get("caption_file", "") or "")
    t_name = str(meta.get("thumbnail_file", "") or "")
    _report("done", 100.0, "Ready")
    return {
        "video_path": str(v_path),
        "caption_path": str(dest_dir / c_name) if c_name and (dest_dir / c_name).exists() else "",
        "thumbnail_path": str(dest_dir / t_name) if t_name and (dest_dir / t_name).exists() else "",
        "video_title": str(meta.get("video_title") or v_path.stem),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run MyCliper on GitHub Actions fast internet and auto-unzip clips.")
    parser.add_argument("--url", type=str, default="", help="Optional single YouTube URL")
    parser.add_argument("--timestamps", type=str, default="", help="Optional timestamps for --url")
    parser.add_argument("--force", action="store_true", help="Re-clip items even if already marked clipped")
    parser.add_argument("--output", type=str, default="", help="Override local unzip destination folder")
    parser.add_argument("--latest-only", action="store_true", help="Only download & unzip the latest completed run")
    parser.add_argument("--open-login", action="store_true", help="Open MyCliper YouTube login browser locally to refresh cookies.txt")
    parser.add_argument("--sync-cookies", action="store_true", help="Force-sync local cookies.txt to GitHub Actions secret YT_COOKIES_TXT")
    args = parser.parse_args()

    if args.open_login:
        from yt_downloader import launch_youtube_login_browser
        ok, msg = launch_youtube_login_browser()
        print(f"[CloudRunner] {msg}")
        if ok:
            sync_cookies_to_github(force=True)
        return

    cfg = load_cloud_config()
    repo = cfg.get("repo", DEFAULT_REPO)
    workflow = cfg.get("workflow", DEFAULT_WORKFLOW)
    ref = cfg.get("ref", DEFAULT_REF)
    dest_dir = resolve_local_output_dir(cfg, args.output or None)

    token = ensure_token(cfg)
    if not token:
        print("[CloudRunner] Opened GitHub Actions in your browser. Run the workflow there.")
        return

    if args.sync_cookies:
        ok = sync_cookies_to_github(cfg, force=True)
        sys.exit(0 if ok else 1)

    if args.latest_only:
        run = find_latest_run(repo, workflow, token, after_ts=0)
        if not run:
            print("[CloudRunner] No workflow runs found.")
            sys.exit(1)
        download_and_extract_artifact(repo, int(run["id"]), token, dest_dir)
        return

    # Auto-sync local cookies.txt -> GitHub secret whenever it changes
    sync_cookies_to_github(cfg)
    print(f"[CloudRunner] Triggering {repo} -> {workflow} ({ref})...")
    started_at = time.time()
    try:
        trigger_workflow(repo, workflow, ref, token, args.url, args.timestamps, args.force)
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        print(f"[CloudRunner] Failed to trigger workflow (HTTP {e.code}): {err_body}")
        sys.exit(1)

    print("[CloudRunner] Waiting for GitHub Actions run to appear...")
    run = None
    for _ in range(20):
        time.sleep(4)
        run = find_latest_run(repo, workflow, token, after_ts=started_at)
        if run:
            break

    if not run:
        print("[CloudRunner] Could not locate the triggered run yet. Check GitHub Actions tab.")
        webbrowser.open(f"https://github.com/{repo}/actions")
        sys.exit(1)

    run_id = int(run["id"])
    html_url = run.get("html_url", f"https://github.com/{repo}/actions/runs/{run_id}")
    print(f"[CloudRunner] Run #{run_id} started: {html_url}")

    last_status = ""
    while True:
        info = get_run(repo, run_id, token)
        status = info.get("status", "")
        conclusion = info.get("conclusion", "")
        if status != last_status:
            print(f"[CloudRunner] Status: {status}" + (f" ({conclusion})" if conclusion else ""), flush=True)
            last_status = status
        if status == "completed":
            break
        time.sleep(15)

    if conclusion != "success":
        print(f"[CloudRunner] Run ended with '{conclusion}'. Checking if any clips were uploaded anyway...")

    count = download_and_extract_artifact(repo, run_id, token, dest_dir)
    if count > 0:
        print(f"\n[CloudRunner] DONE! {count} file(s) ready in: {dest_dir}")
    else:
        print(f"\n[CloudRunner] No files extracted. Check logs at: {html_url}")
        sys.exit(1 if conclusion != "success" else 0)


if __name__ == "__main__":
    main()
