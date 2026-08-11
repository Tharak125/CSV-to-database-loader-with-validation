import pandas as pd
import pytest

from csvloader.config import ColumnRule, TableSchema, SchemaError, load_schema
from csvloader.validate import validate


def schema(**overrides) -> TableSchema:
    columns = overrides.pop("columns", None) or [
        ColumnRule(name="id", dtype="integer", required=True, unique=True, min=1),
        ColumnRule(name="email", dtype="string", required=True, regex=r"[^@]+@[^@]+\.\w+"),
        ColumnRule(name="plan", dtype="string", allowed=["free", "pro"]),
        ColumnRule(name="age", dtype="integer", min=18, max=120),
        ColumnRule(name="joined", dtype="date"),
        ColumnRule(name="active", dtype="boolean"),
    ]
    return TableSchema(table="t", columns=columns, **overrides)


def frame(rows):
    return pd.DataFrame(rows, dtype=str).fillna("")


def test_all_valid_rows_pass():
    result = validate(
        frame([{"id": "1", "email": "a@b.com", "plan": "pro",
                "age": "30", "joined": "2024-01-01", "active": "yes"}]),
        schema(),
    )
    assert len(result.clean) == 1
    assert result.rejects.empty
    assert result.reject_rate == 0.0


def test_missing_required_value_is_rejected():
    result = validate(
        frame([{"id": "1", "email": "", "plan": "pro",
                "age": "30", "joined": "2024-01-01", "active": "yes"}]),
        schema(),
    )
    assert len(result.rejects) == 1
    assert "required value is missing" in result.rejects.iloc[0]["_reasons"]


def test_bad_type_is_rejected():
    result = validate(
        frame([{"id": "abc", "email": "a@b.com", "plan": "pro",
                "age": "30", "joined": "2024-01-01", "active": "yes"}]),
        schema(),
    )
    assert len(result.rejects) == 1
    assert "not an integer" in result.rejects.iloc[0]["_reasons"]


def test_out_of_range_is_rejected():
    result = validate(
        frame([{"id": "1", "email": "a@b.com", "plan": "pro",
                "age": "12", "joined": "2024-01-01", "active": "yes"}]),
        schema(),
    )
    assert "below minimum" in result.rejects.iloc[0]["_reasons"]


def test_value_outside_allowed_list_is_rejected():
    result = validate(
        frame([{"id": "1", "email": "a@b.com", "plan": "platinum",
                "age": "30", "joined": "2024-01-01", "active": "yes"}]),
        schema(),
    )
    assert "not in allowed values" in result.rejects.iloc[0]["_reasons"]


def test_duplicate_unique_value_keeps_first_row():
    rows = [
        {"id": "1", "email": "a@b.com", "plan": "pro", "age": "30",
         "joined": "2024-01-01", "active": "yes"},
        {"id": "1", "email": "c@d.com", "plan": "pro", "age": "31",
         "joined": "2024-01-02", "active": "yes"},
    ]
    result = validate(frame(rows), schema())
    assert len(result.clean) == 1
    assert "duplicate value" in result.rejects.iloc[0]["_reasons"]


def test_bad_date_format_is_rejected():
    result = validate(
        frame([{"id": "1", "email": "a@b.com", "plan": "pro",
                "age": "30", "joined": "01/02/2024", "active": "yes"}]),
        schema(),
    )
    assert "date format" in result.rejects.iloc[0]["_reasons"]


def test_optional_blank_value_is_allowed():
    result = validate(
        frame([{"id": "1", "email": "a@b.com", "plan": "pro",
                "age": "", "joined": "2024-01-01", "active": "yes"}]),
        schema(),
    )
    assert len(result.clean) == 1
    assert pd.isna(result.clean.iloc[0]["age"])


def test_row_collects_every_failure_reason():
    result = validate(
        frame([{"id": "0", "email": "nope", "plan": "platinum",
                "age": "999", "joined": "bad", "active": "maybe"}]),
        schema(),
    )
    reasons = result.rejects.iloc[0]["_reasons"]
    assert reasons.count("|") >= 4


def test_reject_rate_and_source_line_are_reported():
    rows = [
        {"id": "1", "email": "a@b.com", "plan": "pro", "age": "30",
         "joined": "2024-01-01", "active": "yes"},
        {"id": "2", "email": "bad", "plan": "pro", "age": "30",
         "joined": "2024-01-01", "active": "yes"},
    ]
    result = validate(frame(rows), schema())
    assert result.reject_rate == 0.5
    # header is line 1, so the second data row is line 3
    assert result.rejects.iloc[0]["_source_line"] == 3


def test_missing_column_raises():
    with pytest.raises(ValueError, match="missing required column"):
        validate(frame([{"id": "1"}]), schema())


def test_unknown_type_in_schema_raises(tmp_path):
    path = tmp_path / "bad.yml"
    path.write_text("table: t\ncolumns:\n  id:\n    type: complex\n")
    with pytest.raises(SchemaError):
        load_schema(path)
