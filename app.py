"""My Video Downloader — FastAPI + yt-dlp.

Job-based downloads so a long download never blocks the browser, disk
housekeeping so a small free instance cannot fill up, and honest Arabic
errors when a site refuses.

No anti-bot circumvention: no cookies, no user-agent spoofing, no proxies,
no referer tricks. If a site refuses, the app reports the refusal.
"""

from __future__ import annotations

import ipaddress
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import uuid
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse, urljoin

import requests
import yt_dlp
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, HttpUrl

APP_VERSION = "2.1.0"

BASE = Path(__file__).resolve().parent
DOWNLOADS = Path(os.environ.get("DOWNLOADS_DIR") or (BASE / "downloads")).resolve()
DOWNLOADS.mkdir(parents=True, exist_ok=True)


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# Limits tuned for a 512 MB free web instance.
FILE_TTL_SECONDS = _int_env("FILE_TTL_SECONDS", 2 * 3600)        # files live 2 hours
MAX_STORAGE_MB = _int_env("MAX_STORAGE_MB", 350)                 # folder cap (oldest files go first)
MIN_FREE_MB = _int_env("MIN_FREE_MB", 40)                        # keep this much disk free
MAX_CONCURRENT = max(1, _int_env("MAX_CONCURRENT_DOWNLOADS", 2))
MAX_ACTIVE_JOBS = max(2, _int_env("MAX_ACTIVE_JOBS", 8))
JOB_TTL_SECONDS = FILE_TTL_SECONDS + 1800
CLEANUP_INTERVAL_SECONDS = _int_env("CLEANUP_INTERVAL_SECONDS", 120)

MAX_STORAGE_BYTES = MAX_STORAGE_MB * 1024 * 1024
MIN_FREE_BYTES = MIN_FREE_MB * 1024 * 1024
TARGET_STORAGE_BYTES = int(MAX_STORAGE_BYTES * 0.8)

# There is no maximum file size: long videos are allowed through. What is
# guarded is the instance actually running out of disk or memory mid-download,
# which fails the job with a clear message instead of hanging or filling the disk.


# --------------------------------------------------------------------------
# ffmpeg detection
# --------------------------------------------------------------------------
def find_ffmpeg() -> Optional[str]:
    """Return the ffmpeg path if a working binary is available."""
    if (os.environ.get("DISABLE_FFMPEG") or "").strip().lower() in ("1", "true", "yes"):
        return None
    candidates: List[str] = []
    env_path = os.environ.get("FFMPEG_LOCATION") or os.environ.get("FFMPEG_BINARY")
    if env_path:
        found = shutil.which(env_path)
        if found:
            candidates.append(found)
        elif Path(env_path).is_file():
            candidates.append(env_path)
    found = shutil.which("ffmpeg")
    if found:
        candidates.append(found)
    candidates += ["/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/opt/homebrew/bin/ffmpeg"]
    for cand in candidates:
        try:
            proc = subprocess.run(
                [cand, "-version"], capture_output=True, timeout=10, check=False
            )
            if proc.returncode == 0:
                return cand
        except Exception:
            continue
    return None


FFMPEG_PATH = find_ffmpeg()
HAS_FFMPEG = FFMPEG_PATH is not None


def ffmpeg_version() -> Optional[str]:
    if not FFMPEG_PATH:
        return None
    try:
        out = subprocess.run(
            [FFMPEG_PATH, "-version"], capture_output=True, timeout=10, check=False
        ).stdout.decode("utf-8", "replace")
        first = out.splitlines()[0] if out else ""
        return first[:120] or None
    except Exception:
        return None


# --------------------------------------------------------------------------
# Arabic error messages
# --------------------------------------------------------------------------
class DownloadCancelled(Exception):
    pass


class UserFacingError(Exception):
    """An error whose message is already written for the user."""


class JobAbort(Exception):
    """Raised from inside a yt-dlp hook; the job carries the message."""


OUT_OF_SPACE_MESSAGE = (
    "انتهت مساحة الخادم أثناء التنزيل. الملف كبير على المساحة المتاحة في النسخة المجانية، "
    "لذلك أُلغي التنزيل وحُذفت الملفات الجزئية. جرّبي جودة أقل أو احذفي ملفات قديمة ثم أعيدي المحاولة."
)
OUT_OF_MEMORY_MESSAGE = (
    "الذاكرة غير كافية على الخادم لهذا التنزيل. النسخة المجانية محدودة الذاكرة، "
    "فأُلغي التنزيل ونُظّفت ملفاته الجزئية. جرّبي جودة أقل أو دمجاً أخف."
)


ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def clean_error_text(exc: BaseException) -> str:
    text = ANSI_RE.sub("", str(exc))
    text = text.replace("\r", " ").replace("\n", " ")
    text = re.sub(r"^ERROR:\s*", "", text.strip())
    text = re.sub(r"\s+", " ", text).strip()
    return text[:300]


