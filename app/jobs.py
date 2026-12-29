"""Runs one download job at a time and deletes its files when their time is over."""

import logging
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

from app.errors import ErrorCode
from app.process import WorkerProcess
from app.settings import Settings
from app.storage import FileStore
from app.worker import Details, Done, Failed, Progress, run_download
from app.ytdlp import Format, Quality

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Job:
    id: str
    state: Literal["queued", "downloading", "converting", "ready", "failed"] = "queued"
    percent: float | None = None
    title: str | None = None
    path: Path | None = None
    error: ErrorCode | None = None
    resolution: str | None = None
    size: int | None = None
    duration: int | None = None
    image: bytes | None = field(default=None, repr=False)

    @property
    def finished(self) -> bool:
        return self.state in ("ready", "failed")


class JobRunning(Exception):
    def __init__(self, job_id: str):
        super().__init__("another job is running")
        self.job_id = job_id


class JobManager:
    """All methods may be called from any thread. get() never waits.

    start(), cancel() and shutdown() wait for each other and until old files are gone.
    """

    def __init__(
        self,
        settings: Settings,
        store: FileStore,
        target: Callable[..., None] = run_download,
        clock: Callable[[], float] = time.monotonic,
        poll_interval: float = 1.0,
    ):
        self._settings = settings
        self._store = store
        self._target = target
        self._clock = clock
        self._poll_interval = poll_interval
        self._lock = threading.Lock()
        self._current: _JobThread | None = None
        self._closed = False
        store.clear()

    def start(self, url: str, fmt: Format, quality: Quality = "best") -> Job:
        with self._lock:
            if self._closed:
                raise RuntimeError("the job manager is shut down")
            if self._current and not self._current.job.finished:
                raise JobRunning(self._current.job.id)
            self._remove_current()
            self._clear_leftovers()

            job = Job(secrets.token_hex(16))
            thread = _JobThread(
                job,
                (self._target, url, fmt, quality),
                self._settings,
                self._store,
                self._clock,
                self._poll_interval,
            )
            log.info("job queued")
            thread.start()
            self._current = thread
            return job

    def get(self, job_id: str) -> Job | None:
        current = self._current
        if current is None or current.job.id != job_id or current.expired():
            return None
        return current.job

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            if self.get(job_id) is None:
                return False
            self._remove_current()
            return True

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._remove_current()
            self._clear_leftovers()

    def _remove_current(self) -> None:
        # Forgotten first, so that get() cannot show a job whose files are being deleted.
        thread, self._current = self._current, None
        if thread:
            thread.end()

    def _clear_leftovers(self) -> None:
        # A job whose files could not be deleted would otherwise fill the disk for the next one.
        try:
            self._store.clear()
        except Exception as exc:
            log.error("leftover files not deleted: type=%s", type(exc).__name__)


class _JobThread(threading.Thread):
    """Owns one job from start to deletion.

    Only this thread changes the job, its process and its files. Others read `job`, which is
    replaced as a whole, and call end().
    """

    def __init__(
        self,
        job: Job,
        work: tuple[Callable[..., None], str, Format, Quality],
        settings: Settings,
        store: FileStore,
        clock: Callable[[], float],
        poll_interval: float,
    ):
        super().__init__(name="job", daemon=True)
        self.job = job
        self._work = work
        self._settings = settings
        self._store = store
        self._clock = clock
        self._poll_interval = poll_interval
        self._deadline = clock() + settings.job_timeout_seconds
        self._expires_at = float("inf")
        self._end = threading.Event()

    def expired(self) -> bool:
        return self._clock() >= self._expires_at

    def end(self) -> None:
        """Stop the job, delete its files and wait until both are done."""
        self._end.set()
        self.join()

    def run(self) -> None:
        exit_code = None
        try:
            result, exit_code = self._download()
        except Exception as exc:
            # No message: it can contain a file name, which holds the title.
            log.error("job error: type=%s", type(exc).__name__)
            result = ErrorCode.FAILED

        if not self._end.is_set():
            if isinstance(result, ErrorCode):
                self._delete_files()
                log.info("job failed: code=%s exit=%s", result, exit_code)
                self._finish(state="failed", error=result)
            else:
                log.info("job ready: exit=%s", exit_code)
                self._finish(
                    state="ready",
                    percent=100,
                    path=result.path,
                    resolution=result.resolution,
                    size=result.path.stat().st_size,
                )
            while not self.expired() and not self._end.wait(self._poll_interval):
                pass

        if self._delete_files():
            log.info("job removed")

    def _finish(self, **changes) -> None:
        self._expires_at = self._clock() + self._settings.file_lifetime_seconds
        self.job = replace(self.job, **changes)

    def _download(self) -> tuple[Done | ErrorCode, int | None]:
        target, *request = self._work
        job_dir = self._store.new_job_dir(self.job.id)
        worker = WorkerProcess(target, *request, job_dir, self._settings)
        try:
            result = self._watch(worker)
        finally:
            exit_code = worker.stop()
        if isinstance(result, Done):
            # Checked again now that nothing can change the folder: a limit wins over Done.
            path = _file_inside(result.path, job_dir)
            result = self._exceeded_limit() or (
                replace(result, path=path) if path else ErrorCode.FAILED
            )
        return result, exit_code

    def _watch(self, worker: WorkerProcess) -> Done | ErrorCode:
        next_check = time.monotonic()
        while not self._end.is_set():
            # By time and not by event, because a worker can be silent or never pause.
            if time.monotonic() >= next_check:
                if code := self._exceeded_limit():
                    return code
                next_check = time.monotonic() + self._poll_interval
            try:
                event = worker.next_event(self._poll_interval)
            except EOFError:
                event = Failed(ErrorCode.FAILED)
            if isinstance(event, Progress):
                self._show(event)
            elif isinstance(event, Details):
                self.job = replace(self.job, duration=event.duration, image=event.image)
            elif isinstance(event, Done | Failed):
                worker.wait_for_exit()
                return event if isinstance(event, Done) else event.code
        return ErrorCode.FAILED

    def _show(self, event: Progress) -> None:
        if event.state != self.job.state:
            log.info("job %s", event.state)
        self.job = replace(self.job, state=event.state, percent=event.percent, title=event.title)

    def _exceeded_limit(self) -> ErrorCode | None:
        if self._clock() >= self._deadline:
            return ErrorCode.TIMEOUT
        if self._store.size(self.job.id) > self._settings.job_folder_cap_bytes:
            return ErrorCode.TOO_LARGE
        return None

    def _delete_files(self) -> bool:
        try:
            self._store.delete(self.job.id)
        except Exception as exc:
            log.error("job files not deleted: type=%s", type(exc).__name__)
            return False
        return True


def _file_inside(path: Path, job_dir: Path) -> Path | None:
    resolved = path.resolve()
    inside = resolved.is_relative_to(job_dir.resolve())
    return resolved if inside and resolved.is_file() else None
