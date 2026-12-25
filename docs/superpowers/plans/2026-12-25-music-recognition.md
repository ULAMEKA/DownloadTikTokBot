# Music recognition implementation plan

> **For agentic workers:** Use superpowers:executing-plans for inline execution.

**Goal:** Improve recognition of multiple tracks while keeping the queue responsive.

**Architecture:** Keep queue ownership, Telegram delivery and formatting in place. Stream mono PCM from one FFmpeg process to a single ShazamIO session in services/music_recognition.py.

**Tech Stack:** Python 3.10+, asyncio, FFmpeg, ShazamIO 0.9.0, shazamio-core 2.0.0.

**Spec:** The approved conversation plan is captured below. No deployment.

## Global constraints

Keep the media lock, attachment input restrictions and anonymous analytics. No additional recognition providers. Never cache uploads. Use synthetic fixtures with offline recognition tests.
Reject music recognition over seven minutes, including Telegram attachments and links, without restricting other operations. Test the exact boundary and the early Telegram check.

## Review focus

- Bound memory and child lifetime even on cancellation or broken input.
- Preserve A/B/A timestamps and partial final windows.
- Distinguish invalid responses, throttling and timeouts from real misses.
- At most two extra calls per file, none for silence or network errors.
- Reuse only successful link results, without persisting user data.

### Task 1: Streaming recognition and delivery

**Files:** requirements.txt, services/music_recognition.py, services/queue.py, services/telegram_media.py, test_music_recognition.py, test_telegram_media.py, test_music_stream.py.

- [ ] Replace the 15 s expectation with tests of 12 s mono WAV bytes, one decoder, final tail, six-second shift, repeated tracks, silence, cancellation and service failures. Run the targeted tests and confirm failure first.
- [ ] Implement a streaming scanner with a bounded buffer. Preserve _recognize_music_tracks returning formatted text, empty string for no match or None for failure. Use a single HTTP attempt per window, stop on throttling or two consecutive failures. Reserve up to two additional checks for shifted fragments or speed variants if no shift is available. Report incomplete results.
- [ ] Run python -m unittest test_music_stream test_music_recognition test_telegram_media. Expect all green. Commit locally.

### Task 2: Reuse and diagnostics

**Files:** services/music_recognition.py, services/queue.py, services/analytics.py, services/telemetry.py, test_music_stream.py, README.md.

- [ ] Test cache hits, expiry, partial results and anonymous failure counters before implementation. Confirm failure.
- [ ] Add bounded in-memory caching for successful link jobs, count failure reasons, document behavior in both languages.
- [ ] Run python -m unittest test_music_stream test_music_recognition test_telegram_media test_analytics_reports. Expect all green. Commit locally.

### Task 3: User-selected excerpt from a long source

**Files:** services/music_clips.py, services/music_recognition.py, services/queue.py, services/telegram_media.py, handlers/telegram_media.py, routers/command_router.py, README.md, test_music_clips.py.

- [ ] Test minute/hour input examples, negative and reversed ranges, endpoints beyond the source, exactly 420 seconds, scoped replies and expiry, queue persistence, original timestamps and distinct cache entries. Confirm failures first.
- [ ] Accept a reply to the long-recording notice with two timestamps. Render two separate code blocks under «Пример:». Carry the range through the queue for links, use the existing attachment worker for Telegram, and seek before extracting. Keep group and inline permissions intact.
- [ ] Run python -m unittest test_music_clips test_music_stream test_telegram_media_handlers test_music_recognition. Expect all green. Commit locally.

## Final verification

Run python -m unittest discover -p "test_*.py" and python -m unittest discover -s tests, check dependencies, git status and git diff --check. Review whole branch.