def arabic_error(exc: BaseException) -> str:
    """Turn a yt-dlp/OS error into an Arabic sentence that says what happened."""
    if isinstance(exc, UserFacingError):
        return str(exc)
    if isinstance(exc, MemoryError):
        return OUT_OF_MEMORY_MESSAGE
    raw = clean_error_text(exc)
    low = raw.lower()

    def has(*needles: str) -> bool:
        return any(n in low for n in needles)

    if has("403", "forbidden", "access denied", "http error 403"):
        return "الموقع رفض الطلب (403). لا يتجاوز التطبيق منع المواقع، جرّبي رابطاً آخر أو مصدراً يسمح بالتنزيل."
    if has("429", "too many requests"):
        return "الموقع طلب الانتظار (429) بعد طلبات كثيرة. جرّبي بعد قليل."
    if has("404", "not found"):
        return "الرابط غير موجود (404). تأكدي أن الصفحة ما زالت متاحة."
    if has("410", "gone"):
        return "الرابط لم يعد موجوداً (410)."
    if has("401", "407", "unauthorized", "authentication"):
        return "الموقع يحتاج تسجيل دخول. التطبيق لا يستخدم حسابات المواقع، ولا يدعم المحتوى الخاص."
    if has("private video", "this video is private", "login required", "sign in to", "members-only", "premium"):
        return "الفيديو خاص أو يحتاج تسجيل دخول، والتطبيق لا يستخدم حسابات المواقع."
    if has("no space left", "disk full", "enospc", "errno 28", "not enough space"):
        return OUT_OF_SPACE_MESSAGE
    if has("cannot allocate memory", "out of memory", "memoryerror", "oom", "killed"):
        return OUT_OF_MEMORY_MESSAGE
    if has("drm", "protected by drm"):
        return "المحتوى محمي بـ DRM ولا يمكن تنزيله."
    if has("max-filesize", "larger than max-filesize", "file is larger"):
        return "الملف أكبر من الحد المسموح في هذا الخادم."
    if has("ffmpeg", "ffprobe", "you have requested merging", "merging of multiple formats"):
        if not HAS_FFMPEG:
            return "هذه الجودة تحتاج ffmpeg للدمج أو التحويل، وهو غير متاح على الخادم. اختاري جودة بصيغة واحدة فيها صوت."
        return "تعذر الدمج بواسطة ffmpeg. جرّبي جودة أخرى."
    if has("unsupported url", "no suitable extractor", "is not a valid url"):
        return "هذا الرابط غير مدعوم. جرّبي رابط فيديو مباشر (mp4/m3u8) أو موقعاً معروفاً."
    if has("no video formats found", "requested format is not available", "no formats found"):
        return "لا توجد صيغة فيديو قابلة للتنزيل هنا، أو أن الجودة المختارة لم تعد متاحة. جرّبي جودة أخرى."
    if has("timed out", "timeout", "read operation timed out"):
        return "انتهت مهلة الاتصال بالموقع. جرّبي مرة أخرى."
    if has("unable to download video data", "connection reset", "connection aborted", "temporary failure", "network is unreachable"):
        return "انقطعت الاتصال أثناء التنزيل من الموقع. جرّبي مرة أخرى."
    if has("geo", "not available in your country", "blocked in your country"):
        return "المحتوى غير متاح في منطقة الخادم."
    if has("live event", "is live", "premieres in"):
        return "هذا بث مباشر أو عرض لم يبدأ بعد، ولا يمكن تنزيله الآن."
    if has("playlist"):
        return "هذا رابط قائمة تشغيل، والتطبيق ينزّل فيديو واحداً فقط. استخدمي رابط الفيديو نفسه."
    if has("certificate", "ssl"):
        return "تعذر التحقق من شهادة الموقع (SSL)."
    if has("disk", "no space left"):
        return "لا توجد مساحة كافية على الخادم الآن. جرّبي بعد قليل."
    return f"تعذر إتمام الطلب: {raw}" if raw else "تعذر إتمام الطلب لسبب غير معروف."


def human_size(num: Optional[float]) -> str:
    if not num:
        return "غير معروف"
    value = float(num)
    for unit in ("بايت", "كيلوبايت", "ميجابايت", "جيجابايت"):
        if value < 1024 or unit == "جيجابايت":
            if unit == "بايت":
                return f"{int(value)} بايت"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} جيجابايت"


