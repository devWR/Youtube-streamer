"""Stand-ins for run_download. A separate module, because the child process imports them by name.

They leave their process IDs in the data folder, so tests can check that nothing keeps running.
"""

import logging
import os
import subprocess
import sys
import time
from pathlib import Path

from app.errors import ErrorCode
from app.worker import Details, Done, Failed, Progress, run_download

SECRET = "secret-title"
IMAGE = b"\xff\xd8 image"


def _started(settings, name="worker", pid=None):
    path = settings.data_dir / f"{name}.pid"
    path.with_suffix(".tmp").write_text(str(pid or os.getpid()))
    path.with_suffix(".tmp").rename(path)


def _wait_for(path: Path):
    while not path.exists():
        time.sleep(0.005)


def _finish(job_dir, events, size=5):
    path = job_dir / f"{SECRET}.mp4"
    with path.open("wb") as file:
        file.truncate(size)
    events.put(Done(path, "1920×1080"))


def step_by_step(url, fmt, quality, job_dir, settings, events):
    _wait_for(settings.data_dir / "download")
    events.put(Progress("downloading", 12.5, SECRET))
    _wait_for(settings.data_dir / "convert")
    events.put(Progress("converting", None, SECRET))
    _wait_for(settings.data_dir / "finish")
    _finish(job_dir, events)


def finish(url, fmt, quality, job_dir, settings, events):
    _started(settings)
    events.put(Progress("downloading", 50, SECRET))
    _finish(job_dir, events)


def finish_with_image(url, fmt, quality, job_dir, settings, events):
    events.put(Details(635))
    events.put(Details(635, IMAGE))
    _finish(job_dir, events)


def finish_large(url, fmt, quality, job_dir, settings, events):
    _finish(job_dir, events, 100_000_000)


def finish_then_hang(url, fmt, quality, job_dir, settings, events):
    _started(settings)
    _finish(job_dir, events)
    time.sleep(600)


def finish_too_big(url, fmt, quality, job_dir, settings, events):
    _finish(job_dir, events, settings.job_folder_cap_bytes + 1)


def refuse(url, fmt, quality, job_dir, settings, events):
    (job_dir / "part").write_bytes(b"x")
    events.put(Failed(ErrorCode.BLOCKED))


def sleep(url, fmt, quality, job_dir, settings, events):
    _started(settings)
    time.sleep(600)


def write_silently(url, fmt, quality, job_dir, settings, events):
    _started(settings)
    size = 0
    while True:
        size += 1000
        with (job_dir / "part").open("wb") as file:
            file.truncate(size)
        time.sleep(0.005)


def flood(url, fmt, quality, job_dir, settings, events):
    _started(settings)
    while True:
        events.put(Progress("downloading", 1, "x" * 10_000))


def crash(url, fmt, quality, job_dir, settings, events):
    _started(settings)
    (job_dir / "part").write_bytes(b"x")
    os._exit(3)


def crash_while_sending(url, fmt, quality, job_dir, settings, events):
    _started(settings)
    # The header announces 1000 bytes that never come.
    os.write(events.connection.fileno(), b"\x00\x00\x03\xe8abc")
    os._exit(3)


def send_garbage(url, fmt, quality, job_dir, settings, events):
    _started(settings)
    events.connection.send_bytes(b"not a pickle")
    time.sleep(600)


def done_missing(url, fmt, quality, job_dir, settings, events):
    events.put(Done(job_dir / "missing.mp4"))


def done_outside(url, fmt, quality, job_dir, settings, events):
    path = settings.data_dir / "outside.mp4"
    path.write_bytes(b"x")
    events.put(Done(path))


def done_dot_dot(url, fmt, quality, job_dir, settings, events):
    (settings.data_dir / "outside.mp4").write_bytes(b"x")
    events.put(Done(job_dir / ".." / ".." / "outside.mp4"))


def done_link(url, fmt, quality, job_dir, settings, events):
    (settings.data_dir / "outside.mp4").write_bytes(b"x")
    (job_dir / "link.mp4").symlink_to(settings.data_dir / "outside.mp4")
    events.put(Done(job_dir / "link.mp4"))


def done_folder(url, fmt, quality, job_dir, settings, events):
    events.put(Done(job_dir))


def _start_helper(settings):
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    _started(settings, "helper", helper.pid)


def helper_then_sleep(url, fmt, quality, job_dir, settings, events):
    _start_helper(settings)
    sleep(url, fmt, quality, job_dir, settings, events)


def helper_then_crash(url, fmt, quality, job_dir, settings, events):
    _start_helper(settings)
    crash(url, fmt, quality, job_dir, settings, events)


def helper_then_finish(url, fmt, quality, job_dir, settings, events):
    _start_helper(settings)
    finish(url, fmt, quality, job_dir, settings, events)


def noisy(url, fmt, quality, job_dir, settings, events):
    logging.getLogger("app.worker").error("download failed: code=%s type=%s", "failed", "KeyError")
    logging.getLogger("yt_dlp").error("other logger %s", url)
    print("printed", url, flush=True)
    print("printed", url, file=sys.stderr, flush=True)
    subprocess.run(["sh", "-c", 'echo "$0"; echo "$0" >&2', url], check=True)
    raise RuntimeError(url)


def odd_title(url, fmt, quality, job_dir, settings, events):
    """Sites can send half of an emoji, which UTF-8 cannot carry."""
    events.put(Progress("downloading", 50, "clip \ud83d"))
    time.sleep(600)


def _no_guard():
    pass


def download_from(base, url, fmt, quality, job_dir, settings, events):
    """The real worker, but http://clip.example is a test server on this machine."""
    url = url.replace("http://clip.example", base)
    run_download(url, fmt, quality, job_dir, settings, events, guard=_no_guard)
