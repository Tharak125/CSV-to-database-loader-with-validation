import pandas as pd
import pytest

from csvloader.config import (
    ColumnRule,
    CrossColumnCheck,
    SchemaError,
    TableSchema,
    load_schema,
)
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


def row(**overrides):
    base = {"id": "1", "email": "a@b.com", "plan": "pro", "age": "30",
            "joined": "2024-01-01", "active": "yes"}
    base.update(overrides)
    return base


def test_all_valid_rows_pass():
    result = validate(frame([row()]), schema())
    assert len(result.clean) == 1
    assert result.rejects.empty
    assert result.reject_rate == 0.0


def test_missing_required_value_is_rejected():
    result = validate(frame([row(email="")]), schema())
    assert len(result.rejects) == 1
    assert "required value is missing" in result.rejects.iloc[0]["_reasons"]


def test_bad_type_is_rejected():
    result = validate(frame([row(id="abc")]), schema())
    assert len(result.rejects) == 1
    assert "not an integer" in result.rejects.iloc[0]["_reasons"]


def test_out_of_range_is_rejected():
    result = validate(frame([row(age="12")]), schema())
    assert "below minimum" in result.rejects.iloc[0]["_reasons"]


def test_value_outside_allowed_list_is_rejected():
    result = validate(frame([row(plan="platinum")]), schema())
    assert "not in allowed values" in result.rejects.iloc[0]["_reasons"]


def test_duplicate_unique_value_keeps_first_row():
    rows = [row(), row(email="c@d.com", age="31", joined="2024-01-02")]
    result = validate(frame(rows), schema())
    assert len(result.clean) == 1
    assert "duplicate value" in result.rejects.iloc[0]["_reasons"]


def test_bad_date_format_is_rejected():
    result = validate(frame([row(joined="01/02/2024")]), schema())
    assert "date format" in result.rejects.iloc[0]["_reasons"]


def test_optional_blank_value_is_allowed():
    result = validate(frame([row(age="")]), schema())
    assert len(result.clean) == 1
    assert pd.isna(result.clean.iloc[0]["age"])


def test_row_collects_every_failure_reason():
    result = validate(
        frame([row(id="0", email="nope", plan="platinum", age="999",
                   joined="bad", active="maybe")]),
        schema(),
    )
    reasons = result.rejects.iloc[0]["_reasons"]
    assert reasons.count("|") >= 4


def test_reject_rate_and_source_line_are_reported():
    rows = [row(), row(id="2", email="bad")]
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


# --- date bounds -----------------------------------------------------------


def test_date_bound_from_yaml_is_enforced(tmp_path):
    path = tmp_path / "dates.yml"
    path.write_text(
        "table: t\ncolumns:\n  joined:\n    type: date\n    min: 2020-01-01\n"
    )
    loaded = load_schema(path)
    result = validate(frame([{"joined": "2019-06-01"}, {"joined": "2021-06-01"}]),
                      loaded)
    assert len(result.clean) == 1
    assert "below minimum" in result.rejects.iloc[0]["_reasons"]


# --- cross-column checks ---------------------------------------------------


def compare_check(**overrides) -> CrossColumnCheck:
    fields = {"name": "age_below_max", "column": "age", "op": "<=", "value": 65}
    fields.update(overrides)
    return CrossColumnCheck(**fields)


def test_check_passing_row_is_clean():
    result = validate(frame([row(age="30")]), schema(checks=[compare_check()]))
    assert len(result.clean) == 1


def test_check_failure_rejects_the_row():
    result = validate(frame([row(age="70")]), schema(checks=[compare_check()]))
    assert len(result.rejects) == 1
    assert "age_below_max" in result.rejects.iloc[0]["_reasons"]
    assert result.issues["check: age_below_max"] == 1


def test_check_can_compare_two_columns():
    columns = [
        ColumnRule(name="start", dtype="date"),
        ColumnRule(name="end", dtype="date"),
    ]
    check = CrossColumnCheck(name="end_after_start", column="end", op=">=",
                             other="start")
    rows = [{"start": "2024-01-01", "end": "2024-06-01"},
            {"start": "2024-06-01", "end": "2024-01-01"}]
    result = validate(frame(rows), schema(columns=columns, checks=[check]))
    assert len(result.clean) == 1
    assert "end_after_start" in result.rejects.iloc[0]["_reasons"]


def test_when_clause_limits_the_check():
    check = compare_check(when_column="plan", when_values=["free"])
    result = validate(frame([row(plan="pro", age="70")]),
                      schema(checks=[check]))
    assert len(result.clean) == 1     # rule does not apply to pro


def test_present_op_makes_a_column_conditionally_required():
    check = CrossColumnCheck(name="paid_knows_age", column="age", op="present",
                             when_column="plan", when_values=["pro"])
    rows = [row(plan="pro", age=""), row(id="2", email="c@d.com", plan="free",
                                         age="")]
    result = validate(frame(rows), schema(checks=[check]))
    assert len(result.clean) == 1
    assert "paid_knows_age" in result.rejects.iloc[0]["_reasons"]


def test_check_skipped_when_its_column_already_failed():
    """One broken value should produce one reason, not two."""
    check = compare_check()
    result = validate(frame([row(age="abc")]), schema(checks=[check]))
    reasons = result.rejects.iloc[0]["_reasons"]
    assert "not an integer" in reasons
    assert "age_below_max" not in reasons


def test_custom_message_is_used():
    check = compare_check(message="age: must be 65 or under")
    result = validate(frame([row(age="70")]), schema(checks=[check]))
    assert "must be 65 or under" in result.rejects.iloc[0]["_reasons"]


def test_check_referencing_unknown_column_raises(tmp_path):
    path = tmp_path / "bad_check.yml"
    path.write_text(
        "table: t\n"
        "columns:\n  id:\n    type: integer\n"
        "checks:\n  - name: nope\n    column: ghost\n    op: '>'\n    value: 1\n"
    )
    with pytest.raises(SchemaError, match="unknown column"):
        load_schema(path)


def test_check_with_both_other_and_value_raises(tmp_path):
    path = tmp_path / "ambiguous.yml"
    path.write_text(
        "table: t\n"
        "columns:\n  a:\n    type: integer\n  b:\n    type: integer\n"
        "checks:\n  - name: ambiguous\n    column: a\n    op: '>'\n"
        "    other: b\n    value: 1\n"
    )
    with pytest.raises(SchemaError, match="exactly one"):
        load_schema(path)


def test_key_must_be_required_and_unique(tmp_path):
    path = tmp_path / "key.yml"
    path.write_text(
        "table: t\nkey: id\ncolumns:\n  id:\n    type: integer\n"
    )
    with pytest.raises(SchemaError, match="upsert key"):
        load_schema(path)
