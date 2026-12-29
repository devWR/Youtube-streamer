import shutil
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.settings import Settings, load_settings


def pytest_addoption(parser):
    parser.addoption(
        "--require-media", action="store_true", help="fail when a media test is missing or skipped"
    )


def pytest_collection_modifyitems(config, items):
    media = [item for item in items if item.get_closest_marker("media")]
    if config.getoption("require_media") and not media:
        raise pytest.UsageError("no media tests were collected")
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return
    for item in media:
        item.add_marker(pytest.mark.skip(reason="ffmpeg is not installed"))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item):
    report = yield
    required = item.config.getoption("require_media") and item.get_closest_marker("media")
    if required and report.skipped:
        report.outcome = "failed"
        report.longrepr = "a media test was skipped"
    return report


@dataclass
class Route:
    body: bytes = b""
    content_type: str = "video/mp4"
    status: int = 200
    location: str | None = None
    # Without a length the client only learns the size by downloading.
    send_length: bool = True
    delay: float = 0  # before every byte


@dataclass
class Site:
    base: str
    routes: dict[str, Route] = field(default_factory=dict)
    requests: list[str] = field(default_factory=list)

    def add(self, path: str, *args, **kwargs) -> str:
        self.routes[path] = Route(*args, **kwargs)
        return self.base + path


@pytest.fixture
def site() -> Iterator[Site]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state.requests.append(self.path)
            route = state.routes.get(self.path, Route(status=404))
            self.send_response(route.status)
            self.send_header("Content-Type", route.content_type)
            if route.location:
                self.send_header("Location", route.location)
            if route.send_length:
                self.send_header("Content-Length", str(len(route.body)))
            self.end_headers()
            try:
                if not route.delay:
                    self.wfile.write(route.body)
                    return
                for byte in route.body:
                    time.sleep(route.delay)
                    self.wfile.write(bytes([byte]))
            except OSError:
                pass  # the client stopped early, which the size tests expect

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state = Site(f"http://127.0.0.1:{server.server_port}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def settings(tmp_path) -> Settings:
    return load_settings({"ALLOW_ANONYMOUS": "true", "DATA_DIR": str(tmp_path)})
