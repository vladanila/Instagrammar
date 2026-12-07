"""Unit tests for the Instagrammar Desktop Python worker bridge."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import requests
from PIL import Image

ENGINE_DIR = Path(__file__).resolve().parent
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))

from downloader import InstagramDownloaderService  # noqa: E402
from utils import extract_profile_meta_counts, normalize_username  # noqa: E402


class DesktopWorkerTests(unittest.TestCase):
    def test_worker_info_cli_returns_valid_json(self) -> None:
        res = subprocess.run(
            [sys.executable, str(ENGINE_DIR / "worker.py"), "info"],
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(res.stdout.strip())
        self.assertTrue(payload["ok"])
        self.assertTrue(Path(payload["downloads_dir"]).is_dir())
        self.assertIn("instaloader_version", payload)

    def test_engine_downloads_to_username_subfolder_and_converts_webp(self) -> None:
        buf = io.BytesIO()
        Image.new("RGB", (16, 16), (255, 100, 120)).save(buf, "WEBP")
        webp_bytes = buf.getvalue()

        class PostStub:
            shortcode = "DESK01"
            typename = "GraphImage"
            is_video = False
            date_utc = datetime(2026, 7, 1, 10, 0, 0)
            date_local = date_utc
            url = "https://cdn.example.invalid/desk01.webp"
            mediacount = 1

        class ProfileStub:
            username = "nasa"
            mediacount = 1
            is_private = False

            def get_posts(self):
                return iter([PostStub()])

        def fake_get_raw(_url: str) -> requests.Response:
            resp = requests.Response()
            resp.status_code = 200
            resp.headers["Content-Type"] = "image/webp"
            resp.raw = io.BytesIO(webp_bytes)
            return resp

        with tempfile.TemporaryDirectory() as tmpdir:
            downloads = Path(tmpdir)
            svc = InstagramDownloaderService(downloads_dir_provider=lambda: downloads)
            with (
                patch("downloader.instaloader.Profile.from_username", return_value=ProfileStub()),
                patch("instaloader.instaloadercontext.InstaloaderContext.get_raw", side_effect=fake_get_raw),
            ):
                job = svc.start_job("nasa", "photos", max_workers=2)
                while job.status in ("queued", "running"):
                    pass
                snap = job.to_dict()

            self.assertEqual(snap["status"], "completed")
            self.assertEqual(snap["progress_percent"], 100.0)
            self.assertEqual(snap["converted_webp_count"], 1)
            saved = list((downloads / "nasa").iterdir())
            self.assertEqual(len(saved), 1)
            self.assertTrue(saved[0].name.startswith("nasa_"))
            self.assertEqual(saved[0].suffix, ".jpg")

    def test_utils_helpers_available(self) -> None:
        self.assertEqual(normalize_username("@Nasa"), "nasa")
        self.assertEqual(
            extract_profile_meta_counts('<meta property="og:description" content="50 Followers, 77 Posts" />')["mediacount"],
            77,
        )

    def test_worker_emit_handles_unicode_under_cp1252_pipe(self) -> None:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "0"
        env["PYTHONIOENCODING"] = "cp1252"
        script = "\n".join(
            [
                f"import sys; sys.path.insert(0, {str(ENGINE_DIR)!r})",
                "from unittest.mock import patch",
                "import worker",
                "sample = {'username': 'fan_acc', 'full_name': 'Fan \\U0001faad Studio', 'biography': 'Art \\U0001faad'}",
                "with patch.object(worker.InstagramDownloaderService, 'check_profile', return_value=sample):",
                "    sys.argv = ['worker.py', 'check-profile', '--username', 'fan_acc']",
                "    raise SystemExit(worker.main())",
            ]
        )
        res = subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            capture_output=True,
            text=True,
            encoding="ascii",
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        payload = json.loads(res.stdout.strip())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["profile"]["full_name"], "Fan \U0001faad Studio")
        self.assertEqual(payload["profile"]["biography"], "Art \U0001faad")

    def test_logged_out_schema_change_falls_back_to_profile_get_posts(self) -> None:
        import instaloader

        class DummyPost:
            shortcode = "FALLBACK01"
            typename = "GraphImage"
            is_video = False
            date_utc = datetime(2026, 7, 1, 10, 0, 0)
            date_local = date_utc
            url = "https://cdn.example.invalid/fallback01.jpg"
            mediacount = 1

        class FakeProfile(instaloader.Profile):
            def __init__(self) -> None:
                self._context = None  # type: ignore[assignment]
                self._node = {"username": "fallback_user", "is_private": False}
                self._metadata = None

            @property
            def username(self) -> str:
                return "fallback_user"

            @property
            def is_private(self) -> bool:
                return False

            def get_posts(self):
                return iter([DummyPost()])

        buf = io.BytesIO()
        Image.new("RGB", (12, 12), (20, 120, 220)).save(buf, "JPEG")
        jpg_bytes = buf.getvalue()

        def fake_get_raw(_url: str) -> requests.Response:
            resp = requests.Response()
            resp.status_code = 200
            resp.headers["Content-Type"] = "image/jpeg"
            resp.raw = io.BytesIO(jpg_bytes)
            return resp

        with tempfile.TemporaryDirectory() as tmpdir:
            svc = InstagramDownloaderService(downloads_dir_provider=lambda: Path(tmpdir))
            with (
                patch("downloader.instaloader.Profile.from_username", return_value=FakeProfile()),
                patch("instaloader.instaloadercontext.InstaloaderContext.get_page_data", return_value=[]),
                patch("instaloader.instaloadercontext.InstaloaderContext.get_raw", side_effect=fake_get_raw),
            ):
                job = svc.start_job("fallback_user", "photos", max_workers=1)
                while job.status in ("queued", "running"):
                    pass
                snap = job.to_dict()

            self.assertEqual(snap["status"], "completed")
            self.assertEqual(snap["downloaded_count"], 1)
            self.assertTrue(any("falling back" in entry["message"].lower() for entry in snap["logs"]))


if __name__ == "__main__":
    unittest.main()
