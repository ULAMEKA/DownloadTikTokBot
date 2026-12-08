import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from aiogram.exceptions import TelegramBadRequest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from db.base import Base
from db.models import VideoCache
import services.media_cache as media_cache


class MediaIdentityTests(unittest.TestCase):
    def test_extracts_typed_supported_identities_without_network(self):
        """Fails if provider or provider-specific identifier validation is lost."""
        tiktok_video = media_cache.cache_media_identity(
            "https://www.tiktok.com/@a/video/123"
        )
        tiktok_photo = media_cache.cache_media_identity(
            "https://www.tiktok.com/@a/photo/456"
        )
        instagram_reel = media_cache.cache_media_identity(
            "https://www.instagram.com/reel/AbC_123/"
        )
        instagram_reels = media_cache.cache_media_identity(
            "https://www.instagram.com/reels/XYZ-9"
        )

        self.assertEqual(
            tiktok_video,
            media_cache.MediaIdentity(media_cache.MediaProvider.TIKTOK, "123"),
        )
        self.assertEqual(
            tiktok_photo,
            media_cache.MediaIdentity(media_cache.MediaProvider.TIKTOK, "456"),
        )
        self.assertEqual(
            instagram_reel,
            media_cache.MediaIdentity(media_cache.MediaProvider.INSTAGRAM, "AbC_123"),
        )
        self.assertEqual(
            instagram_reels,
            media_cache.MediaIdentity(media_cache.MediaProvider.INSTAGRAM, "XYZ-9"),
        )

    def test_rejects_non_numeric_tiktok_and_invalid_instagram_syntax(self):
        """Fails if malformed provider IDs can enter the cache namespace."""
        self.assertIsNone(
            media_cache.cache_media_identity(
                "https://www.tiktok.com/@a/video/instagram_shortcode"
            )
        )
        self.assertIsNone(
            media_cache.cache_media_identity("https://www.instagram.com/reel/bad%2Fid")
        )
        self.assertIsNone(
            media_cache.cache_media_identity("https://www.tiktok.com/@a/live")
        )

    def test_provider_keys_cannot_collide(self):
        """Fails if equal TikTok and Instagram IDs still share a cache row."""
        tiktok = media_cache.MediaIdentity(media_cache.MediaProvider.TIKTOK, "123")
        instagram = media_cache.MediaIdentity(media_cache.MediaProvider.INSTAGRAM, "123")

        self.assertEqual(media_cache.media_cache_key(tiktok), "h264-aac-v2:tiktok:123")
        self.assertEqual(media_cache.media_cache_key(instagram), "h264-aac-v2:instagram:123")
        self.assertNotEqual(
            media_cache.media_cache_key(tiktok),
            media_cache.media_cache_key(instagram),
        )

    def test_invalid_file_id_classifier_is_narrow(self):
        invalid = TelegramBadRequest(MagicMock(), "Bad Request: wrong file identifier/HTTP URL specified")
        unrelated = TelegramBadRequest(MagicMock(), "Bad Request: message is not modified")
        self.assertTrue(media_cache.is_invalid_cached_file_id_error(invalid))
        self.assertFalse(media_cache.is_invalid_cached_file_id_error(unrelated))


class ProviderAwareCacheLookupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        database_path = Path(self.temp_dir.name) / "cache.sqlite3"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{database_path}")
        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.temp_dir.cleanup()

    async def _insert_cache(self, cache_key: str, file_id: str):
        async with self.session_factory() as session:
            session.add(
                VideoCache(
                    tiktok_id=cache_key,
                    file_id=file_id,
                    storage_message_id=None,
                    description="desc",
                    music_tracks=None,
                    source_url=None,
                    likes=None,
                )
            )
            await session.commit()

    async def test_new_provider_key_precedes_legacy_tiktok_fallback(self):
        """Fails if a legacy TikTok row masks the new provider-aware row."""
        await self._insert_cache("h264-aac-v2:123", "legacy-file")
        await self._insert_cache("h264-aac-v2:tiktok:123", "provider-file")

        async with self.session_factory() as session:
            cached = await media_cache.find_cached_video(
                session,
                "https://www.tiktok.com/@a/video/123",
            )

        self.assertEqual(cached.file_id, "provider-file")
        self.assertEqual(cached.cache_key, "h264-aac-v2:tiktok:123")

    async def test_legacy_tiktok_row_still_hits(self):
        """Fails if migration to provider keys breaks existing TikTok cache rows."""
        await self._insert_cache("h264-aac-v2:123", "legacy-file")

        async with self.session_factory() as session:
            cached = await media_cache.find_cached_video(
                session,
                "https://www.tiktok.com/@a/video/123",
            )

        self.assertEqual(cached.file_id, "legacy-file")
        self.assertEqual(cached.file_ids, ("legacy-file",))
        self.assertEqual(cached.cache_key, "h264-aac-v2:123")

    async def test_instagram_never_uses_legacy_tiktok_namespace(self):
        """Fails if an Instagram shortcode can collide with a legacy TikTok ID."""
        await self._insert_cache("h264-aac-v2:123", "legacy-tiktok-file")

        async with self.session_factory() as session:
            cached = await media_cache.find_cached_video(
                session,
                "https://www.instagram.com/reel/123",
            )

        self.assertIsNone(cached)

    async def test_multipart_cache_round_trip_preserves_order_and_metadata(self):
        identity = media_cache.MediaIdentity(media_cache.MediaProvider.INSTAGRAM, "AbC_123")
        update = media_cache.VideoCacheUpdate(
            cache_key=media_cache.media_cache_key(identity),
            file_id="part-1",
            storage_message_id=11,
            description="desc",
            source_url="https://www.instagram.com/reel/AbC_123/",
            likes=7,
            file_ids=("part-1", "part-2", "part-3"),
            storage_message_ids=(11, 12, 13),
        )

        async with self.session_factory() as session:
            await media_cache.upsert_cached_video(session, update)
            await session.commit()

        async with self.session_factory() as session:
            cached = await media_cache.find_cached_video_by_identity(
                session,
                identity,
                update.source_url,
            )

        self.assertIsNotNone(cached)
        self.assertEqual(cached.file_ids, ("part-1", "part-2", "part-3"))
        self.assertEqual(cached.storage_message_ids, (11, 12, 13))

    async def test_local_downloads_replace_cloud_parts_while_existing_share_links_still_work(self):
        url = "https://www.tiktok.com/@a/video/123"
        identity = media_cache.cache_media_identity(url)
        async with self.session_factory() as session:
            await media_cache.upsert_cached_video(session, media_cache.VideoCacheUpdate(
                cache_key="h264-aac-v2:tiktok:123", file_id="cloud-part-1",
                storage_message_id=None, description=None, source_url=url, likes=None,
                file_ids=("cloud-part-1", "cloud-part-2"),
            ))
            await session.commit()

        with patch.object(media_cache, "LOCAL_BOT_API_URL", "http://127.0.0.1:8081"):
            async with self.session_factory() as session:
                self.assertIsNone(await media_cache.find_cached_video(session, url))
                shared = await media_cache.find_cached_video_by_identity(session, identity, url)
                self.assertEqual(shared.file_ids, ("cloud-part-1", "cloud-part-2"))
                await media_cache.upsert_cached_video(session, media_cache.VideoCacheUpdate(
                    cache_key=media_cache.media_cache_key(identity), file_id="local-whole-video",
                    storage_message_id=None, description=None, source_url=url, likes=None,
                ))
                await session.commit()
                local = await media_cache.find_cached_video(session, url)
                self.assertEqual(local.file_id, "local-whole-video")

    async def test_previous_unlimited_local_cache_is_not_delivered(self):
        url = "https://www.tiktok.com/@a/video/123"
        identity = media_cache.cache_media_identity(url)
        await self._insert_cache("h264-aac-v2-local:tiktok:123", "unchecked-video")
        with patch.object(media_cache, "LOCAL_BOT_API_URL", "http://127.0.0.1:8081"):
            async with self.session_factory() as session:
                self.assertIsNone(await media_cache.find_cached_video(session, url))
                self.assertIsNone(await media_cache.find_cached_video_by_identity(session, identity, url))

    async def test_corrupt_multipart_payload_is_a_cache_miss_not_first_part_fallback(self):
        identity = media_cache.MediaIdentity(media_cache.MediaProvider.INSTAGRAM, "AbC_123")
        async with self.session_factory() as session:
            session.add(
                VideoCache(
                    tiktok_id=media_cache.media_cache_key(identity),
                    file_id="part-1",
                    file_ids="{broken",
                    storage_message_id=11,
                    description=None,
                    music_tracks=None,
                    source_url=None,
                    likes=None,
                )
            )
            await session.commit()

        async with self.session_factory() as session:
            cached = await media_cache.find_cached_video_by_identity(
                session,
                identity,
                "https://www.instagram.com/reel/AbC_123/",
            )

        self.assertIsNone(cached)

    async def test_malformed_multipart_entries_are_cache_misses_without_filtering(self):
        payloads = (
            '{"file_ids":["part-1",7]}',
            '{"file_ids":["part-1",""]}',
            '{"file_ids":[]}',
            '{"file_ids":null}',
        )
        async with self.session_factory() as session:
            for number, file_ids in enumerate(payloads, start=20):
                identity = media_cache.MediaIdentity(
                    media_cache.MediaProvider.INSTAGRAM,
                    f"AbC_{number}",
                )
                session.add(
                    VideoCache(
                        tiktok_id=media_cache.media_cache_key(identity),
                        file_id="part-1",
                        file_ids=file_ids,
                        storage_message_id=11,
                        description=None,
                        music_tracks=None,
                        source_url=None,
                        likes=None,
                    )
                )
            await session.commit()

        async with self.session_factory() as session:
            for number in range(20, 24):
                with self.subTest(number=number):
                    cached = await media_cache.find_cached_video_by_identity(
                        session,
                        media_cache.MediaIdentity(
                            media_cache.MediaProvider.INSTAGRAM,
                            f"AbC_{number}",
                        ),
                        f"https://www.instagram.com/reel/AbC_{number}/",
                    )
                    self.assertIsNone(cached)


if __name__ == "__main__":
    unittest.main()