# --------------------------------------------------------------------------
# URL validation (also stops the server from being used to reach local IPs)
# --------------------------------------------------------------------------
def validate_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "يرجى إدخال رابط HTTP أو HTTPS صالح.")
    host = parsed.hostname.strip().lower()
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        raise HTTPException(400, "هذا العنوان غير مسموح.")
    try:
        addresses = socket.getaddrinfo(host, None)
    except Exception:
        raise HTTPException(400, "تعذر التحقق من عنوان الموقع. تأكدي من الرابط.")
    for item in addresses:
        try:
            ip = ipaddress.ip_address(item[4][0])
        except ValueError:
            raise HTTPException(400, "هذا العنوان غير مسموح.")
        if not ip.is_global:
            raise HTTPException(400, "هذا العنوان غير مسموح.")


# --------------------------------------------------------------------------
# Jobs
# --------------------------------------------------------------------------
ACTIVE_STATUSES = {"queued", "starting", "downloading", "processing"}


@dataclass
class Job:
    id: str
    url: str
    format_id: Optional[str]
    status: str = "queued"
    percent: float = 0.0
    phase: Optional[str] = None
    phase_percent: float = 0.0
    phase_index: int = 0
    speed: Optional[float] = None
    eta: Optional[int] = None
    downloaded_bytes: int = 0
    total_bytes: Optional[int] = None
    expected_size: Optional[int] = None
    size: Optional[int] = None
    title: Optional[str] = None
    filename: Optional[str] = None
    error: Optional[str] = None
    note: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    cancel: threading.Event = field(default_factory=threading.Event)
    abort_message: Optional[str] = None
    _seen_files: List[str] = field(default_factory=list)
    _last_disk_check: float = 0.0

    @property
    def prefix(self) -> str:
        return f"{self.id}_"

    def to_dict(self) -> Dict[str, Any]:
        active = self.status in ACTIVE_STATUSES
        return {
            "job_id": self.id,
            "status": self.status,
            "percent": round(self.percent, 1) if self.status != "done" else 100.0,
            "phase": self.phase,
            "phase_percent": round(self.phase_percent, 1),
            "speed": round(self.speed) if self.speed else None,
            "speed_text": f"{self.speed / 1048576:.1f} ميجابايت/ث" if self.speed else None,
            "eta": int(self.eta) if self.eta else None,
            "downloaded_bytes": self.downloaded_bytes,
            "total_bytes": self.total_bytes,
            "expected_size": self.expected_size,
            "expected_size_text": human_size(self.expected_size) if self.expected_size else None,
            "size": self.size,
            "size_text": human_size(self.size) if self.size else None,
            "title": self.title,
            "filename": self.filename,
            "download_url": f"/api/file/{self.filename}" if self.filename else None,
            "error": self.error,
            "note": self.note,
            "can_cancel": active and self.status != "processing",
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


class JobManager:
    def __init__(self) -> None:
        self.jobs: Dict[str, Job] = {}
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=MAX_CONCURRENT, thread_name_prefix="dl")

    def active_count(self) -> int:
        with self.lock:
            return sum(1 for j in self.jobs.values() if j.status in ACTIVE_STATUSES)

    def create(self, url: str, format_id: Optional[str]) -> Job:
        with self.lock:
            if self.active_count() >= MAX_ACTIVE_JOBS:
                raise HTTPException(429, "الخادم مشغول بتنزيلات أخرى الآن. جرّبي بعد قليل.")
            job = Job(id=uuid.uuid4().hex[:16], url=url, format_id=format_id)
            self.jobs[job.id] = job
        self.pool.submit(self._run, job)
        return job

    def get(self, job_id: str) -> Job:
        with self.lock:
            job = self.jobs.get(job_id)
        if not job:
            raise HTTPException(404, "لا يوجد تنزيل بهذا المعرّف. قد يكون انتهى وحُذف.")
        return job

    # -- worker ------------------------------------------------------------
    def _progress_hook(self, job: Job):
        def hook(data: Dict[str, Any]) -> None:
            if job.cancel.is_set():
                raise DownloadCancelled()
            now = time.time()
            if now - job._last_disk_check > 2:
                job._last_disk_check = now
                if free_disk_bytes() < MIN_FREE_BYTES:
                    job.abort_message = OUT_OF_SPACE_MESSAGE
                    raise JobAbort()
            status = data.get("status")
            info = data.get("info_dict") or {}
            if status == "downloading":
                job.status = "downloading"
                filename = data.get("filename") or ""
                if filename and filename not in job._seen_files:
                    job._seen_files.append(filename)
                    job.phase_index = len(job._seen_files) - 1
                vcodec = info.get("vcodec")
                acodec = info.get("acodec")
                if acodec == "none" and vcodec not in (None, "none"):
                    job.phase = "video"
                elif vcodec == "none" and acodec not in (None, "none"):
                    job.phase = "audio"
                else:
                    job.phase = "file"

                total = data.get("total_bytes") or data.get("total_bytes_estimate")
                done = int(data.get("downloaded_bytes") or 0)
                job.downloaded_bytes = done
                job.total_bytes = int(total) if total else None
                if total:
                    pct = min(100.0, done * 100.0 / float(total))
                else:
                    pct = _parse_percent(data.get("_percent_str"))
                job.phase_percent = pct
                merged = job.format_id and "+" in job.format_id
                if merged:
                    # two phases: the media track, then the audio track
                    if job.phase_index == 0:
                        job.percent = pct * 0.9
                    else:
                        job.percent = 90.0 + pct * 0.09
                else:
                    job.percent = pct
                job.speed = data.get("speed")
                job.eta = data.get("eta")
            elif status == "finished":
                job.phase_percent = 100.0
                job.status = "processing"
                job.percent = 99.0
                job.speed = None
                job.eta = 0
                if job.cancel.is_set():
                    raise DownloadCancelled()
        return hook

    def _opts(self, job: Job) -> Dict[str, Any]:
        outtmpl = str(DOWNLOADS / f"{job.prefix}%(title).80s.%(ext)s")
        opts: Dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "outtmpl": outtmpl,
            "restrictfilenames": True,
            "windowsfilenames": True,
            "trim_file_name": 90,
            "socket_timeout": 20,
            "retries": 2,
            "fragment_retries": 2,
            "concurrent_fragment_downloads": 1,
            "keepvideo": False,
            "overwrites": True,
            "continuedl": False,
            "progress_hooks": [self._progress_hook(job)],
            # deliberately no cookie jar, no UA override, no proxy, no referer
        }
        if FFMPEG_PATH:
            opts["ffmpeg_location"] = FFMPEG_PATH
        fmt = job.format_id
        if not fmt:
            fmt = "bv*+ba/b" if HAS_FFMPEG else "b[ext=mp4]/b"
        opts["format"] = fmt
        if HAS_FFMPEG:
            opts["merge_output_format"] = "mp4"
        return opts

    def _run(self, job: Job) -> None:
        try:
            if job.cancel.is_set():
                raise DownloadCancelled()
            job.status = "starting"
            job.started_at = time.time()

            info = self._inspect(job.url)
            job.title = info.get("title")
            size, fmt = estimate_size(info, job.format_id)
            job.expected_size = int(size) if size else None

            audio_only_available = any(
                (f.get("vcodec") in (None, "none")) and (f.get("acodec") not in (None, "none"))
                for f in (info.get("formats") or [])
            )
            if not HAS_FFMPEG:
                if (
                    audio_only_available
                    and fmt
                    and fmt.get("vcodec") not in (None, "none")
                    and fmt.get("acodec") in (None, "none")
                ):
                    raise UserFacingError(
                        "هذه الجودة فيديو فقط وتحتاج ffmpeg للدمج، وffmpeg غير متاح على الخادم. "
                        "اختاري جودة فيها صوت."
                    )
                job.note = "ffmpeg غير متاح على الخادم، لذلك يُنزَّل ملف واحد بصيغة واحدة بدون دمج أو تحويل."

            ensure_free_space(job)

            if job.cancel.is_set():
                raise DownloadCancelled()

            with yt_dlp.YoutubeDL(self._opts(job)) as ydl:
                ydl.download([job.url])

            files = self._collect_files(job)
            if job.cancel.is_set():
                for f in files:
                    _unlink(f)
                raise DownloadCancelled()
            if not files:
                raise UserFacingError("اكتمل التنزيل لكن لم يُعثر على الملف الناتج. جرّبي مرة أخرى.")

            files.sort(key=lambda p: p.stat().st_size, reverse=True)
            final = files[0]
            for extra in files[1:]:
                if extra.suffix in (".part", ".ytdl", ".temp"):
                    _unlink(extra)
            job.filename = final.name
            job.size = final.stat().st_size
            job.percent = 100.0
            job.status = "done"
            job.finished_at = time.time()
            job.eta = 0
            job.speed = None
        except Exception as exc:  # noqa: BLE001 - every failure becomes a message
            if job.cancel.is_set() or isinstance(exc, DownloadCancelled):
                job.status = "canceled"
                job.error = "أُلغي التنزيل."
            elif job.abort_message:
                job.status = "error"
                job.error = job.abort_message
            elif isinstance(exc, (UserFacingError, HTTPException)):
                job.status = "error"
                job.error = str(getattr(exc, "detail", None) or exc)
            else:
                job.status = "error"
                job.error = arabic_error(exc)
            job.finished_at = time.time()
            job.speed = None
            job.eta = 0
            for f in self._collect_files(job):
                _unlink(f)

    def _collect_files(self, job: Job) -> List[Path]:
        try:
            return [p for p in DOWNLOADS.glob(f"{job.prefix}*") if p.is_file()]
        except OSError:
            return []

    def _inspect(self, url: str) -> Dict[str, Any]:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "socket_timeout": 20,
        }
        if FFMPEG_PATH:
            opts["ffmpeg_location"] = FFMPEG_PATH
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False) or {}


