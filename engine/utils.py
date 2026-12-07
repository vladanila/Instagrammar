"""Utility helpers for path resolution, username normalization, and WebP conversion."""

from __future__ import annotations

import html
import os
import re
import threading
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import urlparse

from PIL import Image

_USERNAME_RE = re.compile(r"^[a-z0-9._]{1,30}$")
_RESERVED_PATH_SEGMENTS = {
    "p",
    "reel",
    "reels",
    "tv",
    "stories",
    "explore",
    "accounts",
    "direct",
    "about",
    "legal",
}
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    "COM1",
    "COM2",
    "COM3",
    "COM4",
    "COM5",
    "COM6",
    "COM7",
    "COM8",
    "COM9",
    "LPT1",
    "LPT2",
    "LPT3",
    "LPT4",
    "LPT5",
    "LPT6",
    "LPT7",
    "LPT8",
    "LPT9",
}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm"}
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS


def get_downloads_folder() -> Path:
    """Resolve the user's OS Downloads folder across Windows, macOS, and Linux."""
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                raw_path, _ = winreg.QueryValueEx(
                    key, "{374DE290-123F-4565-9164-39C4925E467B}"
                )
            expanded = os.path.expandvars(str(raw_path)).strip()
            if expanded:
                downloads_path = Path(expanded)
                downloads_path.mkdir(parents=True, exist_ok=True)
                return downloads_path
        except OSError:
            pass
    elif os.name == "posix":
        xdg_path = _read_xdg_downloads_dir()
        if xdg_path is not None:
            xdg_path.mkdir(parents=True, exist_ok=True)
            return xdg_path

    downloads_path = Path.home() / "Downloads"
    downloads_path.mkdir(parents=True, exist_ok=True)
    return downloads_path


def _read_xdg_downloads_dir() -> Optional[Path]:
    """Parse XDG_DOWNLOAD_DIR from ~/.config/user-dirs.dirs on Linux if present."""
    config_file = Path.home() / ".config" / "user-dirs.dirs"
    if not config_file.is_file():
        return None
    try:
        for line in config_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("XDG_DOWNLOAD_DIR="):
                raw_val = stripped.split("=", 1)[1].strip().strip('"').strip("'")
                raw_val = raw_val.replace("$HOME", str(Path.home()))
                expanded = os.path.expandvars(raw_val)
                if expanded:
                    return Path(expanded)
    except OSError:
        return None
    return None


def normalize_username(raw_input: str) -> str:
    """Normalize an Instagram username, @handle, or profile URL into a clean handle."""
    value = (raw_input or "").strip()
    if not value:
        raise ValueError("Please enter an Instagram username or profile URL.")

    lower_val = value.lower()
    if "instagram.com" in lower_val or lower_val.startswith(("http://", "https://")):
        candidate = value if "://" in value else f"https://{value}"
        parsed = urlparse(candidate)
        netloc = (parsed.hostname or "").lower()
        if netloc != "instagram.com" and not netloc.endswith(".instagram.com"):
            raise ValueError("URL must be an instagram.com profile link.")
        segments = [seg for seg in parsed.path.split("/") if seg]
        if not segments:
            raise ValueError("Could not find a username in that Instagram URL.")
        username = segments[0].lstrip("@")
        if username.lower() in _RESERVED_PATH_SEGMENTS:
            raise ValueError(
                "Please enter a profile URL or username, not a post/reel/stories link."
            )
    else:
        username = value.lstrip("@").strip("/")

    username = username.lower()
    if (
        not _USERNAME_RE.match(username)
        or ".." in username
        or username.startswith(".")
        or username.endswith(".")
    ):
        raise ValueError(
            "Invalid Instagram username. Use 1-30 letters, numbers, periods, or underscores."
        )
    return username


