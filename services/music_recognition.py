"""One bounded audio stream per request. A single client sends fingerprints sequentially."""

import asyncio
import hashlib
import io
import wave
from collections import Counter
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic

from aiohttp import ClientError
from services.music_clips import Clip, MAX_SECONDS, NOTICES, TOO_LONG

PARTIAL = "⚠️ Запись проверена не полностью. Часть треков могла не попасть в список."
FAILED = "❌ Не удалось распознать музыку. Попробуйте ещё раз."
WINDOW = 12
RATE = 16000
WINDOW_BYTES = WINDOW * RATE * 2
# AAC can decode a final padded frame beyond the container's stated duration.
PADDING_BYTES = RATE * 2 // 10
EXTRA_CHECKS = 2
REQUEST_TIMEOUT = 15
SCAN_TIMEOUT = 300
_results: dict[bytes, tuple[float, str]] = {}


def cache_key(url: str, format_id: str | None, clip: Clip | None = None) -> bytes:
    return hashlib.sha256(f"{url}\0{format_id or ''}\0{clip}".encode()).digest()


def lookup(key: bytes) -> str | None:
    item = _results.get(key)
    if item and item[0] > monotonic():
        return item[1]
    _results.pop(key, None)
    return None


def remember(key: bytes, text: str | None) -> None:
    if not text or text in NOTICES or text.endswith(PARTIAL):
        return
    if len(_results) >= 128:
        _results.pop(next(iter(_results)))
    _results[key] = (monotonic() + 3600, text)


class TooLong(Exception):
    pass


@asynccontextmanager
async def _decoder(executable: str, source: Path, input_options: tuple[str, ...], clip: Clip | None):
    seek = ("-ss", str(clip.start)) if clip else ()
    length = clip.end - clip.start if clip else MAX_SECONDS + 1
    process = await asyncio.create_subprocess_exec(
        executable, "-nostdin", "-loglevel", "error", *seek, *input_options, "-i", str(source),
        "-vn", "-map", "0:a:0", "-ac", "1", "-ar", str(RATE), "-t", str(length),
        "-f", "s16le", "pipe:1", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        yield process
    finally:
        # A writer blocked on a full stdout pipe must be killed and drained before wait().
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        await process.communicate()


async def _read(stream: asyncio.StreamReader) -> bytes:
    try:
        return await asyncio.wait_for(stream.readexactly(WINDOW_BYTES), timeout=30)
    except asyncio.IncompleteReadError as end:
        return end.partial


def _wav(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setparams((1, 2, rate, 0, "NONE", ""))
        out.writeframes(pcm)
    return buf.getvalue()


@dataclass
class Scan:
    hits: list[tuple[int, dict]] = field(default_factory=list)
    errors: Counter = field(default_factory=Counter)
    misses: int = 0
    silent: int = 0
    extra: int = 0
    consecutive_errors: int = 0
    audio_bytes: int = 0
    failed_bytes: int = 0
    completed: bool = False

    @property
    def warn_partial(self) -> bool:
        # Fixed-rate PCM makes byte counts proportional to duration, even for a short tail.
        return not self.completed or self.failed_bytes * 5 > self.audio_bytes

    @property
    def stopped(self):
        return self.consecutive_errors >= 2 or bool(self.errors["rate_limit"])

    async def check(self, client, start: int, pcm: bytes, rate: int = RATE) -> bool:
        """Only a genuine no-match can trigger a shifted or speed-adjusted check."""
        from shazamio import RateLimited, SignatureError

        if not pcm.strip(b"\x00"):
            self.silent += 1
            return False
        try:
            response = await asyncio.wait_for(client.recognize(_wav(pcm, rate)), REQUEST_TIMEOUT)
        except RateLimited:
            reason = "rate_limit"
        except asyncio.TimeoutError:
            reason = "timeout"
        except ClientError:
            reason = "network"
        except SignatureError:
            reason = "format"
        except Exception:
            reason = "recognition"
        else:
            if isinstance(response, dict) and not (response.get("error") or response.get("errors")):
                track = response.get("track")
                title = track.get("title") if isinstance(track, dict) else None
                if isinstance(title, str) and title.strip():
                    artist = track.get("subtitle")
                    self.hits.append((start, {"track": {
                        "title": title, "subtitle": artist if isinstance(artist, str) else None,
                    }}))
                    self.consecutive_errors = 0
                    return False
                if track is None and response.get("matches") == []:
                    self.misses += 1
                    self.consecutive_errors = 0
                    return True
            reason = "recognition"
        self.errors[reason] += 1
        self.consecutive_errors += 1
        return False


async def scan(executable: str, source: Path, input_options: tuple[str, ...], stage, clip: Clip | None = None) -> Scan:
    result = Scan()
    try:
        await asyncio.wait_for(_scan_into(result, executable, source, input_options, stage, clip), SCAN_TIMEOUT)
    except asyncio.TimeoutError:
        result.errors["timeout"] += 1
    return result


async def _scan_into(result: Scan, executable: str, source: Path, input_options: tuple[str, ...],
                     stage, clip: Clip | None) -> None:
    from aiohttp_retry import ExponentialRetry
    from shazamio import HTTPClient, Shazam

    previous = b""
    speed_sample = b""
    previous_missed = False
    start = 0
    async with HTTPClient(retry_options=ExponentialRetry(attempts=1)) as http:
        client = Shazam(segment_duration_seconds=WINDOW, http_client=http)
        async with _decoder(executable, source, input_options, clip) as decoder:
            while True:
                with stage("prepare"):
                    pcm = await _read(decoder.stdout)
                if not pcm or (start and len(pcm) <= PADDING_BYTES):
                    if await asyncio.wait_for(decoder.wait(), timeout=10) or not start:
                        result.errors["conversion"] += 1
                    else:
                        result.completed = True
                    break
                # A stop condition on the very last window did not cut the scan short.
                if result.stopped:
                    break
                if start >= MAX_SECONDS:
                    raise TooLong
                with stage("inspect"):
                    result.audio_bytes += len(pcm)
                    errors_before = result.errors.total()
                    missed = await result.check(client, start, pcm)
                    if result.errors.total() > errors_before:
                        result.failed_bytes += len(pcm)
                    if start == 0 and missed:
                        speed_sample = pcm
                    elif len(pcm) >= WINDOW_BYTES // 2:
                        speed_sample = b""
                    if (
                        previous and (missed or previous_missed) and not result.errors
                        and result.extra < EXTRA_CHECKS and len(pcm) >= WINDOW_BYTES // 2
                    ):
                        half = WINDOW_BYTES // 2
                        shifted = previous[-half:] + pcm[:half]
                        result.extra += 1
                        if not await result.check(client, start - WINDOW // 2, shifted):
                            missed = False
                previous, previous_missed = pcm, missed
                start += WINDOW

            # The first window may be followed by too little audio for a full shift.
            if speed_sample and not result.hits and not result.errors and not result.extra:
                with stage("inspect"):
                    for rate in (RATE * 95 // 100, RATE * 105 // 100):
                        result.extra += 1
                        if not await result.check(client, 0, speed_sample, rate):
                            break
