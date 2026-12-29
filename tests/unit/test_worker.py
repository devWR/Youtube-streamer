import dataclasses
import json
import logging
import pickle
import queue
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from urllib.parse import quote

import pytest
from yt_dlp.postprocessor import get_postprocessor
from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
from yt_dlp.utils import PostProcessingError

from app import cover, worker
from app.errors import DownloadError, ErrorCode
from app.worker import (
    Details,
    Done,
    Failed,
    Progress,
    ProgressTracker,
    _remove_leftovers,
    run_download,
)
from app.ytdlp import Downloader, build_options

MEDIA = pytest.mark.media


def no_guard():
    pass


def run(url, fmt, settings, guard=no_guard, quality="best"):
    job_dir = settings.data_dir / "job"
    events = queue.Queue()
    run_download(url, fmt, quality, job_dir, settings, events, guard=guard)
    received = []
    while not events.empty():
        received.append(events.get())
    received = [e for e in received if not isinstance(e, Details)]
    assert [type(e) for e in received[:-1]] == [Progress] * (len(received) - 1)
    assert isinstance(received[-1], Done | Failed)
    percents = [e.percent for e in received[:-1] if e.percent is not None]
    assert percents == sorted(percents)
    assert all(0 <= p <= 100 for p in percents)
    return received, job_dir


def files(job_dir):
    return [p.name for p in job_dir.iterdir()] if job_dir.exists() else []


# --- events ---


@pytest.mark.parametrize(
    "event",
    [Progress("downloading", 12.5, "t"), Done(Path("/x/y.mp4")), Failed(ErrorCode.BLOCKED)],
)
def test_events_can_cross_a_process_and_cannot_change(event):
    assert pickle.loads(pickle.dumps(event)) == event
    with pytest.raises(dataclasses.FrozenInstanceError):
        event.percent = 1


# --- ProgressTracker ---


class Clock:
    now = 0.0

    def __call__(self):
        self.now += 1.0
        return self.now


def tracker(settings, *parts, clock=None):
    events = queue.Queue()
    result = ProgressTracker(events, settings.file_cap_bytes, clock or Clock())
    result.start({"title": "t", "requested_formats": list(parts)})
    return result, events


def percents(events):
    return [events.get().percent for _ in range(events.qsize())]


def step(name, done, total=None, status="downloading", **extra):
    return {
        "status": status,
        "filename": name,
        "downloaded_bytes": done,
        "total_bytes": total,
        **extra,
    }


def test_progress_covers_all_parts_by_size(settings):
    track, events = tracker(settings, {"filesize": 900}, {"filesize": 100})
    for event in (step("v", 450, 900), step("v", 900, 900), step("a", 50, 100)):
        track(event)
    assert percents(events) == [None, 45, 90, 95]


def test_progress_shares_equally_when_a_size_is_unknown(settings):
    track, events = tracker(settings, {"filesize": 900}, {})
    for event in (step("v", 900, 900), step("a", 50, 100)):
        track(event)
    assert percents(events) == [None, 50, 75]


def test_progress_never_goes_back(settings):
    track, events = tracker(settings, {})
    track(step("v", 50, 100))
    track(step("v", 60, None, total_bytes_estimate=600))
    track(step("v", 61, None))
    assert percents(events) == [None, 50, 50, 50]


def test_progress_counts_fragments(settings):
    track, events = tracker(settings, {})
    track(step("v", 5, None, fragment_index=1, fragment_count=4, total_bytes_estimate=6))
    assert percents(events) == [None, 25]


def test_progress_is_unknown_without_a_total(settings):
    track, events = tracker(settings, {})
    track(step("v", 5))
    assert percents(events) == [None, None]


def test_progress_is_throttled(settings):
    clock = Clock()
    track, events = tracker(settings, {}, clock=lambda: clock.now)
    for done in range(100):
        clock.now += 0.01
        track(step("v", done, 100))
    assert len(percents(events)) <= 3


def test_converting_is_reported_once_and_not_for_moving_files(settings):
    track, events = tracker(settings, {})
    track({"status": "started", "postprocessor": "MoveFilesAfterDownload"})
    track({"status": "started", "postprocessor": "Merger"})
    track({"status": "finished", "postprocessor": "Merger"})
    track({"status": "started", "postprocessor": "Metadata"})
    states = [events.get().state for _ in range(events.qsize())]
    assert states == ["downloading", "converting"]


