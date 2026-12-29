"""Starts the app with uvicorn in its own process, as the container does."""

import contextlib
import os
import re
import signal
import socket
import subprocess
import sys
import time

import httpx2
import pytest

OWNER = "0a1b2c3d-aaaa-bbbb-cccc-000000000000"


def command(factory):
    options = ["--port", "0", "--timeout-graceful-shutdown", "1"]
    return [sys.executable, "-m", "uvicorn", factory, "--factory", *options]


def environment(tmp_path, **changes):
    hidden = ("ALLOWED_PRINCIPAL_ID", "ALLOW_ANONYMOUS")
    kept = {k: v for k, v in os.environ.items() if k not in hidden}
    return kept | {"DATA_DIR": str(tmp_path / "data")} | changes


@contextlib.contextmanager
def server(factory, tmp_path, **env):
    """Gives the address and a function that returns everything written so far."""
    output = tmp_path / "output"
    with output.open("wb") as file:
        process = subprocess.Popen(
            command(factory), env=environment(tmp_path, **env), stdout=file, stderr=file
        )
    try:
        deadline = time.monotonic() + 30
        while not (found := re.search(r"running on (http://\S+)", output.read_text())):
            assert process.poll() is None and time.monotonic() < deadline, output.read_text()
            time.sleep(0.05)
        yield found[1], output.read_text
    finally:
        process.terminate()
        process.wait(30)


def run_job(client, url):
    job = client.post("/jobs", json={"url": url, "format": "mp4"}).json()
    deadline = time.monotonic() + 30
    while job["state"] not in ("ready", "failed"):
        assert time.monotonic() < deadline
        time.sleep(0.05)
        job = client.get(f"/jobs/{job['id']}").json()
    return job


def test_logs_of_a_whole_job_are_private(tmp_path):
    env = {"ALLOWED_PRINCIPAL_ID": OWNER}
    with server("tests.unit.fake_server:build", tmp_path, **env) as (address, output):
        with httpx2.Client(base_url=address, headers={"X-MS-CLIENT-PRINCIPAL-ID": OWNER}) as client:
            client.get("/")
            client.post("/jobs", json={"url": "ftp://secret-url", "format": "mp4"})
            job = run_job(client, "https://example.com/secret-url")
            assert job["title"] == "secret-title"
            assert client.get(f"/jobs/{job['id']}/file").status_code == 200
            client.delete(f"/jobs/{job['id']}")
    log = output()
    assert f"GET /jobs/{job['id']}/file" in log  # access logs are part of this check
    for line in ("job queued", "job downloading", "job ready: exit=0", "job removed"):
        assert log.count(line) == 1, log
    assert "secret" not in log
    assert OWNER not in log


def test_stop_during_a_file_download_is_clean_and_private(tmp_path):
    with server("tests.unit.fake_server:build_large", tmp_path, ALLOW_ANONYMOUS="true") as running:
        address, output = running
        with httpx2.Client(base_url=address) as client:
            job = run_job(client, "https://example.com/secret-url")
            with client.stream("GET", f"/jobs/{job['id']}/file") as response:
                chunks = response.iter_raw()  # kept, because dropping it ends the download
                next(chunks)
                os.kill(int(re.search(r"server process \[(\d+)\]", output())[1]), signal.SIGTERM)
                deadline = time.monotonic() + 10
                while "Finished server process" not in output():
                    assert time.monotonic() < deadline, output()
                    time.sleep(0.05)
    log = output()
    assert "Waiting for connections to close" in log
    assert log.count("job removed") == 1
    assert "secret" not in log
    assert "Traceback" not in log


def test_real_entry_point_runs_the_real_worker(tmp_path):
    with server("app.main:build", tmp_path, ALLOW_ANONYMOUS="true") as (address, output):
        with httpx2.Client(base_url=address) as client:
            job = run_job(client, "http://secret-host.invalid/secret-url")
            assert job["state"] == "failed"
    log = output()
    assert log.count("app.worker: download failed: code=") == 1
    assert log.count("app.jobs: job failed: code=") == 1
    assert "secret" not in log


def test_missing_setting_ends_the_process_with_one_line(tmp_path):
    result = subprocess.run(
        command("app.main:build"),
        env=environment(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert result.stderr.strip() == (
        "Configuration error: Set ALLOWED_PRINCIPAL_ID, or ALLOW_ANONYMOUS=true for local use"
    )


@pytest.mark.parametrize("path", ["/", "/jobs/a"])
def test_real_entry_point_checks_the_login(path, tmp_path):
    with server("app.main:build", tmp_path, ALLOWED_PRINCIPAL_ID=OWNER) as (address, _):
        assert httpx2.get(address + path).status_code == 403
        assert httpx2.get(address + "/healthz").status_code == 200


def exchange(address, request):
    """Sends raw bytes and returns the first part of the answer, while the request is open."""
    host, port = address.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=10) as connection:
        connection.sendall(request.replace(b"\n", b"\r\n"))
        return connection.recv(65536).decode()


FOREIGN = [
    b"GET / HTTP/1.1\nHost: evil.example\n\n",
    b"GET / HTTP/1.1\nHost: evil.example\nX-Forwarded-Host: localhost\n"
    b"X-Forwarded-For: 127.0.0.1\nX-Forwarded-Proto: https\nForwarded: host=localhost\n\n",
    b"GET http://localhost/ HTTP/1.1\nHost: evil.example\n\n",
    b"GET / HTTP/1.0\n\n",
    b"HEAD /jobs/a HTTP/1.1\nHost: evil.example\n\n",
    b"OPTIONS * HTTP/1.1\nHost: evil.example\n\n",
    b"POST /jobs HTTP/1.1\nHost: evil.example\nUpgrade: h2c\nConnection: upgrade\n\n",
]


def test_foreign_host_and_large_body_over_the_network(tmp_path):
    with server("app.main:build", tmp_path, ALLOW_ANONYMOUS="true") as (address, output):
        for request in FOREIGN:
            assert " 421 " in exchange(address, request).splitlines()[0], request
        # uvicorn itself refuses these.
        for headers in (b"", b"Host: localhost\nHost: evil.example\n"):
            answer = exchange(address, b"GET / HTTP/1.1\n" + headers + b"\n")
            assert " 400 " in answer.splitlines()[0]
        # There is no route for these, whatever the name is.
        upgrade = b"Upgrade: websocket\nConnection: Upgrade\nSec-WebSocket-Version: 13\n"
        key = b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\n"
        request = b"GET /jobs/a HTTP/1.1\nHost: evil.example\n" + upgrade + key + b"\n"
        assert " 403 " in exchange(address, request).splitlines()[0]

        post = b"POST /jobs HTTP/1.1\nHost: localhost\nContent-Type: text/plain\n"
        length = post + b"Content-Length: 2000000000\n"
        # The answer comes while the client still has everything to send.
        assert " 413 " in exchange(address, length + b"\n").splitlines()[0]
        assert " 413 " in exchange(address, length + b"Expect: 100-continue\n\n").splitlines()[0]
        chunk = b"4e20\n" + b"x" * 20000 + b"\n"
        chunked = post + b"Transfer-Encoding: chunked\n\n" + chunk
        assert " 413 " in exchange(address, chunked).splitlines()[0]
        assert httpx2.get(address + "/healthz").status_code == 200
    assert "Traceback" not in output()
    assert "evil" not in output()
