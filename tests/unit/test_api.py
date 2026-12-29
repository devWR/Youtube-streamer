import asyncio
import base64
import dataclasses
import functools
import hashlib
import json
import multiprocessing
import subprocess
import time
from html.parser import HTMLParser

import httpx2
import pytest
from fastapi.testclient import TestClient

from app.errors import MESSAGES
from app.jobs import JobManager
from app.main import create_app
from app.storage import LocalFileStore
from tests.unit import fake_workers as workers

URL = "https://example.com/secret-url"
BODY = {"url": URL, "format": "mp4"}
OWNER = "0a1b2c3d-aaaa-bbbb-cccc-000000000000"
LOGIN = "X-MS-CLIENT-PRINCIPAL-ID"
LOCAL = "http://localhost:8000"


@pytest.fixture
def make(settings):
    clients = []

    def build(target=workers.sleep, **changes):
        changed = dataclasses.replace(settings, **changes)
        store = LocalFileStore(changed.data_dir)
        manager = JobManager(changed, store, target, poll_interval=0.02)
        client = TestClient(create_app(changed, manager), base_url=LOCAL)
        client.manager = manager
        client.__enter__()
        clients.append(client)
        return client

    yield build
    for client in clients:
        client.__exit__(None, None, None)
    assert multiprocessing.active_children() == []


def finished(client, job_id, headers=None):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        job = client.get(f"/jobs/{job_id}", headers=headers).json()
        if job["state"] in ("ready", "failed"):
            return job
        time.sleep(0.02)
    raise AssertionError("the job did not finish in time")


def ready_job(client):
    return finished(client, client.post("/jobs", json=BODY).json()["id"])


def assert_error(response, status, code):
    assert response.status_code == status
    assert response.headers["content-type"] == "application/json"
    body = response.json()
    assert set(body) == {"code", "message"}
    assert body["code"] == code
    assert body["message"]


# --- jobs ---


def test_start_returns_the_queued_job(make):
    response = make().post("/jobs", json=BODY)
    assert response.status_code == 202
    job = response.json()
    assert job == {
        "id": job["id"],
        "state": "queued",
        "percent": None,
        "title": None,
        "file_name": None,
        "resolution": None,
        "size": None,
        "duration": None,
        "has_image": False,
        "error": None,
    }


def test_url_and_format_reach_the_manager(make, monkeypatch):
    client = make()
    calls, start = [], client.manager.start
    monkeypatch.setattr(client.manager, "start", lambda *a: calls.append(a) or start(*a))
    client.post("/jobs", json={"url": " example.com/v ", "format": "mp3"})
    assert calls == [("https://example.com/v", "mp3", "best")]


@pytest.mark.parametrize("quality", ["best", "2160", "1440", "1080", "720", "480", "360"])
def test_quality_reaches_the_manager(quality, make, monkeypatch):
    client = make()
    calls, start = [], client.manager.start
    monkeypatch.setattr(client.manager, "start", lambda *a: calls.append(a) or start(*a))
    assert client.post("/jobs", json=BODY | {"quality": quality}).status_code == 202
    assert calls == [(URL, "mp4", quality)]
    assert f'<option value="{quality}"' in client.get("/").text


def test_running_job(make, settings):
    client = make(workers.step_by_step)
    job_id = client.post("/jobs", json=BODY).json()["id"]
    (settings.data_dir / "download").touch()
    deadline = time.monotonic() + 20
    while (job := client.get(f"/jobs/{job_id}").json())["state"] == "queued":
        assert time.monotonic() < deadline
    assert (job["state"], job["percent"], job["title"]) == ("downloading", 12.5, "secret-title")


def test_ready_job_shows_the_file_name_and_no_server_path(make, settings):
    client = make(workers.finish)
    job = ready_job(client)
    assert (job["state"], job["percent"], job["error"]) == ("ready", 100, None)
    assert job["file_name"] == "secret-title.mp4"
    assert (job["resolution"], job["size"]) == ("1920×1080", 5)
    assert str(settings.data_dir) not in client.get(f"/jobs/{job['id']}").text


