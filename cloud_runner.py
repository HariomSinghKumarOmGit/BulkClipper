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
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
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


def _probe_range_download(
    api_download_url: str,
    token: str,
    ctx: ssl.SSLContext,
) -> tuple[str, int, bool]:
    """Resolve artifact redirect URL and probe total size + HTTP Range support."""
    dl_url = _resolve_redirect_url(api_download_url, token)
    req = urllib.request.Request(
        dl_url,
        headers={
            "User-Agent": "MyCliper-CloudRunner/1.0",
            "Range": "bytes=0-0",
        },
        method="GET",
    )
    try:
        resp = urllib.request.urlopen(req, timeout=30, context=ctx)
    except urllib.error.HTTPError:
        return dl_url, 0, False
    with resp:
        status = getattr(resp, "status", resp.getcode())
        if status == 206:
            cr = resp.headers.get("Content-Range", "")
            total = 0
            if "/" in cr:
                total_str = cr.split("/", 1)[1].strip()
                if total_str.isdigit():
                    total = int(total_str)
            return dl_url, total, total > 0
        cl = resp.headers.get("Content-Length", "")
        total = int(cl) if cl.isdigit() else 0
        return dl_url, total, False


def _download_artifact_parallel(
    api_download_url: str,
    token: str,
    part_path: Path,
    dest_zip: Path,
    total_size: int,
    initial_dl_url: str,
    existing_prefix: int = 0,
    on_progress: Optional[Callable[[int, int, float, str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    max_retries: int = 8,
    read_chunk_size: int = 256 * 1024,
    num_connections: int = 8,
    segment_size: int = 8 * 1024 * 1024,
) -> bool:
    """Download an artifact using parallel HTTP Range requests with pwrite()."""
    ctx = _ssl_context()
    meta_path = part_path.with_suffix(part_path.suffix + ".chunks.json")

    # Build fixed segment table covering [resume_base, total_size - 1]
    resume_base = max(0, min(existing_prefix, total_size))
    completed_segments: Set[int] = set()
    if meta_path.exists():
        try:
            saved = json.loads(meta_path.read_text(encoding="utf-8"))
            if (
                int(saved.get("total_size", -1)) == total_size
                and int(saved.get("segment_size", -1)) == segment_size
                and int(saved.get("resume_base", -1)) == resume_base
            ):
                completed_segments = {int(i) for i in saved.get("completed", [])}
        except Exception:
            completed_segments = set()

    segments = []
    pos = resume_base
    idx = 0
    while pos < total_size:
        end = min(pos + segment_size - 1, total_size - 1)
        segments.append((idx, pos, end))
        pos = end + 1
        idx += 1

    pending = [s for s in segments if s[0] not in completed_segments]
    pre_done_bytes = resume_base + sum((e - s + 1) for i, s, e in segments if i in completed_segments)

    # Ensure part file exists and is writable for positioned writes
    flags = os.O_CREAT | os.O_RDWR
    fd = os.open(str(part_path), flags, 0o644)
    lock = threading.Lock()
    state = {
        "dl_url": initial_dl_url,
        "downloaded": pre_done_bytes,
        "start_bytes": pre_done_bytes,
        "start_ts": time.monotonic(),
        "last_sample_ts": time.monotonic(),
        "last_sample_bytes": pre_done_bytes,
        "last_report_ts": 0.0,
        "ema_bps": 0.0,
        "cancelled": False,
        "completed": set(completed_segments),
    }

    def _refresh_url() -> str:
        fresh = _resolve_redirect_url(api_download_url, token)
        with lock:
            state["dl_url"] = fresh
        return fresh

    def _save_meta() -> None:
        try:
            tmp = meta_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "total_size": total_size,
                        "segment_size": segment_size,
                        "resume_base": resume_base,
                        "completed": sorted(state["completed"]),
                    }
                ),
                encoding="utf-8",
            )
            os.replace(tmp, meta_path)
        except Exception:
            pass

    def _add_progress(n_bytes: int, force: bool = False) -> None:
        cb_args = None
        with lock:
            state["downloaded"] += n_bytes
            now = time.monotonic()
            if force or (now - state["last_report_ts"]) >= 0.5:
                dt = max(now - state["last_sample_ts"], 0.001)
                inst_bps = max(state["downloaded"] - state["last_sample_bytes"], 0) / dt
                ema = state["ema_bps"]
                ema = inst_bps if ema <= 0 else (0.35 * inst_bps + 0.65 * ema)
                state["ema_bps"] = ema
                state["last_sample_ts"] = now
                state["last_sample_bytes"] = state["downloaded"]
                state["last_report_ts"] = now
                rem = max(total_size - state["downloaded"], 0)
                eta_s = (rem / ema) if (rem > 0 and ema > 0) else 0.0
                cb_args = (state["downloaded"], total_size, ema, _format_eta(eta_s))
        if cb_args and on_progress:
            on_progress(*cb_args)

    def _download_segment(seg_idx: int, seg_start: int, seg_end: int) -> None:
        seg_cur = seg_start
        seg_total = seg_end - seg_start + 1
        last_err: Optional[Exception] = None
        for attempt in range(1, max_retries + 1):
            if state["cancelled"] or (cancel_check and cancel_check()):
                state["cancelled"] = True
                return
            try:
                with lock:
                    url = state["dl_url"]
                if attempt > 1:
                    url = _refresh_url()
                req = urllib.request.Request(
                    url,
                    headers={
                        "User-Agent": "MyCliper-CloudRunner/1.0",
                        "Range": f"bytes={seg_cur}-{seg_end}",
                    },
                    method="GET",
                )
                with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
                    status = getattr(resp, "status", resp.getcode())
                    if status != 206:
                        raise urllib.error.URLError(f"Expected 206 Partial Content, got HTTP {status}")
                    while seg_cur <= seg_end:
                        if state["cancelled"] or (cancel_check and cancel_check()):
                            state["cancelled"] = True
                            return
                        want = min(read_chunk_size, seg_end - seg_cur + 1)
                        chunk = resp.read(want)
                        if not chunk:
                            break
                        os.pwrite(fd, chunk, seg_cur)
                        seg_cur += len(chunk)
                        _add_progress(len(chunk))
                if seg_cur <= seg_end:
                    raise urllib.error.ContentTooShortError(
                        f"Segment {seg_idx} ended early ({seg_cur - seg_start}/{seg_total} bytes)",
                        None,
                    )
                with lock:
                    state["completed"].add(seg_idx)
                    _save_meta()
                return
            except urllib.error.HTTPError as exc:
                last_err = exc
                if exc.code in (401, 403):
                    try:
                        _refresh_url()
                    except Exception:
                        pass
            except (urllib.error.URLError, TimeoutError, OSError, io.BlockingIOError) as exc:
                last_err = exc
            if attempt < max_retries:
                wait_s = min(2 * attempt, 10)
                for _ in range(wait_s * 2):
                    if state["cancelled"] or (cancel_check and cancel_check()):
                        state["cancelled"] = True
                        return
                    time.sleep(0.5)
        raise RuntimeError(f"Segment {seg_idx} failed after {max_retries} attempts: {last_err}") from last_err

    try:
        if pending:
            with ThreadPoolExecutor(max_workers=max(1, min(num_connections, len(pending)))) as pool:
                futures = [pool.submit(_download_segment, i, s, e) for i, s, e in pending]
                for fut in as_completed(futures):
                    fut.result()
        if state["cancelled"]:
            return False
    finally:
        os.close(fd)

    final_size = part_path.stat().st_size if part_path.exists() else 0
    if len(state["completed"]) < len(segments) or final_size < total_size:
        raise RuntimeError(
            f"Parallel download incomplete ({len(state['completed'])}/{len(segments)} segments, {final_size}/{total_size} bytes)"
        )

    if on_progress:
        elapsed = max(time.monotonic() - state["start_ts"], 0.001)
        avg_bps = max(state["downloaded"] - state["start_bytes"], 0) / elapsed
        on_progress(total_size, total_size, avg_bps or state["ema_bps"], "0s")

    meta_path.unlink(missing_ok=True)
    os.replace(part_path, dest_zip)
    return True


