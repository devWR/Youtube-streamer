import dataclasses
import logging
import multiprocessing
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.errors import ErrorCode
from app.jobs import Job, JobManager, JobRunning
from app.storage import LocalFileStore
from tests.unit import fake_workers as workers

URL = "https://example.com/secret-url"
HOUR = 3600


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def wait_for(condition, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if result := condition():
            return result
        time.sleep(0.005)
    raise AssertionError("condition was not met in time")


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(settings):
    return LocalFileStore(settings.data_dir)


@pytest.fixture
def make(settings, store, clock):
    managers = []

    def build(target, poll_interval=0.02, **limits):
        changed = dataclasses.replace(settings, **limits)
        manager = JobManager(changed, store, target, clock, poll_interval)
        managers.append(manager)
        return manager

    yield build
    for manager in managers:
        manager.shutdown()
    assert multiprocessing.active_children() == []


@pytest.fixture
def job_files(settings):
    return lambda: [p for p in (settings.data_dir / "jobs").rglob("*") if p.is_file()]


@pytest.fixture
def job_dirs(settings):
    return lambda: list((settings.data_dir / "jobs").glob("*"))


def pid(settings, name="worker"):
    path = settings.data_dir / f"{name}.pid"
    wait_for(path.exists)
    return int(path.read_text())


def is_running(process_id):
    try:
        os.kill(process_id, 0)
    except ProcessLookupError:
        return False
    return True


def finished(manager, job):
    return wait_for(
        lambda: (now := manager.get(job.id)) and now.state in ("ready", "failed") and now
    )


# --- states ---


def test_states_from_queued_to_ready(make, settings):
    manager = make(workers.step_by_step)
    job = manager.start(URL, "mp4")
    assert job == Job(job.id, "queued")
    assert manager.get(job.id) == job

    (settings.data_dir / "download").touch()
    wait_for(lambda: manager.get(job.id).state != "queued")
    assert manager.get(job.id) == Job(job.id, "downloading", 12.5, "secret-title")

    (settings.data_dir / "convert").touch()
    wait_for(lambda: manager.get(job.id).state != "downloading")
    assert manager.get(job.id) == Job(job.id, "converting", None, "secret-title")

    (settings.data_dir / "finish").touch()
    wait_for(lambda: manager.get(job.id).state != "converting")
    ready = manager.get(job.id)
    assert ready == Job(
        job.id, "ready", 100, "secret-title", ready.path, resolution="1920×1080", size=5
    )
    assert ready.path.stat().st_size == 5


def test_details_stay_until_the_job_is_gone(make):
    manager = make(workers.finish_with_image)
    job = finished(manager, manager.start(URL, "mp4"))
    assert (job.state, job.duration, job.image) == ("ready", 635, workers.IMAGE)
    assert "image" not in repr(job)
    manager.cancel(job.id)
    assert manager.get(job.id) is None


def test_a_job_cannot_be_changed():
    with pytest.raises(dataclasses.FrozenInstanceError):
        Job("a").state = "ready"


def test_the_code_of_the_worker_is_kept_and_its_files_are_not(make, job_dirs):
    manager = make(workers.refuse)
    job = finished(manager, manager.start(URL, "mp4"))
    assert (job.state, job.error, job.path) == ("failed", ErrorCode.BLOCKED, None)
    assert job_dirs() == []


def test_ids_are_long_and_different(make):
    manager = make(workers.finish)
    ids = set()
    for _ in range(3):
        ids.add(finished(manager, manager.start(URL, "mp4")).id)
    assert len(ids) == 3
    assert all(len(i) >= 32 and i.isalnum() for i in ids)


@pytest.mark.parametrize("job_id", ["", "unknown", "../jobs"])
def test_unknown_ids(job_id, make):
    manager = make(workers.sleep)
    job = manager.start(URL, "mp4")
    assert manager.get(job_id) is None
    assert manager.cancel(job_id) is False
    assert manager.get(job.id) is not None


# --- one job at a time ---


def test_second_start_is_refused_and_leaves_the_first_alone(make, settings):
    manager = make(workers.sleep)
    job = manager.start(URL, "mp4")
    worker = pid(settings)
    with pytest.raises(JobRunning) as error:
        manager.start(URL, "mp3")
    assert error.value.job_id == job.id
    assert manager.get(job.id) == job
    assert is_running(worker)


def test_simultaneous_starts_give_one_job(make):
    manager = make(workers.sleep)
    barrier = threading.Barrier(8)

    def start(_):
        barrier.wait()
        try:
            return "started", manager.start(URL, "mp4").id
        except JobRunning as error:
            return "refused", error.job_id

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(start, range(8)))
    assert sorted(kind for kind, _ in results) == ["refused"] * 7 + ["started"]
    assert len({job_id for _, job_id in results}) == 1


