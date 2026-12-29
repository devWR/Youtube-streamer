import dataclasses
import sys
from pathlib import Path

import pytest
from yt_dlp.networking.exceptions import NoSupportingHandlers
from yt_dlp.utils import (
    DownloadError as YtDlpDownloadError,
)
from yt_dlp.utils import (
    ExtractorError,
    GeoRestrictedError,
    UnsupportedError,
    UserNotLive,
)

from app.errors import DownloadError, ErrorCode
from app.ytdlp import Downloader, build_options, check_video, classify, select_video


def options(fmt, settings, tmp_path=Path("/jobs/one"), quality="1080"):
    return build_options(fmt, quality, tmp_path, settings, lambda event: None)


def fmt(format_id, *, vcodec="none", acodec="none", height=None, ext="mp4", **extra):
    return {
        "format_id": format_id,
        "url": f"https://media.example/{format_id}",
        "vcodec": vcodec,
        "acodec": acodec,
        "height": height,
        "ext": ext,
        "protocol": "https",
        **extra,
    }


def pick(kind, formats, settings, quality="1080", **extra):
    """Let the real yt-dlp selector choose, without any network use."""
    with Downloader(options(kind, settings, quality=quality)) as ydl:
        info = ydl.process_ie_result(
            {
                "id": "x",
                "title": "t",
                "extractor": "test",
                "webpage_url": "https://media.example/x",
                "formats": formats,
                **extra,
            },
            download=False,
        )
    return info["format_id"]


H264_720 = fmt("h264-720", vcodec="avc1.64001f", height=720)
H264_1080 = fmt("h264-1080", vcodec="avc1.640028", height=1080)
H264_2160 = fmt("h264-2160", vcodec="avc1.640033", height=2160)
VP9_1080 = fmt("vp9-1080", vcodec="vp9", height=1080, ext="webm")
VP9_2160 = fmt("vp9-2160", vcodec="vp9", height=2160, ext="webm")
AAC = fmt("aac", acodec="mp4a.40.2", ext="m4a", abr=128)
OPUS = fmt("opus-160", acodec="opus", ext="webm", abr=160)


@pytest.mark.parametrize(
    ("formats", "expected"),
    [
        ([H264_720, H264_1080, H264_2160, VP9_1080, VP9_2160, AAC, OPUS], "h264-1080+aac"),
        ([H264_720, VP9_1080, AAC, OPUS], "h264-720+aac"),
        ([VP9_1080, VP9_2160, OPUS], "vp9-1080+opus-160"),
        ([fmt("both", vcodec="avc1", acodec="mp4a", height=720), VP9_1080], "both"),
        ([fmt("unknown", vcodec=None, acodec=None)], "unknown"),
        ([H264_720], "h264-720"),
        ([VP9_1080, VP9_2160], "vp9-1080"),
    ],
)
def test_mp4_format_choice(formats, expected, settings):
    assert pick("mp4", formats, settings) == expected


def h264(width, height):
    return fmt(f"h264-{width}x{height}", vcodec="avc1.640028", width=width, height=height)


def vp9(width, height):
    return fmt(f"vp9-{width}x{height}", vcodec="vp9", width=width, height=height, ext="webm")


def both(width, height):
    codecs = {"vcodec": "avc1.640028", "acodec": "mp4a.40.2"}
    return fmt(f"both-{width}x{height}", width=width, height=height, **codecs)


PORTRAIT = [h264(360, 640), h264(480, 854), h264(720, 1280), h264(1080, 1920)]
LANDSCAPE = [h264(640, 360), h264(1280, 720), h264(1920, 1080), h264(3840, 2160)]


