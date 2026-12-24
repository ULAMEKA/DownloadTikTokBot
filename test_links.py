import unittest
from unittest.mock import patch

from gallery_dl.extractor.message import Message as GalleryMessage

from utils.links import (
    cache_media_id,
    canonicalize_video_url,
    clean_video_url,
    find_video_url,
    uses_post_downloader,
)


class LinkCleanupTests(unittest.TestCase):
    def test_tracking_and_escaped_underscores_are_removed(self):
        self.assertEqual(
            clean_video_url(
                r"https://www.tiktok.com/@creator/video/123?\_r=1&\_t=tracking"
            ),
            "https://www.tiktok.com/@creator/video/123",
        )

    def test_trailing_message_punctuation_is_not_part_of_url(self):
        self.assertEqual(
            find_video_url("Смотри https://vt.tiktok.com/ABC123/)."),
            "https://vt.tiktok.com/ABC123/",
        )
        self.assertEqual(
            find_video_url(
                "[https://vt.tiktok.com/ABC123/](https://vt.tiktok.com/ABC123/)"
            ),
            "https://vt.tiktok.com/ABC123/",
        )

    def test_spoofed_host_is_rejected(self):
        self.assertIsNone(
            find_video_url("https://www.tiktok.com.evil.example/@creator/video/123")
        )

    def test_short_tiktok_url_is_canonicalized(self):
        class FakeExtractor:
            def __iter__(self):
                yield (
                    GalleryMessage.Queue,
                    "https://www.tiktok.com/@creator/video/123?_r=1",
                    {},
                )

        with patch(
            "utils.links.TiktokVmpostExtractor.from_url",
            return_value=FakeExtractor(),
        ):
            self.assertEqual(
                canonicalize_video_url("https://vt.tiktok.com/ABC123/"),
                "https://www.tiktok.com/@creator/video/123",
            )

    def test_cache_media_id_rejects_unrelated_supported_urls(self):
        self.assertIsNone(cache_media_id("https://www.tiktok.com/@creator/live"))

    def test_removed_services(self):
        from utils.links import is_downloadable_video_url, public_source_url, is_partial_video_url
        for host, path in (
            ("facebook.com", "watch?v=123"), ("www.facebook.com", "photo.php?fbid=123"),
            ("fb.watch", "abc"), ("reddit.com", "r/videos/comments/abc123/title/"),
            ("old.reddit.com", "gallery/abc"), ("i.redd.it", "abc.jpg"),
            ("v.redd.it", "abc"), ("redd.it", "abc"), ("vimeo.com", "123"),
            ("player.vimeo.com", "video/123"),
        ):
            with self.subTest(host=host):
                url = f"https://{host}/{path}"
                self.assertIsNone(find_video_url(url))
                self.assertFalse(is_downloadable_video_url(url))
                self.assertFalse(is_partial_video_url(f"https://{host}/"))
                self.assertFalse(uses_post_downloader(url))
                self.assertIsNone(public_source_url(url))
                self.assertEqual(find_video_url(url + " https://youtu.be/abcdefghijk"), "https://youtu.be/abcdefghijk")

    def test_supported_post_links(self):
        examples = (
            ("https://X.com/user/status/123?s=20", "https://x.com/user/status/123"),
            ("https://twitter.com/i/web/status/123/photo/1", "https://twitter.com/i/web/status/123/photo/1"),
            ("https://threads.net/@user/post/ABC_123?xmt=abc", "https://www.threads.com/@user/post/ABC_123"),
            ("youtube.com/watch?v=dQw4w9WgXcQ&list=PL123", "https://youtube.com/watch?v=dQw4w9WgXcQ"),
            ("https://youtu.be/dQw4w9WgXcQ?t=12", "https://youtu.be/dQw4w9WgXcQ"),
            ("https://vkvideo.ru/video-42_123", "https://vkvideo.ru/video-42_123"),
            ("https://pinterest.com/pin/123456/", "https://pinterest.com/pin/123456/"),
            ("https://bsky.app/profile/a.example/post/abc123", "https://bsky.app/profile/a.example/post/abc123"),
            ("https://soundcloud.com/artist/track", "https://soundcloud.com/artist/track"),
            ("https://instagram.com/p/ABC_123", "https://instagram.com/p/ABC_123"),
            ("https://tiktok.com/@author/photo/123", "https://tiktok.com/@author/photo/123"),
        )
        for raw, expected in examples:
            with self.subTest(raw=raw):
                self.assertEqual(find_video_url(f"Смотри {raw}."), expected)
                self.assertTrue(uses_post_downloader(expected))

    def test_profiles_playlists_and_spoofed_urls_are_rejected(self):
        for url in (
            "https://x.com/user",
            "https://www.threads.com/@user",
            "https://www.youtube.com/playlist?list=PL123",
            "https://soundcloud.com/artist/sets",
            "https://x.com.example.org/user/status/123",
            "https://example.org/x.com/user/status/123",
        ):
            with self.subTest(url=url):
                self.assertIsNone(find_video_url(url))

    def test_profile_before_post_does_not_hide_downloadable_link(self):
        self.assertEqual(
            find_video_url("https://x.com/user https://x.com/user/status/123"),
            "https://x.com/user/status/123",
        )


if __name__ == "__main__":
    unittest.main()