def test_a_new_job_deletes_the_previous_file(make):
    manager = make(workers.finish)
    first = finished(manager, manager.start(URL, "mp4"))
    second = manager.start(URL, "mp4")
    assert not first.path.exists()
    assert manager.get(first.id) is None
    assert finished(manager, second).path.exists()


def test_a_new_job_can_follow_a_failed_one(make):
    manager = make(workers.refuse)
    first = finished(manager, manager.start(URL, "mp4"))
    second = manager.start(URL, "mp4")
    assert manager.get(first.id) is None
    assert finished(manager, second).state == "failed"


# --- limits ---


def assert_failed_cleanly(manager, job, code, settings, job_dirs):
    job = finished(manager, job)
    assert (job.state, job.error, job.path) == ("failed", code, None)
    assert job_dirs() == []
    assert multiprocessing.active_children() == []
    for path in settings.data_dir.glob("*.pid"):
        wait_for(lambda path=path: not is_running(int(path.read_text())))


@pytest.mark.parametrize("target", [workers.sleep, workers.flood, workers.helper_then_sleep])
def test_timeout(target, make, clock, settings, job_dirs):
    manager = make(target)
    job = manager.start(URL, "mp4")
    pid(settings)
    clock.now += HOUR - 1
    time.sleep(0.1)
    assert manager.get(job.id).state in ("queued", "downloading")
    clock.now += 1
    assert_failed_cleanly(manager, job, ErrorCode.TIMEOUT, settings, job_dirs)


def test_timeout_covers_conversion(make, clock, settings, job_dirs):
    (settings.data_dir / "download").touch()
    (settings.data_dir / "convert").touch()
    manager = make(workers.step_by_step)
    job = manager.start(URL, "mp4")
    wait_for(lambda: manager.get(job.id).state == "converting")
    clock.now += HOUR
    assert_failed_cleanly(manager, job, ErrorCode.TIMEOUT, settings, job_dirs)


def test_folder_cap_without_any_event(make, settings, job_dirs):
    manager = make(workers.write_silently, job_folder_cap_bytes=20_000)
    job = manager.start(URL, "mp4")
    assert_failed_cleanly(manager, job, ErrorCode.TOO_LARGE, settings, job_dirs)


def test_a_limit_wins_over_done(make, settings, job_dirs):
    # A long interval, so that no regular check runs between the start and Done.
    manager = make(workers.finish_too_big, poll_interval=10, job_folder_cap_bytes=1000)
    job = manager.start(URL, "mp4")
    assert_failed_cleanly(manager, job, ErrorCode.TOO_LARGE, settings, job_dirs)


@pytest.mark.parametrize(
    "target",
    [workers.crash, workers.crash_while_sending, workers.send_garbage, workers.helper_then_crash],
)
def test_worker_that_breaks(target, make, settings, job_dirs):
    manager = make(target)
    job = manager.start(URL, "mp4")
    assert_failed_cleanly(manager, job, ErrorCode.FAILED, settings, job_dirs)


@pytest.mark.parametrize(
    "target",
    [
        workers.done_missing,
        workers.done_outside,
        workers.done_dot_dot,
        workers.done_link,
        workers.done_folder,
    ],
)
def test_done_without_a_file_in_the_job_folder(target, make, settings, job_dirs):
    manager = make(target)
    job = manager.start(URL, "mp4")
    assert_failed_cleanly(manager, job, ErrorCode.FAILED, settings, job_dirs)


def test_worker_that_cannot_start(make, settings, job_dirs):
    manager = make(lambda *args: None)  # cannot be pickled
    job = manager.start(URL, "mp4")
    assert_failed_cleanly(manager, job, ErrorCode.FAILED, settings, job_dirs)


