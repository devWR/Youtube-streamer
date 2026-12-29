"""Everything that depends on how yt-dlp behaves: options, checks and error mapping."""

import functools
import itertools
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from yt_dlp import YoutubeDL
from yt_dlp.downloader import get_suitable_downloader
from yt_dlp.downloader.bunnycdn import BunnyCdnFD
from yt_dlp.downloader.dash import DashSegmentsFD
from yt_dlp.downloader.f4m import F4mFD
from yt_dlp.downloader.hls import HlsFD
from yt_dlp.downloader.http import HttpFD
from yt_dlp.downloader.ism import IsmFD
from yt_dlp.downloader.soop import SoopVodFD
from yt_dlp.globals import plugin_dirs, postprocessors
from yt_dlp.postprocessor.ffmpeg import FFmpegExtractAudioPP, FFmpegPostProcessor
from yt_dlp.utils import (
    ExtractorError,
    GeoRestrictedError,
    PostProcessingError,
    UnsupportedError,
    UserNotLive,
    YoutubeDLError,
)

from app.errors import DownloadError, ErrorCode
from app.settings import Settings

Format = Literal["mp4", "mp3"]
Quality = Literal["best", "2160", "1440", "1080", "720", "480", "360"]

# 900 keeps cinema shapes apart: 1920x804 is sold as 1080p and 2560x1072 as 1440p.
_STEPS = [2160, 1440, 1080, 900, 720, 480, 360]

# Plugins are code from outside the lock file. yt-dlp reads this when the first instance starts.
plugin_dirs.value = []

_NATIVE = {"default": "native"}

# These download inside this process, so the address guard sees every connection.
# Anything else may start ffmpeg, rtmpdump or another program that the guard cannot see.
_GUARDED_DOWNLOADERS = {HttpFD, HlsFD, DashSegmentsFD, IsmFD, F4mFD, BunnyCdnFD, SoopVodFD}

# A server can send a playlist named like a media file. By default ffmpeg follows a concat list
# to other local files, and nothing stops it from opening a URL that it is given directly.
# So inputs are limited to local files in real media containers.
_FFMPEG_INPUT_LIMITS = [
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "mov,mp4,matroska,webm,mpegts,mpeg,mpegvideo,flv,avi,asf,ogg,mp3,aac,ac3,eac3,flac,wav,aiff,"
    "caf,amr,h264,hevc,image2,jpeg_pipe,png_pipe,webp_pipe,gif",
]

_OPTIONAL_POSTPROCESSORS = {"Metadata", "EmbedThumbnail"}


class _SilentLogger:
    """yt-dlp messages contain URLs and titles, which must not reach the logs."""

    def debug(self, message):
        pass

    info = warning = error = debug


class Downloader(YoutubeDL):
    def process_video_result(self, info_dict, download=True):
        # Sites can send half of an emoji, and yt-dlp cannot put that into a file name or a tag.
        for key, value in info_dict.items():
            if isinstance(value, str):
                info_dict[key] = value.encode("utf-8", "replace").decode()
        return super().process_video_result(info_dict, download)

    def _write_thumbnails(self, *args, **kwargs):
        try:
            return super()._write_thumbnails(*args, **kwargs)
        except Exception:
            # yt-dlp only expects HTTP and connection errors here. A malformed or refused cover
            # address raises others. An empty list means "no cover", None would end the job.
            return []

    def run_pp(self, pp, infodict):
        try:
            return super().run_pp(pp, infodict)
        except Exception:
            # Broken cover art or tags must not cost the user a good audio file.
            if pp.pp_key() in _OPTIONAL_POSTPROCESSORS:
                return infodict
            if isinstance(pp, FFmpegExtractAudioPP) and _is_silent(pp, infodict["filepath"]):
                raise DownloadError(ErrorCode.NO_AUDIO) from None
            raise