def test_failed_job_shows_code_and_message(make):
    job = ready_job(make(workers.refuse))
    assert job["state"] == "failed"
    assert job["error"] == {"code": "blocked", "message": MESSAGES["blocked"]}


def test_title_that_is_not_valid_text(make):
    client = make(workers.odd_title)
    job_id = client.post("/jobs", json=BODY).json()["id"]
    deadline = time.monotonic() + 20
    while (job := client.get(f"/jobs/{job_id}").json())["state"] == "queued":
        assert time.monotonic() < deadline
    assert job["title"] == "clip ?"


def test_second_start_gets_409_with_the_running_id(make):
    client = make()
    first = client.post("/jobs", json=BODY).json()
    response = client.post("/jobs", json=BODY)
    assert response.status_code == 409
    body = response.json()
    assert (body["code"], body["id"]) == ("job_running", first["id"])
    assert set(body) == {"code", "message", "id"}


def test_delete_cancels_the_job(make):
    client = make()
    job_id = client.post("/jobs", json=BODY).json()["id"]
    response = client.delete(f"/jobs/{job_id}")
    assert (response.status_code, response.content) == (204, b"")
    assert_error(client.get(f"/jobs/{job_id}"), 404, "not_found")
    assert_error(client.delete(f"/jobs/{job_id}"), 404, "not_found")


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/jobs/unknown"),
        ("DELETE", "/jobs/unknown"),
        ("GET", "/jobs/unknown/file"),
        ("GET", "/unknown"),
        ("GET", "/docs"),
        ("GET", "/redoc"),
        ("GET", "/openapi.json"),
    ],
)
def test_not_found(method, path, make):
    assert_error(make().request(method, path), 404, "not_found")


def test_wrong_method(make):
    assert_error(make().get("/jobs"), 405, "method_not_allowed")


def test_the_manager_is_shut_down_with_the_app(settings):
    manager = JobManager(settings, LocalFileStore(settings.data_dir), workers.sleep)
    with TestClient(create_app(settings, manager), base_url=LOCAL) as client:
        client.post("/jobs", json=BODY)
    assert multiprocessing.active_children() == []
    with pytest.raises(RuntimeError):
        manager.start(URL, "mp4")


# --- input ---


@pytest.fixture
def strict(make, monkeypatch):
    """A client that fails the test when a request reaches the job manager."""
    client = make()

    def start(*args):
        pytest.fail("the job manager was called")

    monkeypatch.setattr(client.manager, "start", start)
    return client


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("ftp://example.com/secret", "unsupported_site"),
        ("https://user:secret@example.com/", "unsupported_site"),
        ("", "unsupported_site"),
        ("http://127.0.0.1/secret", "address_not_allowed"),
        ("http://168.63.129.16/secret", "address_not_allowed"),
    ],
)
def test_refused_url_never_reaches_the_manager(url, code, strict):
    response = strict.post("/jobs", json={"url": url, "format": "mp4"})
    assert_error(response, 422, code)
    assert response.json()["message"] == MESSAGES[code]
    assert "secret" not in response.text


@pytest.mark.parametrize(
    "body",
    [
        {"url": URL, "format": "secret"},
        {"url": URL, "format": "MP4"},
        {**BODY, "quality": "secret"},
        {**BODY, "quality": "4320"},
        {**BODY, "quality": None},
        {"url": URL},
        {"format": "mp4"},
        {"url": ["secret"], "format": "mp4"},
        {"url": "https://example.com/secret".ljust(4097, "a"), "format": "mp4"},
        ["secret"],
        "secret",
        None,
    ],
)
def test_bad_body_is_refused_without_repeating_it(body, strict):
    response = strict.post("/jobs", json=body)
    assert_error(response, 422, "invalid_request")
    assert "secret" not in response.text


@pytest.mark.parametrize("letter", ["a", "\u3042"])
def test_longest_url_is_accepted(letter, make):
    url = "https://example.com/".ljust(4096, letter)
    body = json.dumps({"url": url, "format": "mp4"}, ensure_ascii=False).encode()
    headers = {"content-type": "application/json"}
    assert make().post("/jobs", content=body, headers=headers).status_code == 202


