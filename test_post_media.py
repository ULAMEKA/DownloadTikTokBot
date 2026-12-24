import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.types import InputMediaPhoto, InputMediaVideo
from gallery_dl.extractor.message import Message as GalleryMessage

from handlers import link
from services import post_media, queue


THREADS_URL = "https://www.threads.com/@user/post/target"
X_URL = "https://x.com/user/status/123"


def _response(body: bytes, mime: str):
    response = MagicMock()
    response.__enter__.return_value = response
    response.is_redirect = False
    response.headers = {"Content-Type": mime}
    response.iter_content.return_value = [body]
    return response


class PostExtractionTests(unittest.TestCase):
    def test_threads_preview_fetches_only_post_metadata_and_uses_video_cover(self):
        image = "https://scontent.cdninstagram.com/target.jpg?key=1"
        post = {
            "code": "target",
            "caption": {"text": "Caption"},
            "video_versions": [{"url": "https://video.fbcdn.net/target.mp4"}],
            "image_versions2": {"candidates": [{"url": image}]},
        }
        html = f'<script type="application/json">{json.dumps(post)}</script>'
        with patch.object(post_media.requests, "Session") as session_type:
            session = session_type.return_value.__enter__.return_value
            session.get.return_value = _response(html.encode(), "text/html")
            preview = post_media.inspect_threads_post(THREADS_URL)
        self.assertEqual(preview, post_media.PostPreview("Caption", image, has_audio=True, has_video=True))
        self.assertEqual([call.args[0] for call in session.get.call_args_list], [THREADS_URL])

    def test_gallery_preview_only_reads_metadata_and_keeps_description_and_cover(self):
        image = "https://cdn.example.com/cover.jpg"
        messages = [
            [GalleryMessage.Directory, {"content": "Post text", "count": 1}],
            [GalleryMessage.Url, "https://cdn.example.com/video.mp4", {
                "extension": "mp4", "display_url": image,
            }],
        ]
        with patch.object(post_media.subprocess, "run") as run:
            run.return_value.stdout = json.dumps(messages).encode()
            preview = post_media.inspect_gallery_post(X_URL, as_post=True)
        self.assertEqual(preview, post_media.PostPreview("Post text", image, has_audio=True, has_video=True))
        self.assertIn("--resolve-json", run.call_args.args[0])

    def test_gallery_should_not_treat_a_cover_as_a_downloadable_video(self):
        messages = [
            [GalleryMessage.Url, "https://cdn.example.com/cover.jpg", {"type": "cover", "extension": "jpg"}],
        ]
        with patch.object(post_media.subprocess, "run") as run:
            run.return_value.stdout = json.dumps(messages).encode()
            preview = post_media.inspect_gallery_post("https://www.tiktok.com/@user/video/123", as_post=False)
        self.assertIsNone(preview)

    def test_threads_downloads_only_target_carousel_in_order(self):
        image = "https://scontent.cdninstagram.com/target.jpg?key=1&hash=2"
        video = "https://video.fbcdn.net/target.mp4?token=3"
        small = "https://scontent.cdninstagram.com/small.jpg"
        unrelated = "https://scontent.cdninstagram.com/reply.jpg"
        post = {
            "code": "target",
            "caption": {"text": "Caption"},
            "carousel_media": [
                {"image_versions2": {"candidates": [
                    {"url": small, "width": 10, "height": 10},
                    {"url": image, "width": 800, "height": 600},
                    {"url": "https://cdninstagram.com.example.org/file.jpg", "width": 900, "height": 900},
                ]}},
                {"video_versions": [{"url": video, "width": 400, "height": 400}]},
            ],
        }
        payload = {"thread_items": [
            {"post": {"code": "reply", "image_versions2": {"candidates": [{"url": unrelated}]}}},
            {"post": post},
        ]}
        html = f'<script type="application/json">{json.dumps(payload)}</script>'
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(post_media.requests, "Session") as session_type:
                session = session_type.return_value.__enter__.return_value
                session.get.side_effect = [
                    _response(html.encode(), "text/html"),
                    _response(b"photo-data", "image/jpeg"),
                    _response(b"video-data", "video/mp4"),
                ]
                downloaded = post_media.download_threads_post(THREADS_URL, Path(directory))
            self.assertEqual(downloaded.description, "Caption")
            self.assertEqual([path.suffix for path in downloaded.files], [".jpg", ".mp4"])
            self.assertEqual([path.read_bytes() for path in downloaded.files], [b"photo-data", b"video-data"])
            self.assertEqual([call.args[0] for call in session.get.call_args_list], [THREADS_URL, image, video])

    def test_gallery_uses_download_order_and_excludes_unrelated_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "gallery"
            workspace.mkdir()
            foreign = root / "unrelated.jpg"
            foreign.write_bytes(b"not an attachment")

            def fake_gallery(command, **_kwargs):
                self.assertIn("after:{_path}", command)
                files = [workspace / "z.jpg", workspace / "a.mp4"]
                for path in files:
                    path.write_bytes(b"attachment")
                (workspace / "downloads.txt").write_text(
                    "\n".join(str(path) for path in [*files, foreign]), encoding="utf-8",
                )
                (workspace / "post.txt").write_text("Post text", encoding="utf-8")

            with patch.object(post_media.subprocess, "run", side_effect=fake_gallery):
                result = post_media.download_gallery_post(X_URL, workspace)
            self.assertEqual([path.name for path in result.files], ["z.jpg", "a.mp4"])
            self.assertEqual(result.description, "Post text")


class PostDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_post_link_queues_download_without_video_inspection(self):
        message = SimpleNamespace(text=X_URL, chat=SimpleNamespace(id=42), answer=AsyncMock())
        await link.handle_video_link_private(message)
        markup = message.answer.await_args.kwargs["reply_markup"]
        self.assertTrue(any(button.callback_data.startswith("download:voice:")
                            for row in markup.inline_keyboard for button in row))
        callback = SimpleNamespace(
            data=markup.inline_keyboard[0][0].callback_data,
            from_user=SimpleNamespace(id=42),
            message=None,
            answer=AsyncMock(),
        )
        with (
            patch.object(link, "enqueue_download", AsyncMock(return_value=True)) as enqueue,
            patch.object(link, "video_queue_position", AsyncMock(return_value=1)),
            patch.object(link, "inspect_media") as inspect,
        ):
            await link.handle_download_option(callback, SimpleNamespace(), SimpleNamespace())
        enqueue.assert_awaited_once()
        self.assertEqual(enqueue.await_args.args[1].tiktok_link, X_URL)
        inspect.assert_not_called()

    async def test_queue_delivers_photo_and_video_as_an_album_and_audio_separately(self):
        job = queue.QueueJob(1, "42", "42", "post", X_URL, None, -55, "direct:spoiler", None)
        bot = SimpleNamespace(
            send_media_group=AsyncMock(), send_audio=AsyncMock(), delete_message=AsyncMock(),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def download(_url, workspace):
                return post_media.DownloadedPost(tuple(
                    workspace / filename for filename in ("1.jpg", "2.mp4", "3.mp3")
                ), "Album")

            with (
                patch.object(queue, "VIDEO_DIR", root),
                patch.object(queue, "_download_post", side_effect=download),
                patch.object(queue, "_prepare_post_file", side_effect=[
                    ("photo", root / "1.jpg"), ("video", root / "2.mp4"), ("audio", root / "3.mp3"),
                ]),
                patch.object(queue, "_wait_for_next_job", AsyncMock(side_effect=[job, asyncio.CancelledError()])),
                patch.object(queue, "_discard_job", AsyncMock()) as discard,
            ):
                with self.assertRaises(asyncio.CancelledError):
                    await queue.process_queue(bot)
            self.assertEqual(list(root.iterdir()), [])

        album = bot.send_media_group.await_args.kwargs["media"]
        self.assertIsInstance(album[0], InputMediaPhoto)
        self.assertIsInstance(album[1], InputMediaVideo)
        self.assertTrue(album[0].has_spoiler and album[1].has_spoiler)
        self.assertIn("Album", album[0].caption)
        self.assertIsNone(album[1].caption)
        bot.send_audio.assert_awaited_once()
        bot.delete_message.assert_awaited_once_with(chat_id="42", message_id=55)
        discard.assert_awaited_once_with(job.id)

    async def test_inline_album_opens_in_private_for_any_platform(self):
        from routers.command_router import start_handler
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from db.models import AlbumCache
        from caption import build_caption
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(AlbumCache.__table__.create)
        sessions = async_sessionmaker(engine)
        bot = AsyncMock()
        bot.send_photo.return_value = SimpleNamespace(photo=[SimpleNamespace(file_id="photo-id")], message_id=15)
        bot.send_video.return_value = SimpleNamespace(video=SimpleNamespace(file_id="video-id"), message_id=16)
        files = [("photo", Path("photo.jpg")), ("video", Path("clip.mp4"))]
        for source in (X_URL, THREADS_URL, "https://instagram.com/p/ABC/", "https://www.tiktok.com/@a/photo/123",
                       "https://bsky.app/profile/a.example/post/abc", "https://pin.it/SECRET"):
            bot.reset_mock()
            caption = build_caption("text", source, with_source=True)
            with (patch.object(queue, "SessionLocal", sessions), patch.object(queue, "STORAGE_CHAT_ID", "-1001"),
                  patch.object(queue, "_get_music_bot_username", AsyncMock(return_value="dwlttbot"))):
                await queue._deliver_inline_post(bot, "inline-id", files, caption, True, source)
            edit = bot.edit_message_media.await_args.kwargs
            self.assertEqual(edit["media"].media, "photo-id")
            self.assertNotIn("href", edit["media"].caption)
            url = edit["reply_markup"].inline_keyboard[0][0].url
            self.assertRegex(url, r"^https://t[.]me/dwlttbot[?]start=album_[a-f0-9]{32}$")
            self.assertEqual(bot.delete_message.await_count, 2)
            msg = SimpleNamespace(text="/start " + url.partition("=")[2], chat=SimpleNamespace(type="private", id=77),
                                  from_user=SimpleNamespace(id=77), bot=bot, answer=AsyncMock())
            async with sessions() as session:
                await start_handler(msg, session)
            bot.send_media_group.assert_awaited_once()
            group = bot.send_media_group.await_args.kwargs
            self.assertEqual(group["chat_id"], "77")
            self.assertEqual([x.media for x in group["media"]], ["photo-id", "video-id"])
            self.assertTrue(all(x.has_spoiler for x in group["media"]))

    async def test_no_album_link_on_single_file_or_text(self):
        bot = AsyncMock()
        bot.send_photo.return_value = SimpleNamespace(photo=[SimpleNamespace(file_id="file")], message_id=17)
        with patch.object(queue, "STORAGE_CHAT_ID", "-1001"), patch.object(queue, "SessionLocal") as sessions:
            await queue._deliver_inline_post(bot, "id", [("photo", Path("a"))], None, False, X_URL)
            await queue._deliver_inline_post(bot, "id", [], "text", False, X_URL)
            sessions.assert_not_called()
        self.assertIsNone(bot.edit_message_media.await_args.kwargs["reply_markup"])
        self.assertIsNone(bot.edit_message_text.await_args.kwargs["reply_markup"])
