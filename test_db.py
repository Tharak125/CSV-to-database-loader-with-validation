import sqlite3

import pandas as pd
import pytest

from csvloader import db
from csvloader.cli import evaluate_trend
from csvloader.config import ColumnRule, TableSchema


def schema() -> TableSchema:
    return TableSchema(
        table="customers",
        key="id",
        columns=[
            ColumnRule(name="id", dtype="integer", required=True, unique=True),
            ColumnRule(name="name", dtype="string"),
            ColumnRule(name="value", dtype="float"),
        ],
    )


def url(tmp_path) -> str:
    return f"sqlite:///{tmp_path}/warehouse.db"


def rows(db_url: str, table: str = "customers"):
    path = db_url.replace("sqlite:///", "", 1)
    with sqlite3.connect(path) as conn:
        return conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()


def frame(records):
    return pd.DataFrame(records)


# --- upsert ----------------------------------------------------------------


def test_upsert_inserts_new_rows(tmp_path):
    db_url = url(tmp_path)
    db.create_table(db_url, schema())
    inserted, updated = db.upsert_rows(
        db_url, schema(), frame([{"id": 1, "name": "a", "value": 1.0}])
    )
    assert (inserted, updated) == (1, 0)
    assert rows(db_url) == [(1, "a", 1.0)]


def test_upsert_updates_an_existing_row_in_place(tmp_path):
    db_url = url(tmp_path)
    db.create_table(db_url, schema())
    db.upsert_rows(db_url, schema(), frame([{"id": 1, "name": "a", "value": 1.0}]))

    inserted, updated = db.upsert_rows(
        db_url,
        schema(),
        frame([{"id": 1, "name": "a2", "value": 2.0},
               {"id": 2, "name": "b", "value": 3.0}]),
    )
    assert (inserted, updated) == (1, 1)
    assert rows(db_url) == [(1, "a2", 2.0), (2, "b", 3.0)]


def test_upsert_without_a_key_raises(tmp_path):
    keyless = schema()
    keyless.key = None
    with pytest.raises(ValueError, match="key"):
        db.upsert_rows(url(tmp_path), keyless, frame([{"id": 1}]))


def test_create_table_adds_the_key_index(tmp_path):
    db_url = url(tmp_path)
    db.create_table(db_url, schema())
    path = db_url.replace("sqlite:///", "", 1)
    with sqlite3.connect(path) as conn:
        indexes = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        ).fetchall()
    assert any("ux_customers_id" in name for (name,) in indexes)


# --- append / replace ------------------------------------------------------


def test_replace_empties_the_table_but_keeps_its_definition(tmp_path):
    db_url = url(tmp_path)
    db.create_table(db_url, schema())
    db.load_rows(db_url, "customers", frame([{"id": 1, "name": "a", "value": 1.0}]))
    db.load_rows(
        db_url, "customers", frame([{"id": 2, "name": "b", "value": 2.0}]), "replace"
    )

    assert rows(db_url) == [(2, "b", 2.0)]
    path = db_url.replace("sqlite:///", "", 1)
    with sqlite3.connect(path) as conn:
        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='customers'"
        ).fetchone()[0]
    assert "UNIQUE" in ddl


# --- audit table and trend -------------------------------------------------


def summary(**overrides) -> dict:
    base = {
        "run_id": "abc123", "finished_at": "2026-01-01T00:00:00+00:00",
        "source_file": "f.csv", "target_table": "customers", "rows_read": 10,
        "rows_loaded": 10, "rows_updated": 0, "rows_rejected": 0,
        "reject_rate": 0.0, "baseline_reject_rate": None, "trend_alert": False,
        "status": "OK",
    }
    base.update(overrides)
    return base


def test_recent_runs_is_empty_before_any_run(tmp_path):
    assert db.recent_runs(url(tmp_path), "customers", 10) == []


def test_recent_runs_returns_newest_first(tmp_path):
    db_url = url(tmp_path)
    db.create_table(db_url, schema())
    for rate in (0.01, 0.02, 0.03):
        db.record_run(db_url, summary(reject_rate=rate))
    assert db.recent_runs(db_url, "customers", 10) == [0.03, 0.02, 0.01]


def test_recent_runs_ignores_dry_runs_and_other_tables(tmp_path):
    db_url = url(tmp_path)
    db.create_table(db_url, schema())
    db.record_run(db_url, summary(reject_rate=0.5, status="DRY_RUN"))
    db.record_run(db_url, summary(reject_rate=0.4, target_table="orders"))
    db.record_run(db_url, summary(reject_rate=0.1))
    assert db.recent_runs(db_url, "customers", 10) == [0.1]


def test_audit_table_from_an_older_version_is_migrated(tmp_path):
    db_url = url(tmp_path)
    path = db_url.replace("sqlite:///", "", 1)
    with sqlite3.connect(path) as conn:      # the pre-upgrade schema
        conn.execute(
            "CREATE TABLE load_runs (run_id TEXT, finished_at TEXT, "
            "source_file TEXT, target_table TEXT, rows_read INTEGER, "
            "rows_loaded INTEGER, rows_rejected INTEGER, reject_rate REAL, "
            "status TEXT)"
        )
    db.create_table(db_url, schema())
    db.record_run(db_url, summary(reject_rate=0.2, trend_alert=True))
    assert db.recent_runs(db_url, "customers", 10) == [0.2]


def test_trend_stays_quiet_until_there_is_history():
    assert evaluate_trend([0.01, 0.01], 0.9, 2.0) == (None, False)


def test_trend_alerts_on_a_spike():
    baseline, alert = evaluate_trend([0.02, 0.02, 0.02], 0.20, 2.0)
    assert alert is True
    assert baseline == pytest.approx(0.02)


def test_trend_ignores_a_tiny_absolute_jump():
    _, alert = evaluate_trend([0.0, 0.0, 0.0], 0.005, 2.0)
    assert alert is False


def test_trend_is_quiet_when_the_rate_holds_steady():
    _, alert = evaluate_trend([0.05, 0.06, 0.04], 0.05, 2.0)
    assert alert is False
