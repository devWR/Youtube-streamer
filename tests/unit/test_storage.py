import pytest

from app.storage import LocalFileStore


@pytest.fixture
def store(tmp_path):
    return LocalFileStore(tmp_path)


def test_new_job_dir_is_an_empty_folder_under_the_data_dir(store, tmp_path):
    path = store.new_job_dir("abc")
    assert path.is_dir()
    assert path.is_absolute()
    assert path.is_relative_to(tmp_path.resolve())
    assert list(path.iterdir()) == []


def test_a_job_dir_is_never_reused(store):
    store.new_job_dir("abc")
    with pytest.raises(FileExistsError):
        store.new_job_dir("abc")


def test_size_counts_files_at_every_level(store):
    path = store.new_job_dir("abc")
    (path / "a").write_bytes(b"x" * 10)
    (path / "sub").mkdir()
    (path / "sub" / "b").write_bytes(b"x" * 5)
    store.new_job_dir("other").joinpath("c").write_bytes(b"x" * 100)
    assert store.size("abc") == 15


def test_size_does_not_follow_links(store, tmp_path):
    (tmp_path / "big").write_bytes(b"x" * 100_000)
    (store.new_job_dir("abc") / "link").symlink_to(tmp_path / "big")
    assert store.size("abc") < 1000


def test_size_of_a_missing_job_is_zero(store):
    assert store.size("abc") == 0


def test_size_ignores_a_file_that_disappears(store, monkeypatch):
    path = store.new_job_dir("abc")
    (path / "a").write_bytes(b"x" * 10)
    monkeypatch.setattr("app.storage.os.walk", lambda _: [(str(path), [], ["gone", "a"])])
    assert store.size("abc") == 10


def test_delete_removes_only_that_job(store):
    first, second = store.new_job_dir("a"), store.new_job_dir("b")
    (first / "sub").mkdir()
    (first / "sub" / "f").write_bytes(b"x")
    store.delete("a")
    assert not first.exists()
    assert second.exists()


def test_delete_of_a_missing_job_is_fine(store):
    store.delete("abc")


def test_clear_removes_all_jobs_and_nothing_else(store, tmp_path):
    (store.new_job_dir("a") / "f").write_bytes(b"x")
    path = store.new_job_dir("b")
    (path.parent / "stray").write_bytes(b"x")
    outside = tmp_path / "keep"
    outside.write_bytes(b"x")
    (path.parent / "link").symlink_to(tmp_path)
    store.clear()
    assert list(path.parent.iterdir()) == []
    assert outside.exists()


def test_clear_works_before_the_first_job(tmp_path):
    LocalFileStore(tmp_path / "missing").clear()


BAD_IDS = ["", ".", "..", "../a", "a/b", "/etc", "a\\b", "a\0b", "a\n", "ä", "a" * 65, "a.b"]


@pytest.mark.parametrize("job_id", BAD_IDS)
@pytest.mark.parametrize("method", ["new_job_dir", "size", "delete"])
def test_ids_that_could_leave_the_folder_are_refused(method, job_id, store):
    with pytest.raises(ValueError):
        getattr(store, method)(job_id)