def test_error_in_the_store_fails_the_job(make, store, monkeypatch, settings, job_dirs):
    def broken(job_id):
        raise PermissionError(URL)

    monkeypatch.setattr(store, "size", broken)
    manager = make(workers.sleep)
    job = manager.start(URL, "mp4")
    assert_failed_cleanly(manager, job, ErrorCode.FAILED, settings, job_dirs)


@pytest.mark.parametrize("target", [workers.finish_then_hang, workers.helper_then_finish])
def test_nothing_keeps_running_after_done(target, make, settings):
    manager = make(target)
    job = finished(manager, manager.start(URL, "mp4"))
    assert job.state == "ready"
    assert multiprocessing.active_children() == []
    for path in settings.data_dir.glob("*.pid"):
        wait_for(lambda path=path: not is_running(int(path.read_text())))


# --- lifetime ---


def test_file_expires_without_any_call(make, clock, job_dirs):
    manager = make(workers.finish)
    job = finished(manager, manager.start(URL, "mp4"))
    clock.now += HOUR - 1
    time.sleep(0.1)
    assert manager.get(job.id) == job
    assert job.path.exists()
    clock.now += 1
    wait_for(lambda: job_dirs() == [])
    assert manager.get(job.id) is None
    assert manager.cancel(job.id) is False


def test_lifetime_starts_when_the_job_is_ready(make, clock, settings):
    manager = make(workers.step_by_step)
    job = manager.start(URL, "mp4")
    clock.now += HOUR - 1
    for name in ("download", "convert", "finish"):
        (settings.data_dir / name).touch()
    finished(manager, job)
    clock.now += HOUR - 1
    assert manager.get(job.id).state == "ready"


def test_expiry_is_exact_even_between_two_polls(make, clock):
    manager = make(workers.finish, poll_interval=10)
    job = finished(manager, manager.start(URL, "mp4"))
    clock.now += HOUR
    assert manager.get(job.id) is None


def test_failed_job_is_forgotten(make, clock):
    manager = make(workers.refuse)
    job = finished(manager, manager.start(URL, "mp4"))
    clock.now += HOUR - 1
    assert manager.get(job.id) == job
    clock.now += 1
    assert manager.get(job.id) is None


def test_startup_clears_leftovers(make, store, job_dirs):
    (store.new_job_dir("old") / "f").write_bytes(b"x")
    make(workers.finish)
    assert job_dirs() == []


# --- cancel and shutdown ---


@pytest.mark.parametrize("target", [workers.flood, workers.helper_then_sleep])
def test_cancel_stops_a_running_job(target, make, settings, job_dirs):
    manager = make(target)
    job = manager.start(URL, "mp4")
    running = [pid(settings)]
    if target is workers.helper_then_sleep:
        running.append(pid(settings, "helper"))
    assert manager.cancel(job.id) is True
    assert manager.get(job.id) is None
    assert job_dirs() == []
    assert multiprocessing.active_children() == []
    for process_id in running:
        wait_for(lambda process_id=process_id: not is_running(process_id))
    assert manager.cancel(job.id) is False


def test_cancel_before_the_worker_is_up(make, job_dirs):
    manager = make(workers.sleep)
    for _ in range(5):
        job = manager.start(URL, "mp4")
        assert manager.cancel(job.id) is True
        assert manager.get(job.id) is None
        assert job_dirs() == []


def test_cancel_deletes_a_finished_job(make, job_dirs):
    manager = make(workers.finish)
    job = finished(manager, manager.start(URL, "mp4"))
    assert manager.cancel(job.id) is True
    assert manager.get(job.id) is None
    assert job_dirs() == []


def test_a_cancelled_job_does_not_affect_the_next_one(make, settings):
    manager = make(workers.flood)
    first = manager.start(URL, "mp4")
    wait_for(lambda: manager.get(first.id).state == "downloading")
    manager.cancel(first.id)
    (settings.data_dir / "worker.pid").unlink()

    second = manager.start(URL, "mp4")
    assert manager.cancel(first.id) is False
    assert manager.get(first.id) is None
    wait_for(lambda: manager.get(second.id).state == "downloading")


