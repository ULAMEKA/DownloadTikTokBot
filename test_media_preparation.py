import asyncio
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import services.queue as queue

from services.queue import (
    FFMPEG_EXE,
    MediaProbe,
    MissingAudioError,
    NoFastH264FormatError,
    _is_fast_h264_direct,
    _prepare_telegram_video,
    _build_slideshow,
)


def _make_video(
    path: Path,
    *,
    video_codec: str,
    audio_codec: str | None,
    fps: int = 30,
    duration: float = 0.2,
) -> None:
    command = [
        FFMPEG_EXE,
        "-loglevel", "error",
        "-y",
        "-f", "lavfi",
        "-i", f"testsrc2=size=160x90:rate={fps}",
    ]
    if audio_codec is not None:
        command.extend((
            "-f", "lavfi",
            "-i", "sine=frequency=440:sample_rate=44100",
        ))
    command.extend(("-t", str(duration), "-c:v", video_codec))
    if video_codec == "libx265":
        command.extend((
            "-preset", "ultrafast",
            "-threads", "1",
            "-x265-params", "pools=1:frame-threads=1:log-level=error",
        ))
    else:
        command.extend(("-preset", "ultrafast", "-threads", "1"))
    command.extend(("-pix_fmt", "yuv420p"))
    if audio_codec is None:
        command.append("-an")
    else:
        command.extend(("-c:a", audio_codec, "-shortest"))
    command.append(str(path))
    subprocess.run(command, check=True, capture_output=True)


def _assert_video_stream_is_copied(test_case: unittest.TestCase, command: list[str]) -> None:
    test_case.assertEqual(command[command.index("-c:v") + 1], "copy")
    rendered = " ".join(command)
    for forbidden in ("libx264", "-vf", "scale", "-crf", "-fps_mode"):
        test_case.assertNotIn(forbidden, rendered)


