# CSV-to-Database Loader

A command-line tool that validates a CSV file against a YAML schema, loads the
clean rows into a database, and quarantines the bad rows with an explanation of
exactly what was wrong with each one.

The point is not moving data — `pandas.read_csv().to_sql()` is one line. The
point is what happens when the file is dirty: nothing silently becomes `NULL`,
nothing gets truncated, and a load that looks wrong gets blocked before it
reaches the table.

## What it does

| Stage | Behaviour |
| --- | --- |
| Read | Loads every column as text so the validator owns all type coercion |
| Validate | Checks each row against the schema and collects *all* failures for that row |
| Cross-check | Applies rules that span columns, e.g. "enterprise plans must have a lifetime value" |
| Quarantine | Writes rejected rows to `rejects.csv` with source line number and reasons |
| Guard | Blocks the load entirely if the reject rate exceeds the configured threshold |
| Trend | Compares this run's reject rate against the recent history and alerts on a spike |
| Load | Inserts clean rows into the target table (append, replace, or upsert) |
| Audit | Records every run in a `load_runs` table and writes a markdown report |

## Quickstart

```bash
git clone https://github.com/<your-username>/csv-to-db-loader.git
cd csv-to-db-loader

python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt

# Load a clean file
PYTHONPATH=src python -m csvloader \
  --csv data/customers_clean.csv \
  --schema config/customers.yml \
  --db-url sqlite:///output/warehouse.db
```

Sample files are included so the behaviour is visible immediately:

| File | Result |
| --- | --- |
| `data/customers_clean.csv` | All rows load, status `OK` |
| `data/customers_partial.csv` | 10 of 11 rows load, status `OK_WITH_REJECTS` |
| `data/customers_messy.csv` | 80% reject rate trips the guard, status `BLOCKED`, nothing loads |

Running the messy file:

```
====================================================
  Load run 2e867414
====================================================
  Source        : data/customers_messy.csv
  Target table  : customers
  Rows read     : 10
  Rows loaded   : 0
  Rows rejected : 8 (80.0%)
  Status        : BLOCKED
  Trend         : 4.2% baseline → ALERT
----------------------------------------------------
  Top validation failures:
        1  email: pattern mismatch
        1  full_name: missing required value
        1  signup_date: bad date
        1  age: below minimum
        1  plan: value not allowed
====================================================
```

The process exits with code `1` when a load is blocked, so it can be dropped
into a cron job or a scheduler step and fail loudly.

## Defining a schema

Validation rules live in YAML, not in Python, so adding a new feed means adding
a config file rather than changing code.

```yaml
table: customers
key: customer_id             # column matched on by --mode upsert
max_reject_rate: 0.20        # block the load above this failure rate
allow_extra_columns: true

columns:
  customer_id:
    type: integer
    required: true
    unique: true
    min: 1

  email:
    type: string
    required: true
    unique: true
    regex: "[^@\\s]+@[^@\\s]+\\.[A-Za-z]{2,}"

  signup_date:
    type: date
    date_format: "%Y-%m-%d"
    min: 2015-01-01

  plan:
    type: string
    allowed: ["free", "pro", "enterprise"]
```

### Supported rules

| Rule | Applies to | Meaning |
| --- | --- | --- |
| `type` | all | `string`, `integer`, `float`, `boolean`, `date` |
| `required` | all | Value must be present and non-blank |
| `unique` | all | No repeated value within the file |
| `min` / `max` | numbers, dates | Inclusive bounds |
| `allowed` | all | Value must appear in the list |
| `regex` | all | Value must fully match the pattern |
| `date_format` | dates | `strptime` format, defaults to `%Y-%m-%d` |

## Cross-column rules

A column rule can only see one value at a time. Anything that depends on two
columns — a date ordering, a plan-dependent minimum, a conditionally required
field — goes under `checks`:

```yaml
checks:
  - name: enterprise_has_value
    column: lifetime_value
    op: ">="
    value: 1000
    when:
      column: plan
      equals: enterprise
    message: "lifetime_value: enterprise accounts must be worth at least 1000"

  - name: end_after_start
    column: end_date
    op: ">="
    other: start_date          # compare against another column

  - name: paid_plans_know_age
    column: age
    op: present                # conditionally required
    when:
      column: plan
      in: ["pro", "enterprise"]
```

| Field | Meaning |
| --- | --- |
| `name` | Used to group failures in the summary; defaults to `check_1`, `check_2`, ... |
| `column` | The column being checked |
| `op` | `<`, `<=`, `>`, `>=`, `==`, `!=`, or `present` |
| `other` | Another column to compare against |
| `value` | A literal to compare against — give either `other` or `value`, not both |
| `when` | Optional gate: `{column: X, equals: Y}` or `{column: X, in: [Y, Z]}` |
| `message` | Optional wording for the rejects file, replacing the generated one |

Checks run after column rules, against the coerced values, so a date comparison
does not re-parse anything. If a column a check depends on already failed its
own rules, the check is skipped — one broken value produces one reason, not
two. Schema mistakes (unknown column, both `other` and `value`, bad operator)
raise at load time, not on row 40,000.

