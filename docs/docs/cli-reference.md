title: CLI Reference
description: Complete OracleTrace CLI reference with command syntax, options, workflows, and exit behavior.
keywords: oracletrace cli, oracle trace cli, python oracle trace cli, python trace command, --json option, --compare option, performance regression cli, execution trace command, call graph cli tool, command line profiler, terminal performance analysis, cat logo profiler, blackcat profiler
og_title: OracleTrace CLI Reference
og_description: Command syntax, options, workflows, and exit behavior for OracleTrace.

# CLI Reference

Complete command reference for OracleTrace.

## Command syntax

```bash
oracletrace <target> [--json OUTPUT.json] [--csv OUTPUT.csv] [--html OUTPUT.html] [--compare BASELINE.json]
oracletrace <target> [--ignore REGEX [REGEX ...]]
oracletrace <target> [--top NUMBER]
oracletrace <target> [--repeat NUMBER]
oracletrace <target> [--compare BASELINE.json] [--fail-on-regression] [--threshold PERCENT] [--only-regressions]
oracletrace --version
oracletrace run [options] -- pytest [pytest-args...]
oracletrace baseline save <target> <baseline.json> [options]
oracletrace baseline compare <baseline.json> <current.json> [--fail-on-regression] [--threshold PERCENT] [--only-regressions]
```

## Tracing a Python script

### Required argument

#### `target`

Path to the Python script you want to trace.

Example:

```bash
oracletrace my_app.py
```

## Running a command with `oracletrace run`

The `run` subcommand lets you trace commands like `pytest` instead of a single script.

```bash
oracletrace run [options] -- pytest [pytest-args...]
```

All standard OracleTrace options (`--json`, `--csv`, `--html`, `--compare`, `--fail-on-regression`, `--threshold`, `--ignore`, `--top`, `--repeat`) work with `run`. Use `--` to separate OracleTrace options from the command and its arguments.

Example:

```bash
oracletrace run --json trace.json -- pytest tests/ -x -v
```

### Behaviour

- OracleTrace starts tracing, then calls `pytest.main()` in-process with the provided arguments
- Trace data is captured across all user code exercised by the test suite
- When `--repeat N` (`N > 1`) is specified, the command runs `N` times and trace timings/call counts are aggregated by median across runs (skipping the single-run summary table, matching script mode)
- If `--fail-on-regression` is set and a regression is detected, the exit code is `2` regardless of the pytest exit code
- If no regression is detected, the command's exit code is propagated (if any repeated run exits non-zero, that exit code is returned)

## Managing baselines

Use baseline commands when CI should compare against a saved known-good trace without rerunning the baseline during every job.

### Save a baseline

```bash
oracletrace baseline save my_app.py baseline.json
```

`baseline save` traces the target script and writes a JSON baseline. Standard tracing options such as `--repeat`, `--ignore`, `--top`, `--csv`, and `--html` can be used.

Example:

```bash
oracletrace baseline save my_app.py baseline.json --repeat 50 --ignore ".*debug.*"
```

### Compare saved traces

```bash
oracletrace baseline compare baseline.json current.json --fail-on-regression --threshold 35
```

`baseline compare` compares two existing OracleTrace JSON files. This is useful when a stable baseline is stored as a release asset, repository fixture, or CI artifact.

## Optional arguments

### `--json`

Exports trace results to a JSON file.

```bash
oracletrace my_app.py --json run.json
```

Use this when you want to keep historical traces or compare later.

### `--csv`

Exports the trace results to a CSV file.

```bash
oracletrace my_app.py --csv run.csv
```

### `--html`

Exports the trace results to an interactive HTML file.

```bash
oracletrace my_app.py --html report.html
```

The generated report includes a standalone sortable table with function timing data and callees.

### `--compare`

Compares the current run against a previous JSON trace.

```bash
oracletrace my_app.py --json current.json --compare baseline.json
```

Comparison output includes:

- Functions with performance increase or decrease
- Newly added functions
- Removed functions

### `--fail-on-regression`

Makes OracleTrace return a non-zero exit code when a regression exceeds the configured threshold.

Use this together with `--compare`.

Example:

```bash
oracletrace my_app.py --json current.json --compare baseline.json --fail-on-regression --threshold 25
```

### `--threshold`

Sets the percentage threshold used with `--fail-on-regression`.

Default value: `5.0`

```bash
oracletrace my_app.py --compare baseline.json --fail-on-regression --threshold 25
```

### `--only-regressions`

Shows only the regressions in the diff output when comparing traces.

Use with `--compare`.

Default value: False

```bash
oracletrace my_app.py --compare baseline.json --only-regressions
```

### `--ignore`

Specify file paths and function names to ignore using regular expression syntax.

```bash
oracletrace my_app.py --ignore ".*test.*" ".*helpers.py:debug_.*"
```

The ignored files and functions will not appear in the summary table neither the logic flow output.

Ignore matching is applied on function keys in the form `relative_path.py:qualified_function_name`.

### `--top`

Limit the summary table output to a maximum number of results.

```bash
oracletrace my_app.py --top 10
```

### `--repeat`

Repeat the trace N times to reduce noise and improve comparison accuracy.

```bash
oracletrace my_app.py --repeat 5
```

### `--version`

Prints version information and exits with code 0.

```bash
oracletrace --version
```

## Exit behavior

| Exit code | Meaning |
|-----------|---------|
| `0` | Success |
| `1` | OracleTrace error (invalid arguments, missing files, etc.) **or** traced command error (e.g. pytest failures) when no regression is detected |
| `2` | Performance regression detected (`--fail-on-regression`) |

When `--fail-on-regression` finds a regression, exit code `2` takes priority over the traced command's exit code. Otherwise the traced command's exit code is propagated.

## Typical workflows

### Local development workflow

```bash
oracletrace app.py --json baseline.json
# change code
oracletrace app.py --json current.json --compare baseline.json
```

### CI regression workflow

```bash
oracletrace app.py --json current.json --compare baseline.json --fail-on-regression --threshold 10
```

Store `baseline.json` as a known-good artifact.

### CI regression workflow with baseline commands

```bash
# stable branch or release job
oracletrace baseline save app.py baseline.json --repeat 50

# pull request job
oracletrace app.py --json current.json --repeat 50
oracletrace baseline compare baseline.json current.json --fail-on-regression --threshold 35
```

This separates baseline creation from pull request validation and makes the comparison step independent of target execution.

### CI regression workflow with pytest

```bash
# Generate baseline from a stable branch
oracletrace run --repeat 5 --json baseline.json -- pytest tests/ -q

# Compare in a PR pipeline
oracletrace run --repeat 5 --json current.json --compare baseline.json --fail-on-regression --threshold 25 -- pytest tests/ -q
```

This enables OracleTrace to act as a performance guardrail in test pipelines without modifying test code.

## Tips

- Run from your project root so filtering focuses on your app code
- Keep baseline and current runs as similar as possible
- Use deterministic input data for reliable comparisons
