"""Gets the cover image of a video as a small JPEG. Any problem only means: no image."""

import signal
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import urlsplit

from yt_dlp import YoutubeDL
from yt_dlp.networking import Request

_BOX = 320
_MAX_BYTES = 5_000_000
_MAX_SECONDS = 4  # the download waits for this
_MAX_ATTEMPTS = 3
_NETWORK_TIMEOUT = 2

# The image comes in and goes out through pipes, so ffmpeg may open neither files nor addresses.
_CONVERT = [
    *("ffmpeg", "-nostdin", "-loglevel", "quiet", "-threads", "1"),
    *("-protocol_whitelist", "pipe", "-format_whitelist", "jpeg_pipe,png_pipe,webp_pipe,gif"),
    # A tiny file can hold a picture that needs gigabytes of memory.
    *("-max_pixels", "40000000", "-i", "pipe:0"),
    *("-frames:v", "1", "-an", "-map_metadata", "-1"),
    "-vf",
    f"scale='min({_BOX},iw)':'min({_BOX},ih)':force_original_aspect_ratio=decrease,"
    "scale='max(1,iw)':'max(1,ih)',format=yuvj420p",
    *("-c:v", "mjpeg", "-q:v", "4", "-f", "image2pipe", "pipe:1"),
]


class _OutOfTime(BaseException):
    """Not an Exception, because yt-dlp would catch that and try again."""


@contextmanager
def _time_limit(seconds: float) -> Iterator[None]:
    """A network timeout is not enough: it starts again with every byte that arrives.

    A name lookup cannot be interrupted, so a broken DNS server can take longer than this.
    """

    def stop(*_):
        raise _OutOfTime

    previous = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def fetch_cover(ydl: YoutubeDL, info: dict) -> bytes | None:
    """Only for the main thread of the worker process, because of the signal."""
    try:
        with _time_limit(_MAX_SECONDS):
            for url in _candidates(info.get("thumbnails") or []):
                data = _download(ydl, url)
                if data and (image := convert(data)):
                    return image
    except (_OutOfTime, Exception):
        pass
    return None


def _candidates(thumbnails: list[dict]) -> list[str]:
    """yt-dlp sorts from worst to best, and some addresses of YouTube are only guesses."""
    large = [t for t in thumbnails if (t.get("width") or 0) >= _BOX]
    unknown = [t for t in thumbnails if not t.get("width")]
    small = [t for t in thumbnails if 0 < (t.get("width") or 0) < _BOX]
    large.sort(key=lambda t: t["width"])
    small.sort(key=lambda t: -t["width"])
    return [t["url"] for t in [*large, *reversed(unknown), *small]][:_MAX_ATTEMPTS]


def _download(ydl: YoutubeDL, url: str) -> bytes | None:
    try:
        if urlsplit(url).scheme.lower() not in ("http", "https"):
            return None
        # The same connection rules as for videos, so the address guard sees this too.
        with ydl.urlopen(Request(url, extensions={"timeout": _NETWORK_TIMEOUT})) as response:
            data = response.read(_MAX_BYTES + 1)
    except Exception:
        return None
    return data if len(data) <= _MAX_BYTES else None


def convert(data: bytes) -> bytes | None:
    try:
        result = subprocess.run(
            _CONVERT, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return result if result.startswith(b"\xff\xd8") else None
