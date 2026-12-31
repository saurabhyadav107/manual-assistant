"""One log file per process in the logs folder: api.log, ingest.log, extract.log, cli.log.

Each file keeps 5 MB x 5 old copies. Errors include the full traceback, so a problem can be found by
opening the file for the process that had it and searching for ERROR.
"""
import logging
import sys
from logging.handlers import RotatingFileHandler

from .config import settings

FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


def setup(process):
    """Send this process's logs to the console and to logs/<process>.log. Safe to call twice."""
    root = logging.getLogger()
    if any(getattr(h, "_manual_assistant", False) for h in root.handlers):
        return
    log_dir = settings().log_dir
    log_dir.mkdir(parents=True, exist_ok=True)
    file = RotatingFileHandler(log_dir / f"{process}.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
    console = logging.StreamHandler(sys.stderr)
    for h in (file, console):
        h.setFormatter(logging.Formatter(FORMAT))
        h._manual_assistant = True
    root.setLevel(logging.INFO)
    root.addHandler(file)
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler) for h in root.handlers):
        root.addHandler(console)
    # uvicorn keeps its own handlers; add the file so requests and server errors are recorded too
    for name in ("uvicorn", "uvicorn.access"):  # uvicorn.error passes its records up to "uvicorn"
        logging.getLogger(name).addHandler(file)
    for noisy in ("httpx", "httpcore", "azure", "urllib3"):  # they log every request; keep only their problems
        logging.getLogger(noisy).setLevel(logging.WARNING)
    sys.excepthook = lambda t, v, tb: logging.getLogger(process).critical("crashed", exc_info=(t, v, tb))
