"""Runs a worker function in its own process and stops it with everything it started."""

import logging
import multiprocessing
import os
import signal
import time
from collections.abc import Callable
from contextlib import suppress
from multiprocessing.connection import Connection

log = logging.getLogger(__name__)

# A forked child would inherit the locks and threads of the web server.
_CONTEXT = multiprocessing.get_context("spawn")
_EXIT_GRACE_SECONDS = 1
_KILL_WAIT_SECONDS = 3


class PipeSink:
    """The worker's end. A pipe, because a queue can stay locked when its writer is killed."""

    def __init__(self, connection: Connection):
        self.connection = connection

    def put(self, event: object) -> None:
        self.connection.send(event)


class WorkerProcess:
    """Belongs to one thread: only the thread that created it may use it."""

    def __init__(self, target: Callable[..., None], *args: object):
        self._events, sender = _CONTEXT.Pipe(duplex=False)
        try:
            self._process = _CONTEXT.Process(
                target=_child_main, args=(target, args, sender), daemon=True
            )
            self._process.start()
        except BaseException:
            self._events.close()
            raise
        finally:
            # While this copy is open, the end of the worker would not close the pipe.
            sender.close()

    def next_event(self, timeout: float) -> object | None:
        """Return None when nothing arrived in time. Raises EOFError when the worker is gone."""
        if self._events.poll(timeout):
            try:
                return self._events.recv()
            except OSError:  # killed in the middle of a message
                raise EOFError from None
        # A program started by the worker could hold the pipe open after the worker's end.
        if not self._process.is_alive() and not self._events.poll():
            raise EOFError
        return None

    def wait_for_exit(self) -> None:
        self._process.join(_EXIT_GRACE_SECONDS)

    def stop(self) -> int | None:
        """Kill what is left, wait until it is gone and return the exit code."""
        group = self._process.pid
        # The process first: it may not have made its group yet, and once killed it cannot.
        self._process.kill()
        # macOS answers with a permission error when only finished processes are left.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(group, signal.SIGKILL)
        self._process.join(_KILL_WAIT_SECONDS)
        if not _wait_for_group(group):
            log.warning("worker processes did not stop in time")
        self._events.close()
        return self._process.exitcode


def _wait_for_group(group: int) -> bool:
    deadline = time.monotonic() + _KILL_WAIT_SECONDS
    while time.monotonic() < deadline:
        # As the first process of a container, this app inherits ffmpeg and Deno when the worker
        # is gone, and nobody else would collect them.
        with suppress(ChildProcessError):
            os.waitpid(-group, os.WNOHANG)
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            pass
        time.sleep(0.01)
    return False


def _child_main(target: Callable[..., None], args: tuple, connection: Connection) -> None:
    os.setpgid(0, 0)
    _silence_output()
    target(*args, PipeSink(connection))


def _silence_output() -> None:
    """Keep only the app's own log lines: yt-dlp, ffmpeg and tracebacks can print URLs."""
    log_stream = os.fdopen(os.dup(2), "w")
    null = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null, 1)
    os.dup2(null, 2)
    os.close(null)

    handler = logging.StreamHandler(log_stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    logger = logging.getLogger("app")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