@unittest.skipUnless(Path(FFMPEG_EXE).is_file(), "FFmpeg is required")
class MediaPreparationTests(unittest.TestCase):
    def test_h264_aac_mp4_is_used_directly(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.mp4"
            _make_video(source, video_codec="libx264", audio_codec="aac")

            prepared = _prepare_telegram_video(source)

            self.assertEqual(prepared.path, source)
            self.assertEqual(prepared.preparation_mode, "direct")
            self.assertEqual(prepared.probe.video_codec, "h264")
            self.assertEqual(prepared.probe.audio_codec, "aac")
            self.assertTrue(prepared.bypassed_ffmpeg)
            self.assertFalse(source.with_name(f"{source.stem}.telegram.mp4").exists())

    def test_h264_aac_mkv_remuxes_without_video_encoder(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.mkv"
            _make_video(source, video_codec="libx264", audio_codec="aac")

            real_run = subprocess.run
            with patch.object(queue.subprocess, "run", wraps=real_run) as run:
                prepared = _prepare_telegram_video(source)

            self.assertEqual(prepared.path, source.with_suffix(".mp4"))
            self.assertEqual(prepared.preparation_mode, "remux_copy")
            self.assertEqual(prepared.probe.video_codec, "h264")
            self.assertEqual(prepared.probe.audio_codec, "aac")
            self.assertFalse(prepared.bypassed_ffmpeg)
            remux_command = next(
                call.args[0]
                for call in run.call_args_list
                if "-c:v" in call.args[0]
            )
            _assert_video_stream_is_copied(self, remux_command)

    def test_h264_mp3_remuxes_with_audio_only_conversion(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.mp4"
            _make_video(source, video_codec="libx264", audio_codec="libmp3lame")

            real_run = subprocess.run
            with patch.object(queue.subprocess, "run", wraps=real_run) as run:
                prepared = _prepare_telegram_video(source)

            self.assertEqual(prepared.path, source)
            self.assertEqual(prepared.preparation_mode, "audio_to_aac")
            self.assertFalse(prepared.bypassed_ffmpeg)
            self.assertEqual(prepared.probe.video_codec, "h264")
            self.assertEqual(prepared.probe.audio_codec, "aac")
            command = next(
                call.args[0]
                for call in run.call_args_list
                if "-c:v" in call.args[0]
            )
            _assert_video_stream_is_copied(self, command)
            self.assertEqual(command[command.index("-c:a") + 1], "aac")

    def test_hevc_source_is_rejected_without_video_transcode(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.mp4"
            _make_video(source, video_codec="libx265", audio_codec="aac")

            real_run = subprocess.run
            with patch.object(queue.subprocess, "run", wraps=real_run) as run:
                with self.assertRaises(NoFastH264FormatError):
                    _prepare_telegram_video(source)

            video_processing_commands = [
                call.args[0]
                for call in run.call_args_list
                if "-c:v" in call.args[0]
            ]
            self.assertEqual(video_processing_commands, [])

    def test_video_without_audio_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "silent.mp4"
            _make_video(source, video_codec="libx264", audio_codec=None)

            with self.assertRaises(MissingAudioError):
                _prepare_telegram_video(source)


@unittest.skipUnless(Path(FFMPEG_EXE).is_file(), "FFmpeg is required")
class ConvertedDownloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_queue_delivers_each_converted_format_and_cleans_up(self):
        source_url = "https://www.tiktok.com/@a/video/123"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.mp4"
            work = root / "downloads"
            work.mkdir()
            await asyncio.to_thread(
                _make_video, source, video_codec="libx264", audio_codec="aac", fps=6, duration=61,
            )

            def download(_url, _template, target, _format_id, _metrics):
                target.write_bytes(source.read_bytes())

            for mode in queue.CONVERTED_DOWNLOAD_MODES:
                with self.subTest(mode=mode):
                    uploads = []

                    async def probe_upload(**kwargs):
                        upload = kwargs.get("video_note") or kwargs["audio"]
                        uploads.append(await asyncio.to_thread(queue._probe_media, Path(upload.path)))

                    bot = SimpleNamespace(
                        send_video_note=AsyncMock(side_effect=probe_upload),
                        send_audio=AsyncMock(side_effect=probe_upload),
                        delete_message=AsyncMock(),
                    )
                    job = queue.QueueJob(
                        1, "42", "42", "download", source_url, None, -55, f"direct:{mode}", None,
                    )
                    get_job = AsyncMock(side_effect=[job, asyncio.CancelledError()])
                    with (
                        patch.object(queue, "VIDEO_DIR", work),
                        patch.object(queue, "_download_media", side_effect=download),
                        patch.object(queue, "_wait_for_next_job", get_job),
                        patch.object(queue, "_discard_job", AsyncMock()) as discard,
                    ):
                        with self.assertRaises(asyncio.CancelledError):
                            await queue.process_queue(bot)

                    discard.assert_awaited_once_with(job.id)
                    bot.delete_message.assert_awaited_once_with(chat_id="42", message_id=55)
                    self.assertEqual(list(work.iterdir()), [])
                    probe, = uploads
                    if mode == queue.VIDEO_NOTE_MODE:
                        bot.send_audio.assert_not_awaited()
                        bot.send_video_note.assert_awaited_once()
                        self.assertEqual((probe.width, probe.height), (384, 384))
                        self.assertEqual((probe.video_codec, probe.audio_codec), ("h264", "aac"))
                        self.assertAlmostEqual(probe.duration, 60, places=1)
                    else:
                        bot.send_video_note.assert_not_awaited()
                        bot.send_audio.assert_awaited_once()
                        self.assertFalse(probe.has_video)
                        self.assertEqual(probe.audio_codec, "mp3")
                        self.assertAlmostEqual(probe.duration, 61, places=1)


class FastH264DirectPredicateTests(unittest.TestCase):
    def setUp(self):
        self.compatible_probe = MediaProbe(
            has_video=True,
            has_audio=True,
            video_codec="h264",
            audio_codec="aac",
            pixel_format="yuv420p",
            sample_aspect_ratio="1:1",
        )

    def test_accepts_only_a_compatible_mp4(self):
        self.assertTrue(
            _is_fast_h264_direct(
                Path("video.mp4"),
                self.compatible_probe,
            )
        )

    def test_rejects_wrong_suffix_audio_rotation_and_sar(self):
        incompatible_cases = (
            (Path("video.mkv"), self.compatible_probe),
            (
                Path("video.mp4"),
                replace(self.compatible_probe, audio_codec="mp3"),
            ),
            (
                Path("video.mp4"),
                replace(self.compatible_probe, rotation=90),
            ),
            (
                Path("video.mp4"),
                replace(
                    self.compatible_probe,
                    sample_aspect_ratio="4:3",
                ),
            ),
        )

        for path, probe in incompatible_cases:
            with self.subTest(path=path, probe=probe):
                self.assertFalse(_is_fast_h264_direct(path, probe))


class SlideshowEncodingTests(unittest.TestCase):
    def _capture_command(self, *, audio: bool) -> list[str]:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            images = [root / "one.jpg", root / "two.jpg"]
            for image in images:
                image.write_bytes(b"image")
            audio_path = root / "sound.m4a" if audio else None
            if audio_path:
                audio_path.write_bytes(b"audio")
            command_capture = {}
            with patch.object(
                queue.subprocess,
                "run",
                side_effect=lambda command, **_kwargs: command_capture.setdefault("command", command),
            ):
                _build_slideshow(images, audio_path, root / "output.mp4")
            return command_capture["command"]

    def test_slideshow_uses_fast_h264_exception_settings(self):
        command = self._capture_command(audio=True)
        rendered = " ".join(command)
        self.assertIn("scale=480:854", rendered)
        self.assertIn("ultrafast", rendered)
        self.assertIn("-crf 26", rendered)
        self.assertIn("128k", rendered)

    def test_slideshow_with_external_audio_maps_both_streams(self):
        command = self._capture_command(audio=True)
        self.assertEqual(command[command.index("-map") + 1], "0:v:0")
        self.assertEqual(command[command.index("-map") + 3], "1:a:0")

    def test_silent_slideshow_retains_no_audio_fallback(self):
        command = self._capture_command(audio=False)
        self.assertIn("-an", command)
        self.assertNotIn("1:a:0", command)


if __name__ == "__main__":
    unittest.main()
