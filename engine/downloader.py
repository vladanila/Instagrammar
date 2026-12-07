"""Instagram media download service using Instaloader with parallel CDN workers and WebP-to-JPG conversion."""

from __future__ import annotations

import math
import os
import random
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Literal, Optional, Set, Tuple

import instaloader
from PIL import UnidentifiedImageError
from instaloader.exceptions import (
    AbortDownloadException,
    BadCredentialsException,
    BadResponseException,
    ConnectionException,
    InstaloaderException,
    LoginException,
    LoginRequiredException,
    PrivateProfileNotFollowedException,
    ProfileNotExistsException,
    QueryReturnedBadRequestException,
    QueryReturnedForbiddenException,
    QueryReturnedNotFoundException,
    TooManyRequestsException,
    TwoFactorAuthRequiredException,
)
from instaloader.instaloader import _get_config_dir
from instaloader.instaloadercontext import InstaloaderContext, RateController

from utils import (
    IMAGE_EXTENSIONS,
    MEDIA_EXTENSIONS,
    VIDEO_EXTENSIONS,
    account_folder_name,
    classify_media_kind,
    convert_webp_to_jpg,
    ensure_username_prefix,
    extract_profile_meta_counts,
    get_downloads_folder,
    normalize_username,
)

MediaType = Literal["photos", "reels", "both"]
VALID_MEDIA_TYPES = {"photos", "reels", "both"}
MAX_RETAINED_JOBS = 50
DEFAULT_WORKERS = 6
MAX_WORKERS_LIMIT = 12


@dataclass(frozen=True)
class _MediaDownloadTask:
    """Immutable descriptor for downloading a single photo or reel concurrently."""

    shortcode: str
    url: str
    base_filename: str  # Full path stem without suffix/extension
    suffix: Optional[str]
    expected_kind: str  # "photo" | "reel"
    mtime: datetime
    post_weight: float = 1.0

    @property
    def full_stem(self) -> str:
        return (
            f"{self.base_filename}_{self.suffix}"
            if self.suffix is not None
            else self.base_filename
        )


@dataclass
class DownloadJob:
    """Thread-safe state container for an Instagram download job."""

    job_id: str
    username: str
    media_type: MediaType
    output_dir: Path
    max_items: Optional[int] = None
    max_workers: int = DEFAULT_WORKERS
    session_username: Optional[str] = None
    status: str = "queued"
    phase: str = "Queued"
    processed_posts: int = 0
    completed_posts: float = 0.0
    total_posts_expected: Optional[int] = None
    discovered_posts: int = 0
    has_more_pages: bool = True
    queued_tasks: int = 0
    completed_tasks: int = 0
    downloaded_count: int = 0
    photos_count: int = 0
    reels_count: int = 0
    converted_webp_count: int = 0
    skipped_count: int = 0
    failed_posts_count: int = 0
    error: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    downloaded_files: List[Dict[str, Any]] = field(default_factory=list)
    logs: List[Dict[str, str]] = field(default_factory=list)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.RLock = field(default_factory=threading.RLock)

    def add_log(self, message: str, level: str = "info") -> None:
        """Append a timestamped log entry capped to recent entries."""
        clean_msg = " ".join(str(message).split())
        if not clean_msg:
            return
        with self.lock:
            self.logs.append(
                {
                    "time": datetime.now().strftime("%H:%M:%S"),
                    "level": level,
                    "message": clean_msg,
                }
            )
            if len(self.logs) > 250:
                self.logs = self.logs[-250:]

    def _compute_progress_locked(self) -> Dict[str, Any]:
        """Compute determinate/indeterminate progress fields under self.lock."""
        if self.status == "completed":
            if self.max_items is not None:
                total = (
                    self.downloaded_count
                    if self.downloaded_count < self.max_items
                    else self.max_items
                )
                return {
                    "progress_percent": 100.0,
                    "progress_current": total,
                    "progress_total": total,
                    "progress_unit": "files",
                    "progress_mode": "determinate",
                }
            total = self.total_posts_expected or max(
                self.processed_posts, int(round(self.completed_posts)), 0
            )
            return {
                "progress_percent": 100.0,
                "progress_current": total,
                "progress_total": total,
                "progress_unit": "posts",
                "progress_mode": "determinate",
            }

        if self.max_items is not None and self.max_items > 0:
            raw_pct = (self.downloaded_count / self.max_items) * 100.0
            pct = 100.0 if self.downloaded_count >= self.max_items else min(99.5, raw_pct)
            return {
                "progress_percent": round(max(0.0, pct), 1),
                "progress_current": min(self.downloaded_count, self.max_items),
                "progress_total": self.max_items,
                "progress_unit": "files",
                "progress_mode": "determinate",
            }

        if self.total_posts_expected is not None and self.total_posts_expected > 0:
            effective_total = max(
                self.total_posts_expected,
                self.processed_posts,
                int(math.ceil(self.completed_posts)),
            )
            raw_pct = (self.completed_posts / effective_total) * 100.0
            pct = (
                min(99.5, max(0.0, raw_pct))
                if self.status in ("queued", "running")
                else min(100.0, max(0.0, raw_pct))
            )
            current = min(effective_total, int(round(self.completed_posts)))
            return {
                "progress_percent": round(pct, 1),
                "progress_current": current,
                "progress_total": effective_total,
                "progress_unit": "posts",
                "progress_mode": "determinate",
            }

        if self.queued_tasks > 0:
            return {
                "progress_percent": None,
                "progress_current": self.completed_tasks,
                "progress_total": self.queued_tasks,
                "progress_unit": "queued files",
                "progress_mode": "indeterminate",
            }

        return {
            "progress_percent": None,
            "progress_current": self.processed_posts,
            "progress_total": None,
            "progress_unit": "posts",
            "progress_mode": "indeterminate",
        }

    def to_dict(self) -> Dict[str, Any]:
        """Serialize job status for JSON API responses."""
        with self.lock:
            progress = self._compute_progress_locked()
            return {
                "job_id": self.job_id,
                "username": self.username,
                "media_type": self.media_type,
                "output_dir": str(self.output_dir),
                "max_items": self.max_items,
                "max_workers": self.max_workers,
                "session_username": self.session_username,
                "status": self.status,
                "phase": self.phase,
                "processed_posts": self.processed_posts,
                "completed_posts": round(self.completed_posts, 2),
                "total_posts_expected": self.total_posts_expected,
                "discovered_posts": self.discovered_posts,
                "queued_tasks": self.queued_tasks,
                "completed_tasks": self.completed_tasks,
                "downloaded_count": self.downloaded_count,
                "photos_count": self.photos_count,
                "reels_count": self.reels_count,
                "converted_webp_count": self.converted_webp_count,
                "skipped_count": self.skipped_count,
                "failed_posts_count": self.failed_posts_count,
                "error": self.error,
                "created_at": self.created_at,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "downloaded_files": list(self.downloaded_files),
                "logs": list(self.logs),
                **progress,
            }


