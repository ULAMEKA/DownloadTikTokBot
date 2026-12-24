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
        for target, expected in [(None, ["1", "2", "audio"]), (1080, ["3", "audio"])]:
            selected = queue.youtube_formats(FORMATS, target)
            self.assertEqual([x["format_id"] for x in selected], expected)
        small = [dict(width=640, height=360, vcodec="avc1", acodec="aac")]
        self.assertEqual(queue.youtube_formats(small, None), small)
        self.assertEqual(queue.youtube_formats(small, 1080), [])

    async def test_private_shorts_spoiler_selection(self):
        msg = SimpleNamespace(text=URL, chat=SimpleNamespace(id=42), answer=AsyncMock(), edit_text=AsyncMock())
        await link.handle_video_link_private(msg)
        data = msg.answer.await_args.kwargs["reply_markup"].inline_keyboard[1][1].callback_data
        cb = SimpleNamespace(data=data, from_user=SimpleNamespace(id=42), message=msg, answer=AsyncMock())
        with patch.object(link, "inspect_media", return_value=SimpleNamespace(info={"formats": FORMATS})):
            await link.handle_download_option(cb, None, None)
        buttons = [b for row in msg.edit_text.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertEqual([b.text for b in buttons], ["1080p", "720p", "360p"])
        cb.message = None
        cb.data = buttons[0].callback_data
        with patch.object(link, "enqueue_download", AsyncMock(return_value=True)) as enqueue, patch.object(link, "video_queue_position", AsyncMock(return_value=1)):
            cb.from_user.id = 99
            await link.handle_youtube_quality(cb, None)
            enqueue.assert_not_awaited()
            cb.from_user.id = 42
            await link.handle_youtube_quality(cb, None)
            await link.handle_youtube_quality(cb, None)
            enqueue.assert_awaited_once()
            job = enqueue.await_args.args[1]
            self.assertEqual(job.inline_message_id, "direct:spoiler")
            self.assertEqual(job.format_id, "yt:1080")
