import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services import queue as q, inline_preview as preview, youtube_retry as yt

URL = "https://www.youtube.com/shorts/abcdefghijk"


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(yt, "gate", yt.Gate()))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.jar = Path(tmp.name) / "youtube.cookies.txt"
        self.jar.write_text("test")
        self.files = self.enterContext(patch.object(q, "cookie_files_for_url", return_value=[self.jar]))

    def test_limit(self):
        with patch.object(q.yt_dlp, "YoutubeDL") as ctor, patch("services.youtube_retry.sleep") as wait:
            extract = ctor.return_value.__enter__.return_value.extract_info
            extract.side_effect = q.yt_dlp.utils.DownloadError("Sign in to confirm you're not a bot")
            with tempfile.TemporaryDirectory() as root, self.assertRaises(q.yt_dlp.utils.DownloadError):
                q._download_post(URL, Path(root))
            self.assertEqual(extract.call_count, 8)
            self.assertEqual(wait.call_count, 7)
            self.assertEqual(ctor.call_args.args[0]["retries"], 0)

            paths = [call.args[0].get("cookiefile") for call in ctor.call_args_list]
            self.assertEqual(paths[:4], [None] * 4)
            self.assertTrue(all(paths[4:]))
            self.assertTrue(all(not Path(path).exists() for path in paths[4:]))

    def test_no_cookie(self):
        self.files.return_value = []
        with patch.object(q.yt_dlp, "YoutubeDL") as ctor, patch("services.youtube_retry.sleep"):
            extract = ctor.return_value.__enter__.return_value.extract_info
            extract.side_effect = TimeoutError()
            with self.assertRaises(q.MediaPreparationError):
                q._ydl_download(URL, "unused")
            self.assertEqual(extract.call_count, 4)

    def test_first_authenticated_success(self):
        with patch.object(q.yt_dlp, "YoutubeDL") as ctor, patch("services.youtube_retry.sleep"):
            extract = ctor.return_value.__enter__.return_value.extract_info
            extract.side_effect = [TimeoutError()] * 4 + [{"id": "test"}]
            self.assertEqual(q._ydl_download(URL, "unused")[0], "test")
            self.assertEqual(extract.call_count, 5)
            self.assertIn("cookiefile", ctor.call_args.args[0])

    def test_private(self):
        with patch.object(q.yt_dlp, "YoutubeDL") as ctor:
            extract = ctor.return_value.__enter__.return_value.extract_info
            extract.side_effect = q.yt_dlp.utils.DownloadError("Private video. Sign in")
            with self.assertRaises(q.MediaPreparationError):
                q._ydl_download(URL, "unused")
            self.assertEqual(extract.call_count, 1)

    def test_busy_preview(self):
        from services.youtube_retry import slot
        with slot, patch.object(q.yt_dlp, "YoutubeDL") as ctor:
            self.assertEqual(preview._inspect_preview(URL), preview.PreviewStatus.RETRY)
            ctor.assert_not_called()


    def test_post_recovery(self):
        with patch.object(q.yt_dlp, "YoutubeDL") as ctor, patch("services.youtube_retry.sleep") as wait:
            extract = ctor.return_value.__enter__.return_value.extract_info

            def attempt(url, download):
                if extract.call_count == 1:
                    raise TimeoutError()
                if extract.call_count == 2:
                    raise q.yt_dlp.utils.DownloadError("HTTP Error 429: Too Many Requests")
                Path(ctor.call_args.args[0]["outtmpl"]).with_name("00001.mp4").write_bytes(b"test")
                return {"title": "test"}

            extract.side_effect = attempt
            with tempfile.TemporaryDirectory() as root:
                post = q._download_post(URL, Path(root))
                self.assertEqual(len(post.files), 1)
                self.assertEqual(post.files[0].read_bytes(), b"test")
            self.assertEqual([call.args[0] for call in wait.call_args_list], [5, 5])

    def test_other_platform_unchanged(self):
        self.files.return_value = []
        with patch.object(q.yt_dlp, "YoutubeDL") as ctor:
            extract = ctor.return_value.__enter__.return_value.extract_info
            extract.side_effect = q.yt_dlp.utils.DownloadError("HTTP Error 403")
            with self.assertRaises(q.MediaPreparationError):
                q._ydl_download("https://vimeo.com/123", "unused")
            self.assertEqual(extract.call_count, 1)
            self.assertEqual(ctor.call_args.args[0]["retries"], 5)

    def test_spacing_pause_and_recovery(self):
        with patch.object(yt, "monotonic", return_value=100) as now, patch.object(yt, "sleep") as wait:
            yt.run(lambda: True)
            now.return_value = 102
            yt.run(lambda: True)
            wait.assert_called_once_with(3)
            def denied():
                raise q.yt_dlp.utils.DownloadError("Sign in")

            for _ in range(3):
                with self.assertRaises(q.yt_dlp.utils.DownloadError):
                    yt.run(denied)
            with self.assertRaises(yt.Busy):
                yt.run(lambda: self.fail("sent request during pause"))
            now.return_value += 301
            self.assertTrue(yt.run(lambda: True))