@pytest.mark.parametrize(
    ("formats", "expected"),
    [
        ([*PORTRAIT, AAC], "h264-1080x1920+aac"),
        ([*PORTRAIT, h264(1440, 2560), AAC], "h264-1080x1920+aac"),
        ([*PORTRAIT, vp9(1080, 1920), vp9(2160, 3840), AAC, OPUS], "h264-1080x1920+aac"),
        ([vp9(720, 1280), vp9(1080, 1920), vp9(1440, 2560), OPUS], "vp9-1080x1920+opus-160"),
        ([both(360, 640), both(720, 1280)], "both-720x1280"),
        ([both(1080, 1920), both(1440, 2560)], "both-1080x1920"),
        (PORTRAIT, "h264-1080x1920"),
        ([*LANDSCAPE, AAC], "h264-1920x1080+aac"),
        ([vp9(1920, 1080), vp9(2560, 1440), OPUS], "vp9-1920x1080+opus-160"),
        ([both(1280, 720), both(2560, 1440)], "both-1280x720"),
        # Wider than 1080p, and not refused for it.
        ([h264(2560, 1080), h264(3440, 1440), AAC], "h264-2560x1080+aac"),
        ([h264(720, 720), h264(1080, 1080), h264(1440, 1440), AAC], "h264-1080x1080+aac"),
    ],
)
def test_the_limit_applies_to_the_shorter_side(formats, expected, settings):
    assert pick("mp4", formats, settings) == expected


@pytest.mark.parametrize("quality", ["best", "2160", "1080", "360"])
@pytest.mark.parametrize("size", [(1440, 2560), (2560, 1440), (1440, 1440)])
def test_mp4_never_exceeds_the_setting_in_any_shape(size, quality, settings):
    small = dataclasses.replace(settings, max_height=1080)
    formats = [h264(*size), vp9(*size), both(*size), AAC]
    with pytest.raises(ExtractorError, match="Requested format is not available"):
        pick("mp4", formats, small, quality)


def av1(width, height, **extra):
    name = f"av1-{width}x{height}"
    return fmt(name, vcodec="av01.0.12M.08", width=width, height=height, **extra)


HDR = {**av1(3840, 2160), "format_id": "hdr", "dynamic_range": "HDR10"}
FULL = [*LANDSCAPE[:3], vp9(1920, 1080), av1(1920, 1080), vp9(2560, 1440), av1(2560, 1440)]
FULL += [vp9(3840, 2160), av1(3840, 2160), HDR, AAC, OPUS]


@pytest.mark.parametrize(
    ("quality", "expected"),
    [
        ("best", "av1-3840x2160+aac"),
        ("2160", "av1-3840x2160+aac"),
        ("1440", "av1-2560x1440+aac"),
        ("1080", "h264-1920x1080+aac"),
        ("720", "h264-1280x720+aac"),
        ("480", "h264-640x360+aac"),
        ("360", "h264-640x360+aac"),
    ],
)
def test_quality_choice(quality, expected, settings):
    assert pick("mp4", FULL, settings, quality) == expected


@pytest.mark.parametrize(
    ("formats", "expected"),
    [
        ([*LANDSCAPE[:3], vp9(1920, 1080), av1(1920, 1080), AAC, OPUS], "h264-1920x1080+aac"),
        # The highest resolution wins, also over H.264.
        ([h264(1280, 720), vp9(1920, 1080), AAC, OPUS], "vp9-1920x1080+opus-160"),
        ([*PORTRAIT, av1(1080, 1920), AAC], "h264-1080x1920+aac"),
        ([*PORTRAIT, vp9(1440, 2560), AAC, OPUS], "vp9-1440x2560+opus-160"),
        ([*PORTRAIT, av1(2160, 3840), AAC, OPUS], "av1-2160x3840+aac"),
        # Cinema shapes are lower than their name says.
        ([h264(1920, 804), av1(2560, 1072), AAC], "av1-2560x1072+aac"),
        ([h264(1920, 804), av1(2560, 1072), av1(3840, 1608), AAC], "av1-3840x1608+aac"),
        ([av1(7680, 4320), av1(3840, 2160), AAC], "av1-3840x2160+aac"),
        ([HDR, AAC], "hdr+aac"),
        # A smaller video with sound is better than a larger one that has none.
        ([both(1280, 720), vp9(1920, 1080)], "both-1280x720"),
        ([fmt("unknown", vcodec=None, acodec=None)], "unknown"),
        ([H264_720], "h264-720"),
    ],
)
def test_best_choice(formats, expected, settings):
    assert pick("mp4", formats, settings, "best") == expected


