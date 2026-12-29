"""Runs one download. The job manager starts this in its own process and reads the events."""

import logging
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from app.cover import fetch_cover
from app.errors import DownloadError, ErrorCode
from app.settings import Settings
from app.urls import install_resolver_guard
from app.ytdlp import (
    Downloader,
    Format,
    Quality,
    build_options,
    check_video,
    classify,
    select_video,
)

log = logging.getLogger(__name__)

_PROGRESS_INTERVAL_SECONDS = 0.5
_MAX_NESTED_PLAYLISTS = 3
_MAX_SHOWN_TITLE = 300
_MAX_SHOWN_SECONDS = 1_000_000

# The site chooses the extension, and some types (.svg, .html) can run code when they are opened.
_MEDIA_TYPES = frozenset(
    "mp4 m4v mov qt 3gp 3g2 webm mkv mk3d flv f4v avi divx wmv asf mpg mpeg mpe vob "
    "ts m2ts m2t ogv ogm rm ismv isma "
    "mp3 mpga mp2 m4a m4b m4r f4a f4b mka aac ac3 ogg oga ogx opus spx vorbis flac alac ape "
    "wav aif aiff wma weba ra "
    "unknown_video".split()  # what yt-dlp calls a direct link that does not tell its type
)


@dataclass(frozen=True)
class Progress:
    state: Literal["downloading", "converting"]
    percent: float | None
    title: str | None


@dataclass(frozen=True)
class Details:
    """What helps the user to recognize the video."""

    duration: int | None
    image: bytes | None = None  # a small JPEG


@dataclass(frozen=True)
class Done:
    path: Path
    resolution: str | None = None


@dataclass(frozen=True)
class Failed:
    code: ErrorCode


class EventSink(Protocol):
    def put(self, event: Progress | Details | Done | Failed) -> None: ...


