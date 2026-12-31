"""Setup commands:
  python -m app.cli init-db         create the database if needed and apply migrations
  python -m app.cli create-admin    add an administrator (asks for email and password)
  python -m app.cli import PATH...  queue PDF files, or every PDF in a folder, for the worker
"""
import getpass
import hashlib
import os
import shutil
import sys
from pathlib import Path

from . import auth, db, logs
from .ingest import pdf_path


def import_pdfs(paths):
    files = [f for p in map(Path, paths) for f in (sorted(p.rglob("*.pdf")) if p.is_dir() else [p])]
    for f in files:
        with f.open("rb") as h:
            if b"%PDF-" not in h.read(1024):
                print("skipped, not a PDF:", f.name)
                continue
            h.seek(0)
            doc = hashlib.file_digest(h, "sha256").hexdigest()[:16]
        if db.one("SELECT id FROM documents WHERE id = :d", d=doc):
            print("skipped, already added:", f.name)
            continue
        pdf_path(doc).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(f, pdf_path(doc))
        db.run("INSERT INTO documents (id, name, status) VALUES (:d, :n, 'queued')", d=doc, n=f.name[:260])
        print("queued:", f.name)


def main():
    logs.setup("cli")
    command =sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "init-db":
        db.create_database()
        print("Applied:", ", ".join(db.migrate()) or "nothing new")
    elif command == "create-admin":
        email = os.environ.get("ADMIN_EMAIL") or input("Email: ")
        password = os.environ.get("ADMIN_PASSWORD") or getpass.getpass("Password (12 or more characters): ")
        try:
            auth.create_user(email, password, "admin")
        except ValueError as e:
            sys.exit(str(e))
        print("Administrator created")
    elif command == "import" and len(sys.argv) > 2:
        import_pdfs(sys.argv[2:])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