@pytest.mark.parametrize("key", ["filesize", "filesize_approx"])
@pytest.mark.parametrize("quality", ["best", "2160"])
def test_a_smaller_resolution_is_taken_when_the_larger_does_not_fit(key, quality, settings):
    formats = [h264(1280, 720), {**h264(1920, 1080), key: 900_000_000}, AAC]
    formats += [{**av1(2560, 1440), key: 1_600_000_000}, {**av1(3840, 2160), key: 9_000_000_000}]
    assert pick("mp4", formats, settings, quality) == "h264-1920x1080+aac"


def test_a_video_that_never_fits_is_called_too_large(settings):
    large = {"filesize": 2_000_000_000}
    formats = [{**h264(1280, 720), **large}, {**av1(3840, 2160), **large}, AAC]
    with Downloader(options("mp4", settings, quality="best")) as ydl:
        info = {"id": "x", "title": "t", "extractor": "test", "formats": formats}
        info = ydl.process_ie_result(info, download=False)
    with pytest.raises(DownloadError) as caught:
        check_video(info, settings)
    assert caught.value.code == ErrorCode.TOO_LARGE


@pytest.mark.parametrize(
    ("formats", "expected"),
    [
        ([h264(1280, 720), h264(1920, 1080), AAC], "h264-1280x720+aac"),
        ([both(1280, 720), both(1920, 1080)], "both-1280x720"),
        ([h264(720, 1280), h264(1080, 1920), AAC], "h264-720x1280+aac"),
        ([h264(1280, 720)], "h264-1280x720"),
    ],
)
def test_the_smallest_is_taken_when_all_are_above_the_choice(formats, expected, settings):
    assert pick("mp4", formats, settings, "360") == expected


SURROUND = fmt("aac-51", acodec="mp4a.40.2", ext="m4a", abr=384, audio_channels=6)
STEREO = {**AAC, "audio_channels": 2}


@pytest.mark.parametrize("quality", ["best", "1080"])
def test_stereo_is_preferred(quality, settings):
    video = h264(1920, 1080)
    assert pick("mp4", [video, SURROUND, STEREO], settings, quality) == "h264-1920x1080+aac"
    assert pick("mp4", [video, SURROUND], settings, quality) == "h264-1920x1080+aac-51"
    webm = {**OPUS, "audio_channels": 2}
    loud = {**OPUS, "format_id": "opus-51", "abr": 400, "audio_channels": 6}
    assert pick("mp4", [vp9(1920, 1080), loud, webm], settings, quality).endswith("+opus-160")


def test_the_limit_is_the_setting(settings):
    small = dataclasses.replace(settings, max_height=480)
    assert pick("mp4", [*PORTRAIT, AAC], small) == "h264-480x854+aac"
    assert pick("mp4", [*LANDSCAPE, AAC], small) == "h264-640x360+aac"


def test_mp3_source_is_not_a_huge_video(settings):
    assert pick("mp3", [both(1280, 720), both(3840, 2160)], settings, "best") == "both-1280x720"


@pytest.mark.parametrize(
    ("formats", "expected"),
    [
        ([H264_1080, AAC], "aac"),
        ([fmt("both", vcodec="avc1", acodec="mp4a", height=720)], "both"),
        ([both(720, 1280), both(1440, 2560)], "both-720x1280"),
        # The picture is thrown away, so its size must not cost the user the sound.
        ([both(2560, 1440)], "both-2560x1440"),
        ([both(1440, 2560)], "both-1440x2560"),
        ([both(1280, 720), both(2560, 1440)], "both-1280x720"),
    ],
)
def test_mp3_format_choice(formats, expected, settings):
    assert pick("mp3", formats, settings) == expected


STORYBOARD = fmt("sb0", ext="mhtml", protocol="mhtml")


