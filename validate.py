"""Row-level validation: split a DataFrame into clean rows and rejected rows.

Every rejected row keeps its original source line number and a human-readable
reason, so a person can open rejects.csv and fix the file by hand.
"""

import re
from datetime import datetime

import pandas as pd

from .config import ColumnRule, TableSchema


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

        for rule in schema.columns:
            value, coerce_error = _coerce(row[rule.name], rule)

            if coerce_error:
                errors.append(coerce_error)
                record[rule.name] = None
                continue

            if value is None:
                if rule.required:
                    errors.append((
                        f"{rule.name}: missing required value",
                        f"{rule.name}: required value is missing",
                    ))
                record[rule.name] = None
                continue

            errors.extend(_check_constraints(value, rule))

            if rule.unique:
                if value in seen[rule.name]:
                    errors.append((
                        f"{rule.name}: duplicate value",
                        f"{rule.name}: duplicate value '{value}'",
                    ))
                else:
                    seen[rule.name].add(value)

            record[rule.name] = value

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