def _is_silent(pp: FFmpegPostProcessor, path: str) -> bool:
    try:
        streams = pp.get_metadata_object(path).get("streams")
    except (PostProcessingError, OSError, ValueError):
        return False
    # No streams at all means a broken file, not a silent one.
    return bool(streams) and all(stream.get("codec_type") != "audio" for stream in streams)


def _sizes(limit: int, above: int = 0) -> list[str]:
    # "1080p" means the shorter side, which is the width of a portrait video. yt-dlp has no field
    # for that, so every choice comes twice. "?" keeps formats whose size is unknown, which is
    # normal for direct links.
    if above:
        return [
            f"[aspect_ratio<1][width<={limit}][width>{above}]",
            f"[aspect_ratio>=?1][height<={limit}][height>{above}]",
        ]
    return [f"[aspect_ratio<1][width<=?{limit}]", f"[aspect_ratio>=?1][height<=?{limit}]"]


def _expand(choices: list[str], sizes: list[str]) -> list[str]:
    return [choice.replace("{size}", size) for choice in choices for size in sizes]


def _video_choices() -> list[str]:
    h264, av1 = "[vcodec~='^(avc|h264)']", "[vcodec~='^av0?1']"
    aac, stereo = "[acodec~='^(mp4a|aac)']", "[audio_channels<=?2]"
    any_sound, aac_sound = f"(ba{stereo}/ba)", f"(ba{aac}{stereo}/ba{aac})"
    # HDR looks washed out in many players, so it is taken only when there is nothing else.
    sdr = "[dynamic_range=?SDR]"
    return [
        f"bv*{h264}{{size}}+{aac_sound}",
        f"b{h264}{aac}{{size}}",
        f"bv*{av1}{sdr}{{size}}+{aac_sound}",  # AV1 with AAC still makes an .mp4 file
        f"bv*{sdr}{{size}}+{any_sound}",
        f"bv*{{size}}+{any_sound}",
        "b{size}",
    ]


def _format_selector(fmt: Format, quality: Quality, settings: Settings) -> str:
    if fmt == "mp3":
        # The picture is thrown away, so a large one is only a last choice.
        return "/".join(["ba", *_expand(["b{size}"], _sizes(min(settings.max_height, 1080))), "b"])

    limit = settings.max_height
    if quality != "best":
        limit = min(limit, int(quality))
    choices = _video_choices()

    steps = []
    if quality == "best" or limit > 1080:
        # One step after the other, because H.264 must not win over a higher resolution.
        bounds = [limit, *(step for step in _STEPS if step < limit)]
        for upper, lower in itertools.pairwise(bounds):
            steps += _expand(choices, _sizes(upper, lower))
    steps += _expand([*choices, "bv*{size}"], _sizes(limit))
    if limit < settings.max_height:
        # Everything is larger than what the user chose.
        smallest = ["wv*{size}+(ba[audio_channels<=?2]/ba)", "w{size}", "wv*{size}"]
        steps += _expand(smallest, _sizes(settings.max_height))

    # Some room is left for the sound. When nothing fits, the same choices without this limit
    # lead to the error that says so.
    cap = settings.file_cap_bytes * 95 // 100
    fits = f"[filesize<=?{cap}][filesize_approx<=?{cap}]"
    fitting = [re.sub(r"^([bw]v?\*?)", rf"\1{fits}", step) for step in steps]
    return "/".join(fitting + steps)


def _ffmpeg_input_args() -> dict[str, list[str]]:
    # yt-dlp has no key that covers every step, so each ffmpeg step is named.
    return {
        f"{step.pp_key().lower()}+ffmpeg_i": _FFMPEG_INPUT_LIMITS
        for step in postprocessors.value.values()
        if issubclass(step, FFmpegPostProcessor)
    }