def test_cap_counts_all_parts_together(settings):
    small = dataclasses.replace(settings, file_cap_bytes=1000)
    track, _ = tracker(small, {}, {})
    track(step("v", 700, 700, status="finished"))
    track(step("a", 300))
    with pytest.raises(DownloadError) as caught:
        track(step("a", 301))
    assert caught.value.code == ErrorCode.TOO_LARGE


def test_cap_uses_the_announced_size_at_once(settings):
    small = dataclasses.replace(settings, file_cap_bytes=1000)
    track, _ = tracker(small, {})
    with pytest.raises(DownloadError):
        track(step("v", 1, 1001))


# --- run_download without ffmpeg ---


def test_direct_file(site, settings):
    url = site.add("/clip.mp4", b"x" * 5000)
    events, job_dir = run(url, "mp4", settings)
    assert events[0] == Progress("downloading", None, None)
    assert Progress("downloading", None, "clip") in events
    assert events[-1] == Done(job_dir / "clip.mp4")
    assert files(job_dir) == ["clip.mp4"]


def test_real_extension_is_kept(site, settings):
    url = site.add("/clip.webm", b"x" * 5000, "video/webm")
    events, job_dir = run(url, "mp4", settings)
    assert events[-1] == Done(job_dir / "clip.webm")


@pytest.mark.parametrize(
    "ext", ["svg", "xml", "mhtml", "swf", "json", "jpg", "gif", "vtt", "m3u", "SVG", "mp4.svg"]
)
def test_file_that_is_not_media_is_refused(ext, site, settings):
    """The site chooses the extension, and a browser may run a file such as .svg."""
    url = site.add(f"/clip.{ext}", b"x" * 5000, "video/mp4")
    events, job_dir = run(url, "mp4", settings)
    assert events[-1] == Failed(ErrorCode.UNSUPPORTED_SITE)
    assert files(job_dir) == []


@pytest.mark.parametrize(
    "ext",
    # What the format rules can deliver: merged files, single streams and direct links.
    ["mp4", "MP4", "m4v", "mkv", "webm", "mov", "flv", "f4v", "avi", "wmv", "3gp", "ts", "mpg"]
    + ["mpeg", "ogv", "ismv", "isma", "m4a", "mp3", "mpga", "aac", "opus", "ogg", "wav", "flac"],
)
def test_media_files_are_kept(ext, site, settings):
    events, job_dir = run(site.add(f"/clip.{ext}", b"x" * 5000), "mp4", settings)
    assert events[-1] == Done(job_dir / f"clip.{ext}")


def test_direct_link_without_a_known_type(site, settings):
    url = site.add("/clip.bin", b"x" * 5000, "application/octet-stream")
    events, job_dir = run(url, "mp4", settings)
    assert events[-1] == Done(job_dir / "clip.unknown_video")


def with_title(monkeypatch, title):
    find = worker._find_video
    monkeypatch.setattr(worker, "_find_video", lambda *args: {**find(*args), "title": title})


@pytest.mark.parametrize("kind", ["mp4", pytest.param("mp3", marks=MEDIA)])
def test_title_with_half_an_emoji(kind, site, settings, request):
    """The title comes from a real page, because yt-dlp itself fails on such a title."""
    media = request.getfixturevalue("clip") if kind == "mp3" else b"x" * 5000
    data = json.dumps(
        {
            "@context": "https://schema.org",
            "@type": "VideoObject",
            "name": "clip \ud83d end",
            "description": "text \ud83d",
            "contentUrl": site.add("/clip.mp4", media),
        }
    )
    body = f'<html><script type="application/ld+json">{data}</script></html>'
    events, job_dir = run(site.add("/page", body.encode(), "text/html"), kind, settings)
    assert Progress("downloading", None, "clip ? end") in events
    path = events[-1].path
    assert path.parent == job_dir
    assert path.name.startswith("clip ")
    assert path.name.endswith(f" end.{kind}")
    if kind == "mp3":
        assert probe(path)["format"]["tags"]["title"] == "clip ? end"