def convert_webp_to_jpg(
    webp_path: Path, quality: int = 95, delete_original: bool = True
) -> Path:
    """Convert a .webp image file to .jpg, preserving EXIF, ICC profile, and timestamps."""
    if not webp_path.is_file():
        raise FileNotFoundError(f"WebP file not found: {webp_path}")
    if webp_path.suffix.lower() != ".webp":
        raise ValueError(f"Expected a .webp file, got: {webp_path.name}")

    jpg_path = webp_path.with_suffix(".jpg")
    temp_path = webp_path.with_name(
        f".{webp_path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.jpg"
    )
    stat = webp_path.stat()

    try:
        with Image.open(webp_path) as img:
            if getattr(img, "is_animated", False):
                img.seek(0)
            exif_bytes = img.info.get("exif")
            icc_profile = img.info.get("icc_profile")

            if img.mode in ("RGBA", "LA", "PA") or (
                img.mode == "P" and "transparency" in img.info
            ):
                rgba = img.convert("RGBA")
                background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                rgb_img = Image.alpha_composite(background, rgba).convert("RGB")
            elif img.mode != "RGB":
                rgb_img = img.convert("RGB")
            else:
                rgb_img = img.copy()

            save_kwargs = {"format": "JPEG", "quality": quality, "optimize": True}
            if exif_bytes:
                save_kwargs["exif"] = exif_bytes
            if icc_profile:
                save_kwargs["icc_profile"] = icc_profile
            rgb_img.save(temp_path, **save_kwargs)

        temp_path.replace(jpg_path)
        os.utime(jpg_path, (stat.st_atime, stat.st_mtime))
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise

    if delete_original:
        webp_path.unlink(missing_ok=True)
    return jpg_path


def ensure_username_prefix(file_path: Path, username: str) -> Path:
    """Ensure a downloaded media file's name begins with '<username>_'."""
    prefix = f"{username}_"
    if file_path.name.startswith(prefix):
        return file_path

    candidate = file_path.with_name(f"{prefix}{file_path.name}")
    counter = 1
    while candidate.exists() and candidate != file_path:
        candidate = file_path.with_name(f"{prefix}{file_path.stem}_{counter}{file_path.suffix}")
        counter += 1
    file_path.replace(candidate)
    return candidate


def classify_media_kind(file_path: Path) -> str:
    """Return 'reel' for video files and 'photo' for image files."""
    return "reel" if file_path.suffix.lower() in VIDEO_EXTENSIONS else "photo"


def account_folder_name(username: str) -> str:
    """Return a safe directory name inside Downloads for the given normalized username."""
    clean = username.strip()
    if os.name == "nt" and clean.upper() in _WINDOWS_RESERVED_NAMES:
        return f"{clean}_"
    return clean


_META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_META_ATTR_CONTENT_RE = re.compile(
    r"""\bcontent\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE
)
_META_POSTS_RE = re.compile(
    r"([0-9][0-9.,]*\s*[KMBkmb]?)\s+Posts?\b", re.IGNORECASE
)
_META_FOLLOWERS_RE = re.compile(
    r"([0-9][0-9.,]*\s*[KMBkmb]?)\s+Followers?\b", re.IGNORECASE
)


def _parse_compact_count(raw: str) -> Optional[int]:
    """Convert '77', '1,234', or '273K' into an integer count."""
    cleaned = raw.strip().replace(",", "").replace(" ", "")
    if not cleaned:
        return None
    suffix = cleaned[-1].upper()
    multiplier = 1
    if suffix in ("K", "M", "B"):
        cleaned = cleaned[:-1]
        multiplier = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[suffix]
    try:
        value = float(cleaned) * multiplier
    except ValueError:
        return None
    return max(0, int(round(value)))


def extract_profile_meta_counts(page_html: str) -> Dict[str, Optional[int]]:
    """Extract post and follower counts from Instagram profile HTML meta description tags."""
    posts: Optional[int] = None
    followers: Optional[int] = None
    for tag in _META_TAG_RE.findall(page_html or ""):
        lower_tag = tag.lower()
        if "description" not in lower_tag:
            continue
        m_content = _META_ATTR_CONTENT_RE.search(tag)
        if not m_content:
            continue
        content = html.unescape(m_content.group(1) or m_content.group(2) or "")
        if posts is None:
            m_posts = _META_POSTS_RE.search(content)
            if m_posts:
                posts = _parse_compact_count(m_posts.group(1))
        if followers is None:
            m_followers = _META_FOLLOWERS_RE.search(content)
            if m_followers:
                followers = _parse_compact_count(m_followers.group(1))
        if posts is not None and followers is not None:
            break
    return {"mediacount": posts, "followers": followers}
