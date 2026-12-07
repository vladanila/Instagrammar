"""JSON-lines CLI bridge between the Rust Tauri desktop shell and the Instaloader downloader."""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path

import instaloader

ENGINE_DIR = Path(__file__).resolve().parent
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))

from downloader import InstagramDownloaderService, list_saved_instaloader_sessions  # noqa: E402
from utils import get_downloads_folder  # noqa: E402


def _configure_utf8_stdio() -> None:
    """Ensure stdout and stderr never fail with Windows charmap/cp1252 encoding errors."""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_configure_utf8_stdio()


def _emit(payload: dict) -> None:
    """Write a single ASCII-safe JSON line cleanly to stdout and flush immediately."""
    sys.stdout.write(json.dumps(payload, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def cmd_info() -> int:
    _emit(
        {
            "ok": True,
            "downloads_dir": str(get_downloads_folder()),
            "sessions": list_saved_instaloader_sessions(),
            "instaloader_version": getattr(instaloader, "__version__", "unknown"),
        }
    )
    return 0


def cmd_check_profile(args: argparse.Namespace) -> int:
    svc = InstagramDownloaderService(downloads_dir_provider=get_downloads_folder)
    try:
        profile = svc.check_profile(
            raw_username=args.username,
            session_username=args.session,
        )
        _emit({"ok": True, "profile": profile})
        return 0
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1


def cmd_login(args: argparse.Namespace) -> int:
    svc = InstagramDownloaderService(downloads_dir_provider=get_downloads_folder)
    try:
        password = args.password
        if password is None and not args.two_factor:
            password = ""
        result = svc.login_instaloader_session(
            raw_username=args.username,
            password=password or "",
            two_factor_code=args.two_factor,
        )
        _emit({"ok": True, **result})
        return 0
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1


def cmd_download(args: argparse.Namespace) -> int:
    svc = InstagramDownloaderService(downloads_dir_provider=get_downloads_folder)
    try:
        job = svc.start_job(
            raw_username=args.username,
            media_type=args.media_type,
            max_items=args.max_items,
            session_username=args.session,
            max_workers=args.max_workers,
        )
    except Exception as exc:
        _emit({"event": "error", "error": str(exc)})
        return 1

    def _watch_stdin() -> None:
        try:
            for line in sys.stdin:
                if line.strip().lower() == "cancel":
                    svc.cancel_job(job.job_id)
                    break
        except Exception:
            pass

    watcher = threading.Thread(target=_watch_stdin, daemon=True)
    watcher.start()

    last_sig = ""
    while True:
        snap = job.to_dict()
        sig = (
            f"{snap['status']}:{snap['phase']}:{snap['processed_posts']}:"
            f"{snap['completed_posts']}:{snap['downloaded_count']}:{snap['skipped_count']}:"
            f"{snap['converted_webp_count']}:{len(snap['logs'])}:{snap['progress_percent']}"
        )
        if sig != last_sig:
            last_sig = sig
            _emit({"event": "progress", "job": snap})
        if snap["status"] in ("completed", "failed", "cancelled"):
            break
        time.sleep(0.2)

    return 0 if job.status in ("completed", "cancelled") else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Instagrammar Desktop Python worker")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("info")

    p_check = sub.add_parser("check-profile")
    p_check.add_argument("--username", required=True)
    p_check.add_argument("--session", default=None)

    p_login = sub.add_parser("login")
    p_login.add_argument("--username", required=True)
    p_login.add_argument("--password", default="")
    p_login.add_argument("--two-factor", default=None)

    p_dl = sub.add_parser("download")
    p_dl.add_argument("--username", required=True)
    p_dl.add_argument("--media-type", required=True, choices=["photos", "reels", "both"])
    p_dl.add_argument("--max-items", type=int, default=None)
    p_dl.add_argument("--max-workers", type=int, default=6)
    p_dl.add_argument("--session", default=None)

    args = parser.parse_args()
    if args.command == "info":
        return cmd_info()
    if args.command == "check-profile":
        return cmd_check_profile(args)
    if args.command == "login":
        return cmd_login(args)
    return cmd_download(args)


if __name__ == "__main__":
    raise SystemExit(main())
