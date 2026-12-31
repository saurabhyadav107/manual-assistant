"""Child process used by ingest.py: python -m app.extract_job in.pdf files_dir out.json"""
import json
import sys
from pathlib import Path

import fitz

import logging

from . import logs
from .config import settings
from .extract import extract

if __name__ == "__main__":
    logs.setup("extract")
    log = logging.getLogger("extract")
    pdf, files, out = sys.argv[1:4]
    try:
        with fitz.open(pdf) as doc:
            if doc.needs_pass:
                sys.exit("This PDF is password protected")
            if len(doc) > settings().max_pages:
                sys.exit(f"This PDF has {len(doc)} pages; the limit is {settings().max_pages}")
            log.info("reading %s (%d pages)", Path(pdf).name, len(doc))
        pages = list(extract(pdf, files))
        Path(out).write_text(json.dumps(pages), "utf-8")
        log.info("finished %s: %d pages, %d figures", Path(pdf).name, len(pages), sum(len(p["figures"]) for p in pages))
    except SystemExit as e:
        log.error("rejected %s: %s", Path(pdf).name, e)
        raise