def test_simultaneous_cancels_count_once(make):
    manager = make(workers.sleep)
    job = manager.start(URL, "mp4")
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(manager.cancel, [job.id] * 4))
    assert sorted(results) == [False, False, False, True]


@pytest.mark.parametrize("target", [workers.finish, workers.helper_then_sleep])
def test_shutdown_removes_everything_and_can_run_twice(target, make, settings, job_dirs):
    manager = make(target)
    job = manager.start(URL, "mp4")
    process_id = pid(settings)
    if target is workers.finish:
        finished(manager, job)
    manager.shutdown()
    manager.shutdown()
    assert manager.get(job.id) is None
    assert job_dirs() == []
    assert not is_running(process_id)
    with pytest.raises(RuntimeError):
        manager.start(URL, "mp4")


# --- the real worker ---


def test_real_worker_is_the_default(settings, store, capfd):
    manager = JobManager(settings, store, poll_interval=0.02)
    try:
        job = finished(manager, manager.start("http://127.0.0.1:9/secret.mp4", "mp4"))
    finally:
        manager.shutdown()
    assert job.error is ErrorCode.ADDRESS_NOT_ALLOWED
    err = capfd.readouterr().err
    assert "app.worker: download failed: code=address_not_allowed" in err
    assert "secret" not in err


# --- output ---


def test_only_our_log_lines_leave_the_worker(make, capfd, caplog):
    caplog.set_level(logging.DEBUG)
    manager = make(workers.noisy)
    finished(manager, manager.start(URL, "mp4"))
    out, err = capfd.readouterr()
    assert out == ""
    assert err.count("download failed: code=failed type=KeyError") == 1
    assert "secret" not in err + caplog.text
    assert "printed" not in err


def test_state_changes_are_logged_without_private_text(make, caplog):
    caplog.set_level(logging.DEBUG)
    manager = make(workers.finish)
    job = finished(manager, manager.start(URL, "mp4"))
    manager.cancel(job.id)
    crashing = make(workers.crash)
    finished(crashing, crashing.start(URL, "mp4"))
    messages = [r.getMessage() for r in caplog.records if r.name == "app.jobs"]
    assert messages == [
        "job queued",
        "job downloading",
        "job ready: exit=0",
        "job removed",
        "job queued",
        "job failed: code=failed exit=3",
    ]
    assert "secret" not in caplog.text


def test_error_text_of_the_store_is_not_logged(make, store, monkeypatch, caplog):
    def broken(job_id):
        raise PermissionError("secret")

    monkeypatch.setattr(store, "delete", broken)
    manager = make(workers.finish)
    job = finished(manager, manager.start(URL, "mp4"))
    assert manager.cancel(job.id) is True
    assert "PermissionError" in caplog.text
    assert "secret" not in caplog.text


@pytest.fixture
def first_delete_fails(store, monkeypatch):
    delete, failures = store.delete, [PermissionError("secret")]

    def flaky(job_id):
        if failures:
            raise failures.pop()
        delete(job_id)

    monkeypatch.setattr(store, "delete", flaky)


def test_a_failed_deletion_is_made_up_for_by_the_next_job(
    first_delete_fails, make, job_dirs, caplog
):
    caplog.set_level(logging.INFO)
    manager = make(workers.finish)
    first = finished(manager, manager.start(URL, "mp4"))
    manager.cancel(first.id)
    assert first.path.exists()
    assert "job removed" not in caplog.text

    second = finished(manager, manager.start(URL, "mp4"))
    assert job_dirs() == [second.path.parent]
    manager.cancel(second.id)
    assert "job removed" in caplog.text


def test_a_failed_deletion_is_made_up_for_at_shutdown(first_delete_fails, make, job_dirs):
    manager = make(workers.finish)
    finished(manager, manager.start(URL, "mp4"))
    manager.shutdown()
    assert job_dirs() == []


def test_leftovers_that_cannot_be_deleted_do_not_stop_a_new_job(make, store, monkeypatch, caplog):
    manager = make(workers.finish)

    def broken():
        raise PermissionError("secret")

    monkeypatch.setattr(store, "clear", broken)
    assert finished(manager, manager.start(URL, "mp4")).state == "ready"
    manager.shutdown()
    assert caplog.text.count("leftover files not deleted: type=PermissionError") == 2
    assert "secret" not in caplog.text