def _parse_percent(text: Any) -> float:
    if not text:
        return 0.0
    m = re.search(r"([\d.]+)%", str(text))
    try:
        return float(m.group(1)) if m else 0.0
    except ValueError:
        return 0.0


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def free_disk_bytes() -> int:
    try:
        return shutil.disk_usage(str(DOWNLOADS)).free
    except OSError:
        return 0


def ensure_free_space(job: Job) -> None:
    """Make room before a download starts; refuse clearly if there is none."""
    if free_disk_bytes() >= MIN_FREE_BYTES:
        return
    try:
        cleanup_once()
    except Exception:
        pass
    free = free_disk_bytes()
    if free < MIN_FREE_BYTES:
        job.abort_message = (
            f"لا توجد مساحة كافية على الخادم الآن (المتبقي {human_size(free)}). "
            "احذفي ملفات قديمة أو جرّبي بعد قليل."
        )
        raise JobAbort()


def _size_of(fmt: Dict[str, Any]) -> int:
    value = fmt.get("filesize") or fmt.get("filesize_approx") or 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def estimate_size(info: Dict[str, Any], format_id: Optional[str]):
    """Best-effort expected size for the requested quality."""
    formats = info.get("formats") or []
    if format_id and "+" not in format_id and "/" not in format_id:
        for f in formats:
            if str(f.get("format_id")) == format_id:
                return _size_of(f), f
        return 0, None
    videos = [f for f in formats if f.get("vcodec") not in (None, "none")]
    audios = [f for f in formats if f.get("acodec") not in (None, "none")]
    merged_videos = [f for f in videos if f.get("acodec") not in (None, "none")]
    if merged_videos and not HAS_FFMPEG:
        best = max(merged_videos, key=lambda f: ((f.get("height") or 0), _size_of(f)))
        return _size_of(best), best
    video_only = [f for f in videos if f.get("acodec") in (None, "none")]
    if video_only:
        best = max(video_only, key=lambda f: ((f.get("height") or 0), _size_of(f)))
        total = _size_of(best)
        audio_only = [f for f in audios if f.get("vcodec") in (None, "none")]
        if audio_only:
            total += _size_of(max(audio_only, key=_size_of))
        return total, best
    if videos:
        best = max(videos, key=lambda f: ((f.get("height") or 0), _size_of(f)))
        return _size_of(best), best
    return 0, None