@pytest.mark.parametrize(
    "content_type",
    [
        None,
        "text/plain",
        "application/x-www-form-urlencoded",
        "multipart/form-data; boundary=x",
        "application/vnd.api+json",
        "text/plain; a=application/json",
    ],
)
def test_other_content_types_are_refused(content_type, strict):
    headers = {"content-type": content_type} if content_type else {}
    response = strict.post("/jobs", content=json.dumps(BODY).encode(), headers=headers)
    assert_error(response, 422, "invalid_request")


def test_form_is_refused(strict):
    assert_error(strict.post("/jobs", data=BODY), 422, "invalid_request")


def test_broken_json_is_refused(strict):
    headers = {"content-type": "application/json"}
    response = strict.post("/jobs", content=b'{"url": "secret', headers=headers)
    assert_error(response, 422, "invalid_request")
    assert "secret" not in response.text


def test_content_type_may_have_parameters(make):
    headers = {"content-type": "Application/JSON; charset=utf-8"}
    response = make().post("/jobs", content=json.dumps(BODY).encode(), headers=headers)
    assert response.status_code == 202


def test_no_cors_headers(make):
    client = make()
    origin = {"origin": "https://other.example"}
    preflight = origin | {"access-control-request-method": "POST"}
    for response in (
        client.get("/", headers=origin),
        client.post("/jobs", json=BODY, headers=origin),
        client.options("/jobs", headers=preflight),
    ):
        assert not [h for h in response.headers if h.startswith("access-control-")]
    assert response.status_code == 405


def test_unexpected_error_is_generic(make, monkeypatch, caplog):
    client = make()

    def broken(job_id):
        raise KeyError("secret")

    monkeypatch.setattr(client.manager, "get", broken)
    response = client.get("/jobs/a")
    assert_error(response, 500, "server_error")
    assert_security_headers(response)
    assert "KeyError" in caplog.text
    assert "secret" not in response.text + caplog.text


# --- image ---


def test_image_and_length(make):
    client = make(workers.finish_with_image)
    job = ready_job(client)
    assert (job["duration"], job["has_image"]) == (635, True)
    response = client.get(f"/jobs/{job['id']}/image")
    assert (response.status_code, response.content) == (200, workers.IMAGE)
    assert response.headers["content-type"] == "image/jpeg"
    assert_security_headers(response)
    client.delete(f"/jobs/{job['id']}")
    assert_error(client.get(f"/jobs/{job['id']}/image"), 404, "not_found")


def test_job_without_an_image(make):
    client = make(workers.finish)
    job = ready_job(client)
    assert (job["duration"], job["has_image"]) == (None, False)
    assert_error(client.get(f"/jobs/{job['id']}/image"), 404, "not_found")


# --- file ---


def test_whole_file(make):
    client = make(workers.finish)
    response = client.get(f"/jobs/{ready_job(client)['id']}/file")
    assert (response.status_code, response.content) == (200, bytes(5))
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == 'attachment; filename="secret-title.mp4"'
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["cache-control"] == "no-store"


def test_part_of_the_file(make):
    client = make(workers.finish)
    job = ready_job(client)
    client.manager.get(job["id"]).path.write_bytes(b"abcde")
    path = f"/jobs/{job['id']}/file"
    response = client.get(path, headers={"range": "bytes=1-2"})
    assert (response.status_code, response.content) == (206, b"bc")
    assert response.headers["content-range"] == "bytes 1-2/5"

    # How a browser continues an interrupted download.
    resume = {"range": "bytes=3-", "if-range": response.headers["etag"]}
    response = client.get(path, headers=resume)
    assert (response.status_code, response.content) == (206, b"de")


def test_impossible_range(make):
    client = make(workers.finish)
    path = f"/jobs/{ready_job(client)['id']}/file"
    response = client.get(path, headers={"range": "bytes=9-"})
    assert_error(response, 416, "invalid_request")
    assert response.headers["content-range"] == "bytes */5"
    assert_error(client.get(path, headers={"range": "secret"}), 400, "invalid_request")


@pytest.mark.parametrize("target", [workers.sleep, workers.refuse])
def test_file_of_a_job_that_is_not_ready(target, make):
    client = make(target)
    job_id = client.post("/jobs", json=BODY).json()["id"]
    if target is workers.refuse:
        finished(client, job_id)
    assert_error(client.get(f"/jobs/{job_id}/file"), 409, "not_ready")


