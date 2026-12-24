import unittest
from unittest.mock import AsyncMock, patch
from pathlib import Path

from caption import source_link, build_caption
from services import queue
from utils.links import canonicalize_video_url, public_source_url


class PublicSources(unittest.IsolatedAsyncioTestCase):
    def test_direct_post_identifiers_survive(self):
        for url in (
            "https://www.tiktok.com/@author/video/123", "https://instagram.com/reel/Ab_c/",
            "https://x.com/i/web/status/123", "https://www.threads.com/@user/post/ABC",
            "https://youtube.com/watch?v=abcdefghijk",
            "https://vkvideo.ru/video-42_123", "https://www.pinterest.com/pin/123/",
            "https://bsky.app/profile/a.example/post/abc",
            "https://soundcloud.com/artist/track",
        ):
            with self.subTest(url=url):
                tracked = url + ("&" if "?" in url else "?") + "si=SECRET&igsh=SECRET#SECRET"
                self.assertEqual(public_source_url(tracked), url)
                self.assertIn('href="' + url + '"', source_link(tracked))

    def test_never_publish_unresolved_or_private_paths(self):
        for raw in ("vm.tiktok.com/SECRET/", "vt.tiktok.com/SECRET", "tiktok.com/t/SECRET",
                    "facebook.com/share/r/SECRET", "fb.watch/SECRET", "pin.it/SECRET",
                    "threads.net/share/SECRET", "threads.net/t/SECRET", "reddit.com/r/videos/s/SECRET",
                    "vimeo.com/123/SECRET", "player.vimeo.com/video/123?h=SECRET",
                    "instagram.com/share/reel/SECRET", "evil.com/a", "youtube.com/watch?v=bad",
                    "instagram.com@evil.com/reel/SECRET", "tiktok.com/@x%2FSECRET/video/123",
                    "https://[bad", "https://x.com/user/status/123/SECRET"):
            with self.subTest(url=raw):
                self.assertIsNone(public_source_url(raw))
                self.assertEqual(source_link(raw), "")
                self.assertEqual(build_caption("текст", raw, with_source=True), "<blockquote expandable>текст</blockquote>")

    def test_metadata_cannot_echo_share_url(self):
        caption = build_caption("Смотри https://pin.it/SECRET https://instagram.com/p/ABC/?igsh=SECRET",
                                "https://fb.watch/SECRET", with_source=True)
        self.assertNotIn("SECRET", caption)
        self.assertIn("instagram.com/p/ABC/", caption)

    async def test_no_unsafe_button_or_empty_error_text(self):
        bot = AsyncMock()
        with patch.object(queue, "STORAGE_CHAT_ID", None), self.assertRaises(queue.PostUnavailableError):
            await queue._deliver_inline_post(bot, "inline", [("photo", Path("a"))] * 2,
                                             None, False, "https://pin.it/SECRET")
        await queue._show_download_error(bot, "1", "inline", None)
        args = bot.edit_message_caption.await_args.kwargs
        self.assertIsNone(args["reply_markup"])
        self.assertEqual(args["caption"], "Не удалось загрузить материал")

    def test_strips_redundant_profile_and_share_path_components(self):
        for raw, expected in (
            ("https://twitter.com/SECRET/status/123/photo/1?s=SECRET", "https://x.com/i/web/status/123"),
            ("https://pinterest.com/pin/SECRET--123/", "https://www.pinterest.com/pin/123/"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(public_source_url(raw), expected)
                self.assertEqual(public_source_url(expected), expected)

    def test_descriptions_cannot_bypass_filter_with_prefix_or_redirect(self):
        from utils.links import public_description
        for raw in ("Источник:https://vm.tiktok.com/SECRET/", "https://example.org/redirect?u=SECRET",
                    "//pin.it/SECRET", "Ссылка:fb.watch/SECRET", "https://t.co/SECRET",
                    "https://instagram.com.evil.example/reel/SECRET", "short.example/SECRET"):
            with self.subTest(raw=raw):
                self.assertNotIn("SECRET", public_description(raw))
        self.assertEqual(public_description("Текст: https://instagram.com/p/ABC/?igsh=SECRET, ещё."),
                         "Текст: https://instagram.com/p/ABC/, ещё.")

    async def test_untrusted_preview_thumbnail_and_text_are_filtered(self):
        from routers import inline_router
        from services.post_media import PostPreview
        from types import SimpleNamespace
        query = SimpleNamespace(query="https://pin.it/SECRET", answer=AsyncMock())
        preview = PostPreview("Оригинал:https://pin.it/SECRET", "https://pin.it/SECRET")
        with patch.object(inline_router, "check_inline_preview", return_value=preview):
            await inline_router.handle_inline_query(query, AsyncMock())
        first = query.answer.await_args.kwargs["results"][0]
        self.assertIsNone(first.thumbnail_url)
        self.assertNotIn("SECRET", first.description)

    async def test_old_cache_is_filtered_on_delivery(self):
        from services.media_cache import CachedVideo
        bot = AsyncMock()
        cached = CachedVideo("key", "file", "текст https://fb.watch/SECRET", "https://vm.tiktok.com/SECRET", None)
        await queue.deliver_cached_video(bot, cached, chat_id="42", fallback_source_url="https://pin.it/SECRET")
        caption = bot.send_video.await_args.kwargs["caption"]
        self.assertNotIn("SECRET", caption)
        self.assertNotIn("Source", caption)

    def test_share_redirects_are_checked_before_use(self):
        from types import SimpleNamespace
        for short, target, safe in (
            ("https://pin.it/SECRET", "https://www.pinterest.com/pin/123/?sender=SECRET", "https://www.pinterest.com/pin/123/"),
            ("https://www.threads.com/share/SECRET", "/@artist/post/ABC?xmt=SECRET", "https://www.threads.com/@artist/post/ABC"),
            ("https://pin.it/SECRET", "https://x.com/other/status/123", None),
            ("https://pin.it/SECRET", "https://evil.example/SECRET", None),
            ("https://pin.it/SECRET", "https://pin.it/SECRET", None),
        ):
            with self.subTest(target=target), patch("requests.head", return_value=SimpleNamespace(
                    status_code=302, headers={"Location": target})) as head:
                resolved = canonicalize_video_url(short)
                self.assertEqual(public_source_url(resolved), safe)
                self.assertFalse(head.call_args.kwargs["allow_redirects"])
                self.assertEqual(head.call_count, 1)

    def test_unavailable_redirect_stays_downloadable_but_is_never_public(self):
        import requests
        url = "https://pin.it/SECRET"
        with patch("requests.head", side_effect=requests.Timeout):
            self.assertEqual(canonicalize_video_url(url), url)
            self.assertFalse(source_link(url))

    def test_direct_links_do_not_need_redirect_checks(self):
        with patch("requests.head") as head:
            self.assertEqual(canonicalize_video_url("https://x.com/user/status/123?si=SECRET"),
                             "https://x.com/user/status/123")
            head.assert_not_called()