## Write modes

| Mode | Behaviour |
| --- | --- |
| `append` | Insert every clean row |
| `replace` | Empty the table, then insert. The table definition and its constraints survive |
| `upsert` | Insert new rows, update existing ones, matched on the schema `key` |

Upsert needs `key:` in the schema, naming a column declared `required: true`
and `unique: true`. On SQLite it runs as `INSERT ... ON CONFLICT DO UPDATE`
against a unique index; on other backends it deletes the matching keys and
re-inserts inside one transaction. Either way the run reports inserts and
updates separately:

```bash
PYTHONPATH=src python -m csvloader \
  --csv data/customers_clean.csv \
  --schema config/customers.yml \
  --mode upsert
```

```
  Rows loaded   : 4
  Rows updated  : 3
```

## Trend alerting

A feed that always rejects 3% of rows is healthy. The same feed rejecting 30%
is a story about something that changed upstream — but the per-run threshold
cannot tell the difference, because 30% may still sit under it.

Each run reads the last few rows of `load_runs` for the same table, averages
their reject rates, and flags the run when it exceeds `baseline * tolerance`:

```yaml
trend:
  window: 10                 # how many past runs form the baseline
  tolerance: 2.0             # alert above baseline * tolerance
```

The alert appears in the console output and the markdown report, and is stored
on the audit row. It is advisory by default; `--fail-on-trend` makes it exit
non-zero, and `--no-trend` skips the check. Nothing fires until there are at
least three previous runs, so a fresh database does not alert on itself, and a
jump smaller than one percentage point is ignored however large the ratio.

## CLI reference

| Flag | Default | Purpose |
| --- | --- | --- |
| `--csv` | required | Input CSV file |
| `--schema` | required | YAML schema file |
| `--db-url` | `sqlite:///warehouse.db` | SQLite path or any SQLAlchemy URL |
| `--mode` | `append` | `append`, `replace`, or `upsert` |
| `--rejects` | `output/rejects.csv` | Where rejected rows are written |
| `--report` | `output/report.md` | Where the markdown report is written |
| `--dry-run` | off | Validate and report without touching the database |
| `--fail-on-trend` | off | Exit non-zero when the reject rate spikes |
| `--no-trend` | off | Skip the trend check entirely |

Exit codes: `0` success, `1` load blocked (or trend alert with
`--fail-on-trend`), `2` bad schema, missing file, or unusable CSV.

## Rejected rows

Rejects keep every original column plus two extras, so the file can be handed
back to whoever owns the source data:

| `_source_line` | `_reasons` |
| --- | --- |
| 4 | `email: 'not-an-email' does not match pattern ...` |
| 5 | `full_name: required value is missing` |
| 9 | `customer_id: duplicate value '2'` |
| 12 | `lifetime_value: enterprise accounts must be worth at least 1000` |

A row is checked against every rule before it is rejected, so one pass surfaces
all of its problems rather than one at a time.

## Using PostgreSQL

SQLite needs nothing installed. Any other database goes through SQLAlchemy,
which is imported lazily and kept optional:

```bash
pip install "sqlalchemy>=2.0" psycopg2-binary

PYTHONPATH=src python -m csvloader \
  --csv data/customers_clean.csv \
  --schema config/customers.yml \
  --db-url postgresql+psycopg2://user:password@localhost:5432/warehouse
```

Do not commit real credentials — pass the URL from an environment variable.

## Project structure

```
csv-to-db-loader/
├── config/customers.yml        # validation rules
├── data/                       # sample CSVs (clean, partial, messy)
├── src/csvloader/
│   ├── __main__.py             # python -m csvloader
│   ├── config.py               # schema parsing: columns, checks, key, trend
│   ├── validate.py             # row-level validation engine
│   ├── db.py                   # SQLite / SQLAlchemy loading + audit table
│   ├── report.py               # console and markdown reports
│   └── cli.py                  # argument parsing and orchestration
├── tests/
│   ├── test_validate.py        # column rules and cross-column checks
│   └── test_db.py              # write modes, audit table, trend logic
└── .github/workflows/ci.yml    # runs tests on 3.10 and 3.12
```

## Tests

```bash
pytest -q
```

## Design notes

- **Everything is read as text first.** Letting pandas infer types is how a
  `customer_id` column silently becomes a float and `00123` becomes `123`.
- **Failures are grouped by rule, listed by row.** The summary answers "is this
  feed healthy?"; the rejects file answers "which row do I fix?".
- **The threshold is per-schema.** A reference feed can demand 0% failures while
  a noisy third-party feed tolerates 20%.
- **The audit table is the watchdog's memory.** Every run writes a row, and the
  trend check reads them back, so a feed is measured against its own history
  rather than one fixed number.
- **`replace` empties rather than drops.** `to_sql(if_exists="replace")` would
  recreate the table and silently discard its constraints and indexes.

## Possible extensions

- Chunked reading so a file larger than memory can still be validated
- Airflow or Prefect wrapper for scheduled feeds
- Per-column reject-rate trending, not just the whole-run rate
- Notification hook (email, Slack) on `BLOCKED` or trend alert