manager = JobManager()


# --------------------------------------------------------------------------
# Housekeeping: file expiry + folder cap
# --------------------------------------------------------------------------
def _folder_bytes() -> int:
    total = 0
    try:
        for p in DOWNLOADS.iterdir():
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def cleanup_once(now: Optional[float] = None) -> Dict[str, int]:
    """Delete expired files, enforce the folder cap, forget old jobs."""
    now = now or time.time()
    removed = 0
    freed = 0

    with manager.lock:
        jobs = list(manager.jobs.values())
        active_prefixes = {j.prefix for j in jobs if j.status in ACTIVE_STATUSES}

    referenced = {j.filename for j in jobs if j.filename}

    def is_active_partial(path: Path) -> bool:
        return any(path.name.startswith(pref) for pref in active_prefixes)

    try:
        entries = [p for p in DOWNLOADS.iterdir() if p.is_file()]
    except OSError:
        entries = []

    # 1. expired files (never touch a download that is still running)
    for p in entries:
        if is_active_partial(p):
            continue
        try:
            age = now - p.stat().st_mtime
        except OSError:
            continue
        if age > FILE_TTL_SECONDS:
            size = p.stat().st_size if p.exists() else 0
            _unlink(p)
            if not p.exists():
                removed += 1
                freed += size

    # 2. folder cap: drop the oldest files until under the target
    total = _folder_bytes()
    if total > MAX_STORAGE_BYTES:
        remaining = [p for p in entries if p.exists() and not is_active_partial(p)]
        remaining.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0)
        for p in remaining:
            if total <= TARGET_STORAGE_BYTES:
                break
            size = p.stat().st_size if p.exists() else 0
            _unlink(p)
            if not p.exists():
                total -= size
                removed += 1
                freed += size

    # 3. mark jobs whose file is gone as expired, and forget old jobs
    dropped = 0
    with manager.lock:
        for job_id, job in list(manager.jobs.items()):
            if job.status in ACTIVE_STATUSES:
                continue
            finished = job.finished_at or job.created_at
            file_gone = bool(job.filename) and not (DOWNLOADS / job.filename).exists()
            if file_gone:
                if job.status == "done":
                    job.status = "expired"
                    job.error = "انتهت صلاحية الملف وحُذف من الخادم. أعيدي التنزيل."
                    job.finished_at = now
                elif now - finished > 60:
                    manager.jobs.pop(job_id, None)
                    dropped += 1
            elif now - finished > JOB_TTL_SECONDS:
                manager.jobs.pop(job_id, None)
                dropped += 1

    return {"files_removed": removed, "bytes_freed": freed, "jobs_dropped": dropped}