def test_long_title_is_cut_for_display_only(site, settings, monkeypatch):
    with_title(monkeypatch, "x" * 5000)
    events, _ = run(site.add("/clip.mp4", b"x" * 5000), "mp4", settings)
    assert {e.title for e in events[:-1]} == {None, "x" * 300}
    assert events[-1].path.name == "x" * 180 + ".mp4"


def test_long_emoji_title(site, settings):
    url = site.add("/" + quote("\U0001f3ac" * 200) + ".mp4", b"x" * 5000)
    events, job_dir = run(url, "mp4", settings)
    path = events[-1].path
    assert path.parent == job_dir
    assert path.is_file()
    assert path.name.startswith("\U0001f3ac")
    assert len(path.name.encode()) <= 200


def test_unknown_size_over_the_cap_stops(site, settings):
    small = dataclasses.replace(settings, file_cap_bytes=100_000)
    url = site.add("/clip.mp4", b"x" * 5_000_000, send_length=False)
    events, job_dir = run(url, "mp4", small)
    assert events[-1] == Failed(ErrorCode.TOO_LARGE)
    assert files(job_dir) == []


def test_fragments_over_the_cap_stop(site, settings):
    small = dataclasses.replace(settings, file_cap_bytes=100_000)
    parts = [site.add(f"/{n}.ts", b"x" * 60_000, "video/mp2t") for n in range(5)]
    url = site.add("/v.m3u8", playlist(*parts), "application/x-mpegurl")
    events, _ = run(url, "mp4", small)
    assert events[-1] == Failed(ErrorCode.TOO_LARGE)
    assert "/4.ts" not in site.requests


def playlist(*segments, head=""):
    lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:1", *([head] if head else [])]
    for segment in segments:
        lines += ["#EXTINF:1,", segment]
    return "\n".join([*lines, "#EXT-X-ENDLIST", ""]).encode()


def test_missing_fragment_fails_the_job(site, settings):
    good = site.add("/0.ts", b"x" * 1000, "video/mp2t")
    url = site.add("/v.m3u8", playlist(good, site.base + "/gone.ts", good), "application/x-mpegurl")
    events, job_dir = run(url, "mp4", settings)
    assert isinstance(events[-1], Failed)
    assert files(job_dir) == []


@pytest.mark.parametrize(
    ("status", "code"),
    [(404, "unavailable"), (403, "blocked"), (429, "blocked"), (401, "private_or_login")],
)
def test_http_errors(status, code, site, settings):
    events, _ = run(site.add("/v.mp4", status=status), "mp4", settings)
    assert events[-1] == Failed(ErrorCode(code))


def test_page_without_a_video(site, settings):
    url = site.add("/page", b"<html><title>Private video</title></html>", "text/html")
    events, _ = run(url, "mp4", settings)
    assert events[-1] == Failed(ErrorCode.UNSUPPORTED_SITE)


def rss(site, count):
    items = "".join(
        f"<item><title>i{n}</title><link>{site.base}/{n}.mp4</link></item>" for n in range(count)
    )
    body = f'<?xml version="1.0"?><rss><channel><title>f</title>{items}</channel></rss>'
    return site.add("/feed", body.encode(), "text/xml")


def test_long_playlist_is_refused_without_reading_its_entries(site, settings):
    events, _ = run(rss(site, 50), "mp4", settings)
    assert events[-1] == Failed(ErrorCode.PLAYLIST)
    assert set(site.requests) == {"/feed"}


def test_playlist_with_one_entry_is_downloaded(site, settings):
    site.add("/0.mp4", b"x" * 5000)
    events, _ = run(rss(site, 1), "mp4", settings)
    assert isinstance(events[-1], Done)


def nested_feeds(site, levels):
    """Feeds that each hold one link to the next feed, with a video at the end."""
    target = site.add("/clip.mp4", b"x" * 100)
    for level in range(levels):
        body = (
            '<?xml version="1.0"?><rss><channel><title>f</title>'
            f"<item><title>i</title><link>{target}</link></item></channel></rss>"
        )
        target = site.add(f"/feed{level}", body.encode(), "text/xml")
    return target


def test_three_nested_playlists_are_followed(site, settings):
    events, _ = run(nested_feeds(site, 3), "mp4", settings)
    assert isinstance(events[-1], Done)


