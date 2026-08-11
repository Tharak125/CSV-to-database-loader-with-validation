"""Load and sanity-check the YAML schema that drives validation.

Everything a feed needs lives here: column rules, cross-column checks, the
upsert key, and the trend-alerting window. A malformed schema raises
`SchemaError` at load time rather than failing on row 40,000.
"""

from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

SUPPORTED_TYPES = {"string", "integer", "float", "boolean", "date"}
COMPARISON_OPS = {"<", "<=", ">", ">=", "==", "!="}
CHECK_OPS = COMPARISON_OPS | {"present"}


class SchemaError(Exception):
    """Raised when the schema file itself is malformed."""


def _comparable(value: Any) -> Any:
    """Normalise a YAML literal so it can be compared to a validated value.

    YAML parses `2020-01-01` into a `datetime.date`, but the validator carries
    dates as ISO strings, and ISO strings sort chronologically. Converting here
    means bounds and check literals compare correctly instead of raising
    TypeError on the first row that uses them.
    """
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


@dataclass
class ColumnRule:
    name: str
    dtype: str = "string"
    required: bool = False      # value must be present (not null/empty)
    unique: bool = False
    min: Any = None
    max: Any = None
    allowed: list = field(default_factory=list)
    regex: str | None = None
    date_format: str = "%Y-%m-%d"


@dataclass
class CrossColumnCheck:
    """A rule that compares one column against another column or a literal.

    Optionally gated on a `when` clause, which is how a rule like "enterprise
    customers must have a lifetime value" is expressed without code.
    """

    name: str
    column: str
    op: str
    other: str | None = None            # compare against another column...
    value: Any = None                   # ...or against a literal
    when_column: str | None = None
    when_values: list = field(default_factory=list)
    message: str | None = None

    def describe(self) -> str:
        if self.op == "present":
            text = f"{self.column} must be present"
        else:
            target = self.other if self.other is not None else repr(self.value)
            text = f"{self.column} {self.op} {target}"
        if self.when_column is not None:
            text += f" when {self.when_column} is in {self.when_values}"
        return text


@dataclass
class TableSchema:
    table: str
    columns: list[ColumnRule]
    max_reject_rate: float = 0.10   # watchdog threshold: fail the run above this
    allow_extra_columns: bool = True
    checks: list[CrossColumnCheck] = field(default_factory=list)
    key: str | None = None          # column used by --mode upsert
    trend_window: int = 10          # how many past runs form the baseline
    trend_tolerance: float = 2.0    # alert above baseline * tolerance

    @property
    def column_names(self) -> list[str]:
        return [c.name for c in self.columns]

    def rule(self, name: str) -> ColumnRule | None:
        for column in self.columns:
            if column.name == name:
                return column
        return None


def _parse_columns(raw_columns: dict) -> list[ColumnRule]:
    columns = []
    for name, rules in raw_columns.items():
        rules = rules or {}
        dtype = rules.get("type", "string")
        if dtype not in SUPPORTED_TYPES:
            raise SchemaError(
                f"Column '{name}': unsupported type '{dtype}'. "
                f"Supported: {sorted(SUPPORTED_TYPES)}"
            )
        columns.append(
            ColumnRule(
                name=name,
                dtype=dtype,
                required=rules.get("required", False),
                unique=rules.get("unique", False),
                min=_comparable(rules.get("min")),
                max=_comparable(rules.get("max")),
                allowed=[_comparable(v) for v in (rules.get("allowed") or [])],
                regex=rules.get("regex"),
                date_format=rules.get("date_format", "%Y-%m-%d"),
            )
        )
    return columns


def _parse_when(name: str, when: Any, known: list[str]) -> tuple[str | None, list]:
    if not when:
        return None, []
    if not isinstance(when, dict):
        raise SchemaError(f"Check '{name}': 'when' must be a mapping.")

    column = when.get("column")
    if column not in known:
        raise SchemaError(
            f"Check '{name}': 'when.column' refers to unknown column '{column}'."
        )

    if "equals" in when:
        return column, [_comparable(when["equals"])]
    if "in" in when:
        values = when["in"]
        if not isinstance(values, list) or not values:
            raise SchemaError(f"Check '{name}': 'when.in' must be a non-empty list.")
        return column, [_comparable(v) for v in values]

    raise SchemaError(f"Check '{name}': 'when' needs either 'equals' or 'in'.")


def _parse_checks(raw_checks: Any, known: list[str]) -> list[CrossColumnCheck]:
    if raw_checks is None:
        return []
    if not isinstance(raw_checks, list):
        raise SchemaError("'checks' must be a list of rules.")

    checks = []
    for index, item in enumerate(raw_checks, start=1):
        if not isinstance(item, dict):
            raise SchemaError(f"Check #{index} must be a mapping.")

        name = item.get("name") or f"check_{index}"
        column = item.get("column")
        if column not in known:
            raise SchemaError(
                f"Check '{name}': 'column' refers to unknown column '{column}'."
            )

        op = item.get("op")
        if op not in CHECK_OPS:
            raise SchemaError(
                f"Check '{name}': unsupported op '{op}'. "
                f"Supported: {sorted(CHECK_OPS)}"
            )

        other = item.get("other")
        has_value = "value" in item

        if op == "present":
            if other is not None or has_value:
                raise SchemaError(
                    f"Check '{name}': op 'present' takes neither 'other' nor 'value'."
                )
        else:
            if (other is None) == (not has_value):
                raise SchemaError(
                    f"Check '{name}': give exactly one of 'other' (another column) "
                    "or 'value' (a literal)."
                )
            if other is not None and other not in known:
                raise SchemaError(
                    f"Check '{name}': 'other' refers to unknown column '{other}'."
                )

        when_column, when_values = _parse_when(name, item.get("when"), known)

        checks.append(
            CrossColumnCheck(
                name=name,
                column=column,
                op=op,
                other=other,
                value=_comparable(item.get("value")),
                when_column=when_column,
                when_values=when_values,
                message=item.get("message"),
            )
        )
    return checks


def load_schema(path: str | Path) -> TableSchema:
    path = Path(path)
    if not path.exists():
        raise SchemaError(f"Schema file not found: {path}")

    raw = yaml.safe_load(path.read_text()) or {}

    if "table" not in raw:
        raise SchemaError("Schema must define a 'table' name.")
    if not raw.get("columns"):
        raise SchemaError("Schema must define at least one column.")

    columns = _parse_columns(raw["columns"])
    names = [c.name for c in columns]
    checks = _parse_checks(raw.get("checks"), names)

    key = raw.get("key")
    if key is not None:
        rule = next((c for c in columns if c.name == key), None)
        if rule is None:
            raise SchemaError(f"'key' refers to unknown column '{key}'.")
        if not (rule.required and rule.unique):
            raise SchemaError(
                f"Column '{key}' is the upsert key, so it must be declared "
                "'required: true' and 'unique: true'."
            )

    trend = raw.get("trend") or {}
    if not isinstance(trend, dict):
        raise SchemaError("'trend' must be a mapping with 'window' and 'tolerance'.")

    return TableSchema(
        table=raw["table"],
        columns=columns,
        max_reject_rate=float(raw.get("max_reject_rate", 0.10)),
        allow_extra_columns=bool(raw.get("allow_extra_columns", True)),
        checks=checks,
        key=key,
        trend_window=int(trend.get("window", 10)),
        trend_tolerance=float(trend.get("tolerance", 2.0)),
    )