def _download_artifact_zip_to_disk(
    api_download_url: str,
    token: str,
    dest_zip: Path,
    expected_size: int = 0,
    on_progress: Optional[Callable[[int, int, float, str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    max_retries: int = 8,
    chunk_size: int = 256 * 1024,
    num_connections: int = 8,
    force_fresh: bool = False,
) -> bool:
    """
    Stream a GitHub Actions artifact ZIP directly to `dest_zip` on disk with:
    - Parallel multi-connection HTTP Range downloads (8 streams by default) to avoid CDN throttling
    - Low constant RAM usage (never buffers multi-GB ZIPs in memory)
    - HTTP Range resume & fresh redirect URL resolution on transient drops
    - Automatic fallback to single-stream download if server lacks Range support
    - Responsive cancel_check() and throttled progress callbacks
    Returns True if completed, False if cancelled.
    """
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_zip.with_suffix(dest_zip.suffix + ".part")
    meta_path = part_path.with_suffix(part_path.suffix + ".chunks.json")
    if force_fresh:
        dest_zip.unlink(missing_ok=True)
        part_path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
    ctx = _ssl_context()
    existing_bytes = part_path.stat().st_size if part_path.exists() else 0

    # Fast path: parallel multi-connection Range download for artifacts >= 8 MB
    if num_connections > 1:
        try:
            dl_url, probed_total, supports_range = _probe_range_download(api_download_url, token, ctx)
            total_for_parallel = probed_total or expected_size
            if supports_range and total_for_parallel >= 8 * 1024 * 1024:
                resume_base = existing_bytes
                if meta_path.exists():
                    try:
                        saved = json.loads(meta_path.read_text(encoding="utf-8"))
                        if int(saved.get("total_size", -1)) == total_for_parallel:
                            resume_base = int(saved.get("resume_base", existing_bytes))
                    except Exception:
                        resume_base = existing_bytes
                return _download_artifact_parallel(
                    api_download_url=api_download_url,
                    token=token,
                    part_path=part_path,
                    dest_zip=dest_zip,
                    total_size=total_for_parallel,
                    initial_dl_url=dl_url,
                    existing_prefix=resume_base,
                    on_progress=on_progress,
                    cancel_check=cancel_check,
                    max_retries=max_retries,
                    read_chunk_size=chunk_size,
                    num_connections=num_connections,
                )
        except Exception as exc:
            if cancel_check and cancel_check():
                return False
            print(f"[CloudRunner] Parallel download fallback to single-stream: {exc}", flush=True)
            # Never resume a sparse multi-segment .part file with single-stream Range (leaves zero-filled holes!)
            if meta_path.exists():
                part_path.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)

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
    video_title: str = "",
    subfolder_per_video: bool = False,
    channel_id: str = "",
    job_id: str = "",
    max_height: int = 1080,
    no_whisper: bool = True,
) -> None:
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches"
    inputs: Dict[str, Any] = {
        "video_url": video_url,
        "video_title": video_title[:180],
        "timestamps": timestamps,
        "subfolder_per_video": bool(subfolder_per_video),
        "channel_id": channel_id,
        "job_id": job_id,
        "max_height": str(max_height if max_height > 0 else 1080),
        "no_whisper": bool(no_whisper),
        "force": bool(force),
    }
    payload = {
        "ref": ref,
        "inputs": inputs,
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


def download_and_extract_artifact(
    repo: str,
    run_id: int,
    token: str,
    dest_dir: Path,
    artifact_name: Optional[str] = None,
    force_fresh: bool = False,
) -> int:
    url = f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/artifacts"
    data = json.loads(_gh_request(url, token).decode("utf-8"))
    artifacts = [a for a in data.get("artifacts", []) if not a.get("expired")]
    target = None
    if artifact_name:
        target = next((a for a in artifacts if a.get("name") == artifact_name), None)
    if not target:
        target = next(
            (
                a
                for a in artifacts
                if a.get("name") == ARTIFACT_NAME or str(a.get("name", "")).startswith(f"{ARTIFACT_NAME}-")
            ),
            None,
        )
    if not target:
        print(f"[CloudRunner] No '{artifact_name or ARTIFACT_NAME}' artifact found for run #{run_id}.")
        return 0

    found_name = str(target.get("name") or ARTIFACT_NAME)
    dl_url = target["archive_download_url"]
    expected_bytes = int(target.get("size_in_bytes", 0) or 0)
    size_mb = expected_bytes / (1024 * 1024)
    print(f"[CloudRunner] Downloading '{found_name}' ({size_mb:.1f} MB)...")

    tmp_zip = dest_dir / f".cloud_clips_{run_id}.zip"
    progress_file = dest_dir / f".cloud_clips_{run_id}.progress.json"
    last_print = 0.0
    last_prog_write = 0.0

    def _write_progress(status: str, done: int, total: int, bps: float, eta: str) -> None:
        nonlocal last_prog_write
        now = time.monotonic()
        if status == "downloading" and done < total and (now - last_prog_write) < 1.0:
            return
        last_prog_write = now
        try:
            pct = round((done / total) * 100, 1) if total > 0 else 0.0
            tmp_p = progress_file.with_suffix(".tmp")
            tmp_p.write_text(
                json.dumps(
                    {
                        "run_id": run_id,
                        "artifact_name": found_name,
                        "status": status,
                        "downloaded_bytes": int(done),
                        "total_bytes": int(total),
                        "percent": pct,
                        "speed_bps": float(bps or 0.0),
                        "speed_str": _format_speed(bps) if bps and bps > 0 else "",
                        "eta": eta,
                        "connections": 8,
                        "updated_at": time.time(),
                    }
                ),
                encoding="utf-8",
            )
            os.replace(tmp_p, progress_file)
        except Exception:
            pass

    def _cli_prog(done: int, total: int, bps: float, eta: str) -> None:
        nonlocal last_print
        _write_progress("downloading", done, total, bps, eta)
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

    _write_progress("downloading", 0, expected_bytes, 0.0, "starting...")
    ok = _download_artifact_zip_to_disk(
        dl_url,
        token,
        tmp_zip,
        expected_size=expected_bytes,
        on_progress=_cli_prog,
        force_fresh=force_fresh,
    )
    if not ok:
        tmp_zip.with_suffix(".zip.part").unlink(missing_ok=True)
        progress_file.unlink(missing_ok=True)
        return 0

    _write_progress("extracting", expected_bytes, expected_bytes, 0.0, "unzipping...")
    try:
        extracted = _extract_zip_from_disk(tmp_zip, dest_dir, verbose=True)
    except Exception as unzip_exc:
        # Keep ZIP on disk if extraction fails so downloaded clips are never lost!
        _write_progress("error", expected_bytes, expected_bytes, 0.0, str(unzip_exc)[:80])
        print(
            f"[CloudRunner] ERROR unzipping '{tmp_zip}': {unzip_exc}\n"
            f"[CloudRunner] Keeping ZIP file on disk so you can inspect or re-extract manually.",
            flush=True,
        )
        raise

    # Unzip succeeded cleanly -> remove local ZIP and delete GitHub artifact
    tmp_zip.unlink(missing_ok=True)
    tmp_zip.with_suffix(".zip.part").unlink(missing_ok=True)
    progress_file.unlink(missing_ok=True)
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
            venv_python = BASE_DIR / ".venv" / "bin" / "python3"
            if venv_python.exists() and os.path.abspath(sys.executable) != os.path.abspath(str(venv_python)):
                env = os.environ.copy()
                env["_INSIDE_MYCLIPER_VENV"] = "1"
                helper_code = (
                    "import json, sys; "
                    "from pathlib import Path; "
                    "from yt_downloader import YT_CHROME_PROFILE_DIR, export_youtube_cookies_from_profile; "
                    "dest = Path(sys.argv[1]); "
                    "res = export_youtube_cookies_from_profile(dest_file=dest) if YT_CHROME_PROFILE_DIR.exists() else (False, 0, ''); "
                    "print(json.dumps({'ok': bool(res[0]), 'count': int(res[1]), 'msg': str(res[2])}))"
                )
                proc = subprocess.run(
                    [str(venv_python), "-c", helper_code, str(cookies_path)],
                    cwd=str(BASE_DIR),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    info = json.loads(proc.stdout.strip().splitlines()[-1])
                    if info.get("ok") and info.get("count", 0) > 0:
                        print(f"[CloudRunner] Restored full YouTube cookies ({info['count']}) from Chrome profile.", flush=True)
                elif proc.stderr.strip():
                    print(f"[CloudRunner] Chrome cookie restore warning: {proc.stderr.strip().splitlines()[-1]}", flush=True)
            else:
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


def is_cloud_clipper_enabled() -> bool:
    """True when AutoHub/pipeline clipping should run on GitHub Actions instead of local CPU."""
    if os.environ.get("GITHUB_ACTIONS"):
        return False
    cfg = load_cloud_config()
    token = os.environ.get("GITHUB_TOKEN", "").strip() or str(cfg.get("github_token", "")).strip()
    return bool(cfg.get("use_cloud_clipper", True) and token)


CLOUD_CONFIG_PATH = BASE_DIR / "cloud_clipper_config.json"
CLOUD_ASSETS_DIR = BASE_DIR / "cloud_assets"
_YT_BOT_KEYWORDS = (
    "sign in to confirm",
    "not a bot",
    "cookies",
    "bot detection",
    "datacenter ip",
    "http error 429",
    "too many requests",
    "login_info",
    "age-restricted",
    "members-only",
)


def _bundle_portable_asset(raw_path: str, prefix: str) -> str:
    """Copy a local music/audio file into cloud_assets/ and return its relative path."""
    p_str = str(raw_path or "").strip()
    if not p_str:
        return ""
    if p_str.startswith("cloud_assets/"):
        return p_str if (BASE_DIR / p_str).exists() else ""
    src = Path(p_str).expanduser()
    if not src.exists() or not src.is_file():
        return ""
    CLOUD_ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    size_mb = src.stat().st_size / (1024 * 1024)
    if size_mb > 25.0:
        raise ValueError(f"Asset '{src.name}' is {size_mb:.1f} MB (max 25 MB for git bundling).")
    safe_ext = src.suffix.lower() or ".mp3"
    dest_name = f"{prefix}{safe_ext}"
    dest = CLOUD_ASSETS_DIR / dest_name
    for old in CLOUD_ASSETS_DIR.glob(f"{prefix}.*"):
        if old != dest:
            old.unlink(missing_ok=True)
    if src.resolve() != dest.resolve():
        shutil.copy2(str(src), str(dest))
    return f"cloud_assets/{dest_name}"


def export_cloud_clipper_config() -> tuple[Path, list[Path]]:
    """
    Create a portable `cloud_clipper_config.json` from local `clipper_config.json`:
    - Strips macOS-specific video_path, subtitles.path, storage dirs, and cookies_file path
    - Bundles global BG music / custom audio into `cloud_assets/` with relative paths
    Returns (cloud_config_path, list_of_paths_to_stage).
    """
    src_cfg_path = BASE_DIR / "clipper_config.json"
    if not src_cfg_path.exists():
        raise FileNotFoundError(f"{src_cfg_path} not found. Open MyCliper and save settings first.")
    cfg = copy.deepcopy(json.loads(src_cfg_path.read_text(encoding="utf-8")))

    staged: list[Path] = [CLOUD_CONFIG_PATH]
    for sec in ("shorts_config", "videos_config"):
        if isinstance(cfg.get(sec), dict):
            cfg[sec]["video_path"] = ""
    if isinstance(cfg.get("subtitles"), dict):
        cfg["subtitles"]["path"] = ""
    if isinstance(cfg.get("storage"), dict):
        cfg["storage"] = {"clips_output_dir": "", "downloads_dir": ""}
    if isinstance(cfg.get("youtube_config"), dict):
        cfg["youtube_config"]["cookies_file"] = ""
        cfg["youtube_config"]["enabled"] = True

    if isinstance(cfg.get("music"), dict) and cfg["music"].get("path"):
        rel_music = _bundle_portable_asset(cfg["music"]["path"], "bg_music")
        cfg["music"]["path"] = rel_music
        if rel_music:
            staged.append(BASE_DIR / rel_music)

    if isinstance(cfg.get("audio"), dict) and cfg["audio"].get("path"):
        rel_audio = _bundle_portable_asset(cfg["audio"]["path"], "custom_audio")
        cfg["audio"]["path"] = rel_audio
        if rel_audio:
            staged.append(BASE_DIR / rel_audio)

    tmp = CLOUD_CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, CLOUD_CONFIG_PATH)
    return CLOUD_CONFIG_PATH, staged


def push_template_to_github(commit_message: str = "chore: sync cloud clipper template") -> tuple[bool, str]:
    """
    Export portable `cloud_clipper_config.json` (+ bundled `cloud_assets/`),
    commit & push ONLY those template files (never queue_state.json, cookies.txt, or secrets),
    and sync `cookies.txt` -> GitHub secret `YT_COOKIES_TXT`.
    """
    try:
        cfg_path, staged_files = export_cloud_clipper_config()
    except Exception as exc:
        return False, f"Failed to export cloud template: {exc}"

    rel_paths = [str(p.relative_to(BASE_DIR)) for p in staged_files if p.exists()]
    if not rel_paths:
        return False, "No template files to push."

    try:
        add_cmd = ["git", "add", "--"] + rel_paths
        res_add = subprocess.run(add_cmd, cwd=str(BASE_DIR), capture_output=True, text=True, check=False)
        if res_add.returncode != 0:
            return False, f"git add failed: {res_add.stderr.strip() or res_add.stdout.strip()}"

        # Check whether there are staged changes specifically in our template files
        diff_res = subprocess.run(
            ["git", "diff", "--cached", "--quiet", "--"] + rel_paths,
            cwd=str(BASE_DIR),
            check=False,
        )
        pushed_git = False
        if diff_res.returncode == 1:
            res_commit = subprocess.run(
                ["git", "commit", "-m", commit_message, "--"] + rel_paths,
                cwd=str(BASE_DIR),
                capture_output=True,
                text=True,
                check=False,
            )
            if res_commit.returncode != 0:
                return False, f"git commit failed: {res_commit.stderr.strip() or res_commit.stdout.strip()}"
            res_push = subprocess.run(
                ["git", "push"],
                cwd=str(BASE_DIR),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if res_push.returncode != 0:
                return False, f"git push failed: {res_push.stderr.strip() or res_push.stdout.strip()}"
            pushed_git = True

        cookie_ok = sync_cookies_to_github(force=False)
        parts = []
        if pushed_git:
            parts.append(f"Pushed {', '.join(rel_paths)} to GitHub")
        else:
            parts.append(f"Template ({cfg_path.name}) already up to date on GitHub")
        if cookie_ok:
            parts.append("YT cookies secret verified")
        return True, " | ".join(parts)
    except Exception as exc:
        return False, f"Push template error: {exc}"


RUNS_STATE_FILE = BASE_DIR / ".cloud_runs_state.json"
_RUNS_STATE_LOCK = threading.Lock()


def _extract_yt_video_id(url: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/|shorts/|live/)([A-Za-z0-9_-]{11})", str(url or ""))
    return m.group(1) if m else ""


def _short_video_label(title: str, max_len: int = 44) -> str:
    clean = re.sub(r"\s+", " ", str(title or "").strip())
    if len(clean) <= max_len:
        return clean
    cut = clean[: max_len - 1]
    if " " in cut and len(cut.rsplit(" ", 1)[0]) >= max_len // 2:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" -|,:;") + "…"


def _clean_failure_summary(is_yt_auth: bool, raw_reason: str) -> str:
    txt = str(raw_reason or "").strip()
    if is_yt_auth or re.search(r"not a bot|sign in to confirm|anti-bot|cookie", txt, re.I):
        return "YouTube bot check — cookies expired (re-login / sync YT_COOKIES_TXT)"
    # Strip ISO timestamp prefix like 2026-12-24T03:20:21.7604648Z
    txt = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s*", "", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt[:140] + ("…" if len(txt) > 140 else "") if txt else "Workflow failed"


def _record_run_state(
    run_id: int,
    *,
    job_id: str = "",
    channel_id: str = "",
    video_url: str = "",
    video_title: str = "",
    attempt: int = 1,
    max_retries: int = 3,
    status: str = "",
    conclusion: str = "",
    error_summary: str = "",
    yt_auth_issue: bool = False,
    extracted: int = 0,
) -> None:
    if not run_id:
        return
    with _RUNS_STATE_LOCK:
        try:
            data: Dict[str, Any] = {}
            if RUNS_STATE_FILE.exists():
                try:
                    data = json.loads(RUNS_STATE_FILE.read_text(encoding="utf-8"))
                except Exception:
                    data = {}
            runs_map = data.get("runs") if isinstance(data.get("runs"), dict) else {}
            key = str(run_id)
            prev = runs_map.get(key) if isinstance(runs_map.get(key), dict) else {}
            now_ts = time.time()
            runs_map[key] = {
                "run_id": int(run_id),
                "job_id": job_id or prev.get("job_id", ""),
                "channel_id": channel_id or prev.get("channel_id", ""),
                "video_url": video_url or prev.get("video_url", ""),
                "video_id": _extract_yt_video_id(video_url or prev.get("video_url", "")),
                "video_title": video_title or prev.get("video_title", ""),
                "attempt": int(attempt or prev.get("attempt", 1)),
                "max_retries": int(max_retries or prev.get("max_retries", 3)),
                "status": status or prev.get("status", ""),
                "conclusion": conclusion if conclusion != "" else prev.get("conclusion", ""),
                "error_summary": error_summary if error_summary != "" else prev.get("error_summary", ""),
                "yt_auth_issue": bool(yt_auth_issue or prev.get("yt_auth_issue", False)),
                "extracted": int(extracted or prev.get("extracted", 0)),
                "started_at": prev.get("started_at") or now_ts,
                "updated_at": now_ts,
            }
            # Keep last 120 runs
            if len(runs_map) > 120:
                ordered = sorted(runs_map.items(), key=lambda kv: float(kv[1].get("updated_at") or 0.0), reverse=True)
                runs_map = dict(ordered[:120])
            tmp = RUNS_STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"runs": runs_map}, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, RUNS_STATE_FILE)
        except Exception:
            pass


def _inspect_run_failure_reason(repo: str, run_id: int, token: str) -> tuple[bool, str]:
    """Check GitHub run jobs/logs to see if YouTube bot check / cookies caused the failure."""
    try:
        jobs_url = f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/jobs"
        jobs_data = json.loads(_gh_request(jobs_url, token).decode("utf-8"))
        failed_steps = []
        for job in jobs_data.get("jobs", []):
            for st in job.get("steps", []):
                if st.get("conclusion") == "failure":
                    failed_steps.append(str(st.get("name", "")))
        summary = f"Failed step: {', '.join(failed_steps)}" if failed_steps else "Workflow failed"

        # Try fetching raw logs ZIP (best-effort)
        is_yt_auth = False
        snippet = ""
        try:
            logs_url = f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/logs"
            raw_zip = _gh_request(logs_url, token, follow_redirect_no_auth=True)
            with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
                for member in zf.infolist():
                    if not member.filename.endswith(".txt"):
                        continue
                    txt = zf.read(member).decode("utf-8", errors="ignore")
                    low = txt.lower()
                    for kw in _YT_BOT_KEYWORDS:
                        if kw in low:
                            is_yt_auth = True
                            m = re.search(rf".{{0,80}}{re.escape(kw)}.{{0,120}}", txt, re.IGNORECASE)
                            if m:
                                snippet = m.group(0).strip()
                            break
                    if is_yt_auth:
                        break
        except Exception:
            pass

        if is_yt_auth:
            return True, _clean_failure_summary(True, snippet or summary)
        return False, _clean_failure_summary(False, summary)
    except Exception as exc:
        return False, _clean_failure_summary(False, str(exc))


def _run_single_cloud_video(
    repo: str,
    workflow: str,
    ref: str,
    token: str,
    item: Dict[str, Any],
    channel_id: str,
    dest_dir: Path,
    subfolder_per_video: bool,
    max_height: int,
    max_retries: int,
    log_fn: Callable[[str], None],
) -> Dict[str, Any]:
    url = str(item.get("url", "")).strip()
    title = str(item.get("title") or url).strip()
    label = _short_video_label(title)
    timestamps = str(item.get("timestamps", "")).strip()
    last_err = ""
    yt_auth_issue = False

    for attempt in range(1, max_retries + 1):
        job_id = f"{re.sub(r'[^a-zA-Z0-9_-]+', '', channel_id) or 'ch'}-{uuid.uuid4().hex[:8]}"
        art_name = f"{ARTIFACT_NAME}-{job_id}"
        log_fn(f"[Cloud] [{label}] Dispatching runner (attempt {attempt}/{max_retries}, job={job_id})...")

        existing_ids: Set[int] = set()
        try:
            existing_ids = {int(r.get("id", 0) or 0) for r in _list_recent_runs(repo, workflow, token, per_page=30)}
        except Exception:
            pass

        started_at = time.time()
        try:
            trigger_workflow(
                repo=repo,
                workflow=workflow,
                ref=ref,
                token=token,
                video_url=url,
                timestamps=timestamps,
                video_title=title,
                subfolder_per_video=subfolder_per_video,
                channel_id=channel_id,
                job_id=job_id,
                max_height=max_height,
                no_whisper=True,
            )
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            last_err = f"Dispatch HTTP {e.code}: {err_body[:160]}"
            log_fn(f"[Cloud] [{label}] FAILED to dispatch -> {last_err}")
            if attempt < max_retries:
                time.sleep(8 * attempt)
                continue
            return {"ok": False, "url": url, "title": title, "extracted": 0, "error": last_err, "yt_auth_issue": False}

        # Find the exact run triggered for this job_id
        run = None
        for _ in range(30):
            time.sleep(3)
            try:
                runs = _list_recent_runs(repo, workflow, token, per_page=30)
                matched = next(
                    (r for r in runs if job_id in str(r.get("display_title", "") or r.get("name", ""))),
                    None,
                )
                if matched and int(matched.get("id", 0) or 0) not in existing_ids:
                    _claim_run_id(repo, workflow, int(matched["id"]))
                    run = matched
                    break
                fallback = find_latest_run(repo, workflow, token, after_ts=started_at, exclude_ids=existing_ids, claim=True)
                if fallback:
                    run = fallback
                    break
            except Exception:
                continue

        if not run:
            last_err = "Could not locate triggered GitHub Actions run."
            log_fn(f"[Cloud] [{label}] {last_err}")
            if attempt < max_retries:
                time.sleep(8)
                continue
            return {"ok": False, "url": url, "title": title, "extracted": 0, "error": last_err, "yt_auth_issue": False}

        run_id = int(run["id"])
        html_url = run.get("html_url", f"https://github.com/{repo}/actions/runs/{run_id}")
        log_fn(f"[Cloud] [{label}] Run #{run_id} (attempt {attempt}/{max_retries}) -> {html_url}")
        _record_run_state(
            run_id,
            job_id=job_id,
            channel_id=channel_id,
            video_url=url,
            video_title=title,
            attempt=attempt,
            max_retries=max_retries,
            status="queued",
        )

        last_status = ""
        conclusion = ""
        while True:
            try:
                info = get_run(repo, run_id, token)
            except Exception as poll_exc:
                log_fn(f"[Cloud] [{label}] Poll warning: {poll_exc}; retrying...")
                time.sleep(10)
                continue
            status = str(info.get("status", ""))
            conclusion = str(info.get("conclusion", "") or "")
            if status != last_status:
                log_fn(f"[Cloud] [{label}] Run #{run_id}: {status}" + (f" ({conclusion})" if conclusion else ""))
                _record_run_state(run_id, status=status, conclusion=conclusion)
                last_status = status
            if status == "completed":
                break
            time.sleep(12)

        try:
            extracted = download_and_extract_artifact(repo, run_id, token, dest_dir, artifact_name=art_name)
        except Exception as dl_exc:
            extracted = 0
            last_err = f"Download/unzip failed: {dl_exc}"
            log_fn(f"[Cloud] [{label}] {last_err}")

        if conclusion == "success" and extracted == 0:
            # The cloud clip already SUCCEEDED and is stored on GitHub (7 days).
            # Never waste a re-clip when only the local download/unzip failed (e.g. Mac sleep).
            log_fn(f"[Cloud] [{label}] Retrying fresh artifact download for already-completed Run #{run_id} (no re-clip)...")
            try:
                extracted = download_and_extract_artifact(
                    repo, run_id, token, dest_dir, artifact_name=art_name, force_fresh=True
                )
            except Exception as dl_exc2:
                extracted = 0
                last_err = f"Stored on GitHub Run #{run_id} (download retry failed: {dl_exc2})"
                log_fn(f"[Cloud] [{label}] {last_err}")

        if conclusion == "success" and extracted > 0:
            _record_run_state(run_id, status="completed", conclusion="success", extracted=extracted, error_summary="")
            log_fn(f"[Cloud] [{label}] OK — {extracted} file(s) extracted -> {dest_dir}")
            return {"ok": True, "url": url, "title": title, "extracted": extracted, "run_id": run_id, "error": "", "yt_auth_issue": False}

        if conclusion == "success" and extracted == 0:
            msg = f"Clipped & stored on GitHub Run #{run_id} (7d) — run --collect-pending when back online"
            _record_run_state(run_id, status="completed", conclusion="success", extracted=0, error_summary=msg)
            log_fn(f"[Cloud] [{label}] {msg}")
            return {"ok": False, "url": url, "title": title, "extracted": 0, "run_id": run_id, "error": msg, "yt_auth_issue": False, "stored_on_cloud": True}

        if extracted > 0 and conclusion != "success":
            _record_run_state(run_id, status="completed", conclusion=conclusion, extracted=extracted, error_summary=f"Partial ({conclusion})")
            log_fn(f"[Cloud] [{label}] PARTIAL OK — {extracted} file(s), conclusion={conclusion}")
            return {"ok": True, "url": url, "title": title, "extracted": extracted, "run_id": run_id, "error": f"conclusion={conclusion}", "yt_auth_issue": False}

        is_yt, reason = _inspect_run_failure_reason(repo, run_id, token)
        yt_auth_issue = yt_auth_issue or is_yt
        last_err = f"Run #{run_id} failed: {reason}"
        _record_run_state(run_id, status="completed", conclusion=conclusion or "failure", error_summary=reason, yt_auth_issue=is_yt)
        log_fn(f"[Cloud] [{label}] FAIL (attempt {attempt}/{max_retries}) — {reason}")
        if is_yt:
            log_fn(
                "[Cloud] FIX: Open MyCliper -> re-login to YouTube or click 'Push Cookies -> GitHub' to update YT_COOKIES_TXT."
            )
        if attempt < max_retries:
            wait_s = 12 * attempt
            log_fn(f"[Cloud] [{label}] Retrying in {wait_s}s ({attempt + 1}/{max_retries})...")
            time.sleep(wait_s)

    return {"ok": False, "url": url, "title": title, "extracted": 0, "error": last_err, "yt_auth_issue": yt_auth_issue}


def dispatch_and_collect_cloud_videos(
    items: list[Dict[str, Any]],
    dest_dir: Path,
    channel_id: str = "",
    subfolder_per_video: bool = False,
    max_height: Optional[int] = None,
    max_retries: Optional[int] = None,
    logger_fn: Optional[Callable[[str], None]] = None,
    on_item_done: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """
    Dispatch 1 GitHub Actions runner per video in parallel, monitor all runs,
    stream/unzip finished clips directly into `dest_dir`, delete local ZIP ONLY on clean unzip,
    delete GitHub artifact right after extraction, and retry failed videos up to `max_retries` (default 3).
    """
    log_fn = logger_fn or (lambda msg: print(msg, flush=True))
    cfg = load_cloud_config()
    repo = str(cfg.get("repo", DEFAULT_REPO))
    workflow = str(cfg.get("workflow", DEFAULT_WORKFLOW))
    ref = str(cfg.get("ref", DEFAULT_REF))
    token = os.environ.get("GITHUB_TOKEN", "").strip() or str(cfg.get("github_token", "")).strip()
    if not token:
        raise RuntimeError("No GitHub token configured in mycliper/.github_cloud_config.json or GITHUB_TOKEN env.")

    eff_max_height = int(max_height if max_height is not None else cfg.get("max_height", 1080))
    eff_retries = max(1, int(max_retries if max_retries is not None else cfg.get("max_retries", 3)))
    dest_dir = Path(dest_dir).expanduser()
    dest_dir.mkdir(parents=True, exist_ok=True)

    valid_items = [
        it for it in items
        if str(it.get("url", "")).strip() and str(it.get("timestamps", "")).strip()
    ]
    if not valid_items:
        return {"ok": True, "completed": 0, "failed": 0, "extracted_total": 0, "results": [], "yt_auth_issue": False}

    # Always ensure latest local cookies.txt is synced before launching runners
    sync_cookies_to_github(cfg)
    log_fn(
        f"[CloudClipper] Launching {len(valid_items)} parallel GitHub runner(s) "
        f"(max {eff_max_height}p, no Whisper, retries={eff_retries}) -> {dest_dir}"
    )

    results: list[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=len(valid_items)) as pool:
        futs = [
            pool.submit(
                _run_single_cloud_video,
                repo=repo,
                workflow=workflow,
                ref=ref,
                token=token,
                item=it,
                channel_id=channel_id,
                dest_dir=dest_dir,
                subfolder_per_video=subfolder_per_video,
                max_height=eff_max_height,
                max_retries=eff_retries,
                log_fn=log_fn,
            )
            for it in valid_items
        ]
        for fut in as_completed(futs):
            item_res = fut.result()
            results.append(item_res)
            if on_item_done:
                try:
                    on_item_done(item_res)
                except Exception:
                    pass

    completed = sum(1 for r in results if r.get("ok"))
    failed = sum(1 for r in results if not r.get("ok"))
    extracted_total = sum(int(r.get("extracted", 0) or 0) for r in results)
    yt_auth_issue = any(bool(r.get("yt_auth_issue")) for r in results)

    log_fn(
        f"[Cloud] Batch complete: {completed} succeeded, {failed} failed, "
        f"{extracted_total} file(s) extracted -> {dest_dir}"
    )
    for r in results:
        tag = "OK" if r.get("ok") else "FAIL"
        rid_s = f"Run #{r['run_id']}" if r.get("run_id") else "no-run"
        detail = f"{r.get('extracted', 0)} file(s)" if r.get("ok") else str(r.get("error") or "failed")
        log_fn(f"[Cloud]   [{tag}] {_short_video_label(r.get('title', ''))} ({rid_s}) — {detail}")
    if yt_auth_issue:
        log_fn(
            "[Cloud] ACTION NEEDED: One or more videos hit a YouTube bot/cookie block. "
            "Open MyCliper -> re-login to YouTube or click 'Push Cookies -> GitHub'."
        )
    return {
        "ok": completed > 0 or failed == 0,
        "completed": completed,
        "failed": failed,
        "extracted_total": extracted_total,
        "results": results,
        "yt_auth_issue": yt_auth_issue,
    }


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
    completed = _download_artifact_zip_to_disk(
        target["archive_download_url"],
        token,
        tmp_zip,
        expected_size=expected_bytes,
        on_progress=_on_zip_progress,
        cancel_check=cancel_check,
    )
    if not completed:
        tmp_zip.with_suffix(".zip.part").unlink(missing_ok=True)
        return None
    _report("downloading", 96.0, "Auto-unzipping into downloaded_videos...")
    try:
        _extract_zip_from_disk(
            tmp_zip,
            dest_dir,
            skip_names={"_cloud_meta.json"},
            on_meta=lambda m: meta.update(m),
        )
    except Exception:
        # Keep ZIP on disk if unzip fails so user does not lose the download
        raise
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


def dispatch_cloud_videos_only(
    items: list[Dict[str, Any]],
    channel_id: str = "",
    subfolder_per_video: bool = False,
    max_height: Optional[int] = None,
    logger_fn: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """
    Fire-and-forget dispatch: launch 1 GitHub Actions runner per video and return immediately.
    Your Mac can sleep or shut down right after; finished clips stay stored as GitHub artifacts
    for 7 days until you run `--collect-pending` to download & unzip them.
    """
    log_fn = logger_fn or (lambda msg: print(msg, flush=True))
    cfg = load_cloud_config()
    repo = str(cfg.get("repo", DEFAULT_REPO))
    workflow = str(cfg.get("workflow", DEFAULT_WORKFLOW))
    ref = str(cfg.get("ref", DEFAULT_REF))
    token = os.environ.get("GITHUB_TOKEN", "").strip() or str(cfg.get("github_token", "")).strip()
    if not token:
        raise RuntimeError("No GitHub token configured in mycliper/.github_cloud_config.json or GITHUB_TOKEN env.")

    eff_max_height = int(max_height if max_height is not None else cfg.get("max_height", 1080))
    valid_items = [
        it for it in items
        if str(it.get("url", "")).strip() and str(it.get("timestamps", "")).strip()
    ]
    if not valid_items:
        return {"ok": True, "dispatched": 0, "runs": []}

    sync_cookies_to_github(cfg)
    dispatched: list[Dict[str, Any]] = []
    for it in valid_items:
        url = str(it.get("url", "")).strip()
        title = str(it.get("title") or url).strip()
        ts = str(it.get("timestamps", "")).strip()
        job_id = f"{re.sub(r'[^a-zA-Z0-9_-]+', '', channel_id) or 'ch'}-{uuid.uuid4().hex[:8]}"
        existing_ids: Set[int] = set()
        try:
            existing_ids = {int(r.get("id", 0) or 0) for r in _list_recent_runs(repo, workflow, token, per_page=30)}
        except Exception:
            pass
        started_at = time.time()
        trigger_workflow(
            repo=repo,
            workflow=workflow,
            ref=ref,
            token=token,
            video_url=url,
            timestamps=ts,
            video_title=title,
            subfolder_per_video=subfolder_per_video,
            channel_id=channel_id,
            job_id=job_id,
            max_height=eff_max_height,
            no_whisper=True,
        )
        run = None
        for _ in range(15):
            time.sleep(2)
            runs = _list_recent_runs(repo, workflow, token, per_page=30)
            matched = next(
                (r for r in runs if job_id in str(r.get("display_title", "") or r.get("name", ""))),
                None,
            )
            if matched and int(matched.get("id", 0) or 0) not in existing_ids:
                run = matched
                break
            fb = find_latest_run(repo, workflow, token, after_ts=started_at, exclude_ids=existing_ids, claim=True)
            if fb:
                run = fb
                break
        rid = int(run["id"]) if run else 0
        if rid:
            _record_run_state(
                rid,
                job_id=job_id,
                channel_id=channel_id,
                video_url=url,
                video_title=title,
                attempt=1,
                max_retries=1,
                status=str(run.get("status") or "queued"),
            )
        log_fn(f"[Cloud] Dispatched '{_short_video_label(title)}' -> Run #{rid or '?'} (safe to close PC; stored 7d on GitHub)")
        dispatched.append({"url": url, "title": title, "job_id": job_id, "run_id": rid})
    return {"ok": True, "dispatched": len(dispatched), "runs": dispatched}


def collect_pending_cloud_artifacts(
    channel_id: str = "",
    dest_dir_override: Optional[Path] = None,
    force_fresh: bool = True,
    logger_fn: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """
    Download & unzip all finished GitHub Actions clip artifacts that are still stored
    on GitHub (not expired and not yet extracted locally). Marks matching queue items
    in `yt-studio-bot/channel_queues.json` as `clipped` and deletes each GitHub artifact
    only after clean extraction.
    """
    log_fn = logger_fn or (lambda msg: print(msg, flush=True))
    cfg = load_cloud_config()
    repo = str(cfg.get("repo", DEFAULT_REPO))
    workflow = str(cfg.get("workflow", DEFAULT_WORKFLOW))
    token = os.environ.get("GITHUB_TOKEN", "").strip() or str(cfg.get("github_token", "")).strip()
    if not token:
        raise RuntimeError("No GitHub token configured.")

    cq_path = BASE_DIR.parent / "costome thumbnial" / "yt-studio-bot" / "channel_queues.json"
    queues: Dict[str, Any] = {}
    if cq_path.exists():
        try:
            queues = json.loads(cq_path.read_text(encoding="utf-8")).get("queues", {})
        except Exception:
            queues = {}

    meta_map: Dict[int, Dict[str, Any]] = {}
    if RUNS_STATE_FILE.exists():
        try:
            raw_runs = json.loads(RUNS_STATE_FILE.read_text(encoding="utf-8")).get("runs", {})
            meta_map = {int(k): v for k, v in raw_runs.items() if str(k).isdigit() and isinstance(v, dict)}
        except Exception:
            meta_map = {}

    recent_runs = _list_recent_runs(repo, workflow, token, per_page=50)
    collected: list[Dict[str, Any]] = []
    default_dest = resolve_local_output_dir(cfg)

    for run in recent_runs:
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            continue
        rid = int(run.get("id", 0) or 0)
        if not rid:
            continue
        meta = meta_map.get(rid, {})
        if int(meta.get("extracted", 0) or 0) > 0:
            continue
        r_ch = str(meta.get("channel_id") or "")
        if channel_id and r_ch and r_ch != channel_id:
            continue

        # Check whether an unexpired artifact still exists on GitHub
        try:
            art_data = json.loads(
                _gh_request(f"https://api.github.com/repos/{repo}/actions/runs/{rid}/artifacts", token).decode("utf-8")
            )
            artifacts = [
                a for a in art_data.get("artifacts", [])
                if not a.get("expired")
                and (a.get("name") == ARTIFACT_NAME or str(a.get("name", "")).startswith(f"{ARTIFACT_NAME}-"))
            ]
        except Exception:
            continue
        if not artifacts:
            continue

        q_info = queues.get(r_ch) or (queues.get(channel_id) if channel_id else {}) or {}
        out_dir = Path(dest_dir_override or q_info.get("output_folder") or default_dest).expanduser()
        out_dir.mkdir(parents=True, exist_ok=True)
        art_name = str(artifacts[0].get("name") or "")
        label = _short_video_label(str(meta.get("video_title") or art_name or f"Run #{rid}"))
        log_fn(f"[Collect] Downloading stored artifact for '{label}' (Run #{rid}) -> {out_dir}")
        try:
            cnt = download_and_extract_artifact(repo, rid, token, out_dir, artifact_name=art_name, force_fresh=force_fresh)
        except Exception as exc:
            log_fn(f"[Collect] ERROR collecting Run #{rid}: {exc}")
            collected.append({"run_id": rid, "ok": False, "extracted": 0, "error": str(exc)})
            continue
        if cnt > 0:
            _record_run_state(rid, status="completed", conclusion="success", extracted=cnt, error_summary="")
            v_url = str(meta.get("video_url") or "").strip()
            if v_url and r_ch and cq_path.exists():
                try:
                    doc = json.loads(cq_path.read_text(encoding="utf-8"))
                    for it in doc.get("queues", {}).get(r_ch, {}).get("items", []):
                        if str(it.get("url", "")).strip() == v_url:
                            it["status"] = "clipped"
                    tmp = cq_path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
                    os.replace(tmp, cq_path)
                except Exception:
                    pass
            log_fn(f"[Collect] OK — {cnt} file(s) extracted for '{label}' (Run #{rid})")
            collected.append({"run_id": rid, "ok": True, "extracted": cnt, "title": label})

    return {
        "ok": True,
        "collected": sum(1 for c in collected if c.get("ok")),
        "failed": sum(1 for c in collected if not c.get("ok")),
        "items": collected,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run MyCliper on GitHub Actions fast internet and auto-unzip clips.")
    parser.add_argument("--url", type=str, default="", help="Optional single YouTube URL")
    parser.add_argument("--timestamps", type=str, default="", help="Optional timestamps for --url")
    parser.add_argument("--force", action="store_true", help="Re-clip items even if already marked clipped")
    parser.add_argument("--output", type=str, default="", help="Override local unzip destination folder")
    parser.add_argument("--latest-only", action="store_true", help="Only download & unzip the latest completed run")
    parser.add_argument("--run-id", type=int, default=0, help="Download & unzip a specific GitHub Actions run ID (fresh)")
    parser.add_argument("--collect-pending", action="store_true", help="Download & unzip all finished clip artifacts still stored on GitHub")
    parser.add_argument("--dispatch-only", action="store_true", help="Dispatch jobs to GitHub and exit immediately (clips stay stored 7d on GitHub)")
    parser.add_argument("--open-login", action="store_true", help="Open MyCliper YouTube login browser locally to refresh cookies.txt")
    parser.add_argument("--sync-cookies", action="store_true", help="Force-sync local cookies.txt to GitHub Actions secret YT_COOKIES_TXT")
    parser.add_argument("--push-template", action="store_true", help="Export & push portable cloud_clipper_config.json (+ cloud_assets/) to GitHub")
    parser.add_argument("--channel", type=str, default="", help="Channel ID in yt-studio-bot/channel_queues.json (dispatches 1 runner per video)")
    parser.add_argument("--max-retries", type=int, default=3, help="Retry attempts per failed video on GitHub")
    args = parser.parse_args()

    if args.open_login:
        from yt_downloader import launch_youtube_login_browser
        ok, msg = launch_youtube_login_browser()
        print(f"[CloudRunner] {msg}")
        if ok:
            sync_cookies_to_github(force=True)
        return

    if args.push_template:
        ok, msg = push_template_to_github()
        print(f"[CloudRunner] {msg}")
        sys.exit(0 if ok else 1)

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

    if args.run_id:
        cnt = download_and_extract_artifact(repo, int(args.run_id), token, dest_dir, force_fresh=True)
        if cnt > 0:
            _record_run_state(int(args.run_id), status="completed", conclusion="success", extracted=cnt, error_summary="")
            print(f"[CloudRunner] DONE! Extracted {cnt} file(s) from Run #{args.run_id} -> {dest_dir}")
            sys.exit(0)
        print(f"[CloudRunner] No files extracted from Run #{args.run_id}.")
        sys.exit(1)

    if args.collect_pending:
        out_ovr = Path(args.output).expanduser() if args.output else None
        res = collect_pending_cloud_artifacts(channel_id=args.channel, dest_dir_override=out_ovr, force_fresh=True)
        print(f"[CloudRunner] Collected {res['collected']} run(s), {res['failed']} failed.")
        sys.exit(0 if res["failed"] == 0 else 1)

    if args.channel:
        cq_path = BASE_DIR.parent / "costome thumbnial" / "yt-studio-bot" / "channel_queues.json"
        if not cq_path.exists():
            print(f"[CloudRunner] channel_queues.json not found at {cq_path}")
            sys.exit(1)
        doc = json.loads(cq_path.read_text(encoding="utf-8"))
        q = doc.get("queues", {}).get(args.channel)
        if not q:
            print(f"[CloudRunner] Channel '{args.channel}' not found in channel_queues.json")
            sys.exit(1)
        pending = [
            it for it in q.get("items", [])
            if str(it.get("url", "")).strip()
            and str(it.get("timestamps", "")).strip()
            and (args.force or str(it.get("status", "ready")).lower() != "clipped")
        ]
        target_dir = Path(args.output or q.get("output_folder") or dest_dir).expanduser()
        if args.dispatch_only:
            res = dispatch_cloud_videos_only(
                items=pending,
                channel_id=args.channel,
                subfolder_per_video=bool(q.get("subfolder_per_video", False)),
            )
            print(f"[CloudRunner] Dispatched {res['dispatched']} video(s). Close your PC anytime; run --collect-pending later.")
            sys.exit(0 if res.get("ok") else 1)
        res = dispatch_and_collect_cloud_videos(
            items=pending,
            dest_dir=target_dir,
            channel_id=args.channel,
            subfolder_per_video=bool(q.get("subfolder_per_video", False)),
            max_retries=args.max_retries,
        )
        sys.exit(0 if res.get("ok") else 1)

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