def test_four_nested_playlists_are_refused(site, settings):
    events, _ = run(nested_feeds(site, 4), "mp4", settings)
    assert events[-1] == Failed(ErrorCode.PLAYLIST)


BAD_COVERS = [
    "foo://media.example/a.jpg",
    "rtmp://media.example/a.jpg",
    "http://[bad/a.jpg",
    "http://127.0.0.1:99999/a.jpg",
    "http://bad host/a.jpg",
]


@pytest.mark.parametrize("cover", BAD_COVERS)
def test_bad_cover_url_does_not_stop_the_download(cover, site, settings, tmp_path):
    """The conversion is left out, so this also runs where ffmpeg is missing."""
    url = page(site, site.add("/clip.mp4", b"x" * 100), cover)
    options = build_options("mp3", "best", tmp_path, settings, lambda event: None)
    options["postprocessors"] = []
    with Downloader(options) as ydl:
        ydl.extract_info(url)
    assert files(tmp_path) == ["My song (1).mp4"]


def details(url, settings, fmt="mp4"):
    events = queue.Queue()
    run_download(url, fmt, "best", settings.data_dir / "job", settings, events, guard=no_guard)
    received = [events.get() for _ in range(events.qsize())]
    assert isinstance(received[-1], Done)
    return [e for e in received if isinstance(e, Details)]


@pytest.mark.parametrize("image", [None, *BAD_COVERS, "file:///etc/hosts", "data:image/png,x"])
def test_no_usable_image_does_not_stop_the_download(image, site, settings):
    media = site.add("/clip.mp4", b"x" * 100)
    assert details(page(site, media, image), settings) == [Details(None)]


def test_large_image_is_not_downloaded_completely(site, settings, monkeypatch):
    monkeypatch.setattr(cover, "convert", lambda data: pytest.fail("converted"))
    monkeypatch.setattr(cover, "_MAX_BYTES", 1000)
    image = site.add("/cover.jpg", b"x" * 1001, "image/jpeg")
    media = site.add("/clip.mp4", b"x" * 100)
    assert details(page(site, media, image), settings) == [Details(None)]


def test_slow_image_is_given_up(site, settings, monkeypatch):
    """A server that sends one byte from time to time never runs into a network timeout."""
    monkeypatch.setattr(cover, "_MAX_SECONDS", 0.3)
    media = site.add("/clip.mp4", b"x" * 100)
    image = site.add("/cover.jpg", b"x" * 1000, "image/jpeg", delay=0.05)
    started = time.monotonic()
    assert details(page(site, media, image), settings) == [Details(None)]
    assert time.monotonic() - started < 10
    assert "/cover.jpg" in site.requests


def test_image_order():
    def thumb(name, width=None):
        return {"url": name, "width": width}

    known = [thumb("a", 168), thumb("b", 336), thumb("c", 480), thumb("d", 1280)]
    assert cover._candidates([thumb("x"), *known, thumb("y")]) == ["b", "c", "d"]
    assert cover._candidates([thumb("a", 168), thumb("x"), thumb("y")]) == ["y", "x", "a"]
    assert cover._candidates([]) == []


@pytest.mark.parametrize(
    ("value", "expected"),
    [(634.6, 635), (0, None), (-5, None), (None, None), (float("nan"), None), (1e300, None)],
)
def test_length(value, expected):
    assert worker._duration({"duration": value}) == expected


def test_cleanup_continues_after_an_error(tmp_path, monkeypatch):
    for name in ("a", "b", "c", "keep"):
        (tmp_path / name).write_text("x")
    tried, unlink = [], Path.unlink

    def flaky(self, missing_ok=False):
        tried.append(self.name)
        if len(tried) == 1:
            raise PermissionError
        unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky)
    _remove_leftovers(tmp_path, tmp_path / "keep")
    assert sorted(tried) == ["a", "b", "c"]
    assert sorted(files(tmp_path)) == sorted([tried[0], "keep"])


def test_cleanup_that_cannot_list_the_folder_keeps_the_result(site, settings, monkeypatch):
    def refuse(self):
        raise PermissionError

    monkeypatch.setattr(Path, "iterdir", refuse)
    events = queue.Queue()
    url, job_dir = site.add("/v.mp4", b"x"), settings.data_dir / "job"
    run_download(url, "mp4", "best", job_dir, settings, events, no_guard)
    assert isinstance([events.get() for _ in range(events.qsize())][-1], Done)


