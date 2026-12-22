import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import handlers.link as link_handler
import services.queue as queue


SOURCE_URL = "https://www.tiktok.com/@a/video/123"


class MediaInspectionTests(unittest.TestCase):
    def test_inspection_uses_one_extract_and_sanitizes_info(self):
        ydl = MagicMock()
        ydl.__enter__.return_value = ydl
        ydl.extract_info.return_value = {
            "id": "123",
            "webpage_url": SOURCE_URL,
            "like_count": 9,
            "description": "desc",
            "formats": [],
        }
        ydl.sanitize_info.return_value = {
            "id": "123",
            "webpage_url": SOURCE_URL,
        }

        with patch.object(queue.yt_dlp, "YoutubeDL", return_value=ydl):
            inspection = queue.inspect_media(SOURCE_URL)

        ydl.extract_info.assert_called_once_with(SOURCE_URL, download=False)
        ydl.sanitize_info.assert_called_once_with(ydl.extract_info.return_value)
        self.assertEqual(
            inspection.identity,
            queue.MediaIdentity(queue.MediaProvider.TIKTOK, "123"),
        )
        self.assertEqual(inspection.info["id"], "123")

    def test_inspection_from_snapshot_restores_application_fields(self):
        info = {
            "id": "123",
            "webpage_url": SOURCE_URL,
            "like_count": 9,
            "description": "desc",
            "width": 720,
            "height": 1280,
            "duration": 12.5,
            "formats": [
                {
                    "format_id": "combined",
                    "vcodec": "h264",
                    "acodec": "aac",
                    "width": 720,
                    "height": 1280,
                    "fps": 30,
                    "filesize": 20_000_000,
                }
            ],
        }

        inspection = queue._inspection_from_snapshot(SOURCE_URL, info)

        self.assertEqual(
            inspection.identity,
            queue.MediaIdentity(queue.MediaProvider.TIKTOK, "123"),
        )
        self.assertEqual(inspection.source_url, SOURCE_URL)
        self.assertEqual(inspection.likes, 9)
        self.assertEqual(inspection.description, "desc")
        self.assertEqual((inspection.width, inspection.height), (720, 1280))
        self.assertEqual(inspection.duration, 12.5)
        self.assertEqual([quality.format_id for quality in inspection.qualities], ["combined"])
        self.assertIs(inspection.info, info)

    def test_inspection_snapshot_selects_fast_h264_format(self):
        info = {
            "id": "123",
            "webpage_url": SOURCE_URL,
            "formats": [
                {"format_id": "hevc", "vcodec": "h265", "acodec": "aac", "fps": 60},
                {"format_id": "h264-aac", "vcodec": "avc1.4d401f", "acodec": "aac", "fps": 30},
            ],
        }

        inspection = queue._inspection_from_snapshot(SOURCE_URL, info)

        self.assertEqual(inspection.fast_format_id, "h264-aac")

    def test_instagram_unknown_mp4_fallback_selects_high_quality_candidate(self):
        info = {
            "id": "Dac5mHoN9x-",
            "webpage_url": "https://www.instagram.com/reel/Dac5mHoN9x-/",
            "formats": [
                {
                    "format_id": "unknown-mp4",
                    "ext": "mp4",
                    "vcodec": None,
                    "acodec": None,
                    "width": None,
                    "height": None,
                    "fps": None,
                },
                {
                    "format_id": "audio",
                    "ext": "m4a",
                    "vcodec": "none",
                    "acodec": "mp4a.40.5",
                    "abr": 128,
                },
            ],
        }

        inspection = queue._inspection_from_snapshot(
            "https://www.instagram.com/reel/Dac5mHoN9x-/",
            info,
        )

        self.assertEqual(inspection.fast_format_id, "unknown-mp4")

    def test_instagram_explicit_h264_is_preferred_over_unknown_mp4(self):
        formats = [
            {
                "format_id": "unknown-high",
                "ext": "mp4",
                "vcodec": "unknown",
                "acodec": None,
                "width": 1080,
                "height": 1920,
                "fps": 60,
            },
            {
                "format_id": "h264",
                "ext": "mp4",
                "vcodec": "avc1.64002a",
                "acodec": "aac",
                "width": 720,
                "height": 1280,
                "fps": 30,
            },
        ]

        self.assertEqual(
            queue.select_fast_h264_format(formats, allow_unknown_mp4=True),
            "h264",
        )

    def test_instagram_unknown_candidates_keep_fps_resolution_bitrate_order(self):
        formats = [
            {
                "format_id": "unknown-low",
                "ext": "mp4",
                "vcodec": None,
                "acodec": None,
                "width": 720,
                "height": 1280,
                "fps": 30,
                "tbr": 800,
            },
            {
                "format_id": "unknown-high",
                "ext": "mp4",
                "vcodec": "unknown",
                "acodec": None,
                "width": 1080,
                "height": 1920,
                "fps": 60,
                "tbr": 1200,
            },
        ]

        self.assertEqual(
            queue.select_fast_h264_format(formats, allow_unknown_mp4=True),
            "unknown-high",
        )

    def test_unknown_mp4_fallback_is_not_enabled_for_tiktok(self):
        formats = [
            {
                "format_id": "unknown-mp4",
                "ext": "mp4",
                "vcodec": None,
                "acodec": "aac",
            }
        ]

        self.assertIsNone(queue.select_fast_h264_format(formats))

    def test_post_download_known_bad_codec_is_rejected_after_probe(self):
        probe = queue.MediaProbe(
            has_video=True,
            has_audio=True,
            video_codec="vp9",
            audio_codec="aac",
        )

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "video.mp4"
            path.write_bytes(b"video")
            with patch.object(queue, "_probe_media", return_value=probe):
                with self.assertRaises(queue.NoFastH264FormatError):
                    queue._prepare_telegram_video(path)

    def test_require_fast_h264_format_rejects_snapshot_without_h264(self):
        inspection = queue.MediaInspection(
            identity=None,
            source_url=SOURCE_URL,
            likes=None,
            description=None,
            width=None,
            height=None,
            duration=None,
            qualities=(),
            info={"formats": [{"format_id": "hevc", "vcodec": "h265", "acodec": "aac"}]},
        )

        with self.assertRaises(queue.NoFastH264FormatError):
            queue.require_fast_h264_format(inspection)

    def test_snapshot_write_is_atomic_and_loads_only_json_objects(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            queue, "VIDEO_DIR", Path(directory)
        ), patch.object(queue.os, "replace", wraps=os.replace) as replace:
            path = queue.write_info_snapshot("job", {"id": "123"})

            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"id": "123"})
            self.assertEqual(queue._load_info_snapshot("job"), {"id": "123"})
            replace.assert_called_once()
            temporary_path, final_path = map(Path, replace.call_args.args)
            self.assertEqual(final_path, path)
            self.assertIn("job.", temporary_path.name)
            self.assertTrue(temporary_path.name.endswith(".info.tmp"))
            self.assertFalse(temporary_path.exists())

            path.write_text("[]", encoding="utf-8")
            with self.assertRaises(queue.StaleInfoSnapshotError):
                queue._load_info_snapshot("job")

    def test_corrupt_snapshot_raises_typed_stale_error(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            queue, "VIDEO_DIR", Path(directory)
        ):
            (Path(directory) / "job.info.json").write_text("{broken", encoding="utf-8")

            with self.assertRaises(queue.StaleInfoSnapshotError):
                queue._load_info_snapshot("job")

    def test_permission_error_is_not_classified_as_stale_snapshot(self):
        """Fails if a local permission/ENOSPC error triggers a second extractor path."""
        with tempfile.TemporaryDirectory() as directory, patch.object(
            queue, "VIDEO_DIR", Path(directory)
        ):
            snapshot = Path(directory) / "job.info.json"
            snapshot.write_text("{}", encoding="utf-8")
            with patch.object(Path, "read_text", side_effect=PermissionError("denied")):
                with self.assertRaises(PermissionError):
                    queue._load_info_snapshot("job")

    def test_download_from_info_file_uses_snapshot_and_rejects_nonzero_exit(self):
        info = {
            "id": "123",
            "description": "desc",
            "width": 720,
            "height": 1280,
            "duration": 12.5,
        }
        with tempfile.TemporaryDirectory() as directory, patch.object(
            queue, "VIDEO_DIR", Path(directory)
        ):
            info_path = queue.write_info_snapshot("job", info)
            ydl = MagicMock()
            ydl.__enter__.return_value = ydl
            ydl.download_with_info_file.return_value = 0

            with patch.object(queue.yt_dlp, "YoutubeDL", return_value=ydl) as youtube_dl:
                metadata = queue._ydl_download_from_info_file(
                    SOURCE_URL,
                    info_path,
                    str(Path(directory) / "job.%(ext)s"),
                    "format-1",
                )

            self.assertEqual(metadata, ("123", 720, 1280, "desc", 12.5))
            ydl.download_with_info_file.assert_called_once_with(str(info_path))
            options = youtube_dl.call_args.args[0]
            self.assertEqual(options["format"], "format-1")
            self.assertEqual(options["max_filesize"], queue.MAX_SOURCE_VIDEO_BYTES)
            ydl.extract_info.assert_not_called()

            ydl.download_with_info_file.return_value = 1
            with patch.object(queue.yt_dlp, "YoutubeDL", return_value=ydl) as youtube_dl:
                with self.assertRaises(queue.NoFastH264FormatError):
                    queue._ydl_download_from_info_file(
                        SOURCE_URL,
                        info_path,
                        str(Path(directory) / "job.%(ext)s"),
                        None,
                    )
            youtube_dl.assert_not_called()

    def test_cleanup_removes_snapshot_remux_temp_and_part_directories(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            queue, "VIDEO_DIR", Path(directory)
        ):
            for name in ("job.info.json", "job.atomic.info.tmp", "job.telegram.mp4"):
                (Path(directory) / name).write_bytes(b"x")
            parts = Path(directory) / "job_parts_abc"
            parts.mkdir()
            (parts / "part_001.mp4").write_bytes(b"x")

            queue._remove_download_files("job")

            self.assertFalse(any(Path(directory).iterdir()))

    def test_gallery_fallback_uses_local_identity_without_ytdlp_resolve(self):
        """Fails if direct gallery fallback performs another yt-dlp URL extraction."""
        instagram_url = "https://www.instagram.com/reel/AbC_123"
        probe = queue.MediaProbe(
            has_video=True,
            has_audio=True,
            video_codec="h264",
            audio_codec="aac",
            width=640,
            height=360,
            duration=5.0,
        )

        with tempfile.TemporaryDirectory() as directory, patch.object(
            queue,
            "VIDEO_DIR",
            Path(directory),
        ):
            output = Path(directory) / "job.mp4"

            def gallery_cli(command, **_kwargs):
                work_dir = Path(command[command.index("--directory") + 1])
                (work_dir / "1_video.mp4").write_bytes(b"video")
                return SimpleNamespace(returncode=0)

            with (
                patch.object(
                    queue,
                    "_gallery_tiktok_video_download",
                    side_effect=queue.NoFastH264FormatError("advanced HEVC"),
                ),
                patch.object(queue, "cookie_files_for_url", return_value=[]),
                patch.object(queue.subprocess, "run", side_effect=gallery_cli),
                patch.object(queue, "_probe_media", return_value=probe),
                patch.object(queue.yt_dlp, "YoutubeDL") as youtube_dl,
            ):
                result = queue._gallery_download(instagram_url, output)

        self.assertEqual(result.media_id, "AbC_123")
        self.assertEqual(result.path.suffix, ".mp4")
        youtube_dl.assert_not_called()

    def test_gallery_cookie_variants_preserve_no_fast_after_later_generic_failure(self):
        no_fast_error = queue.NoFastH264FormatError("downloaded HEVC")
        context = (object(), {"post_type": "video"}, SOURCE_URL)

        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(
                    queue,
                    "cookie_files_for_url",
                    return_value=[Path(directory) / "cookies.txt"],
                ),
                patch.object(queue, "_gallery_tiktok_context", return_value=context),
                patch.object(
                    queue,
                    "_download_tiktok_post",
                    side_effect=[no_fast_error, RuntimeError("cookie retry failed")],
                ),
            ):
                with self.assertRaises(queue.NoFastH264FormatError) as captured:
                    queue._gallery_tiktok_video_download(
                        SOURCE_URL,
                        Path(directory) / "video.mp4",
                    )

        self.assertIs(captured.exception, no_fast_error)


class InfoSnapshotWorkerFallbackTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _photo_inspection() -> queue.MediaInspection:
        info = {
            "id": "123",
            "webpage_url": SOURCE_URL,
            "formats": [
                {"format_id": "audio", "vcodec": "none", "acodec": "aac"},
            ],
        }
        return queue.MediaInspection(
            queue.MediaIdentity(queue.MediaProvider.TIKTOK, "123"),
            SOURCE_URL,
            9,
            "desc",
            None,
            None,
            None,
            (),
            info,
            None,
        )

    @staticmethod
    def _photo_job(job_id: int = 10) -> queue.QueueJob:
        return queue.QueueJob(
            job_id,
            "1",
            "1",
            f"photo-{job_id}",
            SOURCE_URL,
            None,
            None,
            "direct:no_description",
            None,
        )

    async def test_photo_snapshot_without_fast_video_selector_calls_gallery_slideshow(self):
        """Fails if selector absence terminates before the gallery fallback."""
        job = self._photo_job()
        inspection = self._photo_inspection()
        gallery = MagicMock(return_value=None)

        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(queue, "VIDEO_DIR", Path(directory)),
                patch.object(
                    queue,
                    "_find_worker_cached_video",
                    AsyncMock(return_value=None),
                ),
                patch.object(queue, "_load_info_snapshot", return_value=inspection.info),
                patch.object(queue, "_inspection_from_snapshot", return_value=inspection),
                patch.object(queue, "_ydl_download_from_info_file") as snapshot_download,
                patch.object(queue, "_gallery_download", gallery),
                patch.object(queue, "_discard_job", AsyncMock()),
                patch.object(queue, "_show_download_error", AsyncMock()),
                patch.object(queue, "_remove_download_files"),
                self.assertLogs(level="INFO"),
            ):
                await queue._process_video_job(MagicMock(), job)

        gallery.assert_called_once_with(
            SOURCE_URL,
            Path(directory) / f"{job.filename}.mp4",
        )
        snapshot_download.assert_not_called()

    async def _run_generated_photo_slideshow(self, *, has_audio: bool) -> list[str]:
        job = self._photo_job(11 if has_audio else 12)
        inspection = self._photo_inspection()
        metrics = queue.JobStageMetrics(job.id)
        ffmpeg_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as directory:
            work_dir = Path(directory)
            image = work_dir / "1_photo.jpg"
            image.write_bytes(b"image")
            audio = work_dir / "1_audio.m4a" if has_audio else None
            if audio is not None:
                audio.write_bytes(b"audio")
            output = work_dir / f"{job.filename}.mp4"
            probe = queue.MediaProbe(
                has_video=True,
                has_audio=has_audio,
                video_codec="h264",
                audio_codec="aac" if has_audio else None,
                width=queue.SLIDESHOW_WIDTH,
                height=queue.SLIDESHOW_HEIGHT,
                duration=5.0,
                pixel_format="yuv420p",
                sample_aspect_ratio="1:1",
            )

            def ffmpeg_run(command, **_kwargs):
                ffmpeg_commands.append(command)
                Path(command[-1]).write_bytes(b"slideshow")
                return SimpleNamespace(returncode=0)

            def gallery_download(_url, slideshow_path):
                queue._build_slideshow([image], audio, slideshow_path)
                return queue.GalleryDownloadResult(
                    "123",
                    slideshow_path,
                    probe,
                    probe.width,
                    probe.height,
                    None,
                    probe.duration,
                    generated_slideshow=True,
                )

            prepare = MagicMock(side_effect=AssertionError("generated slideshow was re-prepared"))
            deliver = AsyncMock(return_value="telegram-file-id")
            show_error = AsyncMock()
            log_summary = MagicMock(wraps=metrics.log_summary)
            with (
                patch.object(queue, "VIDEO_DIR", work_dir),
                patch.object(queue, "JobStageMetrics", return_value=metrics),
                patch.object(metrics, "log_summary", log_summary),
                patch.object(queue, "_find_worker_cached_video", AsyncMock(return_value=None)),
                patch.object(queue, "_load_info_snapshot", return_value=inspection.info),
                patch.object(queue, "_inspection_from_snapshot", return_value=inspection),
                patch.object(queue, "_ydl_download_from_info_file") as snapshot_download,
                patch.object(queue, "_gallery_download", side_effect=gallery_download) as gallery,
                patch.object(queue.subprocess, "run", side_effect=ffmpeg_run),
                patch.object(queue, "_prepare_telegram_video", prepare),
                patch.object(
                    queue,
                    "_split_video",
                    return_value=queue.VideoSplitOutcome([output], None, 0),
                ),
                patch.object(queue, "_deliver_video", deliver),
                patch.object(queue, "_finish_video_job", AsyncMock()),
                patch.object(queue, "_discard_job", AsyncMock()),
                patch.object(queue, "_show_download_error", show_error),
                patch.object(queue, "_remove_download_files"),
                patch.object(queue.asyncio, "sleep", AsyncMock()),
            ):
                await queue._process_video_job(MagicMock(), job)

            gallery.assert_called_once_with(SOURCE_URL, output)
            snapshot_download.assert_not_called()
            prepare.assert_not_called()
            show_error.assert_not_awaited()
            deliver.assert_awaited_once()
            self.assertEqual(metrics.preparation_mode, "slideshow_encode")
            log_summary.assert_called_once_with(
                cache_status="miss",
                ffmpeg_bypassed=False,
                queue_wait_ms=None,
            )

        self.assertEqual(len(ffmpeg_commands), 1)
        return ffmpeg_commands[0]

    async def test_photo_gallery_with_audio_delivers_slideshow_encode_mode(self):
        command = await self._run_generated_photo_slideshow(has_audio=True)

        self.assertIn("-c:a", command)
        self.assertIn("aac", command)
        self.assertIn("0:v:0", command)
        self.assertIn("1:a:0", command)
        self.assertNotIn("-an", command)

    async def test_photo_gallery_without_audio_delivers_silent_slideshow(self):
        command = await self._run_generated_photo_slideshow(has_audio=False)

        self.assertIn("-an", command)
        self.assertNotIn("-c:a", command)

    async def test_legacy_hevc_format_id_cannot_force_slow_transcode(self):
        """A queued legacy selector must not bypass the current H.264 inspection."""
        job = queue.QueueJob(
            7,
            "1",
            "1",
            "legacy",
            SOURCE_URL,
            "hevc-id",
            None,
            None,
            None,
        )
        inspection = queue.MediaInspection(
            queue.MediaIdentity(queue.MediaProvider.TIKTOK, "123"),
            SOURCE_URL,
            None,
            None,
            640,
            360,
            5.0,
            (),
            {"id": "123", "webpage_url": SOURCE_URL},
            "h264-aac",
        )

        with tempfile.TemporaryDirectory() as directory:
            video_path = Path(directory) / "legacy.mp4"

            def download(*_args):
                video_path.write_bytes(b"video")
                return "123", 640, 360, None, 5.0

            with (
                patch.object(queue, "VIDEO_DIR", Path(directory)),
                patch.object(queue, "_load_info_snapshot", return_value=inspection.info),
                patch.object(queue, "_inspection_from_snapshot", return_value=inspection),
                patch.object(queue, "_ydl_download_from_info_file", side_effect=download) as snapshot_download,
                patch.object(
                    queue,
                    "_prepare_telegram_video",
                    side_effect=queue.MediaPreparationError("stop after download"),
                ),
                patch.object(queue, "_discard_job", AsyncMock()),
                patch.object(queue, "_show_download_error", AsyncMock()),
                patch.object(queue, "_remove_download_files"),
                self.assertLogs(level="ERROR"),
            ):
                await queue._process_video_job(MagicMock(), job)

        self.assertEqual(snapshot_download.call_args.args[3], "h264-aac")

    async def test_typed_snapshot_download_failure_calls_gallery_directly(self):
        job = queue.QueueJob(
            1,
            "1",
            "1",
            "job",
            SOURCE_URL,
            None,
            None,
            None,
            None,
        )
        inspection = queue.MediaInspection(
            queue.MediaIdentity(queue.MediaProvider.TIKTOK, "123"),
            SOURCE_URL,
            9,
            "desc",
            720,
            1280,
            10.0,
            (),
            {"id": "123", "webpage_url": SOURCE_URL},
            "h264-aac",
        )

        with tempfile.TemporaryDirectory() as directory:
            video_path = Path(directory) / "job.mp4"

            def fallback_download(*_args):
                video_path.write_bytes(b"video")
                probe = queue.MediaProbe(
                    has_video=True,
                    has_audio=True,
                    video_codec="h264",
                    audio_codec="aac",
                    width=720,
                    height=1280,
                    duration=10.0,
                )
                return queue.GalleryDownloadResult(
                    "123",
                    video_path,
                    probe,
                    720,
                    1280,
                    "desc",
                    10.0,
                )

            with (
                patch.object(queue, "VIDEO_DIR", Path(directory)),
                patch.object(
                    queue,
                    "_find_worker_cached_video",
                    AsyncMock(side_effect=[None, None]),
                ),
                patch.object(queue, "_load_info_snapshot", return_value=inspection.info),
                patch.object(queue, "_inspection_from_snapshot", return_value=inspection),
                patch.object(
                    queue,
                    "_ydl_download_from_info_file",
                    side_effect=queue.InfoSnapshotDownloadError("stale snapshot"),
                ) as snapshot_download,
                patch.object(
                    queue,
                    "_gallery_download",
                    side_effect=fallback_download,
                ) as gallery_download,
                patch.object(queue, "_download_media") as url_download,
                patch.object(
                    queue,
                    "_prepare_telegram_video",
                    side_effect=queue.MediaPreparationError("stop after fallback"),
                ),
                patch.object(queue, "_discard_job", AsyncMock()),
                patch.object(queue, "_show_download_error", AsyncMock()),
                patch.object(queue, "_remove_download_files"),
                self.assertLogs(level="ERROR"),
            ):
                await queue._process_video_job(MagicMock(), job)

        snapshot_download.assert_called_once()
        gallery_download.assert_called_once_with(
            SOURCE_URL,
            Path(directory) / "job.mp4",
        )
        url_download.assert_not_called()

    async def test_unexpected_snapshot_error_never_starts_a_second_downloader(self):
        """Fails if programming/local errors are mistaken for an expiring media URL."""
        job = queue.QueueJob(2, "1", "1", "job", SOURCE_URL, None, None, None, None)
        inspection = queue.MediaInspection(
            queue.MediaIdentity(queue.MediaProvider.TIKTOK, "123"),
            SOURCE_URL,
            None,
            None,
            None,
            None,
            None,
            (),
            {"id": "123", "webpage_url": SOURCE_URL},
            "h264-aac",
        )
        show_error = AsyncMock()

        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(queue, "VIDEO_DIR", Path(directory)),
                patch.object(queue, "_find_worker_cached_video", AsyncMock(return_value=None)),
                patch.object(queue, "_load_info_snapshot", return_value=inspection.info),
                patch.object(queue, "_inspection_from_snapshot", return_value=inspection),
                patch.object(
                    queue,
                    "_ydl_download_from_info_file",
                    side_effect=RuntimeError("programming error"),
                ),
                patch.object(queue, "_download_media") as url_download,
                patch.object(queue, "_gallery_download") as gallery_download,
                patch.object(queue, "_discard_job", AsyncMock()),
                patch.object(queue, "_show_download_error", show_error),
                patch.object(queue, "_remove_download_files"),
                patch.object(queue.asyncio, "sleep", AsyncMock()),
                self.assertLogs(level="ERROR"),
            ):
                await queue._process_video_job(MagicMock(), job)

        url_download.assert_not_called()
        gallery_download.assert_not_called()
        self.assertEqual(show_error.await_args.args[4], "❌ Не удалось загрузить видео.")

    async def test_snapshot_permission_error_never_reextracts(self):
        """Fails if _load_info_snapshot swallows a local OSError as a restart miss."""
        job = queue.QueueJob(3, "1", "1", "job", SOURCE_URL, None, None, None, None)
        inspect = MagicMock()
        show_error = AsyncMock()

        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "job.info.json").write_text("{}", encoding="utf-8")
            with (
                patch.object(queue, "VIDEO_DIR", Path(directory)),
                patch.object(queue, "_find_worker_cached_video", AsyncMock(return_value=None)),
                patch.object(Path, "read_text", side_effect=PermissionError("denied")),
                patch.object(queue, "inspect_media", inspect),
                patch.object(queue, "_ydl_download_from_info_file") as snapshot_download,
                patch.object(queue, "_download_media") as url_download,
                patch.object(queue, "_gallery_download") as gallery_download,
                patch.object(queue, "_discard_job", AsyncMock()),
                patch.object(queue, "_show_download_error", show_error),
                patch.object(queue, "_remove_download_files"),
                patch.object(queue.asyncio, "sleep", AsyncMock()),
                self.assertLogs(level="ERROR"),
            ):
                await queue._process_video_job(MagicMock(), job)

        inspect.assert_not_called()
        snapshot_download.assert_not_called()
        url_download.assert_not_called()
        gallery_download.assert_not_called()
        self.assertEqual(show_error.await_args.args[4], "❌ Не удалось загрузить видео.")