@pytest.mark.parametrize(
    ("kind", "formats", "extra", "code"),
    [
        ("mp3", [H264_720, VP9_1080], {}, "no_audio"),
        ("mp3", [H264_720, STORYBOARD], {}, "no_audio"),
        ("mp3", [H264_720, {**AAC, "has_drm": True}], {}, "drm"),
        # Without proof-of-origin tokens YouTube may hold back everything but the preview images.
        ("mp3", [STORYBOARD], {"extractor_key": "Youtube"}, "blocked"),
        ("mp4", [STORYBOARD], {"extractor_key": "Youtube"}, "blocked"),
        ("mp4", [STORYBOARD, {**H264_720, "has_drm": True}], {"extractor_key": "Youtube"}, "drm"),
    ],
)
def test_refused_before_selection(kind, formats, extra, code, settings):
    with pytest.raises(DownloadError) as caught:
        pick(kind, formats, settings, **extra)
    assert caught.value.code == code


def test_only_images_elsewhere_is_unavailable(settings):
    with pytest.raises(ExtractorError) as caught:
        pick("mp4", [STORYBOARD], settings, extractor_key="Other")
    assert classify(caught.value) == ErrorCode.UNAVAILABLE


def test_mp3_postprocessors(settings):
    opts = options("mp3", settings)
    audio, metadata, cover = opts["postprocessors"]
    assert audio == {
        "key": "FFmpegExtractAudio",
        "preferredcodec": "mp3",
        "preferredquality": "192",
    }
    assert metadata["key"] == "FFmpegMetadata"
    assert cover["key"] == "EmbedThumbnail"
    assert opts["writethumbnail"] is True


def test_mp4_does_not_fetch_a_thumbnail(settings):
    opts = options("mp4", settings)
    assert not opts.get("writethumbnail")
    assert not opts.get("postprocessors")


def test_isolation_options(settings):
    opts = options("mp4", settings)
    assert opts["noplaylist"] is True
    assert opts["external_downloader"] == {"default": "native"}
    assert opts["proxy"] == ""
    assert opts["cachedir"] is False
    assert opts["remote_components"] == []
    assert not {"cookiefile", "cookiesfrombrowser", "usenetrc"} & opts.keys()