class _InterruptibleRateController(RateController):
    """RateController that logs long pauses and aborts promptly on job cancellation."""

    def __init__(self, context: InstaloaderContext, job: DownloadJob) -> None:
        super().__init__(context)
        self._job = job

    def sleep(self, secs: float) -> None:
        if self._job.cancel_event.is_set():
            raise AbortDownloadException("Download cancelled by user.")
        if secs >= 5:
            self._job.add_log(
                f"Instagram rate limit pause: waiting {int(round(secs))}s before retrying...",
                level="warning",
            )
        if self._job.cancel_event.wait(timeout=max(0.0, secs)):
            raise AbortDownloadException("Download cancelled by user.")


def list_saved_instaloader_sessions() -> List[str]:
    """List usernames that already have a saved local Instaloader session file."""
    config_dir = Path(_get_config_dir())
    if not config_dir.is_dir():
        return []
    sessions: List[str] = []
    for entry in sorted(config_dir.iterdir()):
        if entry.is_file() and entry.name.startswith("session-"):
            sessions.append(entry.name[len("session-") :])
    return sessions


class InstagramDownloaderService:
    """Coordinates background Instagram download jobs with parallel CDN workers."""

    def __init__(
        self,
        downloads_dir_provider: Callable[[], Path] = get_downloads_folder,
        loader_factory: Optional[Callable[..., instaloader.Instaloader]] = None,
    ) -> None:
        self._downloads_dir_provider = downloads_dir_provider
        self._loader_factory = loader_factory
        self._jobs: Dict[str, DownloadJob] = {}
        self._pending_2fa: Dict[str, instaloader.Instaloader] = {}
        self._lock = threading.RLock()

    def get_output_dir(self) -> Path:
        """Return the active target Downloads directory."""
        return self._downloads_dir_provider()

    def list_jobs(self) -> List[Dict[str, Any]]:
        """Return serialized summaries of recent jobs, newest first."""
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
            return [job.to_dict() for job in jobs[:20]]

    def get_job(self, job_id: str) -> Optional[DownloadJob]:
        """Look up a job by ID."""
        with self._lock:
            return self._jobs.get(job_id)

    def cancel_job(self, job_id: str) -> Optional[DownloadJob]:
        """Signal a running or queued job to cancel."""
        job = self.get_job(job_id)
        if job is None:
            return None
        with job.lock:
            if job.status in ("queued", "running"):
                job.cancel_event.set()
                job.phase = "Cancelling..."
                job.add_log("Cancellation requested by user.", level="warning")
        return job

    def start_job(
        self,
        raw_username: str,
        media_type: str,
        max_items: Optional[int] = None,
        session_username: Optional[str] = None,
        max_workers: int = DEFAULT_WORKERS,
    ) -> DownloadJob:
        """Validate inputs, register a new job, and start downloading in a background thread."""
        username = normalize_username(raw_username)
        normalized_media = (media_type or "").strip().lower()
        if normalized_media not in VALID_MEDIA_TYPES:
            raise ValueError("Please choose 'photos', 'reels', or 'both'.")

        if max_items is not None:
            if isinstance(max_items, bool) or not isinstance(max_items, int) or max_items < 1:
                raise ValueError("Max items must be a positive integer.")

        if (
            isinstance(max_workers, bool)
            or not isinstance(max_workers, int)
            or not (1 <= max_workers <= MAX_WORKERS_LIMIT)
        ):
            raise ValueError(
                f"Parallel workers must be an integer between 1 and {MAX_WORKERS_LIMIT}."
            )

        clean_session_user: Optional[str] = None
        if session_username and session_username.strip():
            clean_session_user = normalize_username(session_username)

        base_downloads_dir = self.get_output_dir()
        base_downloads_dir.mkdir(parents=True, exist_ok=True)
        output_dir = (base_downloads_dir / account_folder_name(username)).resolve()
        if output_dir.parent != base_downloads_dir.resolve():
            raise ValueError("Invalid account folder path.")
        output_dir.mkdir(parents=True, exist_ok=True)

        job = DownloadJob(
            job_id=uuid.uuid4().hex[:12],
            username=username,
            media_type=normalized_media,  # type: ignore[arg-type]
            output_dir=output_dir,
            max_items=max_items,
            max_workers=max_workers,
            session_username=clean_session_user,
        )
        job.add_log(
            f"Prepared download for @{username} ({normalized_media}, {max_workers} parallel workers) into {output_dir}"
        )

        with self._lock:
            self._jobs[job.job_id] = job
            self._prune_old_jobs()

        worker = threading.Thread(
            target=self._run_job,
            args=(job,),
            name=f"instagrammar-{job.job_id}",
            daemon=True,
        )
        worker.start()
        return job

    def _prune_old_jobs(self) -> None:
        """Keep memory bounded by removing oldest finished jobs past MAX_RETAINED_JOBS."""
        if len(self._jobs) <= MAX_RETAINED_JOBS:
            return
        finished = sorted(
            (
                job
                for job in self._jobs.values()
                if job.status in ("completed", "failed", "cancelled")
            ),
            key=lambda j: j.created_at,
        )
        excess = len(self._jobs) - MAX_RETAINED_JOBS
        for job in finished[:excess]:
            self._jobs.pop(job.job_id, None)

    def check_profile(
        self, raw_username: str, session_username: Optional[str] = None
    ) -> Dict[str, Any]:
        """Fetch basic public/session metadata for an Instagram profile."""
        username = normalize_username(raw_username)
        clean_session = (
            normalize_username(session_username)
            if session_username and session_username.strip()
            else None
        )
        sniffed: Dict[str, Optional[int]] = {}
        loader = self._build_loader(
            output_dir=self.get_output_dir(),
            download_pictures=False,
            download_videos=False,
            session_username=clean_session,
        )
        if isinstance(loader, instaloader.Instaloader):
            self._attach_profile_meta_sniffer(
                loader.context,
                username,
                lambda counts: sniffed.update(
                    {k: v for k, v in counts.items() if v is not None}
                ),
            )
        try:
            profile = instaloader.Profile.from_username(loader.context, username)
            if isinstance(profile, instaloader.Profile) and not loader.context.is_logged_in:
                node = getattr(profile, "_node", None) or {}
                raw_media = (node.get("edge_owner_to_timeline_media") or {}).get("count")
                raw_followers = (node.get("edge_followed_by") or {}).get("count")
                if node or sniffed:
                    return {
                        "username": profile.username,
                        "full_name": node.get("full_name") or "",
                        "biography": node.get("biography") or "",
                        "mediacount": int(raw_media or sniffed.get("mediacount") or 0),
                        "followers": int(raw_followers or sniffed.get("followers") or 0),
                        "followees": int(
                            ((node.get("edge_follow") or {}).get("count")) or 0
                        ),
                        "is_private": bool(node.get("is_private", False)),
                        "is_verified": bool(node.get("is_verified", False)),
                    }
            return {
                "username": profile.username,
                "full_name": profile.full_name or "",
                "biography": profile.biography or "",
                "mediacount": int(getattr(profile, "mediacount", 0) or 0),
                "followers": int(getattr(profile, "followers", 0) or 0),
                "followees": int(getattr(profile, "followees", 0) or 0),
                "is_private": bool(getattr(profile, "is_private", False)),
                "is_verified": bool(getattr(profile, "is_verified", False)),
            }
        except InstaloaderException as exc:
            raise RuntimeError(self._format_instaloader_error(exc, username)) from exc

    def login_instaloader_session(
        self, raw_username: str, password: str, two_factor_code: Optional[str] = None
    ) -> Dict[str, Any]:
        """Authenticate an Instaloader session manually and save its local session file."""
        username = normalize_username(raw_username)
        with self._lock:
            pending_loader = self._pending_2fa.get(username)

        if two_factor_code and pending_loader is not None:
            try:
                pending_loader.two_factor_login(two_factor_code.strip())
                pending_loader.save_session_to_file()
                with self._lock:
                    self._pending_2fa.pop(username, None)
                return {
                    "status": "authenticated",
                    "session_username": username,
                    "sessions": list_saved_instaloader_sessions(),
                }
            except InstaloaderException as exc:
                raise RuntimeError(f"2FA verification failed: {exc}") from exc

        if not password:
            raise ValueError("Password is required to sign into an Instaloader session.")

        loader = self._build_loader(
            output_dir=self.get_output_dir(),
            download_pictures=False,
            download_videos=False,
        )
        try:
            loader.login(username, password)
            loader.save_session_to_file()
            return {
                "status": "authenticated",
                "session_username": username,
                "sessions": list_saved_instaloader_sessions(),
            }
        except TwoFactorAuthRequiredException:
            with self._lock:
                self._pending_2fa[username] = loader
            return {
                "status": "two_factor_required",
                "session_username": username,
                "message": "Two-factor authentication code required.",
            }
        except BadCredentialsException as exc:
            raise RuntimeError("Invalid Instagram username or password.") from exc
        except (LoginException, InstaloaderException) as exc:
            raise RuntimeError(f"Instagram login failed: {exc}") from exc

    def _build_loader(
        self,
        output_dir: Path,
        download_pictures: bool,
        download_videos: bool,
        job: Optional[DownloadJob] = None,
        session_username: Optional[str] = None,
    ) -> instaloader.Instaloader:
        """Create and configure an Instaloader instance for a job or lookup."""
        if self._loader_factory is not None:
            return self._loader_factory(
                output_dir=output_dir,
                download_pictures=download_pictures,
                download_videos=download_videos,
                job=job,
                session_username=session_username,
            )

        escaped_dir = str(output_dir).replace("{", "{{").replace("}", "}}")
        rate_ctrl_factory = (
            (lambda ctx: _InterruptibleRateController(ctx, job))
            if job is not None
            else None
        )
        loader = instaloader.Instaloader(
            sleep=True,
            quiet=True,
            dirname_pattern=escaped_dir,
            filename_pattern="{target}_{date_utc}_UTC_{shortcode}",
            download_pictures=download_pictures,
            download_videos=download_videos,
            download_video_thumbnails=False,
            download_geotags=False,
            download_comments=False,
            save_metadata=False,
            post_metadata_txt_pattern="",
            max_connection_attempts=3,
            request_timeout=60.0,
            rate_controller=rate_ctrl_factory,
            sanitize_paths=True,
        )

        if job is not None:
            context = loader.context
            cancel_event = job.cancel_event

            def _hook_log(*msg: Any, sep: str = "", end: str = "\n", flush: bool = False) -> None:
                text = sep.join(str(part) for part in msg).strip()
                if text and "exists" not in text:
                    job.add_log(text, level="info")

            def _hook_error(msg: Any, repeat_at_end: bool = True) -> None:
                job.add_log(str(msg), level="warning")

            orig_do_sleep = context.do_sleep

            def _hook_sleep() -> None:
                if cancel_event.is_set():
                    raise AbortDownloadException("Download cancelled by user.")
                if context.sleep:
                    delay = min(random.expovariate(0.6), 15.0)
                    if cancel_event.wait(timeout=delay):
                        raise AbortDownloadException("Download cancelled by user.")
                else:
                    orig_do_sleep()

            orig_doc_id_query = getattr(context, "doc_id_graphql_query", None)
            post_metadata_doc_id = "27128499623469141"
            fallback_state = {"use_page_fallback": False}

            def _hook_doc_id_graphql_query(
                doc_id: str,
                variables: Dict[str, Any],
                referer: Optional[str] = None,
                web_api: bool = False,
            ) -> Dict[str, Any]:
                assert orig_doc_id_query is not None
                if doc_id != post_metadata_doc_id:
                    return orig_doc_id_query(
                        doc_id, variables, referer=referer, web_api=web_api
                    )

                shortcode = str((variables or {}).get("shortcode") or "")
                if fallback_state["use_page_fallback"] and shortcode:
                    return self._fetch_post_metadata_from_page(context, shortcode)

                try:
                    resp = orig_doc_id_query(
                        doc_id, variables, referer=referer, web_api=web_api
                    )
                    web_info = (resp.get("data") or {}).get(
                        "xdt_api__v1__media__shortcode__web_info"
                    ) or {}
                    items = web_info.get("items") or []
                    if items:
                        return resp
                    if not context.is_logged_in and shortcode:
                        fallback_state["use_page_fallback"] = True
                        job.add_log(
                            "GraphQL post metadata unavailable anonymously; using public post page embed.",
                            level="info",
                        )
                        return self._fetch_post_metadata_from_page(context, shortcode)
                    return resp
                except (
                    BadResponseException,
                    ConnectionException,
                    QueryReturnedBadRequestException,
                    QueryReturnedForbiddenException,
                    QueryReturnedNotFoundException,
                ):
                    if not context.is_logged_in and shortcode:
                        fallback_state["use_page_fallback"] = True
                        job.add_log(
                            "GraphQL post metadata restricted; using public post page embed.",
                            level="info",
                        )
                        return self._fetch_post_metadata_from_page(context, shortcode)
                    raise

            context.log = _hook_log  # type: ignore[method-assign]
            context.error = _hook_error  # type: ignore[method-assign]
            context.do_sleep = _hook_sleep  # type: ignore[method-assign]
            if callable(orig_doc_id_query):
                context.doc_id_graphql_query = _hook_doc_id_graphql_query  # type: ignore[method-assign]

            def _on_meta_counts(counts: Dict[str, Optional[int]]) -> None:
                media_cnt = counts.get("mediacount")
                if media_cnt and media_cnt > 0:
                    with job.lock:
                        if job.total_posts_expected is None:
                            job.total_posts_expected = media_cnt

            self._attach_profile_meta_sniffer(context, job.username, _on_meta_counts)

        if session_username:
            try:
                loader.load_session_from_file(session_username)
                if job is not None:
                    job.add_log(f"Loaded saved Instaloader session for @{session_username}.")
            except FileNotFoundError as exc:
                raise RuntimeError(
                    f"No saved Instaloader session found for @{session_username}."
                ) from exc

        return loader

    def _run_job(self, job: DownloadJob) -> None:
        """Execute a download job in the background thread."""
        with job.lock:
            job.status = "running"
            job.started_at = time.time()
            job.phase = f"Loading @{job.username} profile..."

        try:
            loader = self._build_loader(
                output_dir=job.output_dir,
                download_pictures=(job.media_type in ("photos", "both")),
                download_videos=(job.media_type in ("reels", "both")),
                job=job,
                session_username=job.session_username,
            )

            if job.cancel_event.is_set():
                raise AbortDownloadException("Download cancelled by user.")

            profile = instaloader.Profile.from_username(loader.context, job.username)
            if isinstance(profile, instaloader.Profile):
                node = getattr(profile, "_node", None) or {}
                mediacount = (
                    (node.get("edge_owner_to_timeline_media") or {}).get("count")
                    or 0
                )
            else:
                mediacount = getattr(profile, "mediacount", 0) or 0
            with job.lock:
                if mediacount > 0:
                    job.total_posts_expected = int(mediacount)
                expected_total = job.total_posts_expected or 0
            if expected_total > 0:
                job.add_log(
                    f"Connected to @{profile.username} ({expected_total} total posts detected)."
                )
            else:
                job.add_log(f"Connected to @{profile.username}; scanning posts...")

            seen_shortcodes: Set[str] = set()
            seen_stems: Set[str] = set()

            with ThreadPoolExecutor(
                max_workers=job.max_workers,
                thread_name_prefix=f"igdl-{job.job_id}",
            ) as executor:
                if job.media_type == "photos":
                    self._download_photos(
                        loader, profile, job, executor, seen_shortcodes, seen_stems
                    )
                elif job.media_type == "reels":
                    self._download_reels(
                        loader, profile, job, executor, seen_shortcodes, seen_stems
                    )
                else:
                    self._download_both(
                        loader, profile, job, executor, seen_shortcodes, seen_stems
                    )

            with job.lock:
                job.has_more_pages = False
                if job.total_posts_expected is None:
                    job.total_posts_expected = max(
                        job.processed_posts, int(round(job.completed_posts))
                    )
                job.status = "completed"
                job.phase = "Completed"
                job.finished_at = time.time()
            job.add_log(
                f"Finished! {job.downloaded_count} file(s) saved in {job.output_dir} "
                f"({job.converted_webp_count} WebP converted to JPG).",
                level="success",
            )
        except AbortDownloadException:
            self._cleanup_temp_files(job.output_dir, job.username)
            with job.lock:
                job.status = "cancelled"
                job.phase = "Cancelled"
                job.finished_at = time.time()
            job.add_log("Download cancelled.", level="warning")
        except Exception as exc:
            self._cleanup_temp_files(job.output_dir, job.username)
            friendly = (
                self._format_instaloader_error(exc, job.username)
                if isinstance(exc, InstaloaderException)
                else str(exc)
            )
            with job.lock:
                job.status = "failed"
                job.phase = "Failed"
                job.error = friendly
                job.finished_at = time.time()
            job.add_log(friendly, level="error")

    def _reached_limit(self, job: DownloadJob, in_flight_count: int = 0) -> bool:
        """Check whether max_items has been satisfied including active in-flight tasks."""
        if job.max_items is None:
            return False
        with job.lock:
            return (job.downloaded_count + in_flight_count) >= job.max_items

    def _download_photos(
        self,
        loader: instaloader.Instaloader,
        profile: instaloader.Profile,
        job: DownloadJob,
        executor: ThreadPoolExecutor,
        seen_shortcodes: Set[str],
        seen_stems: Set[str],
    ) -> None:
        """Download only photo posts and image slides from carousels in parallel."""
        with job.lock:
            job.phase = f"Downloading photos ({job.max_workers}x parallel)..."
        loader.download_pictures = True
        loader.download_videos = False

        posts = self._get_profile_posts_iter(
            loader=loader,
            profile=profile,
            job=job,
            seen_shortcodes=seen_shortcodes,
            want_photos=True,
            want_videos=False,
        )
        self._stream_posts_parallel(
            posts=posts,
            loader=loader,
            job=job,
            executor=executor,
            seen_shortcodes=seen_shortcodes,
            seen_stems=seen_stems,
            want_photos=True,
            want_videos=False,
        )

    def _download_reels(
        self,
        loader: instaloader.Instaloader,
        profile: instaloader.Profile,
        job: DownloadJob,
        executor: ThreadPoolExecutor,
        seen_shortcodes: Set[str],
        seen_stems: Set[str],
    ) -> None:
        """Download only reels and video posts in parallel."""
        loader.download_pictures = False
        loader.download_videos = True

        with job.lock:
            job.phase = f"Fetching & downloading reels ({job.max_workers}x parallel)..."

        reels_restricted = False
        try:
            self._stream_posts_parallel(
                posts=profile.get_reels(),
                loader=loader,
                job=job,
                executor=executor,
                seen_shortcodes=seen_shortcodes,
                seen_stems=seen_stems,
                want_photos=False,
                want_videos=True,
            )
        except (
            LoginRequiredException,
            QueryReturnedNotFoundException,
            QueryReturnedBadRequestException,
            QueryReturnedForbiddenException,
            BadResponseException,
            ConnectionException,
            KeyError,
            TypeError,
        ) as exc:
            reels_restricted = True
            job.add_log(
                f"Reels tab restricted or unavailable ({exc}); checking profile timeline for video reels...",
                level="warning",
            )

        if job.cancel_event.is_set() or (
            job.max_items is not None and job.downloaded_count >= job.max_items
        ):
            return

        with job.lock:
            job.phase = f"Scanning profile timeline for reels/videos ({job.max_workers}x parallel)..."

        try:
            posts = self._get_profile_posts_iter(
                loader=loader,
                profile=profile,
                job=job,
                seen_shortcodes=seen_shortcodes,
                want_photos=False,
                want_videos=True,
            )
            self._stream_posts_parallel(
                posts=posts,
                loader=loader,
                job=job,
                executor=executor,
                seen_shortcodes=seen_shortcodes,
                seen_stems=seen_stems,
                want_photos=False,
                want_videos=True,
            )
        except InstaloaderException:
            if reels_restricted and job.downloaded_count == 0:
                raise
            if not reels_restricted:
                raise

    def _download_both(
        self,
        loader: instaloader.Instaloader,
        profile: instaloader.Profile,
        job: DownloadJob,
        executor: ThreadPoolExecutor,
        seen_shortcodes: Set[str],
        seen_stems: Set[str],
    ) -> None:
        """Download both photos and reels/videos in parallel without duplicates."""
        with job.lock:
            job.phase = f"Downloading photos & grid reels ({job.max_workers}x parallel)..."
        loader.download_pictures = True
        loader.download_videos = True

        posts = self._get_profile_posts_iter(
            loader=loader,
            profile=profile,
            job=job,
            seen_shortcodes=seen_shortcodes,
            want_photos=True,
            want_videos=True,
        )
        self._stream_posts_parallel(
            posts=posts,
            loader=loader,
            job=job,
            executor=executor,
            seen_shortcodes=seen_shortcodes,
            seen_stems=seen_stems,
            want_photos=True,
            want_videos=True,
        )

        if job.cancel_event.is_set() or (
            job.max_items is not None and job.downloaded_count >= job.max_items
        ):
            return

        with job.lock:
            job.phase = f"Checking Reels tab for additional reels ({job.max_workers}x parallel)..."
        loader.download_pictures = False
        loader.download_videos = True

        try:
            self._stream_posts_parallel(
                posts=profile.get_reels(),
                loader=loader,
                job=job,
                executor=executor,
                seen_shortcodes=seen_shortcodes,
                seen_stems=seen_stems,
                want_photos=False,
                want_videos=True,
            )
        except (
            LoginRequiredException,
            QueryReturnedNotFoundException,
            QueryReturnedBadRequestException,
            QueryReturnedForbiddenException,
            BadResponseException,
            ConnectionException,
            KeyError,
            TypeError,
        ) as exc:
            job.add_log(
                f"Grid posts & grid reels downloaded; Reels-only tab could not be queried ({exc}).",
                level="warning",
            )

    @staticmethod
    def _attach_profile_meta_sniffer(
        context: InstaloaderContext,
        target_username: str,
        on_counts: Callable[[Dict[str, Optional[int]]], None],
    ) -> None:
        """Intercept the profile page HTML fetch to read meta post/follower counts with zero extra HTTP calls."""
        orig_get_page = getattr(context, "_get_page", None)
        if not callable(orig_get_page):
            return
        expected_path = target_username.strip("/").lower()

        def _hook_get_page(*args: Any, **kwargs: Any) -> str:
            html_text = orig_get_page(*args, **kwargs)
            path = kwargs.get("path")
            if path is None:
                path = args[1] if len(args) > 1 else (args[0] if len(args) == 1 else "")
            if str(path).strip("/").lower() == expected_path:
                counts = extract_profile_meta_counts(html_text)
                if any(v is not None for v in counts.values()):
                    on_counts(counts)
            return html_text

        context._get_page = _hook_get_page  # type: ignore[method-assign]

    @staticmethod
    def _fetch_post_metadata_from_page(
        context: InstaloaderContext, shortcode: str
    ) -> Dict[str, Any]:
        """Extract normalized Polaris post payload from Instagram's public post HTML page."""
        blocks = context.get_page_data(f"p/{shortcode}/")
        for block in blocks:
            web_info = block.get("xdt_api__v1__media__shortcode__web_info")
            if isinstance(web_info, dict) and web_info.get("items"):
                return {"data": {"xdt_api__v1__media__shortcode__web_info": web_info}}

        for block in blocks:
            polaris_media = block.get("xig_polaris_media")
            if not isinstance(polaris_media, dict):
                continue
            media = polaris_media.get("if_not_gated_logged_out")
            if media is None and polaris_media.get("media_type") is not None:
                media = polaris_media
            if not isinstance(media, dict):
                if polaris_media.get("gating_ruling") is not None:
                    raise LoginRequiredException(
                        f"Post {shortcode} is restricted and requires an Instagram session."
                    )
                continue
            user = media.get("user")
            if isinstance(user, dict) and "pk" not in user and "id" in user:
                user["pk"] = user["id"]
            return {
                "data": {
                    "xdt_api__v1__media__shortcode__web_info": {"items": [media]}
                }
            }

        raise BadResponseException(f"Fetching Post metadata failed for {shortcode}.")

    def _get_profile_posts_iter(
        self,
        loader: instaloader.Instaloader,
        profile: Any,
        job: DownloadJob,
        seen_shortcodes: Set[str],
        want_photos: bool,
        want_videos: bool,
    ) -> Iterable[Any]:
        """Yield profile posts, filtering logged-out timeline nodes before falling back to Instaloader."""
        if not (
            isinstance(profile, instaloader.Profile)
            and isinstance(loader, instaloader.Instaloader)
            and not loader.context.is_logged_in
        ):
            return profile.get_posts()

        def _iter_with_fallback() -> Iterable[Any]:
            yielded_any = False
            try:
                for post in self._iter_logged_out_timeline(
                    context=loader.context,
                    profile=profile,
                    job=job,
                    seen_shortcodes=seen_shortcodes,
                    want_photos=want_photos,
                    want_videos=want_videos,
                ):
                    yielded_any = True
                    yield post
            except (
                BadResponseException,
                QueryReturnedNotFoundException,
                QueryReturnedBadRequestException,
                QueryReturnedForbiddenException,
                KeyError,
                TypeError,
            ) as exc:
                if yielded_any or job.processed_posts > 0 or job.cancel_event.is_set():
                    raise
                job.add_log(
                    f"Web timeline layout changed ({exc}); falling back to Instaloader timeline iterator.",
                    level="warning",
                )
                yield from profile.get_posts()

        return _iter_with_fallback()

    def _iter_logged_out_timeline(
        self,
        context: InstaloaderContext,
        profile: instaloader.Profile,
        job: DownloadJob,
        seen_shortcodes: Set[str],
        want_photos: bool,
        want_videos: bool,
    ) -> Iterable[instaloader.Post]:
        """Iterate a public profile's timeline cleanly without fetching skipped post pages."""
        if getattr(profile, "is_private", False):
            raise LoginRequiredException(
                f"Login required to access the posts of private profile {profile.username}."
            )

        page = context.get_page_data(f"{profile.username}/")
        if any((data.get("xig_user_by_username") or {}).get("is_private") for data in page):
            raise LoginRequiredException(
                f"Login required to access the posts of private profile {profile.username}."
            )
        user = next(
            (
                data["xig_user_by_username"]
                for data in page
                if "polaris_ordered_timeline_connection"
                in (data.get("xig_user_by_username") or {})
            ),
            None,
        )
        if user is None:
            raise BadResponseException(
                f"The page of profile {profile.username} did not contain its posts."
            )

        timeline_id = user.get("id")
        conn = user.get("polaris_ordered_timeline_connection") or {}
        resolved_count = 0
        last_error: Optional[Exception] = None

        while True:
            edges = conn.get("edges") or []
            page_info = conn.get("page_info") or {}
            has_next = bool(page_info.get("has_next_page") and page_info.get("end_cursor"))
            with job.lock:
                job.discovered_posts += len(edges)
                job.has_more_pages = has_next
                if not has_next and job.total_posts_expected is None:
                    job.total_posts_expected = max(
                        job.discovered_posts, job.processed_posts
                    )

            for edge in edges:
                if job.cancel_event.is_set():
                    raise AbortDownloadException("Download cancelled by user.")

                node = (edge or {}).get("node") or {}
                code = node.get("code")
                if not code or code in seen_shortcodes:
                    continue

                media_type = node.get("media_type")
                if want_photos and not want_videos and media_type == 2:
                    seen_shortcodes.add(code)
                    with job.lock:
                        job.processed_posts += 1
                        job.completed_posts += 1.0
                        job.skipped_count += 1
                    continue
                if want_videos and not want_photos and media_type == 1:
                    seen_shortcodes.add(code)
                    with job.lock:
                        job.processed_posts += 1
                        job.completed_posts += 1.0
                        job.skipped_count += 1
                    continue

                try:
                    post = instaloader.Post.from_shortcode(context, code)
                    resolved_count += 1
                    yield post
                except AbortDownloadException:
                    raise
                except (
                    BadResponseException,
                    QueryReturnedNotFoundException,
                    QueryReturnedForbiddenException,
                    QueryReturnedBadRequestException,
                    ConnectionException,
                    LoginRequiredException,
                    KeyError,
                ) as exc:
                    last_error = exc
                    seen_shortcodes.add(code)
                    with job.lock:
                        job.processed_posts += 1
                        job.completed_posts += 1.0
                        job.failed_posts_count += 1
                        job.skipped_count += 1
                    job.add_log(
                        f"Skipped post {code}: {exc}",
                        level="warning",
                    )

            if not has_next:
                break

            try:
                next_resp = context.doc_id_graphql_query(
                    "28904005159232689",
                    {
                        "id": timeline_id,
                        "after": page_info["end_cursor"],
                        "first": 12,
                        "__relay_internal__pv__PolarisSEOIsCrawlerrelayprovider": False,
                    },
                    referer=f"https://www.instagram.com/{profile.username}/",
                    web_api=True,
                )
            except (
                BadResponseException,
                ConnectionException,
                QueryReturnedBadRequestException,
                QueryReturnedForbiddenException,
                QueryReturnedNotFoundException,
            ) as exc:
                if resolved_count == 0:
                    raise
                job.add_log(
                    f"Stopped loading older pages ({exc}); keeping media found so far.",
                    level="warning",
                )
                break

            next_conn = ((next_resp.get("data") or {}).get("node") or {}).get(
                "polaris_ordered_timeline_connection"
            )
            if not next_conn or not next_conn.get("edges"):
                break
            conn = next_conn

        if resolved_count == 0 and last_error is not None:
            raise last_error

    def _stream_posts_parallel(
        self,
        posts: Iterable[Any],
        loader: instaloader.Instaloader,
        job: DownloadJob,
        executor: ThreadPoolExecutor,
        seen_shortcodes: Set[str],
        seen_stems: Set[str],
        want_photos: bool,
        want_videos: bool,
    ) -> None:
        """Produce post/media tasks sequentially while executing CDN downloads concurrently."""
        pending: Set[Future[Any]] = set()
        max_in_flight = max(job.max_workers * 3, job.max_workers)
        supports_per_file = self._supports_per_file_download(loader)

        try:
            for post in posts:
                if job.cancel_event.is_set():
                    raise AbortDownloadException("Download cancelled by user.")

                # Wait while max_items slots are currently saturated or queue is full.
                while pending and (
                    len(pending) >= max_in_flight
                    or self._reached_limit(job, len(pending))
                ):
                    self._collect_completed(pending, job, wait_first=True)
                    if job.cancel_event.is_set():
                        raise AbortDownloadException("Download cancelled by user.")
                    if job.max_items is not None and job.downloaded_count >= job.max_items:
                        self._cancel_pending_futures(pending)
                        return

                if job.max_items is not None and job.downloaded_count >= job.max_items:
                    self._cancel_pending_futures(pending)
                    return

                shortcode = post.shortcode
                if shortcode in seen_shortcodes:
                    continue
                seen_shortcodes.add(shortcode)

                with job.lock:
                    job.processed_posts += 1

                if want_photos and not want_videos and not self._post_has_photos(post):
                    with job.lock:
                        job.skipped_count += 1
                        job.completed_posts += 1.0
                    continue
                if want_videos and not want_photos and not self._post_has_videos(post):
                    with job.lock:
                        job.skipped_count += 1
                        job.completed_posts += 1.0
                    continue

                if supports_per_file and hasattr(post, "url"):
                    tasks = self._extract_media_tasks(
                        loader=loader,
                        post=post,
                        job=job,
                        want_photos=want_photos,
                        want_videos=want_videos,
                    )
                    if not tasks:
                        with job.lock:
                            job.completed_posts += 1.0
                        continue
                    for task in tasks:
                        if job.cancel_event.is_set():
                            raise AbortDownloadException("Download cancelled by user.")

                        while pending and (
                            len(pending) >= max_in_flight
                            or self._reached_limit(job, len(pending))
                        ):
                            self._collect_completed(pending, job, wait_first=True)
                            if job.cancel_event.is_set():
                                raise AbortDownloadException("Download cancelled by user.")
                            if job.max_items is not None and job.downloaded_count >= job.max_items:
                                self._cancel_pending_futures(pending)
                                return

                        if job.max_items is not None and job.downloaded_count >= job.max_items:
                            self._cancel_pending_futures(pending)
                            return

                        if task.full_stem in seen_stems:
                            with job.lock:
                                job.completed_posts += task.post_weight
                            continue
                        seen_stems.add(task.full_stem)

                        if self._skip_if_existing(task, job):
                            with job.lock:
                                job.completed_posts += task.post_weight
                            continue

                        with job.lock:
                            job.queued_tasks += 1
                        future = executor.submit(
                            self._run_media_task, loader, task, job
                        )
                        pending.add(future)
                else:
                    # Fallback for custom test loaders that implement download_post only.
                    stem = loader.format_filename(post, target=job.username)
                    if stem in seen_stems:
                        with job.lock:
                            job.completed_posts += 1.0
                        continue
                    seen_stems.add(stem)
                    with job.lock:
                        job.queued_tasks += 1
                    future = executor.submit(
                        self._try_download_single_post, loader, post, job
                    )
                    pending.add(future)

                # Opportunistically harvest finished futures without blocking.
                if pending:
                    self._collect_completed(pending, job, wait_first=False)

            while pending:
                if job.cancel_event.is_set():
                    raise AbortDownloadException("Download cancelled by user.")
                self._collect_completed(pending, job, wait_first=True)
        except AbortDownloadException:
            self._cancel_pending_futures(pending)
            raise
        except Exception:
            self._cancel_pending_futures(pending)
            raise

    @staticmethod
    def _supports_per_file_download(loader: Any) -> bool:
        """Return True when loader supports thread-safe per-file download_pic calls."""
        return isinstance(loader, instaloader.Instaloader) or callable(
            getattr(loader, "download_pic", None)
        )

    @staticmethod
    def _collect_completed(
        pending: Set[Future[Any]], job: DownloadJob, wait_first: bool
    ) -> None:
        """Harvest completed futures, propagating fatal abort/rate-limit exceptions."""
        if not pending:
            return
        if wait_first:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
        else:
            done = {f for f in pending if f.done()}

        for fut in done:
            pending.discard(fut)
            try:
                fut.result()
            except (
                AbortDownloadException,
                LoginRequiredException,
                PrivateProfileNotFollowedException,
                TooManyRequestsException,
            ):
                raise
            except Exception as exc:
                job.add_log(f"Worker error: {exc}", level="warning")

    @staticmethod
    def _cancel_pending_futures(pending: Set[Future[Any]]) -> None:
        """Cancel unstarted futures and wait for currently running workers to exit."""
        for fut in pending:
            fut.cancel()
        if pending:
            wait(pending)
        pending.clear()

    def _extract_media_tasks(
        self,
        loader: instaloader.Instaloader,
        post: Any,
        job: DownloadJob,
        want_photos: bool,
        want_videos: bool,
    ) -> List[_MediaDownloadTask]:
        """Resolve media CDN URLs on the producer thread so workers stay stateless."""
        base_stem = loader.format_filename(post, target=job.username)
        base_path = os.path.join(str(job.output_dir), base_stem)
        mtime = getattr(post, "date_local", None) or getattr(
            post, "date_utc", None
        ) or datetime.now()
        tasks: List[_MediaDownloadTask] = []

        try:
            typename = post.typename
            if typename == "GraphSidecar":
                slide_start = getattr(loader, "slide_start", 0)
                slide_end = getattr(loader, "slide_end", -1)
                mediacount = getattr(post, "mediacount", 0) or 0
                start_idx = (slide_start % mediacount + 1) if mediacount > 0 else 1
                for edge_num, node in enumerate(
                    post.get_sidecar_nodes(slide_start, slide_end),
                    start=start_idx,
                ):
                    video_url = node.video_url
                    if video_url is not None:
                        if want_videos:
                            tasks.append(
                                _MediaDownloadTask(
                                    shortcode=post.shortcode,
                                    url=video_url,
                                    base_filename=base_path,
                                    suffix=str(edge_num),
                                    expected_kind="reel",
                                    mtime=mtime,
                                )
                            )
                    elif want_photos:
                        tasks.append(
                            _MediaDownloadTask(
                                shortcode=post.shortcode,
                                url=node.display_url,
                                base_filename=base_path,
                                suffix=str(edge_num),
                                expected_kind="photo",
                                mtime=mtime,
                            )
                        )
            elif typename == "GraphImage":
                if want_photos:
                    tasks.append(
                        _MediaDownloadTask(
                            shortcode=post.shortcode,
                            url=post.url,
                            base_filename=base_path,
                            suffix=None,
                            expected_kind="photo",
                            mtime=mtime,
                        )
                    )
            elif typename == "GraphVideo" or getattr(post, "is_video", False):
                if want_videos:
                    video_url = post.video_url
                    if video_url:
                        tasks.append(
                            _MediaDownloadTask(
                                shortcode=post.shortcode,
                                url=video_url,
                                base_filename=base_path,
                                suffix=None,
                                expected_kind="reel",
                                mtime=mtime,
                            )
                        )
        except (
            AbortDownloadException,
            LoginRequiredException,
            PrivateProfileNotFollowedException,
            TooManyRequestsException,
        ):
            raise
        except (InstaloaderException, KeyError, IndexError, TypeError) as exc:
            with job.lock:
                job.failed_posts_count += 1
                job.skipped_count += 1
            job.add_log(
                f"Skipped post {post.shortcode} metadata error: {exc}",
                level="warning",
            )
            return []

        if len(tasks) > 1:
            weight = 1.0 / len(tasks)
            tasks = [replace(task, post_weight=weight) for task in tasks]
        return tasks

    def _skip_if_existing(self, task: _MediaDownloadTask, job: DownloadJob) -> bool:
        """Skip already-saved target media in O(1) before dispatching network work."""
        exts = VIDEO_EXTENSIONS if task.expected_kind == "reel" else (".jpg", ".jpeg", ".png")
        for ext in exts:
            candidate = Path(f"{task.full_stem}{ext}")
            if candidate.is_file():
                with job.lock:
                    job.skipped_count += 1
                job.add_log(f"Skipped {candidate.name} (already exists in Downloads).")
                return True
        return False

    def _run_media_task(
        self,
        loader: instaloader.Instaloader,
        task: _MediaDownloadTask,
        job: DownloadJob,
    ) -> None:
        """Download one photo or reel on a worker thread and convert WebP -> JPG if needed."""
        if job.cancel_event.is_set():
            raise AbortDownloadException("Download cancelled by user.")

        job.output_dir.mkdir(parents=True, exist_ok=True)
        full_stem_path = Path(task.full_stem)
        webp_candidate = Path(f"{task.full_stem}.webp")

        try:
            converted_from_webp = False
            saved_path: Optional[Path] = None

            # Recover leftover .webp from an interrupted run before hitting network.
            if webp_candidate.is_file():
                try:
                    saved_path = convert_webp_to_jpg(
                        webp_candidate, quality=95, delete_original=True
                    )
                    converted_from_webp = True
                except (OSError, UnidentifiedImageError):
                    webp_candidate.unlink(missing_ok=True)

            if saved_path is None:
                downloaded_new = loader.download_pic(
                    filename=task.base_filename,
                    url=task.url,
                    mtime=task.mtime,
                    filename_suffix=task.suffix,
                )

                if webp_candidate.is_file():
                    saved_path = convert_webp_to_jpg(
                        webp_candidate, quality=95, delete_original=True
                    )
                    converted_from_webp = True
                    with job.lock:
                        job.converted_webp_count += 1
                    job.add_log(f"Converted WebP to JPG: {saved_path.name}")
                elif downloaded_new:
                    for ext in (".jpg", ".jpeg", ".png", ".mp4", ".mov", ".m4v", ".webm"):
                        candidate = Path(f"{task.full_stem}{ext}")
                        if candidate.is_file():
                            saved_path = candidate
                            break
                else:
                    with job.lock:
                        job.skipped_count += 1
                        job.completed_tasks += 1
                        job.completed_posts += task.post_weight
                    return
            else:
                with job.lock:
                    job.converted_webp_count += 1
                job.add_log(f"Converted leftover WebP to JPG: {saved_path.name}")

            if saved_path is None or not saved_path.is_file():
                with job.lock:
                    job.skipped_count += 1
                    job.completed_tasks += 1
                    job.completed_posts += task.post_weight
                return

            final_path = ensure_username_prefix(saved_path, job.username)
            kind = classify_media_kind(final_path)
            entry = {
                "filename": final_path.name,
                "kind": kind,
                "size_bytes": final_path.stat().st_size,
                "converted_from_webp": converted_from_webp,
                "shortcode": task.shortcode,
            }
            with job.lock:
                job.downloaded_files.append(entry)
                job.downloaded_count += 1
                if kind == "reel":
                    job.reels_count += 1
                else:
                    job.photos_count += 1
                job.completed_tasks += 1
                job.completed_posts += task.post_weight
            job.add_log(f"Saved {final_path.name}")
        except AbortDownloadException:
            self._cleanup_stem_temp(full_stem_path)
            raise
        except (InstaloaderException, OSError, UnidentifiedImageError, ValueError) as exc:
            self._cleanup_stem_temp(full_stem_path)
            with job.lock:
                job.failed_posts_count += 1
                job.skipped_count += 1
                job.completed_tasks += 1
                job.completed_posts += task.post_weight
            job.add_log(
                f"Skipped media for {task.shortcode} due to error: {exc}",
                level="warning",
            )

    @staticmethod
    def _cleanup_stem_temp(full_stem_path: Path) -> None:
        """Remove partial .temp files for a specific media stem on error/cancel."""
        parent = full_stem_path.parent
        name = full_stem_path.name
        if not parent.is_dir():
            return
        try:
            with os.scandir(parent) as entries:
                for entry in entries:
                    if not entry.is_file():
                        continue
                    if (entry.name.startswith(f"{name}.") and entry.name.endswith(".temp")) or (
                        entry.name.startswith(f".{name}.") and entry.name.endswith(".tmp.jpg")
                    ):
                        Path(entry.path).unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _post_has_photos(post: Any) -> bool:
        """Determine whether a post contains at least one still image."""
        if post.typename == "GraphImage":
            return True
        if post.typename == "GraphSidecar":
            try:
                return not all(post.get_is_videos())
            except Exception:
                return True
        return not post.is_video

    @staticmethod
    def _post_has_videos(post: Any) -> bool:
        """Determine whether a post contains at least one video or reel."""
        if post.typename == "GraphVideo" or post.is_video:
            return True
        if post.typename == "GraphSidecar":
            try:
                return any(post.get_is_videos())
            except Exception:
                return False
        return False

    def _try_download_single_post(
        self, loader: instaloader.Instaloader, post: Any, job: DownloadJob
    ) -> None:
        """Download a single post via download_post (used when loader lacks download_pic)."""
        if job.cancel_event.is_set():
            raise AbortDownloadException("Download cancelled by user.")
        try:
            self._download_single_post(loader, post, job)
            with job.lock:
                job.completed_tasks += 1
                job.completed_posts += 1.0
        except (
            AbortDownloadException,
            LoginRequiredException,
            PrivateProfileNotFollowedException,
            TooManyRequestsException,
        ):
            raise
        except (InstaloaderException, OSError, UnidentifiedImageError, ValueError) as exc:
            shortcode = getattr(post, "shortcode", "unknown")
            self._cleanup_temp_files(job.output_dir, job.username)
            with job.lock:
                job.failed_posts_count += 1
                job.skipped_count += 1
                job.completed_tasks += 1
                job.completed_posts += 1.0
            job.add_log(
                f"Skipped post {shortcode} due to error: {exc}",
                level="warning",
            )

    def _download_single_post(
        self, loader: instaloader.Instaloader, post: Any, job: DownloadJob
    ) -> None:
        """Download a single post, convert any WebP images to JPG, and record output files."""
        job.output_dir.mkdir(parents=True, exist_ok=True)
        stem = loader.format_filename(post, target=job.username)
        before_files = {p.name for p in self._matching_post_files(job.output_dir, stem)}

        loader.download_post(post, target=job.username)

        after_paths = self._matching_post_files(job.output_dir, stem)

        converted_targets: Set[str] = set()
        for path in after_paths:
            if path.suffix.lower() == ".webp":
                jpg_path = convert_webp_to_jpg(path, quality=95, delete_original=True)
                jpg_path = ensure_username_prefix(jpg_path, job.username)
                converted_targets.add(jpg_path.name)
                with job.lock:
                    job.converted_webp_count += 1
                job.add_log(f"Converted WebP to JPG: {jpg_path.name}")

        final_paths = self._matching_post_files(job.output_dir, stem)

        added_any = False
        for path in final_paths:
            if path.suffix.lower() not in MEDIA_EXTENSIONS:
                continue
            final_path = ensure_username_prefix(path, job.username)
            is_new = (final_path.name not in before_files) or (
                final_path.name in converted_targets
            )
            if not is_new:
                continue

            added_any = True
            kind = classify_media_kind(final_path)
            entry = {
                "filename": final_path.name,
                "kind": kind,
                "size_bytes": final_path.stat().st_size,
                "converted_from_webp": final_path.name in converted_targets,
                "shortcode": post.shortcode,
            }
            with job.lock:
                job.downloaded_files.append(entry)
                job.downloaded_count += 1
                if kind == "reel":
                    job.reels_count += 1
                else:
                    job.photos_count += 1

        if added_any:
            job.add_log(f"Saved media for post {post.shortcode}.")
        else:
            with job.lock:
                job.skipped_count += 1
            job.add_log(f"Skipped {post.shortcode} (already exists in Downloads).")

    @staticmethod
    def _matching_post_files(output_dir: Path, stem: str) -> List[Path]:
        """Return files in output_dir matching the exact post filename stem."""
        matches: List[Path] = []
        with os.scandir(output_dir) as entries:
            for entry in entries:
                if entry.is_file() and (
                    entry.name == stem
                    or entry.name.startswith(f"{stem}.")
                    or entry.name.startswith(f"{stem}_")
                ):
                    matches.append(Path(entry.path))
        matches.sort(key=lambda p: p.name)
        return matches

    @staticmethod
    def _cleanup_temp_files(output_dir: Path, username: str) -> None:
        """Remove any leftover .temp or .tmp.jpg files for this username after abort/error."""
        if not output_dir.is_dir():
            return
        try:
            with os.scandir(output_dir) as entries:
                for entry in entries:
                    if not entry.is_file():
                        continue
                    is_instaloader_temp = entry.name.startswith(f"{username}_") and entry.name.endswith(".temp")
                    is_converter_temp = entry.name.startswith(f".{username}_") and entry.name.endswith(".tmp.jpg")
                    if is_instaloader_temp or is_converter_temp:
                        Path(entry.path).unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _format_instaloader_error(exc: InstaloaderException, username: str) -> str:
        """Translate Instaloader exceptions into actionable user messages."""
        if isinstance(exc, ProfileNotExistsException):
            return f"Instagram account '@{username}' does not exist."
        if isinstance(exc, PrivateProfileNotFollowedException):
            return (
                f"Account '@{username}' is private and not followed by the active session."
            )
        if isinstance(exc, LoginRequiredException):
            return (
                f"Instagram requires an authenticated session to access '@{username}' "
                "(private account or anonymous access restricted). "
                "You can optionally attach a local Instaloader session below."
            )
        if isinstance(exc, TooManyRequestsException):
            return (
                "Instagram temporarily rate-limited requests (HTTP 429). "
                "Wait a few minutes before retrying."
            )
        return str(exc)