def test_live_stream_is_refused(site, settings):
    live = playlist(site.base + "/0.ts").replace(b"#EXT-X-ENDLIST", b"")
    url = site.add("/v.m3u8", live, "application/x-mpegurl")
    events, _ = run(url, "mp4", settings)
    assert events[-1] == Failed(ErrorCode.LIVE)
    assert "/0.ts" not in site.requests


def test_guard_runs_before_any_request(site, settings):
    url = site.add("/clip.mp4", b"x")
    seen = []
    run(url, "mp4", settings, guard=lambda: seen.append(list(site.requests)))
    assert seen == [[]]


def test_failing_guard_stops_the_job(site, settings):
    def broken():
        raise RuntimeError("no guard")

    events, _ = run(site.add("/clip.mp4", b"x"), "mp4", settings, guard=broken)
    assert events[-1] == Failed(ErrorCode.FAILED)
    assert site.requests == []


def test_proxy_environment_is_not_used(site, settings, monkeypatch):
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    events, _ = run(site.add("/clip.mp4", b"x" * 100), "mp4", settings)
    assert isinstance(events[-1], Done)


def test_logs_and_output_hold_no_url_or_title(site, settings, caplog, capfd):
    caplog.set_level(logging.DEBUG, logger="app")
    run(site.add("/secret-title.mp4", status=404), "mp4", settings)
    assert "unavailable" in caplog.text
    printed = capfd.readouterr()
    for text in (caplog.text, printed.out, printed.err):
        assert "secret-title" not in text
        assert "127.0.0.1" not in text


# The real guard cannot be removed once installed, so it runs in its own process.
# There 127.0.0.1 is allowed, because the test server has to be reachable before the redirect.
GUARDED = """
import json, queue, sys
from pathlib import Path
from app import urls
from app.settings import load_settings
from app.worker import run_download

original = urls.is_allowed_address
urls.is_allowed_address = lambda ip: ip == "127.0.0.1" or original(ip)
urls.install_resolver_guard()
# Added after the guard, so it only sees connections that the guard let through.
hosts = set()
sys.addaudithook(lambda e, a: e == "socket.connect" and hosts.add(a[1][0]))
events = queue.Queue()
settings = load_settings({"ALLOW_ANONYMOUS": "true"})
run_download(sys.argv[1], sys.argv[3], "best", Path(sys.argv[2]), settings, events)
last = [events.get() for _ in range(events.qsize())][-1]
assert hosts == {"127.0.0.1"}, hosts
print(json.dumps([type(last).__name__, str(getattr(last, "code", ""))]))
"""


def run_guarded(url, tmp_path, fmt="mp4"):
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(GUARDED), url, str(tmp_path / "job"), fmt],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=Path(__file__).parents[2],
        check=True,
    )
    return json.loads(result.stdout)


@pytest.mark.parametrize(
    "target", ["http://169.254.169.254/v.mp4", "http://10.0.0.1/v.mp4", "http://[::1]/v.mp4"]
)
def test_redirect_to_a_refused_address(target, site, tmp_path):
    url = site.add("/go", status=302, location=target)
    assert run_guarded(url, tmp_path) == ["Failed", "address_not_allowed"]
    assert set(site.requests) == {"/go"}


def test_fragment_on_a_refused_address(site, tmp_path):
    url = site.add("/v.m3u8", playlist("http://10.0.0.1/0.ts"), "application/x-mpegurl")
    assert run_guarded(url, tmp_path) == ["Failed", "address_not_allowed"]


def test_allowed_address_passes_the_real_guard(site, tmp_path):
    url = site.add("/clip.mp4", b"x" * 100)
    assert run_guarded(url, tmp_path) == ["Done", ""]


# --- media tests ---


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *map(str, args)], check=True)


def probe(path):
    command = ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path]
    return json.loads(subprocess.run(command, check=True, capture_output=True).stdout)


def codecs(path):
    return sorted(stream["codec_name"] for stream in probe(path)["streams"])


VIDEO = ["-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=10"]
AUDIO = ["-f", "lavfi", "-i", "sine=duration=2"]
H264 = ["-c:v", "libx264", "-pix_fmt", "yuv420p"]