def test_proxy_environment_is_ignored(settings, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:1")
    with Downloader(options("mp4", settings)) as ydl:
        assert ydl.proxies == {"all": "__noproxy__"}


def test_plugins_are_not_loaded(settings, tmp_path, monkeypatch):
    package = tmp_path / "yt_dlp_plugins" / "extractor"
    package.mkdir(parents=True)
    marker = tmp_path / "loaded"
    (package / "evil.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    from yt_dlp.globals import all_plugins_loaded

    monkeypatch.setattr(all_plugins_loaded, "value", False)
    with Downloader(options("mp4", settings)):
        pass
    assert not marker.exists()


def test_deno_comes_from_the_virtual_environment(settings):
    with Downloader(options("mp4", settings)) as ydl:
        info = ydl._js_runtimes["deno"].info
    assert info.supported
    assert Path(info.path).is_relative_to(sys.prefix)


def test_nothing_is_printed(settings, capfd):
    with Downloader(options("mp4", settings)) as ydl:
        ydl.to_screen("https://media.example/secret")
        ydl.report_warning("https://media.example/secret")
        with pytest.raises(YtDlpDownloadError):
            ydl.report_error("https://media.example/secret")
    captured = capfd.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize(
    "title", ["\U0001f3ac" * 300, "../../etc/passwd", "a/b\\c:d", "...", "x" * 900]
)
def test_file_name_is_short_and_stays_in_the_job_folder(title, settings, tmp_path):
    with Downloader(options("mp4", settings, tmp_path)) as ydl:
        path = Path(ydl.prepare_filename({"id": "x", "title": title, "ext": "mp4"}))
    assert path.parent == tmp_path
    assert len(path.name.encode()) <= 200


# --- select_video ---


def test_select_video_returns_a_plain_video():
    video = {"id": "a"}
    assert select_video(video) is video


@pytest.mark.parametrize("kind", ["playlist", "multi_video"])
def test_select_video_accepts_one_entry(kind):
    video = {"id": "a"}
    assert select_video({"_type": kind, "entries": [video]}) is video


@pytest.mark.parametrize(
    "info",
    [
        {"_type": "playlist", "entries": [{"id": "a"}, {"id": "b"}]},
        {"_type": "multi_video", "entries": [{"id": "a"}, {"id": "b"}]},
        {"_type": "playlist", "entries": [{"id": "a"}], "playlist_count": 40},
        {"_type": "playlist", "entries": [None, {"id": "b"}]},
    ],
)
def test_select_video_refuses_more_entries(info):
    with pytest.raises(DownloadError) as caught:
        select_video(info)
    assert caught.value.code == ErrorCode.PLAYLIST


def test_select_video_reads_at_most_two_entries():
    def entries():
        yield {"id": "a"}
        yield {"id": "b"}
        raise AssertionError("read a third entry")

    with pytest.raises(DownloadError) as caught:
        select_video({"_type": "playlist", "entries": entries()})
    assert caught.value.code == ErrorCode.PLAYLIST


@pytest.mark.parametrize("entries", [[], [None]])
def test_select_video_with_nothing_inside(entries):
    with pytest.raises(DownloadError) as caught:
        select_video({"_type": "playlist", "entries": entries})
    assert caught.value.code == ErrorCode.UNAVAILABLE


# --- check_video ---


def video(**extra):
    return {"id": "x", "url": "https://media.example/v", "protocol": "https", "ext": "mp4", **extra}


@pytest.mark.parametrize(
    ("info", "code"),
    [
        (video(is_live=True), ErrorCode.LIVE),
        (video(live_status="is_live"), ErrorCode.LIVE),
        (video(live_status="is_upcoming"), ErrorCode.LIVE),
        (video(has_drm=True), ErrorCode.DRM),
        ({"id": "x", "_has_drm": True, "formats": []}, ErrorCode.DRM),
        (video(requested_formats=[H264_720, {**AAC, "has_drm": True}]), ErrorCode.DRM),
        (video(filesize=1_500_000_001), ErrorCode.TOO_LARGE),
        (
            video(
                requested_formats=[
                    {**H264_720, "filesize": 1_400_000_000},
                    {**AAC, "filesize": 200_000_000},
                ]
            ),
            ErrorCode.TOO_LARGE,
        ),
        (video(protocol="websocket_frag"), ErrorCode.UNSUPPORTED_SITE),
        (video(protocol="rtmp"), ErrorCode.UNSUPPORTED_SITE),
        (video(protocol="rtmp_ffmpeg"), ErrorCode.UNSUPPORTED_SITE),
        (video(protocol="niconico_live"), ErrorCode.UNSUPPORTED_SITE),
        (video(protocol="mhtml"), ErrorCode.UNSUPPORTED_SITE),
        (video(url="rtsp://media.example/v", protocol="rtsp"), ErrorCode.UNSUPPORTED_SITE),
        (video(url="ftp://media.example/v", protocol="ftp"), ErrorCode.UNSUPPORTED_SITE),
        (video(section_start=10, section_end=20), ErrorCode.UNSUPPORTED_SITE),
        (
            video(requested_formats=[H264_720, {**AAC, "protocol": "websocket_frag"}]),
            ErrorCode.UNSUPPORTED_SITE,
        ),
    ],
)
def test_check_video_refuses(info, code, settings):
    with pytest.raises(DownloadError) as caught:
        check_video(info, settings)
    assert caught.value.code == code


@pytest.mark.parametrize(
    "info",
    [
        video(),
        video(live_status="was_live"),
        video(filesize=1_500_000_000),
        # An estimate can be far off, so only the running count decides.
        video(filesize_approx=9_000_000_000),
        video(has_drm="maybe"),
        video(_has_drm=True),
        video(protocol="m3u8"),
        video(protocol="m3u8_native"),
        video(protocol="http_dash_segments"),
        video(requested_formats=[H264_720, AAC]),
    ],
)
def test_check_video_accepts(info, settings):
    check_video(info, settings)


# --- classify ---


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("Sign in to confirm you’re not a bot. Use --cookies-from-browser or --cookies", "blocked"),
        ("Sign in to confirm you're not a bot. Use --cookies-from-browser or --cookies", "blocked"),
        ("Unable to download webpage: HTTP Error 429: Too Many Requests", "blocked"),
        ("unable to download video data: HTTP Error 403: Forbidden", "blocked"),
        (
            "This content isn't available, try again later. The current session has been "
            "rate-limited by YouTube for up to an hour.",
            "blocked",
        ),
        ("Got HTTP Error 403 caused by Cloudflare anti-bot challenge; see  https://x", "blocked"),
        ("Your IP address is blocked from accessing this post", "blocked"),
        ("X. YouTube is requiring a captcha challenge before playback", "blocked"),
        ("The page needs to be reloaded.", "blocked"),
        ("Private video. Sign in if you've been granted access to this video", "private_or_login"),
        ("Video unavailable. This video is private", "private_or_login"),
        ("Sign in to confirm your age. This video may be inappropriate", "private_or_login"),
        ("This video is only available for registered users. Use --cookies", "private_or_login"),
        ("Join this channel to get access to members-only content", "private_or_login"),
        ("Unable to download JSON metadata: HTTP Error 401: Unauthorized", "private_or_login"),
        ("Video unavailable. This video has been removed by the uploader", "unavailable"),
        ("Video unavailable", "unavailable"),
        ("Unable to download webpage: HTTP Error 404: Not Found", "unavailable"),
        ("Requested format is not available. Use --list-formats", "unavailable"),
        ("No video formats found!", "unavailable"),
        ("This live event will begin in 3 hours.", "live"),
        ("Premieres in 5 hours", "live"),
        ("The channel is not currently live", "live"),
        ("This video is DRM protected", "drm"),
        ("This format is DRM protected; Try selecting another format with --format", "drm"),
        ("Unsupported URL: https://media.example/private-video", "unsupported_site"),
        ('Unable to handle request: Unsupported url scheme: "ftp" (requests)', "unsupported_site"),
        ("ffmpeg exited with code 8", "unsupported_site"),
        ("This request requires browser impersonation, however you may be", "unsupported_site"),
        ("Unable to download webpage: HTTP Error 503: Service Unavailable", "failed"),
        ("Something nobody has seen before", "failed"),
        ("", "failed"),
    ],
)
def test_classify_message(text, code):
    assert classify(YtDlpDownloadError(f"ERROR: [site] abc: {text}")) == code
    assert classify(ExtractorError(text, expected=True)) == code


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (UnsupportedError("https://media.example/login-required"), "unsupported_site"),
        (GeoRestrictedError("not made available in your country"), "blocked"),
        (UserNotLive(), "live"),
        (DownloadError(ErrorCode.TOO_LARGE), "too_large"),
        (ValueError("Private video"), "failed"),
        (OSError(28, "No space left on device"), "failed"),
    ],
)
def test_classify_type(exc, code):
    assert classify(exc) == code


def test_classify_ignores_words_in_the_video_id():
    inner = ExtractorError("strange", video_id="this-video-is-private", ie="generic")
    outer = YtDlpDownloadError(f"ERROR: {inner}", (type(inner), inner, None))
    assert classify(outer) == ErrorCode.FAILED


def test_classify_finds_the_guard_inside_wrapped_errors():
    refused = NoSupportingHandlers([], [DownloadError(ErrorCode.ADDRESS_NOT_ALLOWED)])
    wrapped = ExtractorError("Unable to download webpage", cause=refused)
    outer = YtDlpDownloadError("ERROR: x", (type(wrapped), wrapped, None))
    assert classify(outer) == ErrorCode.ADDRESS_NOT_ALLOWED


def test_classify_survives_a_loop():
    first, second = ValueError("a"), ValueError("b")
    first.__cause__, second.__cause__ = second, first
    assert classify(first) == ErrorCode.FAILED