def test_file_that_vanished(make):
    client = make(workers.finish)
    job = ready_job(client)
    client.manager.get(job["id"]).path.unlink()
    assert_error(client.get(f"/jobs/{job['id']}/file"), 404, "not_found")


# --- login ---

ROUTES = [
    ("GET", "/"),
    ("POST", "/jobs"),
    ("GET", "/jobs/a"),
    ("DELETE", "/jobs/a"),
    ("GET", "/jobs/a/file"),
    ("GET", "/unknown"),
    ("GET", "/healthz/"),
    ("POST", "/healthz/../jobs"),
]


@pytest.mark.parametrize(("method", "path"), ROUTES)
@pytest.mark.parametrize(
    "headers",
    [
        [],
        [(LOGIN, "")],
        [(LOGIN, OWNER[:-1])],
        [(LOGIN, OWNER + "0")],
        [(LOGIN, "\u00e9".encode())],
        [(LOGIN, OWNER), (LOGIN, OWNER)],
        [(LOGIN, "other"), (LOGIN, OWNER)],
        [(LOGIN, f"{OWNER}, {OWNER}")],
    ],
)
def test_wrong_login_is_refused_everywhere(headers, method, path, make):
    response = make(allowed_principal_id=OWNER).request(method, path, headers=headers)
    assert_error(response, 403, "forbidden")
    assert_security_headers(response)


@pytest.mark.parametrize("allowed", [OWNER, OWNER.upper()])
@pytest.mark.parametrize("sent", [OWNER, OWNER.upper()])
def test_owner_is_let_in(sent, allowed, make):
    client = make(allowed_principal_id=allowed)
    assert client.get("/", headers={LOGIN: sent}).status_code == 200
    assert client.post("/jobs", json=BODY, headers={LOGIN: sent}).status_code == 202


def test_health_needs_no_login(make):
    response = make(allowed_principal_id=OWNER).get("/healthz")
    assert (response.status_code, response.json()) == (200, {"status": "ok"})


# --- host name ---


