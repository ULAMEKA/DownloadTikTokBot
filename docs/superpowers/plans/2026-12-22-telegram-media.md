# Telegram media implementation plan

> **For agentic workers:** Use superpowers:executing-plans or superpowers:subagent-driven-development for the tasks below.

**Goal:** Offer a circle, music recognition or MP3 for videos and automatically identify music in audio.
**Architecture:** Route Telegram attachments before the link fallback. Use ephemeral per-menu metadata and per-job files. Reuse the bot's FFmpeg and ShazamIO routines directly.
**Tech stack:** aiogram, Python, FFmpeg, ShazamIO, unittest.
**Spec:** The user's request in this conversation. Handle private attachments and group mentions in replies to media. Never cache these materials.

## Global constraints

No new database rows, cache lookups, storage channel copies or production actions. Keep ordinary links working. In groups require an explicit mention of this bot. Keep the existing 60-second limit for video notes.

## Review focus

- Wrong or missing mention in groups must not activate recognition.
- A different user or chat cannot use a menu, and repeated clicks cannot duplicate a job.
- An audio file, a silent video and an invalid document require distinct handling.
- Failed transfer, conversion, cancellation and send must clean up temporary files.
- Recognition failures and long track lists must not cause caching or silent loss of results.

### Task 1: Process Telegram media without persistence

Files: services/telegram_media.py, services/queue.py, test_telegram_media.py.
Interface: process_media(bot, message, file_id, action) downloads one Telegram file, reports status and replies in the original chat.
- [ ] Add failing tests for three actions, no cache access, silent video, invalid input, errors, cleanup, long results and size limits. Run python -m unittest test_telegram_media.
- [ ] Implement temporary download, bounded work, probe and reuse conversion and recognition. Reject playlists and unsupported inputs. Keep network and CPU work out of the event loop where applicable.
- [ ] Repeat tests and exercise FFmpeg with generated fixtures. Commit the service and its tests locally.

### Task 2: Route private attachments and group mentions

Files: handlers/telegram_media.py, main.py, handlers/link.py, routers/command_router.py, README.md, test_telegram_media_handlers.py.
Interface: pass approved file_id and action to process_media. Register before link.
- [ ] Test private media, documents, group replies and captions, mention boundaries, unrelated updates, menu owner, expiry and double clicks. Run python -m unittest test_telegram_media_handlers.
- [ ] Implement filters, a bounded expiring menu, automatic audio recognition, help and documentation.
- [ ] Repeat handler tests, then run python -m unittest discover -p "test_*.py" and git diff --check. Commit locally and review the integrated branch.