@pytest.fixture
def clip(tmp_path):
    path = tmp_path / "source.mp4"
    ffmpeg(*VIDEO, *AUDIO, *H264, "-c:a", "aac", path)
    return path.read_bytes()


@pytest.fixture
def silent_clip(tmp_path):
    path = tmp_path / "silent.mp4"
    ffmpeg(*VIDEO, *H264, path)
    return path.read_bytes()


@pytest.fixture
def sound(tmp_path):
    path = tmp_path / "sound.m4a"
    ffmpeg(*AUDIO, "-c:a", "aac", path)
    return path.read_bytes()


@MEDIA
def test_mp4_is_valid(site, settings, clip):
    events, job_dir = run(site.add("/clip.mp4", clip), "mp4", settings)
    assert codecs(events[-1].path) == ["aac", "h264"]
    assert files(job_dir) == ["clip.mp4"]


def page(site, media, image=None):
    """A page with cover art. yt-dlp adds "(1)" to the title, because pages can hold more videos."""
    art = f'<meta property="og:image" content="{image}">' if image else ""
    body = f'<html><head><title>My song</title>{art}</head><video src="{media}"></video></html>'
    return site.add("/page", body.encode(), "text/html")


@MEDIA
def test_mp3_has_bitrate_title_and_cover(site, settings, clip, tmp_path):
    cover = tmp_path / "cover.jpg"
    ffmpeg("-f", "lavfi", "-i", "color=red:size=64x64", "-frames:v", 1, cover)
    image = site.add("/cover.jpg", cover.read_bytes(), "image/jpeg")
    url = page(site, site.add("/clip.mp4", clip), image)
    events, job_dir = run(url, "mp3", settings)
    result = probe(events[-1].path)
    audio, art = result["streams"]
    assert audio["codec_name"] == "mp3"
    assert audio["bit_rate"] == "192000"
    assert art["disposition"]["attached_pic"] == 1
    assert result["format"]["tags"]["title"] == "My song (1)"
    assert "converting" in [e.state for e in events[:-1]]
    assert files(job_dir) == ["My song (1).mp3"]


@MEDIA
@pytest.mark.parametrize("art", [None, "missing", "broken", "page"])
def test_mp3_without_usable_cover(art, site, settings, clip):
    image = None if art is None else site.base + "/cover.jpg"
    if art == "broken":
        site.add("/cover.jpg", b"\xff\xd8\xff\xe0 not an image", "image/jpeg")
    if art == "page":
        site.add("/cover.jpg", b"<html>gone</html>", "text/html")
    events, job_dir = run(page(site, site.add("/clip.mp4", clip), image), "mp3", settings)
    assert codecs(events[-1].path) == ["mp3"]
    assert files(job_dir) == ["My song (1).mp3"]


@MEDIA
@pytest.mark.parametrize("cover", BAD_COVERS)
def test_mp3_with_a_bad_cover_url(cover, site, settings, clip):
    events, job_dir = run(page(site, site.add("/clip.mp4", clip), cover), "mp3", settings)
    assert codecs(events[-1].path) == ["mp3"]
    assert files(job_dir) == ["My song (1).mp3"]


@MEDIA
@pytest.mark.parametrize("redirect", [False, True])
def test_mp3_with_a_cover_on_a_refused_address(redirect, site, clip, tmp_path):
    cover = "http://10.0.0.1/a.jpg"
    if redirect:
        cover = site.add("/a.jpg", status=302, location=cover)
    url = page(site, site.add("/clip.mp4", clip), cover)
    assert run_guarded(url, tmp_path, "mp3") == ["Done", ""]
    assert ("/a.jpg" in site.requests) is redirect
    assert codecs(tmp_path / "job" / "My song (1).mp3") == ["mp3"]


@MEDIA
def test_silent_clip(site, settings, silent_clip):
    url = site.add("/clip.mp4", silent_clip)
    events, _ = run(url, "mp4", settings)
    assert codecs(events[-1].path) == ["h264"]
    events, job_dir = run(url, "mp3", settings)
    assert events[-1] == Failed(ErrorCode.NO_AUDIO)
    assert files(job_dir) == []