async def call(app, headers, method="GET", path="/", chunks=(b"",)):
    """Sends exactly these headers, which a real client would not allow. Counts the body reads."""
    messages = [{"type": "http.request", "body": c, "more_body": True} for c in chunks]
    messages[-1]["more_body"] = False
    sent, reads = [], 0

    async def receive():
        nonlocal reads
        reads += 1
        return messages[reads - 1] if reads <= len(messages) else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": method, "path": path, "raw_path": path.encode()}
    scope |= {"query_string": b"", "headers": headers, "http_version": "1.1", "root_path": ""}
    scope |= {"scheme": "http", "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8000)}
    await app(scope, receive, send)
    body = b"".join(m.get("body", b"") for m in sent[1:])
    return httpx2.Response(sent[0]["status"], headers=sent[0]["headers"], content=body), reads


def hosts(*values):
    return [(b"host", value) for value in values]


FOREIGN_HOSTS = [
    [],
    hosts(b""),
    hosts(b"evil.example"),
    hosts(b"evil.example:8000"),
    hosts(b"localhost.evil.example"),
    hosts(b"evil.localhost"),
    hosts(b"localhost."),
    hosts(b"localhost:"),
    hosts(b"localhost:80x"),
    hosts(b"localhost:8000:8000"),
    hosts(b"localhost, evil.example"),
    hosts(b"evil@localhost"),
    hosts(b" localhost"),
    hosts(b"localhost\n"),
    hosts(b"127.0.0.2"),
    hosts(b"127.1"),
    hosts(b"0.0.0.0:8000"),
    hosts(b"192.168.1.2:8000"),
    hosts(b"::1"),
    hosts(b"[::1"),
    hosts(b"[::2]:8000"),
    hosts("loc\u00e4lhost".encode()),
    hosts("local\u017fost".encode()),
    hosts(b"localhost", b"localhost"),
    hosts(b"localhost", b"evil.example"),
    hosts(b"evil.example", b"localhost"),
    [
        *hosts(b"evil.example"),
        (b"x-forwarded-host", b"localhost"),
        (b"origin", b"http://localhost"),
    ],
]


@pytest.mark.parametrize("headers", FOREIGN_HOSTS)
def test_foreign_host_is_refused_without_a_login(headers, make):
    """Another website can point its own name to this computer (DNS rebinding)."""
    response, reads = asyncio.run(call(make().app, headers))
    assert_error(response, 421, "wrong_host")
    assert_security_headers(response)
    assert "evil" not in response.text
    assert reads == 0


@pytest.mark.parametrize("host", ["localhost", "LocalHost", "127.0.0.1", "[::1]"])
@pytest.mark.parametrize("port", ["", ":80", ":8000", ":65535"])
def test_local_host_is_accepted(host, port, make):
    assert make().get("/", headers={"host": host + port}).status_code == 200


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS", "POST", "PUT", "DELETE", "TRACE"])
@pytest.mark.parametrize("path", ["/", "/jobs", "/jobs/a", "/jobs/a/file", "/unknown", "/healthz/"])
def test_foreign_host_is_refused_on_every_route(method, path, strict):
    headers = {"host": "evil.example"}
    response = strict.request(method, path, headers=headers)
    assert response.status_code == 421
    assert_security_headers(response)


def test_health_answers_on_any_host(make):
    response = make().get("/healthz", headers={"host": "10.0.0.4"})
    assert (response.status_code, response.json()) == (200, {"status": "ok"})


def test_host_does_not_matter_with_a_login(make):
    client = make(allowed_principal_id=OWNER)
    headers = {"host": "app.example", LOGIN: OWNER}
    assert client.get("/", headers=headers).status_code == 200
    assert client.post("/jobs", json=BODY, headers=headers).status_code == 202
    assert_error(client.get("/", headers={"host": "localhost"}), 403, "forbidden")


# --- body size ---

HOST = hosts(b"localhost")
LIMIT = 16 * 1024
BODY_ROUTES = [
    ("POST", "/jobs"),
    ("GET", "/"),
    ("DELETE", "/jobs/a"),
    ("GET", "/healthz"),
    ("PUT", "/unknown"),
]


@pytest.mark.parametrize(("method", "path"), BODY_ROUTES)
@pytest.mark.parametrize("size", [LIMIT + 1, 2_000_000_000, 10**30])
def test_announced_large_body_is_refused_unread(size, method, path, strict):
    headers = [*HOST, (b"content-length", b"%d" % size), (b"content-type", b"text/plain")]
    response, reads = asyncio.run(call(strict.app, headers, method, path))
    assert_error(response, 413, "request_too_large")
    assert_security_headers(response)
    assert reads == 0


@pytest.mark.parametrize(("method", "path"), BODY_ROUTES)
def test_large_body_without_a_length_is_refused_early(method, path, strict):
    headers = [*HOST, (b"transfer-encoding", b"chunked"), (b"content-type", b"application/json")]
    chunks = [b"x" * 1000] * 5000
    response, reads = asyncio.run(call(strict.app, headers, method, path, chunks))
    assert_error(response, 413, "request_too_large")
    assert_security_headers(response)
    assert reads == 17


@pytest.mark.parametrize("length", [b"5", b"-1", b"abc", b""])
def test_body_is_counted_whatever_the_length_says(length, strict):
    headers = [*HOST, (b"content-length", length), (b"content-type", b"application/json")]
    chunks = [b"x" * LIMIT, b"x"]
    response, _ = asyncio.run(call(strict.app, headers, "POST", "/jobs", chunks))
    assert_error(response, 413, "request_too_large")


@pytest.mark.parametrize("announced", [True, False])
def test_body_up_to_the_limit_arrives_whole(announced, make, monkeypatch):
    client = make()
    calls, start = [], client.manager.start
    monkeypatch.setattr(client.manager, "start", lambda *a: calls.append(a) or start(*a))
    url = "https://example.com/".ljust(4096, "a")
    body = json.dumps({"url": url, "format": "mp3"}).encode().ljust(LIMIT)
    chunks = [body[n : n + 1000] for n in range(0, LIMIT, 1000)]
    headers = {"content-type": "application/json"}
    content = body if announced else iter(chunks)
    response = client.post("/jobs", content=content, headers=headers)
    assert response.status_code == 202
    assert ("content-length" in response.request.headers) is announced
    assert calls == [(url, "mp3", "best")]


def test_login_is_checked_before_the_body(make):
    app = make(allowed_principal_id=OWNER).app
    headers = [*HOST, (b"content-length", b"99999")]
    response, reads = asyncio.run(call(app, headers, "POST", "/jobs"))
    assert_error(response, 403, "forbidden")
    assert reads == 0


def test_client_that_leaves_during_the_body_gets_no_answer(strict):
    async def leave():
        return {"type": "http.disconnect"}

    async def send(message):
        pytest.fail("nobody is there")

    scope = {"type": "http", "method": "POST", "path": "/jobs", "headers": HOST}
    asyncio.run(strict.app(scope, leave, send))


# --- page and headers ---


class Page(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.tags, self.texts, self._inside = [], {}, None
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        self._inside = tag

    def handle_data(self, data):
        if self._inside in ("script", "style"):
            self.texts.setdefault(self._inside, []).append(data)

    def handle_endtag(self, tag):
        self._inside = None


def assert_security_headers(response):
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    policy = response.headers["content-security-policy"]
    assert "unsafe" not in policy
    assert "default-src 'none'" in policy
    assert "connect-src 'self'" in policy
    assert "img-src 'self'" in policy
    assert "frame-ancestors 'none'" in policy


def test_every_kind_of_response_has_the_security_headers(make):
    client = make(workers.finish)
    job_id = ready_job(client)["id"]
    for path in ("/", "/healthz", f"/jobs/{job_id}", f"/jobs/{job_id}/file", "/unknown"):
        assert_security_headers(client.get(path))


def test_policy_allows_exactly_the_script_and_style_of_the_page(make):
    response = make().get("/")
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    page = Page(response.text)
    policy = dict(
        part.strip().split(" ", 1)
        for part in response.headers["content-security-policy"].split(";")
    )
    for tag in ("script", "style"):
        (text,) = page.texts[tag]
        digest = base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()
        assert policy[f"{tag}-src"] == f"'sha256-{digest}'"


def test_page_loads_nothing_and_never_writes_html(make):
    text = make().get("/").text
    tags = Page(text).tags
    assert "script" in dict(tags)
    for tag, attrs in tags:
        assert not [name for name in attrs if name.startswith("on") or name in ("style", "src")]
        assert tag not in ("iframe", "object", "embed", "base")
    for risky in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert risky not in text
    assert "https://" not in text.replace('placeholder="https://', "")


def test_page_explains_every_reason_for_a_lost_download(make):
    text = make().get("/").text
    for reason in ("expired", "restarted", "another tab or device", "deleted"):
        assert reason in text


def test_link_box_can_never_end_up_in_an_address(make):
    """Without a name the browser leaves it out, should the form ever be sent without script."""
    inputs = [attrs for tag, attrs in Page(make().get("/").text).tags if tag == "input"]
    assert inputs
    assert all("name" not in attrs for attrs in inputs)


# --- everything together ---


@pytest.mark.media
@pytest.mark.parametrize(("fmt", "codec"), [("mp4", "h264"), ("mp3", "mp3")])
def test_real_download(fmt, codec, make, site, tmp_path):
    source, result = tmp_path / "source.mp4", tmp_path / "result"
    video = ["-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=10"]
    audio = ["-f", "lavfi", "-i", "sine=duration=2"]
    encoding = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"]
    command = ["ffmpeg", "-loglevel", "error", *video, *audio, *encoding, str(source)]
    subprocess.run(command, check=True)
    site.add("/clip.mp4", source.read_bytes())

    client = make(functools.partial(workers.download_from, site.base))
    body = {"url": "http://clip.example/clip.mp4", "format": fmt}
    job = finished(client, client.post("/jobs", json=body).json()["id"])
    assert (job["state"], job["file_name"]) == ("ready", f"clip.{fmt}")

    result.write_bytes(client.get(f"/jobs/{job['id']}/file").content)
    probe = ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0"]
    output = subprocess.run([*probe, str(result)], check=True, capture_output=True, text=True)
    assert codec in output.stdout.split()
