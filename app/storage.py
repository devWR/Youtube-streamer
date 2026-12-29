"""Where job files live. Blob Storage can replace the local disk behind the same protocol."""

import os
import re
import shutil
from pathlib import Path
from typing import Protocol

_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class FileStore(Protocol):
    def new_job_dir(self, job_id: str) -> Path: ...

    def size(self, job_id: str) -> int: ...

    def delete(self, job_id: str) -> None: ...

    def clear(self) -> None: ...


class LocalFileStore:
    def __init__(self, data_dir: Path):
        # An own subfolder, because clear() would otherwise empty whatever DATA_DIR points to.
        self._root = data_dir.resolve() / "jobs"

    def _path(self, job_id: str) -> Path:
        if not _JOB_ID.fullmatch(job_id):
            raise ValueError("invalid job id")
        return self._root / job_id

    def new_job_dir(self, job_id: str) -> Path:
        path = self._path(job_id)
        path.mkdir(parents=True)
        return path

    def size(self, job_id: str) -> int:
        total = 0
        for folder, _, names in os.walk(self._path(job_id)):
            for name in names:
                try:
                    total += os.lstat(os.path.join(folder, name)).st_size
                except FileNotFoundError:
                    pass  # yt-dlp renames and removes parts while this runs
        return total

    def delete(self, job_id: str) -> None:
        _remove(self._path(job_id))

    def clear(self) -> None:
        if self._root.exists():
            for path in list(self._root.iterdir()):
                _remove(path)


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)