@MEDIA
def test_broken_file_is_not_called_silent(site, settings):
    events, _ = run(site.add("/clip.mp4", b"x" * 5000), "mp3", settings)
    assert events[-1] == Failed(ErrorCode.FAILED)


@MEDIA
@pytest.mark.parametrize("kind", ["jpg", "png", "webp", "gif"])
@pytest.mark.parametrize("fmt", ["mp4", "mp3"])
def test_image_becomes_a_small_jpeg(kind, fmt, site, settings, clip, tmp_path):
    source = tmp_path / f"cover.{kind}"
    ffmpeg("-f", "lavfi", "-i", "color=red:size=1280x720", "-frames:v", 1, source)
    # The type that the site tells does not matter.
    image = site.add("/cover", source.read_bytes(), "text/html")
    first, second = details(page(site, site.add("/clip.mp4", clip), image), settings, fmt)
    assert first.image is None
    result = tmp_path / "result.jpg"
    result.write_bytes(second.image)
    (stream,) = probe(result)["streams"]
    assert (stream["codec_name"], stream["width"], stream["height"]) == ("mjpeg", 320, 180)


@MEDIA
@pytest.mark.parametrize("size", ["4000x20", "20x4000", "64x64"])
def test_odd_image_shapes_stay_inside_the_box(size, tmp_path):
    source, result = tmp_path / "cover.png", tmp_path / "result.jpg"
    ffmpeg("-f", "lavfi", "-i", f"color=red:size={size}", "-frames:v", 1, source)
    result.write_bytes(cover.convert(source.read_bytes()))
    (stream,) = probe(result)["streams"]
    assert 0 < stream["width"] <= 320
    assert 0 < stream["height"] <= 320


@MEDIA
def test_what_is_not_a_plain_image_is_refused(site, clip, tmp_path):
    huge = tmp_path / "huge.png"
    ffmpeg("-f", "lavfi", "-i", "color=red:size=9000x9000", "-frames:v", 1, huge)
    svg = f'<svg xmlns="http://www.w3.org/2000/svg"><image href="{site.base}/x"/></svg>'
    inputs = [clip, huge.read_bytes(), svg.encode(), concat(site.base + "/x"), b"", b"x" * 5000]
    inputs.append(playlist(site.base + "/x"))
    assert [cover.convert(data) for data in inputs] == [None] * len(inputs)
    assert site.requests == []


@MEDIA
def test_image_on_a_refused_address(site, clip, tmp_path):
    redirect = site.add("/a.jpg", status=302, location="http://10.0.0.1/a.jpg")
    assert run_guarded(page(site, site.add("/clip.mp4", clip), redirect), tmp_path) == ["Done", ""]
    assert "/a.jpg" in site.requests


def manifest(site, videos, audio_url):
    """The videos are given as {(width, height): address}."""
    representations = "".join(
        f'''<Representation id="{width}x{height}" codecs="avc1.640028" width="{width}"
            height="{height}" bandwidth="{width * height}"><BaseURL>{url}</BaseURL>
          </Representation>'''
        for (width, height), url in videos.items()
    )
    return site.add(
        "/v.mpd",
        f"""<?xml version="1.0"?>
        <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"
             mediaPresentationDuration="PT2S"><Period>
          <AdaptationSet mimeType="video/mp4">{representations}</AdaptationSet>
          <AdaptationSet mimeType="audio/mp4"><Representation id="a" codecs="mp4a.40.2"
            bandwidth="1000"><BaseURL>{audio_url}</BaseURL></Representation></AdaptationSet>
        </Period></MPD>""".encode(),
        "application/dash+xml",
    )


@MEDIA
def test_portrait_video_is_not_reduced(site, settings, sound, tmp_path):
    videos = {}
    for width, height in [(360, 640), (608, 1080), (1080, 1920)]:
        path = tmp_path / f"{width}.mp4"
        source = f"testsrc=duration=2:size={width}x{height}:rate=10"
        ffmpeg("-f", "lavfi", "-i", source, *H264, path)
        videos[width, height] = site.add(f"/{width}.mp4", path.read_bytes())
    videos[1440, 2560] = site.base + "/too-large.mp4"

    url = manifest(site, videos, site.add("/a.m4a", sound))
    events, _ = run(url, "mp4", settings, quality="1080")
    assert events[-1].resolution == "1080×1920"
    streams = {s["codec_type"]: s for s in probe(events[-1].path)["streams"]}
    assert (streams["video"]["width"], streams["video"]["height"]) == (1080, 1920)
    assert streams["audio"]["codec_name"] == "aac"
    assert "/too-large.mp4" not in site.requests


