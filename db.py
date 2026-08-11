"""Database layer.

SQLite works with nothing installed (stdlib `sqlite3`), which keeps the demo
runnable anywhere. Any other database URL (Postgres, MySQL, ...) is handled by
SQLAlchemy, which is imported lazily so it stays an optional dependency.

Three write modes:
  append   insert every clean row
  replace  empty the table, then insert (the table definition survives)
  upsert   insert new rows, update existing ones, matched on the schema key
"""

import sqlite3
from contextlib import closing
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

# Ordered, so a table created by an older version can be migrated forward
# instead of blowing up when a run writes a column that does not exist yet.
AUDIT_COLUMNS = {
    "run_id": "TEXT",
    "finished_at": "TEXT",
    "source_file": "TEXT",
    "target_table": "TEXT",
    "rows_read": "INTEGER",
    "rows_loaded": "INTEGER",
    "rows_updated": "INTEGER",
    "rows_rejected": "INTEGER",
    "reject_rate": "REAL",
    "baseline_reject_rate": "REAL",
    "trend_alert": "INTEGER",
    "status": "TEXT",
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


def _py(value):
    """Convert a pandas/numpy scalar into something sqlite3 will accept."""
    if value is None:
        return None
    if not isinstance(value, (list, tuple, dict, set)) and pd.isna(value):
        return None
    item = getattr(value, "item", None)
    return item() if callable(item) else value


def _ensure_audit_table(conn: sqlite3.Connection) -> None:
    definition = ", ".join(f"{name} {sql}" for name, sql in AUDIT_COLUMNS.items())
    conn.execute(f"CREATE TABLE IF NOT EXISTS {AUDIT_TABLE} ({definition})")

    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({AUDIT_TABLE})")}
    for name, sql in AUDIT_COLUMNS.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {AUDIT_TABLE} ADD COLUMN {name} {sql}")


def create_table(db_url: str, schema: TableSchema) -> None:
    """Create the target table and audit table from the schema if needed."""
    if not _is_sqlite(db_url):
        return  # pandas.to_sql creates it for SQLAlchemy backends

    columns = ", ".join(
        f'"{c.name}" {SQL_TYPES[c.dtype]}' + (" UNIQUE" if c.unique else "")
        for c in schema.columns
    )
    with closing(_connect(db_url)) as conn:
        conn.execute(f'CREATE TABLE IF NOT EXISTS "{schema.table}" ({columns})')

        if schema.key:
            # ON CONFLICT needs a unique index on the key, and a table created
            # by an earlier version may not have one.
            conn.execute(
                f'CREATE UNIQUE INDEX IF NOT EXISTS '
                f'"ux_{schema.table}_{schema.key}" '
                f'ON "{schema.table}" ("{schema.key}")'
            )

        _ensure_audit_table(conn)
        conn.commit()


def load_rows(
    db_url: str, table: str, df: pd.DataFrame, mode: str = "append"
) -> int:
    """Write the clean rows. `mode` is 'append' or 'replace'."""
    if df.empty:
        return 0

    if _is_sqlite(db_url) and mode == "replace":
        # to_sql(if_exists="replace") drops and recreates the table, discarding
        # the UNIQUE constraints and the key index. Emptying it keeps the DDL.
        with closing(_connect(db_url)) as conn:
            conn.execute(f'DELETE FROM "{table}"')
            df.to_sql(table, conn, if_exists="append", index=False)
            conn.commit()
        return len(df)

    connection = _connect(db_url)
    try:
        df.to_sql(table, connection, if_exists=mode, index=False)
    finally:
        if isinstance(connection, sqlite3.Connection):
            connection.commit()
            connection.close()
    return len(df)


def _existing_keys(conn, table: str, key: str, values: list) -> set:
    """Which of these key values are already in the table."""
    found = set()
    for start in range(0, len(values), 500):
        batch = values[start:start + 500]
        placeholders = ", ".join("?" for _ in batch)
        rows = conn.execute(
            f'SELECT "{key}" FROM "{table}" WHERE "{key}" IN ({placeholders})',
            batch,
        )
        found.update(row[0] for row in rows)
    return found


def upsert_rows(db_url: str, schema: TableSchema, df: pd.DataFrame) -> tuple[int, int]:
    """Insert new rows and update existing ones, matched on `schema.key`.

    Returns (inserted, updated). Rows arrive already de-duplicated by the
    uniqueness rules in validation, so one key appears at most once per run.
    """
    if not schema.key:
        raise ValueError(
            "Upsert mode needs a 'key' in the schema naming the column to "
            "match on (it must be required and unique)."
        )
    if df.empty:
        return 0, 0

    columns = list(df.columns)
    key = schema.key
    records = [[_py(row[c]) for c in columns] for _, row in df.iterrows()]
    key_index = columns.index(key)
    key_values = [record[key_index] for record in records]

    if not _is_sqlite(db_url):
        return _upsert_sqlalchemy(db_url, schema, df, key_values)

    updatable = [c for c in columns if c != key]
    placeholders = ", ".join("?" for _ in columns)
    quoted = ", ".join(f'"{c}"' for c in columns)
    assignments = ", ".join(f'"{c}" = excluded."{c}"' for c in updatable)
    statement = (
        f'INSERT INTO "{schema.table}" ({quoted}) VALUES ({placeholders}) '
        f'ON CONFLICT("{key}") DO UPDATE SET {assignments}'
        if updatable
        else f'INSERT OR IGNORE INTO "{schema.table}" ({quoted}) '
             f'VALUES ({placeholders})'
    )

    with closing(_connect(db_url)) as conn:
        already = _existing_keys(conn, schema.table, key, key_values)
        conn.executemany(statement, records)
        conn.commit()

    updated = sum(1 for value in key_values if value in already)
    return len(records) - updated, updated


def _upsert_sqlalchemy(
    db_url: str, schema: TableSchema, df: pd.DataFrame, key_values: list
) -> tuple[int, int]:
    """Portable upsert: delete the matching keys, then insert, in one go."""
    from sqlalchemy import text

    engine = _connect(db_url)
    key = schema.key
    updated = 0

    with engine.begin() as conn:
        try:
            for start in range(0, len(key_values), 500):
                batch = key_values[start:start + 500]
                names = {f"k{i}": v for i, v in enumerate(batch)}
                binds = ", ".join(f":{n}" for n in names)
                found = conn.execute(
                    text(f'SELECT "{key}" FROM "{schema.table}" '
                         f'WHERE "{key}" IN ({binds})'),
                    names,
                ).fetchall()
                updated += len(found)
                conn.execute(
                    text(f'DELETE FROM "{schema.table}" '
                         f'WHERE "{key}" IN ({binds})'),
                    names,
                )
        except Exception:      # table does not exist yet; to_sql will create it
            updated = 0
        df.to_sql(schema.table, conn, if_exists="append", index=False)

    return len(df) - updated, updated


def recent_runs(db_url: str, table: str, window: int) -> list[float]:
    """Reject rates of the last `window` real runs for this table, newest first.

    The audit table is the watchdog's memory; this is how it gets read back.
    Dry runs are excluded because they never touched the data.
    """
    if window <= 0:
        return []

    query = (
        f"SELECT reject_rate FROM {AUDIT_TABLE} "
        "WHERE target_table = ? AND status <> 'DRY_RUN' "
        "ORDER BY rowid DESC LIMIT ?"
    )

    if _is_sqlite(db_url):
        path = _sqlite_path(db_url)
        if not Path(path).exists():
            return []
        try:
            with closing(sqlite3.connect(path)) as conn:
                rows = conn.execute(query, (table, window)).fetchall()
        except sqlite3.OperationalError:
            return []       # first ever run: no audit table yet
        return [float(row[0]) for row in rows if row[0] is not None]

    try:
        from sqlalchemy import text

        engine = _connect(db_url)
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    f"SELECT reject_rate FROM {AUDIT_TABLE} "
                    "WHERE target_table = :t AND status <> 'DRY_RUN' "
                    "ORDER BY finished_at DESC LIMIT :n"
                ),
                {"t": table, "n": window},
            ).fetchall()
        return [float(row[0]) for row in rows if row[0] is not None]
    except Exception:       # pragma: no cover - depends on environment
        return []


def record_run(db_url: str, summary: dict) -> None:
    """Append one row to the audit table so every run leaves a trace."""
    if _is_sqlite(db_url):
        names = [c for c in AUDIT_COLUMNS if c in summary]
        placeholders = ", ".join("?" for _ in names)
        values = [_py(summary[c]) for c in names]
        with closing(_connect(db_url)) as conn:
            _ensure_audit_table(conn)
            conn.execute(
                f"INSERT INTO {AUDIT_TABLE} ({', '.join(names)}) "
                f"VALUES ({placeholders})",
                values,
            )
            conn.commit()
        return

    frame = pd.DataFrame([summary])
    engine = _connect(db_url)
    frame.to_sql(AUDIT_TABLE, engine, if_exists="append", index=False)
