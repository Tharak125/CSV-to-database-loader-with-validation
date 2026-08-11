"""Row-level validation: split a DataFrame into clean rows and rejected rows.

Every rejected row keeps its original source line number and a human-readable
reason, so a person can open rejects.csv and fix the file by hand.

Validation runs in two passes per row. Column rules come first (type, bounds,
pattern, uniqueness); cross-column checks run afterwards, against the coerced
values, so a rule can compare two dates without re-parsing either of them.
"""

import operator
import re
from datetime import datetime

import pandas as pd

from .config import ColumnRule, CrossColumnCheck, TableSchema

_OPS = {
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
    "==": operator.eq,
    "!=": operator.ne,
}


class ValidationResult:
    def __init__(self, clean: pd.DataFrame, rejects: pd.DataFrame, issues: dict):
        self.clean = clean
        self.rejects = rejects
        self.issues = issues          # {rule_name: count}

    @property
    def total(self) -> int:
        return len(self.clean) + len(self.rejects)

    @property
    def reject_rate(self) -> float:
        return len(self.rejects) / self.total if self.total else 0.0


def _is_blank(value) -> bool:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return True
    if pd.isna(value):
        return True
    return str(value).strip() == ""


def _coerce(value, rule: ColumnRule):
    """Return (coerced_value, error_or_None) where error is (rule_key, message)."""
    if _is_blank(value):
        return None, None

    text = str(value).strip()

    if rule.dtype == "string":
        return text, None

    if rule.dtype == "integer":
        try:
            # accept "42" and "42.0", reject "42.7"
            as_float = float(text)
            if as_float != int(as_float):
                raise ValueError
            return int(as_float), None
        except (ValueError, OverflowError):
            return None, (
                f"{rule.name}: bad integer",
                f"{rule.name}: '{text}' is not an integer",
            )

    if rule.dtype == "float":
        try:
            return float(text), None
        except ValueError:
            return None, (
                f"{rule.name}: bad number",
                f"{rule.name}: '{text}' is not a number",
            )

    if rule.dtype == "boolean":
        lowered = text.lower()
        if lowered in {"true", "t", "yes", "y", "1"}:
            return True, None
        if lowered in {"false", "f", "no", "n", "0"}:
            return False, None
        return None, (
            f"{rule.name}: bad boolean",
            f"{rule.name}: '{text}' is not a boolean",
        )

    if rule.dtype == "date":
        try:
            return datetime.strptime(text, rule.date_format).date().isoformat(), None
        except ValueError:
            return None, (
                f"{rule.name}: bad date",
                f"{rule.name}: '{text}' does not match date format "
                f"{rule.date_format}",
            )

    return text, None


def _check_constraints(value, rule: ColumnRule) -> list[tuple[str, str]]:
    """Constraints that apply once a value is present and correctly typed.

    Each error is (rule_key, message): the key groups failures in the summary,
    the message tells a person how to fix that specific row.
    """
    errors = []

    if rule.allowed and value not in rule.allowed:
        errors.append((
            f"{rule.name}: value not allowed",
            f"{rule.name}: '{value}' not in allowed values {rule.allowed}",
        ))

    if rule.regex is not None and not re.fullmatch(rule.regex, str(value)):
        errors.append((
            f"{rule.name}: pattern mismatch",
            f"{rule.name}: '{value}' does not match pattern {rule.regex}",
        ))

    if rule.min is not None and value < rule.min:
        errors.append((
            f"{rule.name}: below minimum",
            f"{rule.name}: {value} is below minimum {rule.min}",
        ))

    if rule.max is not None and value > rule.max:
        errors.append((
            f"{rule.name}: above maximum",
            f"{rule.name}: {value} is above maximum {rule.max}",
        ))

    return errors


def _run_check(
    check: CrossColumnCheck, record: dict, unusable: set[str]
) -> tuple[str, str] | None:
    """Evaluate one cross-column check against a row's coerced values.

    Returns an (rule_key, message) error, or None if the row satisfies the check
    or the check does not apply to it.
    """
    referenced = [check.column, check.other, check.when_column]
    if any(name in unusable for name in referenced if name is not None):
        # A column this check depends on already failed its own rules; a second
        # error about the same value would only add noise to the rejects file.
        return None

    if check.when_column is not None:
        if record.get(check.when_column) not in check.when_values:
            return None

    key = f"check: {check.name}"
    left = record.get(check.column)

    if check.op == "present":
        if left is None:
            return key, check.message or f"{check.name}: {check.describe()}"
        return None

    right = record.get(check.other) if check.other is not None else check.value
    if left is None or right is None:
        return None      # nothing to compare; column rules own missing values

    try:
        satisfied = _OPS[check.op](left, right)
    except TypeError:
        return (
            f"{key} (type mismatch)",
            f"{check.name}: cannot compare {left!r} to {right!r}",
        )

    if satisfied:
        return None

    detail = f"{check.name}: {left!r} fails '{check.describe()}'"
    return key, check.message or detail


def validate(df: pd.DataFrame, schema: TableSchema) -> ValidationResult:
    missing = [c for c in schema.column_names if c not in df.columns]
    if missing:
        raise ValueError(f"CSV is missing required column(s): {missing}")

    extra = [c for c in df.columns if c not in schema.column_names]
    if extra and not schema.allow_extra_columns:
        raise ValueError(f"CSV has unexpected column(s): {extra}")

    clean_rows, reject_rows = [], []
    issues: dict[str, int] = {}
    seen: dict[str, set] = {c.name: set() for c in schema.columns if c.unique}

    for position, (_, row) in enumerate(df.iterrows(), start=2):  # line 1 = header
        record, errors = {}, []
        unusable: set[str] = set()   # columns whose value cannot be trusted

        for rule in schema.columns:
            value, coerce_error = _coerce(row[rule.name], rule)

            if coerce_error:
                errors.append(coerce_error)
                record[rule.name] = None
                unusable.add(rule.name)
                continue

            if value is None:
                if rule.required:
                    errors.append((
                        f"{rule.name}: missing required value",
                        f"{rule.name}: required value is missing",
                    ))
                    unusable.add(rule.name)
                record[rule.name] = None
                continue

            column_errors = _check_constraints(value, rule)
            if column_errors:
                errors.extend(column_errors)
                unusable.add(rule.name)

            if rule.unique:
                if value in seen[rule.name]:
                    errors.append((
                        f"{rule.name}: duplicate value",
                        f"{rule.name}: duplicate value '{value}'",
                    ))
                else:
                    seen[rule.name].add(value)

            record[rule.name] = value

        for check in schema.checks:
            error = _run_check(check, record, unusable)
            if error:
                errors.append(error)

        if errors:
            for key, _ in errors:
                issues[key] = issues.get(key, 0) + 1
            rejected = dict(row)
            rejected["_source_line"] = position
            rejected["_reasons"] = " | ".join(message for _, message in errors)
            reject_rows.append(rejected)
        else:
            clean_rows.append(record)

    clean = pd.DataFrame(clean_rows, columns=schema.column_names)
    rejects = pd.DataFrame(reject_rows)
    return ValidationResult(clean, rejects, issues)
