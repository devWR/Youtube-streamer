import logging
from typing import TextIO


def configure_logging(stream: TextIO) -> None:
    """Send the app's own log lines to the stream, each exactly once."""
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    logger = logging.getLogger("app")
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False
