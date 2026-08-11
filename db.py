"""Database layer.

SQLite works with nothing installed (stdlib `sqlite3`), which keeps the demo
runnable anywhere. Any other database URL (Postgres, MySQL, ...) is handled by
SQLAlchemy, which is imported lazily so it stays an optional dependency.
"""

import sqlite3
from pathlib import Path

import pandas as pd

from .config import TableSchema

AUDIT_TABLE = "load_runs"

SQL_TYPES = {
    "string": "TEXT",
    "integer": "INTEGER",
    "float": "REAL",
    "boolean": "INTEGER",
    "date": "TEXT",
}


def _is_sqlite(db_url: str) -> bool:
    return db_url.startswith("sqlite:///")


def _sqlite_path(db_url: str) -> str:
    return db_url.replace("sqlite:///", "", 1)


def _connect(db_url: str):
    """Return a DB-API connection (SQLite) or a SQLAlchemy engine."""
    if _is_sqlite(db_url):
        path = _sqlite_path(db_url)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(path)

    try:
        from sqlalchemy import create_engine
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise RuntimeError(
            f"'{db_url}' needs SQLAlchemy plus a driver. "
            "Install with: pip install 'sqlalchemy>=2.0' psycopg2-binary"
        ) from exc
    return create_engine(db_url)


def create_table(db_url: str, schema: TableSchema) -> None:
    """Create the target table from the schema if it does not exist yet."""
    if not _is_sqlite(db_url):
        return  # pandas.to_sql creates it for SQLAlchemy backends

    columns = ", ".join(
        f'"{c.name}" {SQL_TYPES[c.dtype]}' + (" UNIQUE" if c.unique else "")
        for c in schema.columns
    )
    with _connect(db_url) as conn:
        conn.execute(f'CREATE TABLE IF NOT EXISTS "{schema.table}" ({columns})')
        conn.execute(
            f"""CREATE TABLE IF NOT EXISTS {AUDIT_TABLE} (
                    run_id TEXT,
                    finished_at TEXT,
                    source_file TEXT,
                    target_table TEXT,
                    rows_read INTEGER,
                    rows_loaded INTEGER,
                    rows_rejected INTEGER,
                    reject_rate REAL,
                    status TEXT
                )"""
        )
        conn.commit()


def load_rows(db_url: str, table: str, df: pd.DataFrame, mode: str = "append") -> int:
    """Write the clean rows. `mode` is 'append' or 'replace'."""
    if df.empty:
        return 0

    connection = _connect(db_url)
    try:
        df.to_sql(table, connection, if_exists=mode, index=False)
    finally:
        if isinstance(connection, sqlite3.Connection):
            connection.commit()
            connection.close()
    return len(df)


def record_run(db_url: str, summary: dict) -> None:
    """Append one row to the audit table so every run leaves a trace."""
    frame = pd.DataFrame([summary])
    connection = _connect(db_url)
    try:
        frame.to_sql(AUDIT_TABLE, connection, if_exists="append", index=False)
    finally:
        if isinstance(connection, sqlite3.Connection):
            connection.commit()
            connection.close()
