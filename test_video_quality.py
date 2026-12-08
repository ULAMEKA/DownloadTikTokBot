import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import services.queue as queue

from services.queue import (
    MAX_SOURCE_VIDEO_BYTES,
    MAX_TELEGRAM_PART_BYTES,
    VideoQuality,
    _next_segment_time_seconds,
    _quality_options,
    _segment_time_seconds,
    _tiktok_audio_urls,
    _tiktok_video_candidates,
    _ydl_base_options,
    needs_quality_choice,
    select_fast_h264_format,
)


class VideoQualityTests(unittest.TestCase):
    def test_fast_h264_selector_prefers_combined_aac_before_separate_streams(self):
        formats = [
            {"format_id": "hevc", "vcodec": "h265", "acodec": "aac", "fps": 60,
             "width": 1080, "height": 1920, "tbr": 1200, "filesize": 20_000_000},
            {"format_id": "h264-aac", "vcodec": "h264", "acodec": "aac", "fps": 30,
             "width": 576, "height": 1024, "tbr": 381, "filesize": 8_400_000},
            {"format_id": "h264-video", "vcodec": "h264", "acodec": "none", "fps": 60,
             "width": 720, "height": 1280, "tbr": 600, "filesize": 9_000_000},
            {"format_id": "aac", "vcodec": "none", "acodec": "aac", "abr": 128,
             "filesize": 1_000_000},
        ]

        self.assertEqual(select_fast_h264_format(formats), "h264-aac")

    def test_fast_h264_selector_uses_best_aac_when_no_combined_mp4_exists(self):
        formats = [
            {"format_id": "video", "vcodec": "avc1.640028", "acodec": "none", "fps": 60,
             "width": 720, "height": 1280, "tbr": 700, "filesize": 9_000_000},
            {"format_id": "aac-low", "vcodec": "none", "acodec": "aac", "abr": 64,
             "filesize": 400_000},
            {"format_id": "aac-high", "vcodec": "none", "acodec": "aac", "abr": 128,
             "filesize": 800_000},
        ]

        self.assertEqual(select_fast_h264_format(formats), "video+aac-high")

    def test_fast_h264_selector_returns_none_for_hevc_only(self):
        self.assertIsNone(select_fast_h264_format([
            {"format_id": "hevc", "vcodec": "h265", "acodec": "aac"},
        ]))

    def test_fast_selector_accepts_combined_h264_with_unknown_audio_codec(self):
        formats = [
            {
                "format_id": "combined-unknown",
                "vcodec": "h264",
                "acodec": None,
                "fps": 30,
                "width": 720,
                "height": 1280,
            },
        ]

        self.assertEqual(select_fast_h264_format(formats), "combined-unknown")

    def test_fast_selector_accepts_combined_h264_with_non_aac_audio_codec(self):
        formats = [
            {
                "format_id": "combined-opus",
                "vcodec": "avc1.640028",
                "acodec": "opus",
                "fps": 60,
                "width": 720,
                "height": 1280,
            },
        ]

        self.assertEqual(select_fast_h264_format(formats), "combined-opus")

    def test_fast_selector_rejects_explicit_audio_none(self):
        formats = [
            {
                "format_id": "combined-unknown",
                "vcodec": "h264",
                "acodec": None,
                "fps": 30,
                "width": 720,
                "height": 1280,
            },
            {
                "format_id": "silent-video",
                "vcodec": "h264",
                "acodec": "none",
                "fps": 60,
                "width": 1080,
                "height": 1920,
            },
        ]

        self.assertEqual(select_fast_h264_format(formats), "combined-unknown")

    def test_list_video_qualities_remains_a_compatibility_wrapper(self):
        inspection = queue.MediaInspection(
            identity=queue.MediaIdentity(queue.MediaProvider.TIKTOK, "123"),
            source_url="https://www.tiktok.com/@a/video/123",
            likes=None,
            description=None,
            width=None,
            height=None,
            duration=None,
            qualities=(VideoQuality("format", "quality", 1),),
            info={"id": "123"},
        )

        with patch.object(queue, "inspect_media", return_value=inspection) as inspect:
            qualities = queue.list_video_qualities(inspection.source_url)

        inspect.assert_called_once_with(inspection.source_url)
        self.assertEqual(qualities, list(inspection.qualities))

    def test_ytdlp_prioritizes_source_fps_before_resolution(self):
        self.assertEqual(_ydl_base_options()["format_sort"], ["fps", "res", "br"])

    def test_quality_options_keep_best_video_and_attach_best_audio(self):
        options = _quality_options([
            {
                "format_id": "audio",
                "vcodec": "none",
                "acodec": "aac",
                "abr": 192,
                "filesize": 2_000_000,
            },
            {
                "format_id": "combined",
                "vcodec": "h264",
                "acodec": "aac",
                "width": 720,
                "height": 1280,
                "fps": 30,
                "tbr": 900,
                "filesize": 20_000_000,
            },
            {
                "format_id": "best-video",
                "vcodec": "h265",
                "acodec": "none",
                "width": 1080,
                "height": 1920,
                "fps": 60,
                "tbr": 1800,
                "filesize": 30_000_000,
            },
            {
                "format_id": "best-video-duplicate",
                "vcodec": "h265",
                "acodec": "none",
                "width": 1080,
                "height": 1920,
                "fps": 60,
                "tbr": 1800,
                "filesize": 30_000_000,
            },
            {
                "format_id": "too-large",
                "vcodec": "h264",
                "acodec": "aac",
                "filesize": MAX_SOURCE_VIDEO_BYTES + 1,
            },
        ])

        self.assertEqual(
            [option.format_id for option in options],
            ["best-video+audio", "combined"],
        )
        self.assertIn("60 FPS", options[0].label)
        self.assertEqual(options[0].filesize, 32_000_000)

    def test_tiktok_fallback_filters_non_h264_before_ranking_and_matching_audio(self):
        post = {
            "video": {
                "bitrateInfo": [
                    {
                        "Bitrate": 900,
                        "BitrateFPS": 60,
                        "CodecType": "h264",
                        "PlayAddr": {
                            "Width": 720,
                            "Height": 1280,
                            "DataSize": 10,
                            "UrlList": ["https://cdn/720"],
                        },
                        "VideoExtra": '{"audio_file_id":"audio-low"}',
                    },
                    {
                        "Bitrate": 1600,
                        "BitrateFPS": 30,
                        "CodecType": "h265_hvc1",
                        "PlayAddr": {
                            "Width": 1080,
                            "Height": 1920,
                            "DataSize": 20,
                            "UrlList": ["https://cdn/1080"],
                        },
                        "VideoExtra": '{"audio_file_id":"audio-high"}',
                    },
                    {
                        "Bitrate": 1500,
                        "BitrateFPS": 60,
                        "CodecType": "h265_hvc1",
                        "PlayAddr": {
                            "Width": 1080,
                            "Height": 1920,
                            "DataSize": 21,
                            "UrlList": ["https://cdn/1080-60"],
                        },
                        "VideoExtra": '{"audio_file_id":"audio-60"}',
                    },
                ],
                "bitrateAudioInfo": [
                    {
                        "FileId": "audio-low",
                        "Bitrate": 64,
                        "UrlList": {"MainUrl": "https://cdn/audio-low"},
                    },
                    {
                        "FileId": "audio-high",
                        "Bitrate": 128,
                        "UrlList": {"MainUrl": "https://cdn/audio-high"},
                    },
                    {
                        "FileId": "audio-60",
                        "Bitrate": 128,
                        "UrlList": {"MainUrl": "https://cdn/audio-60"},
                    },
                ],
            },
        }

        candidates = _tiktok_video_candidates(post)

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["urls"], ["https://cdn/720"])
        self.assertEqual(candidates[0]["fps"], 60)
        self.assertEqual(candidates[0]["audio_id"], "audio-low")
        self.assertEqual(
            _tiktok_audio_urls(post["video"], candidates[0]["audio_id"]),
            ["https://cdn/audio-low"],
        )

    def test_tiktok_fallback_does_not_trade_sixty_fps_for_resolution(self):
        post = {
            "video": {
                "bitrateInfo": [
                    {
                        "Bitrate": 2000,
                        "BitrateFPS": 30,
                        "CodecType": "h265_hvc1",
                        "PlayAddr": {
                            "Width": 1080,
                            "Height": 1920,
                            "UrlList": ["https://cdn/1080-30"],
                        },
                    },
                    {
                        "Bitrate": 1200,
                        "BitrateFPS": 60,
                        "CodecType": "h264",
                        "PlayAddr": {
                            "Width": 720,
                            "Height": 1280,
                            "UrlList": ["https://cdn/720-60"],
                        },
                    },
                ],
            },
        }

        candidates = _tiktok_video_candidates(post)

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["urls"], ["https://cdn/720-60"])
        self.assertEqual(candidates[0]["fps"], 60)

    def test_tiktok_external_audio_is_not_muxed_until_downloaded_video_is_h264(self):
        post = {
            "post_type": "video",
            "id": "123",
            "video": {
                "bitrateInfo": [{
                    "CodecType": "h264",
                    "PlayAddr": {"UrlList": ["https://cdn/video"]},
                    "VideoExtra": '{"audio_file_id":"audio"}',
                }],
                "bitrateAudioInfo": [{
                    "FileId": "audio",
                    "UrlList": {"MainUrl": "https://cdn/audio"},
                }],
            },
        }
        hevc_probe = queue.MediaProbe(
            has_video=True,
            has_audio=False,
            video_codec="hevc",
        )
        h264_probe = queue.MediaProbe(
            has_video=True,
            has_audio=True,
            video_codec="h264",
            audio_codec="aac",
        )

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "video.mp4"
            with (
                patch.object(queue, "_download_gallery_stream"),
                patch.object(queue, "_probe_media", side_effect=[hevc_probe, h264_probe]),
                patch.object(queue, "_mux_external_audio") as mux_audio,
            ):
                with self.assertRaises(queue.NoFastH264FormatError):
                    queue._download_tiktok_post(object(), post, output)

            mux_audio.assert_not_called()

    def test_tiktok_candidates_preserve_no_fast_error_after_later_generic_failure(self):
        post = {
            "post_type": "video",
            "video": {
                "bitrateInfo": [
                    {
                        "BitrateFPS": 60,
                        "CodecType": "h264",
                        "PlayAddr": {"UrlList": ["https://cdn/first"]},
                    },
                    {
                        "BitrateFPS": 30,
                        "CodecType": "h264",
                        "PlayAddr": {"UrlList": ["https://cdn/second"]},
                    },
                ],
            },
        }
        no_fast_probe = queue.MediaProbe(
            has_video=True,
            has_audio=True,
            video_codec="hevc",
            audio_codec="aac",
        )

        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(
                    queue,
                    "_download_gallery_stream",
                    side_effect=[None, RuntimeError("second candidate failed")],
                ),
                patch.object(queue, "_probe_media", return_value=no_fast_probe),
            ):
                with self.assertRaises(queue.NoFastH264FormatError):
                    queue._download_tiktok_post(
                        object(),
                        post,
                        Path(directory) / "video.mp4",
                    )

    def test_tiktok_candidates_keep_generic_error_when_no_typed_error_occurs(self):
        post = {
            "post_type": "video",
            "video": {
                "bitrateInfo": [
                    {
                        "BitrateFPS": 60,
                        "CodecType": "h264",
                        "PlayAddr": {"UrlList": ["https://cdn/first"]},
                    },
                    {
                        "BitrateFPS": 30,
                        "CodecType": "h264",
                        "PlayAddr": {"UrlList": ["https://cdn/second"]},
                    },
                ],
            },
        }

        with tempfile.TemporaryDirectory() as directory, patch.object(
            queue,
            "_download_gallery_stream",
            side_effect=[
                RuntimeError("first candidate failed"),
                RuntimeError("second candidate failed"),
            ],
        ):
            with self.assertRaises(queue.MediaPreparationError) as captured:
                queue._download_tiktok_post(
                    object(),
                    post,
                    Path(directory) / "video.mp4",
                )

        self.assertNotIsInstance(captured.exception, queue.NoFastH264FormatError)
        self.assertEqual(str(captured.exception.__cause__), "second candidate failed")

    def test_hevc_only_tiktok_metadata_raises_no_fast_error_after_full_fallback(self):
        post = {
            "post_type": "video",
            "video": {
                "bitrateInfo": [
                    {
                        "CodecType": "h265_hvc1",
                        "PlayAddr": {"UrlList": ["https://cdn/hevc"]},
                    },
                ],
            },
        }
        context = (object(), post, "https://www.tiktok.com/@a/video/123")

        with tempfile.TemporaryDirectory() as directory, patch.object(
            queue,
            "VIDEO_DIR",
            Path(directory),
        ):
            output = Path(directory) / "job.mp4"
            with (
                patch.object(queue, "cookie_files_for_url", return_value=[]),
                patch.object(queue, "_gallery_tiktok_context", return_value=context),
                patch.object(queue, "_download_gallery_stream") as stream_download,
                patch.object(
                    queue.subprocess,
                    "run",
                    return_value=SimpleNamespace(returncode=1),
                ),
            ):
                with self.assertRaises(queue.NoFastH264FormatError):
                    queue._gallery_download(
                        "https://www.tiktok.com/@a/video/123",
                        output,
                    )

        stream_download.assert_not_called()

    def test_photo_post_without_h264_video_remains_eligible_for_slideshow(self):
        post = {
            "post_type": "photo",
            "video": {
                "bitrateInfo": [
                    {
                        "CodecType": "h265_hvc1",
                        "PlayAddr": {"UrlList": ["https://cdn/hevc"]},
                    },
                ],
            },
        }
        context = (object(), post, "https://www.tiktok.com/@a/photo/123")
        silent_probe = queue.MediaProbe(
            has_video=True,
            has_audio=False,
            video_codec="h264",
            width=queue.SLIDESHOW_WIDTH,
            height=queue.SLIDESHOW_HEIGHT,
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
                (work_dir / "1_photo.jpg").write_bytes(b"image")
                return SimpleNamespace(returncode=0)

            def build_slideshow(_images, _audio, slideshow_path):
                slideshow_path.write_bytes(b"slideshow")

            with (
                patch.object(queue, "cookie_files_for_url", return_value=[]),
                patch.object(queue, "_gallery_tiktok_context", return_value=context),
                patch.object(queue, "_download_gallery_stream") as stream_download,
                patch.object(queue.subprocess, "run", side_effect=gallery_cli),
                patch.object(queue, "_build_slideshow", side_effect=build_slideshow),
                patch.object(queue, "_probe_media", return_value=silent_probe),
            ):
                result = queue._gallery_download(
                    "https://www.tiktok.com/@a/photo/123",
                    output,
                )

        self.assertIsNotNone(result)
        self.assertTrue(result.generated_slideshow)
        self.assertFalse(result.has_audio)
        stream_download.assert_not_called()

    def test_generic_gallery_rejects_non_h264_video_before_moving_it(self):
        probe = queue.MediaProbe(
            has_video=True,
            has_audio=True,
            video_codec="hevc",
            audio_codec="aac",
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
                patch.object(queue, "_gallery_tiktok_video_download", return_value=None),
                patch.object(queue, "cookie_files_for_url", return_value=[]),
                patch.object(queue.subprocess, "run", side_effect=gallery_cli),
                patch.object(queue, "_probe_media", return_value=probe),
            ):
                with self.assertRaises(queue.NoFastH264FormatError):
                    queue._gallery_download(
                        "https://www.instagram.com/reel/AbC_123",
                        output,
                    )

            self.assertFalse(output.exists())

    def test_gallery_fallback_preserves_advanced_no_fast_error_when_cli_finds_nothing(self):
        no_fast_error = queue.NoFastH264FormatError("downloaded HEVC")

        with tempfile.TemporaryDirectory() as directory, patch.object(
            queue,
            "VIDEO_DIR",
            Path(directory),
        ):
            output = Path(directory) / "job.mp4"
            with (
                patch.object(
                    queue,
                    "_gallery_tiktok_video_download",
                    side_effect=no_fast_error,
                ),
                patch.object(queue, "cookie_files_for_url", return_value=[]),
                patch.object(
                    queue.subprocess,
                    "run",
                    return_value=SimpleNamespace(returncode=1),
                ),
            ):
                with self.assertRaises(queue.NoFastH264FormatError) as captured:
                    queue._gallery_download(
                        "https://www.tiktok.com/@a/video/123",
                        output,
                    )

            self.assertIs(captured.exception, no_fast_error)

    def test_quality_menu_is_only_needed_for_large_sources(self):
        self.assertFalse(needs_quality_choice([
            VideoQuality("small", "small", MAX_TELEGRAM_PART_BYTES),
            VideoQuality("unknown", "unknown", None),
        ]))
        self.assertTrue(needs_quality_choice([
            VideoQuality("large", "large", MAX_TELEGRAM_PART_BYTES + 1),
        ]))

    def test_segment_time_targets_about_fifty_megabytes_and_retries_proportionally(self):
        self.assertEqual(
            _segment_time_seconds(MAX_TELEGRAM_PART_BYTES * 4, 120),
            29,
        )
        self.assertEqual(_segment_time_seconds(MAX_TELEGRAM_PART_BYTES * 2, None), 30)
        self.assertEqual(
            _next_segment_time_seconds(60, MAX_TELEGRAM_PART_BYTES * 2),
            28,
        )

    def test_split_reports_real_ffmpeg_attempt_count(self):
        """Fails if adaptive split retries are absent from required telemetry."""
        with tempfile.TemporaryDirectory() as directory, patch.object(
            queue,
            "VIDEO_DIR",
            Path(directory),
        ), patch.object(queue, "MAX_TELEGRAM_PART_BYTES", 10):
            video = Path(directory) / "large.mp4"
            video.write_bytes(b"x" * 100)
            ffmpeg_calls = 0

            def split_once(command, **_kwargs):
                nonlocal ffmpeg_calls
                ffmpeg_calls += 1
                output_dir = Path(command[-1]).parent
                size = 20 if ffmpeg_calls == 1 else 5
                (output_dir / "part_000.mp4").write_bytes(b"x" * size)

            with patch.object(queue.subprocess, "run", side_effect=split_once):
                outcome = queue._split_video(video, duration=10.0)

            self.assertEqual(outcome.attempts, 2)
            self.assertEqual(len(outcome.parts), 1)
            self.assertEqual(outcome.parts[0].stat().st_size, 5)

    def test_local_mode_splits_over_two_gigabytes_and_rejects_over_five(self):
        limit = 2_000_000_000
        source_limit = 5_000_000_000
        real_stat = Path.stat
        sizes = {
            "whole.mp4": limit,
            "large.mp4": limit + 1,
            "too_large.mp4": source_limit + 1,
            "part_000.mp4": limit,
            "part_001.mp4": 1,
        }

        def stat_by_name(path, *args, **kwargs):
            if path.name in sizes:
                return SimpleNamespace(st_size=sizes[path.name])
            return real_stat(path, *args, **kwargs)

        def split_file(command, **_kwargs):
            directory = Path(command[-1]).parent
            for name in ("part_000.mp4", "part_001.mp4"):
                (directory / name).touch()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            whole_path = root / "whole.mp4"
            with (
                patch.object(queue, "VIDEO_DIR", root),
                patch.object(queue, "LOCAL_BOT_API_URL", "http://127.0.0.1:8081"),
                patch.object(queue, "MAX_TELEGRAM_PART_BYTES", limit),
                patch.object(queue, "MAX_SOURCE_VIDEO_BYTES", source_limit),
                patch.object(Path, "stat", stat_by_name),
                patch.object(queue.subprocess, "run", side_effect=split_file) as ffmpeg,
            ):
                whole = queue._split_video(whole_path, 2000)
                self.assertEqual(whole.parts, [whole_path])
                ffmpeg.assert_not_called()
                self.assertFalse(queue._source_video_too_large(source_limit))
                with self.assertRaises(queue.VideoTooLargeError):
                    queue._split_video(root / "too_large.mp4", 2000)
                ffmpeg.assert_not_called()
                self.assertIn("5 ГБ", queue._source_size_limit_message())

                split = queue._split_video(root / "large.mp4", 2000)
                self.assertEqual(len(split.parts), 2)
                self.assertEqual(list(queue._media_batch_bounds(split.parts)), [(0, 1), (1, 2)])
                ffmpeg.assert_called_once()

    def test_selected_streams_over_five_gigabytes_are_rejected_before_download(self):
        info = {
            "formats": [
                {"format_id": "video", "filesize": 5_000_000_000},
                {"format_id": "audio", "filesize": 1},
            ],
        }
        with (
            patch.object(queue, "MAX_SOURCE_VIDEO_BYTES", 5_000_000_000),
            patch.object(queue, "_load_info_snapshot", return_value=info),
            patch.object(queue.yt_dlp, "YoutubeDL") as downloader,
        ):
            with self.assertRaises(queue.VideoTooLargeError):
                queue._ydl_download_from_info_file(
                    "https://www.tiktok.com/@a/video/123",
                    Path("job.info.json"),
                    "job.%(ext)s",
                    "video+audio",
                )
        downloader.assert_not_called()

    def test_exhausted_split_reports_all_six_attempts(self):
        """Fails if failed split jobs log zero attempts after six FFmpeg runs."""
        with tempfile.TemporaryDirectory() as directory, patch.object(
            queue,
            "VIDEO_DIR",
            Path(directory),
        ), patch.object(queue, "MAX_TELEGRAM_PART_BYTES", 10):
            video = Path(directory) / "large.mp4"
            video.write_bytes(b"x" * 100)

            def always_oversized(command, **_kwargs):
                output_dir = Path(command[-1]).parent
                (output_dir / "part_000.mp4").write_bytes(b"x" * 20)

            with patch.object(queue.subprocess, "run", side_effect=always_oversized):
                with self.assertRaises(queue.VideoSplitError) as captured:
                    queue._split_video(video, duration=10.0)

            self.assertEqual(captured.exception.attempts, 6)


if __name__ == "__main__":
    unittest.main()
