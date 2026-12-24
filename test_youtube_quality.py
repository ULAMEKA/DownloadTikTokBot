import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from handlers import link
from services import queue

URL = "https://www.youtube.com/shorts/abcdefghijk"
FORMATS = [
    dict(width=w, height=h, vcodec="avc1", acodec="none", format_id=str(i))
    for i, (w, h) in enumerate([(360, 640), (720, 1278), (720, 1280), (1080, 1920)])
] + [dict(vcodec="none", acodec="aac", format_id="audio")]


class QualityTests(unittest.IsolatedAsyncioTestCase):
    def test_select_short_side_and_preserve_audio(self):
        selected = queue.youtube_formats(FORMATS)
        self.assertEqual([x["format_id"] for x in selected], ["1", "2", "audio"])
        small = [dict(width=640, height=360, vcodec="avc1", acodec="aac")]
        self.assertEqual(queue.youtube_formats(small), small)
        wide = [dict(width=1920, height=h, vcodec="vp9") for h in (482, 722, 962)]
        self.assertEqual(queue.youtube_formats(wide), [wide[1]])
        self.assertEqual(queue.youtube_formats([wide[2]]), [])

    async def test_private_shorts_spoiler_queues_without_inspection(self):
        msg = SimpleNamespace(text=URL, chat=SimpleNamespace(id=42), answer=AsyncMock())
        await link.handle_video_link_private(msg)
        data = msg.answer.await_args.kwargs["reply_markup"].inline_keyboard[1][1].callback_data
        cb = SimpleNamespace(data=data, from_user=SimpleNamespace(id=42), message=None, answer=AsyncMock())
        with (patch.object(link, "inspect_media") as inspect,
              patch.object(link, "enqueue_download", AsyncMock(return_value=True)) as enqueue,
              patch.object(link, "video_queue_position", AsyncMock(return_value=1))):
            await link.handle_download_option(cb, None, None)
            inspect.assert_not_called()
            enqueue.assert_awaited_once()
            job = enqueue.await_args.args[1]
            self.assertEqual(job.inline_message_id, "direct:spoiler")
            self.assertIsNone(job.format_id)

    async def test_group_youtube_is_silent_and_other_links_still_work(self):
        for url in (URL, "https://youtu.be/abcdefghijk", "https://www.youtube.com/watch?v=abcdefghijk"):
            with patch.object(link, "enqueue_download", AsyncMock()) as enqueue:
                await link.handle_video_link_group(SimpleNamespace(text=url), None, None)
                enqueue.assert_not_awaited()
        self.assertEqual(link.find_video_url(URL + " https://x.com/user/status/123", allow_youtube=False),
                         "https://x.com/user/status/123")
