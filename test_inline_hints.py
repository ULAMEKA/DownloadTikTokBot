import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from routers import inline_router
from routers.inline_router import (
    INLINE_EMPTY_QUERY_HINT,
    INLINE_UNSUPPORTED_HINT,
    handle_inline_query,
)
from services import inline_preview
from services.inline_preview import PreviewStatus
from services.post_media import PostPreview
from services.queue import VOICE_MODE, AUDIO_ONLY_MODE, INLINE_CONVERSION_PREFIX, VIDEO_NOTE_MODE
from utils.telegram_api import MAX_SOURCE_VIDEO_BYTES


VIDEO_URL = "https://www.tiktok.com/@user/video/1234567890"
THUMBNAIL = "https://cdn.example.com/cover.jpg"


class InlineHintTests(unittest.IsolatedAsyncioTestCase):
    async def _answer_for(self, text: str):
        query = SimpleNamespace(query=text, answer=AsyncMock())
        await handle_inline_query(query, AsyncMock())
        query.answer.assert_awaited_once()
        return query.answer.await_args

    async def test_empty_query_shows_link_hint(self):
        call = await self._answer_for("   ")

        self.assertEqual(call.args[0], [])
        self.assertEqual(call.kwargs["button"].text, INLINE_EMPTY_QUERY_HINT)

    async def test_unsupported_query_shows_download_error_hint(self):
        call = await self._answer_for("просто текст")

        self.assertEqual(call.args[0], [])
        self.assertEqual(call.kwargs["button"].text, INLINE_UNSUPPORTED_HINT)

    async def test_partially_typed_link_keeps_input_hint(self):
        call = await self._answer_for("https://vm.tik")

        self.assertEqual(call.kwargs["button"].text, INLINE_EMPTY_QUERY_HINT)

    async def test_profile_link_is_reported_as_unsupported(self):
        call = await self._answer_for("https://www.tiktok.com/@user")

        self.assertEqual(call.args[0], [])
        self.assertEqual(call.kwargs["button"].text, INLINE_UNSUPPORTED_HINT)

    async def test_video_link_shows_send_menu_without_hint(self):
        with (
            patch.object(inline_router, "STORAGE_CHAT_ID", "-1001"),
            patch.object(
                inline_router, "check_inline_preview",
                return_value=PostPreview("Подпись\nк видео", THUMBNAIL, has_audio=True, has_video=True),
            ) as check,
        ):
            call = await self._answer_for(VIDEO_URL)
        check.assert_awaited_once_with(VIDEO_URL)

        self.assertNotIn("button", call.kwargs)
        first, *other_results = call.kwargs["results"]
        self.assertEqual(first.id, "download")
        self.assertEqual(first.description, "Подпись к видео")
        self.assertEqual(first.thumbnail_url, THUMBNAIL)
        self.assertTrue(all(result.thumbnail_url is None for result in other_results))
        self.assertEqual([item.id for item in other_results], [
            "download_spoiler", "download_no_description", "download_no_description_spoiler",
            "recognize_music", "download_circle", "download_audio", "download_voice",
        ])
        self.assertEqual(other_results[-3].title, "Отправить как кружок")
        self.assertIn("60 с", other_results[-3].description)

    async def test_silent_video_only_offers_circle_conversion(self):
        with (
            patch.object(inline_router, "STORAGE_CHAT_ID", "-1001"),
            patch.object(inline_router, "check_inline_preview", return_value=PostPreview(has_video=True)),
        ):
            call = await self._answer_for(VIDEO_URL)
        ids = {result.id for result in call.kwargs["results"]}
        self.assertIn("download_circle", ids)
        self.assertNotIn("download_audio", ids)
        self.assertNotIn("download_voice", ids)

    async def test_storage_is_required_for_inline_conversion(self):
        with (
            patch.object(inline_router, "STORAGE_CHAT_ID", None),
            patch.object(
                inline_router, "check_inline_preview", return_value=PostPreview(has_audio=True, has_video=True),
            ),
        ):
            call = await self._answer_for(VIDEO_URL)
        ids = {result.id for result in call.kwargs["results"]}
        self.assertFalse({"download_circle", "download_audio", "download_voice"} & ids)

    async def test_conversion_keeps_the_inline_message_as_destination(self):
        for result_id, mode in (("download_circle", VIDEO_NOTE_MODE), ("download_audio", AUDIO_ONLY_MODE), ("download_voice", VOICE_MODE)):
            with (
                self.subTest(mode=mode),
                patch.object(inline_router, "STORAGE_CHAT_ID", "-1001"),
                patch.object(inline_router, "_canonical_url", return_value=VIDEO_URL),
                patch.object(inline_router, "enqueue_download", return_value=True) as enqueue,
            ):
                result = SimpleNamespace(
                    result_id=result_id, query=VIDEO_URL,
                    inline_message_id="inline:target", from_user=SimpleNamespace(id=42),
                )
                await inline_router.chosen_conversion(result, AsyncMock(), AsyncMock())
                item = enqueue.await_args.args[1]
                self.assertEqual(item.inline_message_id, f"{INLINE_CONVERSION_PREFIX}{mode}:inline:target")
                self.assertEqual(item.tiktok_link, VIDEO_URL)

    async def test_unavailable_video_has_warning_and_no_send_results(self):
        with (
            patch.object(inline_router, "check_inline_preview", return_value=PreviewStatus.UNAVAILABLE),
            patch.object(inline_router, "find_cached_video", return_value=None),
        ):
            call = await self._answer_for(VIDEO_URL)
        self.assertEqual(call.args[0], [])
        self.assertEqual(call.kwargs["button"].text, "Не удалось загрузить материал")

    async def test_cache_can_serve_video_if_original_is_unavailable(self):
        with (
            patch.object(inline_router, "check_inline_preview", return_value=PreviewStatus.UNAVAILABLE),
            patch.object(inline_router, "find_cached_video", return_value=SimpleNamespace(description="Из кеша")),
        ):
            call = await self._answer_for(VIDEO_URL)
        self.assertEqual(call.kwargs["results"][0].description, "Из кеша")

    async def test_youtube_is_private_only(self):
        for url in ("https://youtu.be/12345678901", "https://youtube.com/shorts/abcdefghijk"):
            with patch.object(inline_router, "check_inline_preview") as preview:
                call = await self._answer_for(url)
                self.assertEqual(call.args[0], [])
                self.assertIn("личке", call.kwargs["button"].text)
                self.assertIsNone(await inline_router._canonical_url(url))
                preview.assert_not_called()

    async def test_temporary_failure_has_retry_message(self):
        with patch.object(inline_router, "check_inline_preview", return_value=PreviewStatus.RETRY):
            call = await self._answer_for("https://x.com/user/status/123")
        self.assertEqual(call.args[0], [])
        self.assertEqual(call.kwargs["button"].text, "Не удалось загрузить материал")


class InlinePreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_queries_share_inspection(self):
        preview = PostPreview("Caption", THUMBNAIL, has_audio=True, has_video=True)
        inspection = SimpleNamespace(
            fast_format_id="1", info={"description": "Caption", "thumbnail": THUMBNAIL},
        )
        with patch.object(inline_preview, "inspect_media", return_value=inspection) as inspect:
            results = await asyncio.gather(*(inline_preview.check_inline_preview(VIDEO_URL) for _ in range(3)))
        self.assertEqual(results, [preview] * 3)
        inspect.assert_called_once_with(VIDEO_URL, preview=True)

    async def test_post_with_no_downloadable_formats_uses_gallery_fallback(self):
        url = "https://www.instagram.com/p/ABC/"
        metadata = SimpleNamespace(info={"title": "No attachments", "entries": [None]})
        preview = PostPreview("Photo caption", THUMBNAIL)
        with (
            patch.object(inline_preview, "inspect_media", return_value=metadata),
            patch.object(inline_preview, "inspect_gallery_post", return_value=preview) as gallery,
        ):
            self.assertEqual(await inline_preview.check_inline_preview(url), preview)
        gallery.assert_called_once_with(url, as_post=True)

    async def test_selected_streams_over_limit_do_not_count_as_available(self):
        inspection = SimpleNamespace(
            fast_format_id="video+audio",
            info={"formats": [
                {"format_id": "video", "filesize": MAX_SOURCE_VIDEO_BYTES},
                {"format_id": "audio", "filesize_approx": 1000},
            ]},
        )
        with (
            patch.object(inline_preview, "inspect_media", return_value=inspection),
            patch.object(inline_preview, "inspect_gallery_post", return_value=None),
        ):
            self.assertIs(await inline_preview.check_inline_preview(VIDEO_URL), PreviewStatus.UNAVAILABLE)

    async def test_post_playlist_previews_first_downloadable_video(self):
        metadata = SimpleNamespace(info={
            "description": "Post caption",
            "entries": [
                {"is_live": True, "ext": "mp4", "url": "https://cdn.example.com/live.mp4"},
                {"ext": "mp4", "url": "https://cdn.example.com/video.mp4", "thumbnail": THUMBNAIL},
            ],
        })
        with patch.object(inline_preview, "inspect_media", return_value=metadata):
            preview = await inline_preview.check_inline_preview("https://x.com/user/status/123")
        self.assertEqual(preview, PostPreview("Post caption", THUMBNAIL, has_audio=True, has_video=True))

    async def test_timed_out_query_can_reuse_inspection_still_in_progress(self):
        started = asyncio.Event()
        release = asyncio.Event()
        preview = PostPreview("Caption", THUMBNAIL)

        async def inspect(_function, _url):
            started.set()
            await release.wait()
            return preview

        with (
            patch.object(inline_preview.asyncio, "to_thread", side_effect=inspect) as offload,
            patch.object(inline_preview, "_PREVIEW_TIMEOUT", 0.02),
        ):
            self.assertEqual(await inline_preview.check_inline_preview(VIDEO_URL), PreviewStatus.RETRY)
            self.assertTrue(started.is_set())
            release.set()
            self.assertEqual(await inline_preview.check_inline_preview(VIDEO_URL), preview)
        offload.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