def build_options(
    fmt: Format,
    quality: Quality,
    job_dir: Path,
    settings: Settings,
    hook: Callable[[dict], None],
) -> dict:
    options = {
        "format": _format_selector(fmt, quality, settings),
        "paths": {"home": str(job_dir)},
        # Limited in bytes: file systems allow 255 and yt-dlp adds suffixes to partial files.
        "outtmpl": {"default": "%(title).180B.%(ext)s"},
        "windowsfilenames": True,
        "noplaylist": True,
        # Two entries are enough to know that a link is a real playlist.
        "playlist_items": "1:2",
        "extract_flat": "in_playlist",
        "match_filter": functools.partial(_refuse_before_selection, fmt),
        "external_downloader": _NATIVE,
        # yt-dlp hands some HLS streams to ffmpeg after the download has started, whatever the
        # option above says. This makes ffmpeg refuse the network in that case too.
        "external_downloader_args": {"ffmpeg_i": _FFMPEG_INPUT_LIMITS},
        "postprocessor_args": _ffmpeg_input_args(),
        # The default skips missing fragments and delivers a damaged file as a success.
        "skip_unavailable_fragments": False,
        "retries": 5,
        "fragment_retries": 5,
        "proxy": "",
        "cachedir": False,
        "remote_components": [],
        "js_runtimes": {"deno": {}},
        "logger": _SilentLogger(),
        "quiet": True,
        "noprogress": True,
        "progress_hooks": [hook],
        "postprocessor_hooks": [hook],
    }
    if fmt == "mp3":
        options["writethumbnail"] = True
        options["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(settings.mp3_bitrate_kbps),
            },
            {"key": "FFmpegMetadata", "add_chapters": False, "add_infojson": False},
            {"key": "EmbedThumbnail"},
        ]
    return options


def select_video(info: dict) -> dict:
    if info.get("_type", "video") not in ("playlist", "multi_video"):
        return info
    entries = list(itertools.islice(info.get("entries") or (), 2))
    if len(entries) > 1 or (info.get("playlist_count") or 0) > 1:
        raise DownloadError(ErrorCode.PLAYLIST)
    if not entries or not entries[0]:
        raise DownloadError(ErrorCode.UNAVAILABLE)
    return entries[0]


def _refuse_live(info: dict) -> None:
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        raise DownloadError(ErrorCode.LIVE)


def _refuse_before_selection(fmt: Format, info: dict, *, incomplete) -> None:
    """Refuse what would otherwise surface as a vague "format is not available"."""
    if (info.get("n_entries") or 0) > 1:
        raise DownloadError(ErrorCode.PLAYLIST)
    if incomplete is True:  # a playlist entry that has not been looked up yet
        return
    _refuse_live(info)
    formats = info.get("formats") or [info]
    # A codec that is not known counts as present.
    has_audio = any(f.get("acodec") != "none" for f in formats)
    has_media = has_audio or any(f.get("vcodec") != "none" for f in formats)
    if has_audio or (has_media and fmt == "mp4"):
        return
    if info.get("_has_drm"):
        raise DownloadError(ErrorCode.DRM)
    if has_media:
        raise DownloadError(ErrorCode.NO_AUDIO)
    # YouTube may hold back all formats but the preview images when it distrusts the client.
    if info.get("extractor_key") == "Youtube":
        raise DownloadError(ErrorCode.BLOCKED)


def check_video(info: dict, settings: Settings) -> None:
    _refuse_live(info)
    # yt-dlp cuts clips with an ffmpeg that reads from the network.
    if info.get("section_start") or info.get("section_end"):
        raise DownloadError(ErrorCode.UNSUPPORTED_SITE)

    parts = info.get("requested_formats") or [info]
    for part in parts:
        # "maybe" means yt-dlp could not tell, and the download itself will show it.
        if part.get("has_drm") not in (None, False, "maybe"):
            raise DownloadError(ErrorCode.DRM)
        if not part.get("url"):
            raise DownloadError(ErrorCode.DRM if info.get("_has_drm") else ErrorCode.UNAVAILABLE)

        # A copy, because yt-dlp writes the protocol back into what it is given.
        merged = {**info, **part}
        downloader = get_suitable_downloader(merged, {"external_downloader": _NATIVE})
        if downloader not in _GUARDED_DOWNLOADERS or urlsplit(part["url"]).scheme.lower() not in (
            "http",
            "https",
            "data",
        ):
            raise DownloadError(ErrorCode.UNSUPPORTED_SITE)

    if sum(part.get("filesize") or 0 for part in parts) > settings.file_cap_bytes:
        raise DownloadError(ErrorCode.TOO_LARGE)


