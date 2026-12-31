"""SQL Server access: a pooled engine, small query helpers and numbered migrations."""
import re
from functools import lru_cache
from pathlib import Path

import pyodbc
from sqlalchemy import URL, create_engine, text

from .config import settings


def _url(database):
    s = settings()
    drivers = [d for d in pyodbc.drivers() if re.fullmatch(r"ODBC Driver \d+ for SQL Server", d)]
    driver = s.db_driver or (max(drivers, key=lambda d: int(re.search(r"\d+", d)[0])) if drivers else "")
    if not driver:
        raise RuntimeError("Install 'ODBC Driver 18 for SQL Server', or set DB_DRIVER")
    query = {"driver": driver, "Encrypt": "yes" if s.db_encrypt else "no",
             "TrustServerCertificate": "yes" if s.db_trust_certificate else "no"}
    if not s.db_user:
        query["Trusted_Connection"] = "yes"
    return URL.create("mssql+pyodbc", s.db_user or None, s.db_password or None, s.db_server, database=database, query=query)


@lru_cache
def engine():
    return create_engine(_url(settings().db_name), pool_pre_ping=True, pool_size=10, max_overflow=20,
                         pool_recycle=1800, fast_executemany=True, connect_args={"timeout": 10})


def tx():
    return engine().begin()


def rows(sql, con=None, **params):
    if con is not None:
        return [dict(r) for r in con.execute(text(sql), params).mappings()]
    with engine().connect() as c:
        return [dict(r) for r in c.execute(text(sql), params).mappings()]


def one(sql, con=None, **params):
    found = rows(sql, con, **params)
    return found[0] if found else None


def run(sql, con=None, **params):
    """Execute a statement and return the number of rows it changed."""
    if con is not None:
        return con.execute(text(sql), params).rowcount
    with tx() as c:
        return c.execute(text(sql), params).rowcount


def bump_index(con):
    run("UPDATE meta SET v = v + 1 WHERE k = 'index_version'", con)


def create_database():
    """Create the database if it is missing. Needs a login that may do so."""
    name = settings().db_name
    if not re.fullmatch(r"\w{1,60}", name):
        raise ValueError("DB_NAME may contain only letters, digits and _")
    master = create_engine(_url("master"), isolation_level="AUTOCOMMIT")
    with master.connect() as c:
        if not c.execute(text("SELECT DB_ID(:n)"), {"n": name}).scalar():
            c.execute(text(f"CREATE DATABASE [{name}]"))
    master.dispose()


def migrate():
    """Apply every migrations/NNN_*.sql that has not run yet, each in its own transaction."""
    done = []
    with tx() as c:
        c.execute(text("IF OBJECT_ID('schema_migrations') IS NULL CREATE TABLE schema_migrations "
                       "(name VARCHAR(120) PRIMARY KEY, at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME())"))
    for path in sorted((Path(__file__).parent / "migrations").glob("*.sql")):
        with tx() as c:
            c.execute(text("EXEC sp_getapplock @Resource='migrate', @LockMode='Exclusive', @LockTimeout=60000"))
            if one("SELECT name FROM schema_migrations WHERE name = :n", c, n=path.name):
                continue
            c.exec_driver_sql(path.read_text("utf-8"))
            run("INSERT INTO schema_migrations (name) VALUES (:n)", c, n=path.name)
            done.append(path.name)
    return done