def _cleanup_loop() -> None:
    while True:
        try:
            time.sleep(CLEANUP_INTERVAL_SECONDS)
            cleanup_once()
        except Exception:
            time.sleep(30)


threading.Thread(target=_cleanup_loop, name="cleanup", daemon=True).start()



# --------------------------------------------------------------------------
# Read-only page diagnostics (no DRM bypass, login, cookies or proxy)
# --------------------------------------------------------------------------
class _MediaHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: List[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        values = dict(attrs)
        if tag.lower() in ("video", "source", "iframe"):
            for key in ("src", "data-src"):
                value = values.get(key)
                if value:
                    self.links.append((value.strip(), tag.lower()))


def _media_kind(url: str) -> Optional[str]:
    path = urlparse(url).path.lower()
    if path.endswith(".m3u8"):
        return "HLS (m3u8)"
    if path.endswith(".mpd"):
        return "DASH (mpd)"
    if path.endswith((".mp4", ".m4v", ".webm", ".mov")):
        return "ملف فيديو مباشر"
    return None


def diagnose_page(url: str) -> Dict[str, Any]:
    """Fetch only the public page HTML and report visible media references."""
    current = url
    response = None
    try:
        for _ in range(4):
            validate_url(current)
            response = requests.get(
                current,
                headers={"Accept": "text/html,application/xhtml+xml"},
                timeout=(8, 15),
                allow_redirects=False,
                stream=True,
            )
            if response.is_redirect or response.is_permanent_redirect:
                location = response.headers.get("Location")
                response.close()
                if not location:
                    raise UserFacingError("الموقع أعاد تحويلًا بلا عنوان وجهة.")
                current = urljoin(current, location)
                continue
            break
        else:
            raise UserFacingError("عدد التحويلات بين الصفحات أكبر من المسموح.")
        status = response.status_code
        content_type = response.headers.get("Content-Type", "")
        if status >= 400:
            response.close()
            return {
                "page_status": status,
                "content_type": content_type,
                "final_host": urlparse(current).hostname,
                "candidates": [],
                "drm_hint": False,
                "message": (
                    "الموقع رفض طلب صفحة المشاهدة (403)."
                    if status == 403 else
                    "صفحة المشاهدة غير موجودة (404)."
                    if status == 404 else
                    f"السيرفر أعاد حالة HTTP {status}."
                ),
            }
        chunks = []
        total = 0
        for chunk in response.iter_content(chunk_size=16384):
            if not chunk:
                continue
            total += len(chunk)
            if total > 2 * 1024 * 1024:
                break
            chunks.append(chunk)
        response.close()
        raw = b"".join(chunks)
        encoding = response.encoding or "utf-8"
        html = raw.decode(encoding, "replace")
        parser = _MediaHTMLParser()
        parser.feed(html)
        found: Dict[str, Dict[str, str]] = {}
        raw_refs = list(parser.links)
        pattern = r"""(?:(?:https?:)?//|/)[^"'\s<>]+?\.(?:m3u8|mpd|mp4|m4v|webm|mov)(?:\?[^"'\s<>]*)?"""
        raw_refs.extend((match, "page source") for match in re.findall(pattern, html, re.I))
        for ref, origin in raw_refs:
            candidate = urljoin(current, ref.replace("\\/", "/"))
            parsed = urlparse(candidate)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                continue
            kind = _media_kind(candidate)
            if not kind:
                continue
            # Validate candidate host before reporting it; never request it here.
            try:
                validate_url(candidate)
            except HTTPException:
                continue
            key = parsed.scheme + "://" + parsed.netloc + parsed.path
            found[key] = {
                "kind": kind,
                "host": parsed.hostname or "",
                "path": parsed.path[-100:],
                "found_in": origin,
            }
        lower = html.lower()
        drm_hint = any(marker in lower for marker in (
            "widevine", "playready", "fairplay", "com.widevine", "cenc:"
        ))
        candidates = list(found.values())[:20]
        if status == 200 and not candidates:
            message = (
                "صفحة المشاهدة وصلت، لكن لم يظهر رابط فيديو مباشر في HTML الأولي. "
                "قد يكون المشغّل ينشئ المصدر بعد تشغيل JavaScript أو يطلبه من خدمة منفصلة."
            )
        elif candidates:
            message = "تم العثور على إشارات لمصادر فيديو داخل الصفحة. هذا لا يضمن أن الروابط ما زالت صالحة."
        else:
            message = "لم يمكن تحديد مصدر فيديو من الصفحة."
        return {
            "page_status": status,
            "content_type": content_type,
            "final_host": urlparse(current).hostname,
            "candidates": candidates,
            "drm_hint": drm_hint,
            "message": message,
            "truncated": total > 2 * 1024 * 1024,
        }
    except UserFacingError:
        raise
    except requests.RequestException as exc:
        raise UserFacingError("تعذر الوصول إلى صفحة المشاهدة من خادم التطبيق: " + clean_error_text(exc))
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------
app = FastAPI(title="My Video Downloader", version=APP_VERSION)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


# --------------------------------------------------------------------------
# Shared-secret gate
#
# The app is meant to be reachable from a phone on a public URL, so every
# request except the platform health probe needs a shared secret. The secret
# lives in the APP_TOKEN environment variable, never in the repo. Without it
# the app refuses to start rather than running open.
# --------------------------------------------------------------------------
APP_TOKEN = (os.environ.get("APP_TOKEN") or os.environ.get("APP_SECRET") or "").strip()
if not APP_TOKEN:
    raise SystemExit(
        "APP_TOKEN is not set, so this app refuses to start. "
        "Set APP_TOKEN to a long random value, then open the app once as "
        "https://<host>/?t=<that value> to sign this browser in."
    )

COOKIE_NAME = "vd_auth"
COOKIE_MAX_AGE = 60 * 60 * 24 * 365
# The platform's health probe cannot carry the secret; this path returns a
# bare 200 and no information about the app.
PUBLIC_PATHS = {"/healthz"}


class LockedPage(HTMLResponse):
    def __init__(self) -> None:
        super().__init__(
            """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>التطبيق محمي</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#101827;
color:#f5f7fb;font-family:system-ui,Tahoma,Arial,sans-serif;padding:24px}
main{max-width:520px;background:#192231;border:1px solid #354154;border-radius:20px;padding:24px}
h1{font-size:20px;margin:0 0 10px}p{line-height:1.9;color:#c3cede;margin:0}
</style></head><body><main>
<h1>التطبيق محمي</h1>
<p>افتحي الرابط الكامل الذي فيه المفتاح مرة واحدة من هذا المتصفح، وبعدها يعمل التطبيق عادي من نفس الجهاز.
<br><br>الرابط شكله: <span dir="ltr">https://&lt;العنوان&gt;/?t=&lt;المفتاح&gt;</span></p>
</main></body></html>""",
            status_code=401,
        )


def _supplied_token(request: Request):
    """Return (value, source) for the secret carried by this request."""
    value = request.query_params.get("t")
    if value:
        return value, "query"
    value = request.headers.get("x-app-token")
    if value:
        return value, "header"
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip(), "header"
    value = request.cookies.get(COOKIE_NAME)
    if value:
        return value, "cookie"
    return None, None


def _is_https(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").lower()
    return proto.split(",")[0].strip() == "https"


def _url_without_token(request: Request) -> str:
    pairs = [(k, v) for k, v in request.query_params.multi_items() if k != "t"]
    url = request.url.replace(query="")
    if pairs:
        from urllib.parse import urlencode

        url = url.replace(query=urlencode(pairs))
    return str(url)


@app.middleware("http")
async def require_token(request: Request, call_next):
    if request.url.path in PUBLIC_PATHS:
        return await call_next(request)
    value, source = _supplied_token(request)
    if value and secrets.compare_digest(value, APP_TOKEN):
        if source == "query":
            # Turn the one-time link into a cookie and drop the secret from the address bar.
            response = RedirectResponse(_url_without_token(request), status_code=303)
            response.set_cookie(
                COOKIE_NAME,
                APP_TOKEN,
                max_age=COOKIE_MAX_AGE,
                httponly=True,
                samesite="lax",
                secure=_is_https(request),
            )
            return response
        return await call_next(request)
    wants_html = "text/html" in (request.headers.get("accept") or "")
    if wants_html or request.url.path == "/":
        return LockedPage()
    return JSONResponse(
        {"detail": "هذا التطبيق محمي بمفتاح. افتحي الرابط الكامل مرة واحدة من هذا المتصفح."},
        status_code=401,
    )


@app.get("/healthz")
def healthz() -> Dict[str, bool]:
    return {"ok": True}


class InspectRequest(BaseModel):
    url: HttpUrl


class DownloadRequest(BaseModel):
    url: HttpUrl
    format_id: Optional[str] = None


class DiagnoseRequest(BaseModel):
    url: HttpUrl


FORMAT_ID_RE = re.compile(r"^[A-Za-z0-9_.+\-*/]{1,80}$")


@app.get("/", response_class=HTMLResponse)
def home() -> HTMLResponse:
    return HTMLResponse((BASE / "static" / "index.html").read_text(encoding="utf-8"))


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "version": APP_VERSION,
        "ffmpeg": HAS_FFMPEG,
        "ffmpeg_version": ffmpeg_version(),
        "max_storage_mb": MAX_STORAGE_MB,
        "min_free_mb": MIN_FREE_MB,
        "free_disk_mb": round(free_disk_bytes() / 1048576, 1),
        "file_ttl_seconds": FILE_TTL_SECONDS,
        "max_concurrent_downloads": MAX_CONCURRENT,
        "active_jobs": manager.active_count(),
        "storage_used_mb": round(_folder_bytes() / 1048576, 1),
    }


@app.post("/api/inspect")
def inspect(req: InspectRequest) -> Dict[str, Any]:
    url = str(req.url)
    validate_url(url)
    try:
        info = manager._inspect(url)
    except Exception as exc:
        raise HTTPException(422, arabic_error(exc))

    formats: List[Dict[str, Any]] = []
    has_audio_only = any(
        (f.get("vcodec") in (None, "none")) and (f.get("acodec") not in (None, "none"))
        for f in (info.get("formats") or [])
    )
    for f in info.get("formats") or []:
        if f.get("vcodec") == "none":
            continue
        size = _size_of(f)
        height = f.get("height") or 0
        has_audio = f.get("acodec") not in (None, "none")
        label = f.get("format_note") or (f"{height}p" if height else (f.get("ext") or "متاح"))
        formats.append(
            {
                "format_id": str(f.get("format_id", "")),
                "label": str(label),
                "ext": f.get("ext", ""),
                "height": height,
                "fps": f.get("fps") or None,
                "has_audio": has_audio,
                "filesize": size or None,
                "filesize_text": human_size(size) if size else None,
                "needs_merge": bool(not has_audio and HAS_FFMPEG and has_audio_only),
                "needs_ffmpeg_missing": bool(not has_audio and not HAS_FFMPEG and has_audio_only),
            }
        )
    formats.sort(key=lambda x: (x["height"], x["has_audio"], x["filesize"] or 0), reverse=True)

    return {
        "title": info.get("title") or "فيديو",
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "extractor": info.get("extractor_key") or info.get("extractor"),
        "formats": formats[:60],
        "default_format": "" if HAS_FFMPEG else "b",
        "ffmpeg": HAS_FFMPEG,
        "free_disk_mb": round(free_disk_bytes() / 1048576, 1),
    }


@app.post("/api/diagnose")
def diagnose(req: DiagnoseRequest) -> Dict[str, Any]:
    url = str(req.url)
    validate_url(url)
    try:
        return diagnose_page(url)
    except UserFacingError as exc:
        raise HTTPException(422, str(exc))


@app.post("/api/download", status_code=202)
def start_download(req: DownloadRequest) -> Dict[str, Any]:
    url = str(req.url)
    validate_url(url)
    fmt = (req.format_id or "").strip() or None
    if fmt and not FORMAT_ID_RE.match(fmt):
        raise HTTPException(400, "معرّف الجودة غير صالح.")
    job = manager.create(url, fmt)
    return {
        "job_id": job.id,
        "status": job.status,
        "poll_url": f"/api/job/{job.id}",
        "ffmpeg": HAS_FFMPEG,
    }


@app.get("/api/job/{job_id}")
def job_status(job_id: str) -> Dict[str, Any]:
    return manager.get(job_id).to_dict()


@app.post("/api/job/{job_id}/cancel")
def cancel_job(job_id: str) -> Dict[str, Any]:
    job = manager.get(job_id)
    if job.status not in ACTIVE_STATUSES:
        return {"job_id": job.id, "status": job.status, "cancelled": False}
    job.cancel.set()
    if job.status == "queued":
        job.status = "canceled"
        job.error = "أُلغي التنزيل."
        job.finished_at = time.time()
    return {"job_id": job.id, "status": job.status, "cancelled": True}


@app.delete("/api/job/{job_id}")
def delete_job(job_id: str) -> Dict[str, Any]:
    job = manager.get(job_id)
    if job.status in ACTIVE_STATUSES:
        raise HTTPException(409, "التنزيل ما زال جارياً.")
    if job.filename:
        _unlink(DOWNLOADS / job.filename)
    with manager.lock:
        manager.jobs.pop(job_id, None)
    return {"job_id": job_id, "deleted": True}


@app.get("/api/file/{filename}")
def get_file(filename: str) -> FileResponse:
    if Path(filename).name != filename:
        raise HTTPException(400, "اسم ملف غير صالح.")
    p = DOWNLOADS / filename
    if not p.is_file():
        raise HTTPException(404, "الملف غير موجود أو انتهت صلاحيته. أعد التنزيل.")
    media_type = "video/mp4" if p.suffix.lower() == ".mp4" else "application/octet-stream"
    return FileResponse(p, filename=p.name, media_type=media_type)


@app.get("/favicon.ico")
def favicon() -> Response:
    return Response(status_code=204)