# The first match wins, so narrow wording comes before the general wording it contains.
_MESSAGES: list[tuple[str, ErrorCode]] = [
    (r"unsupported url", ErrorCode.UNSUPPORTED_SITE),
    (r"browser impersonation|tls fingerprint", ErrorCode.UNSUPPORTED_SITE),
    (r"ffmpeg exited with code", ErrorCode.UNSUPPORTED_SITE),
    (r"drm protected", ErrorCode.DRM),
    (r"not a bot|anti-bot|captcha", ErrorCode.BLOCKED),
    (r"page needs to be reloaded", ErrorCode.BLOCKED),
    (r"rate-limited|rate limit|try again later", ErrorCode.BLOCKED),
    (r"ip address is (blocked|unable)|request has been blocked", ErrorCode.BLOCKED),
    (r"available (in your country|from your location)", ErrorCode.BLOCKED),
    (r"http error (403|429)", ErrorCode.BLOCKED),
    (r"live event will begin|premieres in|premiere will begin", ErrorCode.LIVE),
    (r"not currently live|live event is scheduled", ErrorCode.LIVE),
    (r"private video|is private|members-only|join this channel", ErrorCode.PRIVATE_OR_LOGIN),
    (r"sign in|log in|logged[- ]in|login required|--cookies", ErrorCode.PRIVATE_OR_LOGIN),
    (r"registered users|age-restricted|requires authentication", ErrorCode.PRIVATE_OR_LOGIN),
    (r"http error 401", ErrorCode.PRIVATE_OR_LOGIN),
    (r"(video|tweet|content|post) (is )?unavailable", ErrorCode.UNAVAILABLE),
    (r"has been (removed|deleted)|no longer available", ErrorCode.UNAVAILABLE),
    (r"(video|content|format) is(n't| not) available", ErrorCode.UNAVAILABLE),
    (r"no video formats found", ErrorCode.UNAVAILABLE),
    (r"http error (404|410)", ErrorCode.UNAVAILABLE),
]

_TYPES: list[tuple[type[Exception], ErrorCode]] = [
    (UnsupportedError, ErrorCode.UNSUPPORTED_SITE),
    (GeoRestrictedError, ErrorCode.BLOCKED),
    (UserNotLive, ErrorCode.LIVE),
]


def _related(exc: BaseException) -> Iterator[BaseException]:
    """The error and everything it wraps, in all the places where yt-dlp keeps the original."""
    seen: set[int] = set()
    pending = [exc]
    while pending:
        current = pending.pop(0)
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        pending += [
            (getattr(current, "exc_info", None) or (None, None))[1],
            getattr(current, "cause", None),
            *getattr(current, "unexpected_errors", ()),
            current.__cause__,
            current.__context__,
        ]


def _text(exc: BaseException) -> str:
    if isinstance(exc, ExtractorError):
        return exc.orig_msg  # without the video ID, which can contain any word
    if not isinstance(exc, YoutubeDLError):
        return ""
    if (getattr(exc, "exc_info", None) or (None, None))[1] is not None:
        return ""  # repeats the wrapped error, with the video ID added
    return str(exc)


def classify(exc: Exception) -> ErrorCode:
    errors = list(_related(exc))
    for error in errors:
        if isinstance(error, DownloadError):
            return error.code
    for kind, code in _TYPES:
        if any(isinstance(error, kind) for error in errors):
            return code
    text = "\n".join(_text(error) for error in errors).lower()
    for pattern, code in _MESSAGES:
        if re.search(pattern, text):
            return code
    return ErrorCode.FAILED