@MEDIA
def test_separate_parts_are_merged(site, settings, silent_clip, sound):
    url = manifest(site, {(320, 240): site.add("/v.mp4", silent_clip)}, site.add("/a.m4a", sound))
    events, job_dir = run(url, "mp4", settings)
    assert events[-1] == Done(job_dir / "v.mp4", "320×240")
    assert codecs(events[-1].path) == ["aac", "h264"]
    assert files(job_dir) == ["v.mp4"]


@MEDIA
def test_cap_covers_separate_parts(site, settings, silent_clip, sound):
    cap = len(silent_clip) + len(sound) - 1
    url = manifest(site, {(320, 240): site.add("/v.mp4", silent_clip)}, site.add("/a.m4a", sound))
    events, _ = run(url, "mp4", dataclasses.replace(settings, file_cap_bytes=cap))
    assert events[-1] == Failed(ErrorCode.TOO_LARGE)
    assert "/a.m4a" in site.requests


@MEDIA
def test_hls_is_downloaded_natively(site, settings, clip, tmp_path):
    (tmp_path / "in.mp4").write_bytes(clip)
    ffmpeg("-i", tmp_path / "in.mp4", "-c", "copy", tmp_path / "0.ts")
    part = site.add("/0.ts", (tmp_path / "0.ts").read_bytes(), "video/mp2t")
    url = site.add("/v.m3u8", playlist(part), "application/x-mpegurl")
    events, _ = run(url, "mp4", settings)
    assert codecs(events[-1].path) == ["aac", "h264"]
    # A second reader of the playlist or the segment would be ffmpeg.
    assert site.requests.count("/0.ts") == 1


@MEDIA
def test_hls_that_ytdlp_would_hand_to_ffmpeg(site, settings):
    part = site.add("/0.ts", b"x" * 1000, "video/mp2t")
    key = f'#EXT-X-KEY:METHOD=SAMPLE-AES,URI="{site.base}/key"'
    url = site.add("/v.m3u8", playlist(part, head=key), "application/x-mpegurl")
    events, _ = run(url, "mp4", settings)
    assert events[-1] == Failed(ErrorCode.UNSUPPORTED_SITE)
    # yt-dlp reads the playlist itself, so only ffmpeg would ask for these.
    assert not {"/0.ts", "/key"} & set(site.requests)


@MEDIA
@pytest.mark.parametrize("kind", ["hls", "concat"])
def test_disguised_playlist_reaches_no_other_url(kind, site, settings):
    target = site.add("/target.ts", b"x" * 1000, "video/mp2t")
    body = playlist(target) if kind == "hls" else concat(target)
    events, _ = run(site.add("/clip.mp4", body), "mp3", settings)
    assert events[-1] == Failed(ErrorCode.FAILED)
    assert "/target.ts" not in site.requests


def concat(target):
    return f"ffconcat version 1.0\nfile {target}\n".encode()


@MEDIA
@pytest.mark.parametrize(
    "step", ["FFmpegMerger", "FFmpegExtractAudio", "FFmpegMetadata", "EmbedThumbnail"]
)
def test_ffmpeg_steps_do_not_follow_a_disguised_playlist(step, settings, clip, tmp_path):
    (tmp_path / "other.mp4").write_bytes(clip)
    disguised = tmp_path / "clip.mp4"
    # A plain ffmpeg does follow this one, so the test fails if the limits are not applied.
    disguised.write_bytes(concat("other.mp4"))
    ffmpeg("-i", disguised, "-c", "copy", tmp_path / "proof.mp4")

    with Downloader(build_options("mp3", "best", tmp_path, settings, lambda event: None)) as ydl:
        processor = get_postprocessor(step)(ydl)
        with pytest.raises(PostProcessingError):
            FFmpegPostProcessor.run_ffmpeg(
                processor, str(disguised), str(tmp_path / "out.mp4"), ["-c", "copy"]
            )