class PrivateInspectionTests(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        link_handler._pending.clear()

    @staticmethod
    def _download_callback(token: str):
        return SimpleNamespace(
            data=f"download:normal:{token}",
            from_user=SimpleNamespace(id=42),
            message=SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock()),
            answer=AsyncMock(),
        )

    async def test_one_inspection_starts_download_without_quality_choice_and_keeps_snapshot(self):
        token = "private-inspection"
        inspection = queue.MediaInspection(
            identity=queue.MediaIdentity(queue.MediaProvider.TIKTOK, "123"),
            source_url=SOURCE_URL,
            likes=9,
            description="desc",
            width=1080,
            height=1920,
            duration=12.5,
            qualities=(),
            info={"id": "123", "webpage_url": SOURCE_URL, "formats": []},
        )
        link_handler._pending[token] = link_handler.PendingDownload(42, SOURCE_URL)
        callback = self._download_callback(token)
        with tempfile.TemporaryDirectory() as directory, patch.object(
            queue, "VIDEO_DIR", Path(directory)
        ):
            with (
                patch("handlers.link.try_deliver_cached_video", AsyncMock(return_value=False)),
                patch("handlers.link.inspect_media", return_value=inspection) as inspect,
                patch("handlers.link._start_pending_download", AsyncMock()) as start,
            ):
                await link_handler.handle_download_option(
                    callback,
                    SimpleNamespace(),
                    SimpleNamespace(),
                )

            inspect.assert_called_once_with(SOURCE_URL)
            start.assert_awaited_once()
            self.assertTrue(start.await_args.kwargs["callback_answered"])
            self.assertNotIn("format_id", start.await_args.kwargs)
            self.assertEqual(
                json.loads(start.await_args.args[3].snapshot_path.read_text(encoding="utf-8")),
                inspection.info,
            )
            callback.message.edit_text.assert_not_awaited()

    async def test_enqueue_rejection_restores_bounded_snapshot_for_retry(self):
        placeholder = SimpleNamespace(message_id=55, delete=AsyncMock())
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=42),
            message=SimpleNamespace(answer_animation=AsyncMock(return_value=placeholder)),
            answer=AsyncMock(),
        )
        captured_filename = None

        async def reject_enqueue(_session, item, _user_id):
            nonlocal captured_filename
            captured_filename = item.filename
            return False

        with tempfile.TemporaryDirectory() as directory, patch.object(
            queue, "VIDEO_DIR", Path(directory)
        ):
            pending = link_handler.PendingDownload(
                42,
                SOURCE_URL,
                mode="normal",
                snapshot_path=queue.write_info_snapshot("pending_token", {"id": "123"}),
            )
            with patch("handlers.link.enqueue_download", side_effect=reject_enqueue):
                await link_handler._start_pending_download(
                    callback,
                    SimpleNamespace(),
                    "token",
                    pending,
                    callback_answered=False,
                )

            self.assertIsNotNone(captured_filename)
            self.assertIs(link_handler._pending["token"], pending)
            self.assertEqual(queue._load_info_snapshot(captured_filename), {"id": "123"})
            self.assertTrue(pending.snapshot_path.exists())
            placeholder.delete.assert_awaited_once()
            self.assertNotIn(("42", 55), queue._placeholder_ready_at)


if __name__ == "__main__":
    unittest.main()