class ProgressTracker:
    """Turns yt-dlp hook calls into progress events and enforces the file cap."""

    def __init__(
        self,
        events: EventSink,
        file_cap_bytes: int,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._events = events
        self._cap = file_cap_bytes
        self._clock = clock
        self._title: str | None = None
        self._weights = [1.0]
        self._bytes: dict[str, int] = {}  # by file name, in the order the parts are downloaded
        self._percent: float | None = None
        self._last_sent = float("-inf")
        self._converting = False

    def start(self, info: dict) -> None:
        title = info.get("title")
        self._title = title and title[:_MAX_SHOWN_TITLE]
        parts = info.get("requested_formats") or [info]
        sizes = [part.get("filesize") or part.get("filesize_approx") for part in parts]
        self._weights = sizes if all(sizes) else [1.0] * len(parts)
        self._events.put(Progress("downloading", None, self._title))

    def __call__(self, event: dict) -> None:
        if "postprocessor" in event:
            self._on_postprocessor(event)
        elif event["status"] in ("downloading", "finished"):
            self._on_download(event)

    def _on_postprocessor(self, event: dict) -> None:
        # Moving the file runs for every job and takes no time.
        if self._converting or event["postprocessor"] == "MoveFilesAfterDownload":
            return
        self._converting = True
        self._events.put(Progress("converting", None, self._title))

    def _on_download(self, event: dict) -> None:
        name, done = event["filename"], event.get("downloaded_bytes") or 0
        self._bytes[name] = max(done, event.get("total_bytes") or 0)
        if sum(self._bytes.values()) > self._cap:
            raise DownloadError(ErrorCode.TOO_LARGE)

        fraction = _fraction(event)
        if fraction is not None:
            part = min(list(self._bytes).index(name), len(self._weights) - 1)
            weight = sum(self._weights[:part]) + min(fraction, 1) * self._weights[part]
            percent = round(100 * weight / sum(self._weights), 1)
            # Estimated totals change while a stream downloads, so the raw value can drop.
            self._percent = max(percent, self._percent or 0)

        now = self._clock()
        if now - self._last_sent >= _PROGRESS_INTERVAL_SECONDS:
            self._last_sent = now
            self._events.put(Progress("downloading", self._percent, self._title))


def _fraction(event: dict) -> float | None:
    if event["status"] == "finished":
        return 1
    # The size of a stream is only an estimate, but its number of fragments is known.
    if event.get("fragment_count"):
        return event.get("fragment_index", 0) / event["fragment_count"]
    total = event.get("total_bytes") or event.get("total_bytes_estimate")
    return (event.get("downloaded_bytes") or 0) / total if total else None


def _find_video(ydl: Downloader, url: str) -> dict:
    info = ydl.extract_info(url, download=False)
    for _ in range(_MAX_NESTED_PLAYLISTS):
        if _is_video(info):
            break
        info = select_video(info or {"_type": "playlist"})
        if not _is_video(info):
            info = ydl.process_ie_result(info, download=False)
    if not _is_video(info):
        raise DownloadError(ErrorCode.PLAYLIST)
    return info


def _is_video(info: dict | None) -> bool:
    return bool(info) and info.get("_type", "video") == "video"


def _duration(info: dict) -> int | None:
    seconds = info.get("duration") or 0
    return round(seconds) if 0 < seconds < _MAX_SHOWN_SECONDS else None


def _resolution(info: dict) -> str | None:
    width, height = info.get("width"), info.get("height")
    return f"{int(width)}×{int(height)}" if width and height else None


def _download(
    url: str,
    fmt: Format,
    quality: Quality,
    job_dir: Path,
    settings: Settings,
    events: EventSink,
) -> Done:
    tracker = ProgressTracker(events, settings.file_cap_bytes)
    with Downloader(build_options(fmt, quality, job_dir, settings, tracker)) as ydl:
        info = _find_video(ydl, url)
        check_video(info, settings)
        tracker.start(info)
        events.put(Details(_duration(info)))
        if image := fetch_cover(ydl, info):
            events.put(Details(_duration(info), image))
        # Not a second extract_info: that would look the video up again, and the formats that
        # were just checked might not be the ones that are downloaded.
        ydl.process_info(info)

    path = Path(info.get("filepath") or "")
    if path.parent != job_dir or not path.is_file() or path.is_symlink():
        raise DownloadError(ErrorCode.FAILED)
    if fmt == "mp3" and path.suffix != ".mp3":
        raise DownloadError(ErrorCode.FAILED)
    if path.suffix[1:].lower() not in _MEDIA_TYPES:
        raise DownloadError(ErrorCode.UNSUPPORTED_SITE)
    return Done(path, _resolution(info) if fmt == "mp4" else None)


def _remove_leftovers(job_dir: Path, keep: Path | None) -> None:
    try:
        paths = list(job_dir.iterdir())
    except OSError as exc:
        log.warning("cleanup failed: type=%s", type(exc).__name__)
        return
    for path in paths:
        if path == keep:
            continue
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("cleanup failed: type=%s", type(exc).__name__)


def run_download(
    url: str,
    fmt: Format,
    quality: Quality,
    job_dir: Path,
    settings: Settings,
    events: EventSink,
    guard: Callable[[], None] = install_resolver_guard,
) -> None:
    """Download one video into job_dir. The last event is always one Done or one Failed.

    The guard is a parameter only so that tests can reach a local server. Nothing in the
    environment or the settings can replace it.
    """
    path = None
    try:
        guard()
        events.put(Progress("downloading", None, None))
        job_dir.mkdir(parents=True, exist_ok=True)
        result = _download(url, fmt, quality, job_dir, settings, events)
        path = result.path
    except Exception as exc:
        code = classify(exc)
        # No message and no traceback: both can contain the URL or the title.
        log.error("download failed: code=%s type=%s", code, type(exc).__name__)
        result = Failed(code)

    _remove_leftovers(job_dir, path)
    events.put(result)
