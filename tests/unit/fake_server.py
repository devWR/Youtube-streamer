"""The app as uvicorn starts it, but with a fake download."""

import os
import sys

from app.jobs import JobManager
from app.logs import configure_logging
from app.main import create_app
from app.settings import load_settings
from app.storage import LocalFileStore
from tests.unit import fake_workers


def build(target=fake_workers.finish):
    configure_logging(sys.stderr)
    settings = load_settings(os.environ)
    store = LocalFileStore(settings.data_dir)
    return create_app(settings, JobManager(settings, store, target))


def build_large():
    return build(fake_workers.finish_large)
