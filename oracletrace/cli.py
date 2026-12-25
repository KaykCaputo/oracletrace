import os
import re
import sys
import csv
import json
import runpy
import argparse
from re import Pattern
from statistics import median
from dataclasses import asdict
from importlib.metadata import version
from argparse import ArgumentParser, Namespace
from typing import Any, Callable, Dict, List, Optional, Tuple
from json import JSONDecodeError

from .reporters import generate_html_report, generate_markdown_report
from .runner import execute_command, UnsupportedCommandError
from .compare import compare_traces, ComparisonData
from .display import print_comparison
from .git_baseline import GitBaselineError, get_baseline_from_git
from .tracer import Tracer, TracerData, TracerMetadata, FunctionData, FunctionAggregate


_MODULE_NAME: str = __name__.split(".")[0]


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "run":
        return _run_command(sys.argv[2:])
    if len(sys.argv) >= 2 and sys.argv[1] == "baseline":
        return _run_baseline_command(sys.argv[2:])
    return _run_target()


def _validate_top(top_str: Optional[str]) -> Tuple[Optional[int], Optional[int]]:
    if top_str is None:
        return None, None
    try:
        top = int(top_str)
        if top < 1:
            raise ValueError
    except ValueError:
        print(f"argument --top: invalid int value: '{top_str}'", file=sys.stderr)
        return None, 1
    return top, None


def _validate_repeat(repeat_str: Any) -> Tuple[int, Optional[int]]:
    try:
        repeat = int(repeat_str)
        if repeat < 1:
            raise ValueError
    except ValueError:
        print(f"argument --repeat: invalid int value: '{repeat_str}'", file=sys.stderr)
        return 0, 1
    return repeat, None


def _compile_ignore_patterns(
    patterns: Optional[List[str]],
) -> Tuple[Optional[List[Pattern]], Optional[int]]:
    if not patterns:
        return [], None
    compiled: List[Pattern] = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern))
        except re.error as e:
            print(f"Regex error: {pattern} -> {e}", file=sys.stderr)
            return None, 1
    return compiled, None


_BASE_PARSER: ArgumentParser = ArgumentParser(add_help=False)
_BASE_PARSER.add_argument("--json", help="Export trace result to JSON file")
_BASE_PARSER.add_argument("--csv", help="Export trace result to CSV file")
_BASE_PARSER.add_argument("--html", help="Export trace result to interactive HTML file")
_BASE_PARSER.add_argument("--markdown", help="Export a Markdown report (PR-comment / CI-summary ready)")
_BASE_PARSER.add_argument("--compare", help="Compare against previous trace JSON")
_BASE_PARSER.add_argument(
    "--get-baseline-from-branch",
    metavar="BRANCH",
    help="Retrieve or generate a baseline trace from a Git branch and compare against it",
)
_BASE_PARSER.add_argument(
    "--get-baseline-from-commit",
    metavar="COMMIT",
    help="Retrieve or generate a baseline trace from a Git commit and compare against it",
)
_BASE_PARSER.add_argument(
    "--ignore",
    metavar="REGEX",
    nargs="+",
    help="Space separated list of regex patterns for keys (file path and function name) to ignore.",
)
_BASE_PARSER.add_argument(
    "--top",
    metavar="NUMBER",
    help="Limits the number of functions shown in the summary table",
)
_BASE_PARSER.add_argument(
    "--fail-on-regression",
    action="store_true",
    help="Exit with a non-zero code when regression exceeds threshold.",
)
_BASE_PARSER.add_argument(
    "--threshold",
    type=float,
    default=5.0,
    help="Regression threshold percentage used with --fail-on-regression.",
)
_BASE_PARSER.add_argument(
    "--only-regressions",
    action="store_true",
    help="Hide functions which didn't run slower than baseline. Use with --compare",
)
_BASE_PARSER.add_argument(
    "--repeat",
    metavar="NUMBER",
    help="Number of times to repeat the trace run and aggregate results",
    default=1,
)

_BASELINE_SAVE_PARSER: ArgumentParser = ArgumentParser(add_help=False)
_BASELINE_SAVE_PARSER.add_argument("--csv", help="Export trace result to CSV file")
_BASELINE_SAVE_PARSER.add_argument("--html", help="Export trace result to interactive HTML file")
_BASELINE_SAVE_PARSER.add_argument("--markdown", help="Export a Markdown report (PR-comment / CI-summary ready)")
_BASELINE_SAVE_PARSER.add_argument(
    "--ignore",
    metavar="REGEX",
    nargs="+",
    help="Space separated list of regex patterns for keys (file path and function name) to ignore.",
)
_BASELINE_SAVE_PARSER.add_argument(
    "--top",
    metavar="NUMBER",
    help="Limits the number of functions shown in the summary table",
)
_BASELINE_SAVE_PARSER.add_argument(
    "--repeat",
    metavar="NUMBER",
    help="Number of times to repeat the trace run and aggregate results",
    default=1,
)


def _set_default(obj: Any) -> Any:
    if isinstance(obj, set):
        return list(obj)
    raise TypeError


def _export_results(
    data: TracerData,
    args: Namespace,
    comparison: Optional[ComparisonData] = None,
) -> None:
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(asdict(data), f, indent=4, default=_set_default)

    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as f:
            writer: csv.DictWriter = csv.DictWriter(
                f, fieldnames=["function", "total_time", "calls", "avg_time"]
            )
            writer.writeheader()
            for fn in data.functions:
                writer.writerow({
                    "function": fn.name,
                    "total_time": fn.total_time,
                    "calls": fn.call_count,
                    "avg_time": fn.avg_time,
                })

    if args.html:
        generate_html_report(data, args.html)
        print(f"HTML report generated: {os.path.abspath(args.html)}")

    if getattr(args, "markdown", None):
        generate_markdown_report(data, args.markdown, comparison=comparison, top=args.top)
        print(f"Markdown report generated: {os.path.abspath(args.markdown)}")


def _validate_baseline_sources(args: Namespace) -> Optional[int]:
    sources = [
        flag
        for flag, value in (
            ("--compare", getattr(args, "compare", None)),
            ("--get-baseline-from-branch", getattr(args, "get_baseline_from_branch", None)),
            ("--get-baseline-from-commit", getattr(args, "get_baseline_from_commit", None)),
        )
        if value
    ]
    if len(sources) > 1:
        print(
            f"error: cannot combine {', '.join(sources)}; specify only one baseline source.",
            file=sys.stderr,
        )
        return 1
    return None


def _load_comparison(
    data: TracerData,
    args: Namespace,
    *,
    target: Optional[str] = None,
    command: Optional[List[str]] = None,
) -> Tuple[Optional[int], Optional[ComparisonData]]:
    """Load the requested baseline (--compare or Git ref) and run the
    comparison. Returns (error_code, None) on any failure, (None, None) when no
    baseline was requested, or (None, comparison) on success. Pure of side
    effects beyond printing errors — the display and the exit-code gate live in
    the caller so exports can reuse the same comparison."""
    err = _validate_baseline_sources(args)
    if err is not None:
        return err, None

    branch = getattr(args, "get_baseline_from_branch", None)
    commit = getattr(args, "get_baseline_from_commit", None)

    if branch or commit:
        try:
            old_data: TracerData = get_baseline_from_git(
                cwd=os.getcwd(),
                branch=branch,
                commit=commit,
                target=target,
                command=command,
                ignore_patterns=getattr(args, "ignore", None),
                repeat=getattr(args, "repeat", 1) or 1,
            )
        except GitBaselineError as e:
            print(f"Git baseline error: {e}", file=sys.stderr)
            return 1, None
        comparison_result: ComparisonData = compare_traces(
            old_data,
            data,
            threshold=args.threshold,
        )
        return None, comparison_result

    if not args.compare:
        return None, None

    if not os.path.exists(args.compare):
        print(f"Compare file not found: {args.compare}", file=sys.stderr)
        return 1, None

    try:
        with open(args.compare, "r", encoding="utf-8") as f:
            loaded_data = json.load(f)
    except JSONDecodeError as e:
        print(f"Compare file contains invalid JSON: {e}", file=sys.stderr)
        return 1, None
    except OSError as e:
        print(f"Compare file read error: {e}", file=sys.stderr)
        return 1, None

    try:
        old_data = TracerData.from_dict(loaded_data)
    except (KeyError, TypeError, ValueError) as e:
        print(f"Compare file has invalid schema: {e}", file=sys.stderr)
        return 1, None

    comparison_result = compare_traces(
        old_data,
        data,
        threshold=args.threshold,
    )
    return None, comparison_result


def _report_comparison(comparison: ComparisonData, args: Namespace) -> Optional[int]:
    """Print the comparison and apply the regression gate."""
    print_comparison(comparison, only_regressions=args.only_regressions)

    if args.fail_on_regression and comparison.has_regression:
        print(
            f"Build failed: performance regression above {args.threshold:.2f}% detected.",
            file=sys.stderr,
        )
        return 2

    return None


def _compare_files(args: Namespace) -> int:
    if not os.path.exists(args.baseline):
        print(f"Baseline file not found: {args.baseline}", file=sys.stderr)
        return 1

    if not os.path.exists(args.current):
        print(f"Current trace file not found: {args.current}", file=sys.stderr)
        return 1

    with open(args.baseline, "r", encoding="utf-8") as f:
        baseline_data: TracerData = TracerData.from_dict(json.load(f))

    with open(args.current, "r", encoding="utf-8") as f:
        current_data: TracerData = TracerData.from_dict(json.load(f))

    comparison_result: ComparisonData = compare_traces(
        baseline_data,
        current_data,
        threshold=args.threshold,
    )
    print_comparison(comparison_result, only_regressions=args.only_regressions)

    if args.fail_on_regression and comparison_result.has_regression:
        print(
            f"Build failed: performance regression above {args.threshold:.2f}% detected.",
            file=sys.stderr,
        )
        return 2

    return 0


def _finish_trace(
    tracer: Tracer,
    args: Namespace,
    *,
    target: Optional[str] = None,
    command: Optional[List[str]] = None,
) -> Optional[int]:
    data = tracer.get_trace_data()
    err, comparison = _load_comparison(data, args, target=target, command=command)
    if err is not None:
        return err
    _export_results(data, args, comparison)
    tracer.show_results(args.top)
    if comparison is not None:
        return _report_comparison(comparison, args)
    return None


def _aggregate_repeated_runs(
    runs: int,
    run_once: Callable[[], Tuple[Tracer, TracerData, int]],
) -> Tuple[TracerData, Optional[Tracer], int]:
    """Run ``run_once`` ``runs`` times and median-aggregate when ``runs > 1``."""
    if runs == 1:
        tracer, data, exit_code = run_once()
        return data, tracer, exit_code

    aggs: Dict[str, FunctionAggregate] = {}
    wall_times: List[float] = []
    last_data: Optional[TracerData] = None
    final_exit: int = 0

    for _ in range(runs):
        _, run_data, run_exit = run_once()
        last_data = run_data
        if run_exit != 0:
            final_exit = run_exit
        wall_times.append(run_data.metadata.total_execution_time)
        for function_data in run_data.functions:
            if function_data.name not in aggs:
                aggs[function_data.name] = FunctionAggregate(name=function_data.name)
            aggs[function_data.name].add(function_data)

    assert last_data is not None
    aggregated = TracerData(
        metadata=TracerMetadata(
            root_path=last_data.metadata.root_path,
            total_functions=len(aggs),
            total_execution_time=median(wall_times),
        ),
        functions=[agg.to_function_data() for agg in aggs.values()],
    )
    return aggregated, None, final_exit


def _finalize_trace_data(
    data: TracerData,
    tracer: Optional[Tracer],
    args: Namespace,
    *,
    target: Optional[str] = None,
    command: Optional[List[str]] = None,
) -> Optional[int]:
    """Export, optionally display, and compare trace data."""
    if tracer is not None:
        return _finish_trace(tracer, args, target=target, command=command)

    err, comparison = _load_comparison(data, args, target=target, command=command)
    if err is not None:
        return err
    _export_results(data, args, comparison)
    if comparison is not None:
        return _report_comparison(comparison, args)
    return None


def _trace_script(
    target: str, args: Namespace
) -> Tuple[Optional[int], Optional[TracerData], Optional[Tracer], int]:
    top, err = _validate_top(args.top)
    if err is not None:
        return err, None, None, 0
    args.top = top

    repeat, err = _validate_repeat(args.repeat)
    if err is not None:
        return err, None, None, 0
    args.repeat = repeat

    ignore_patterns, err = _compile_ignore_patterns(args.ignore)
    if err is not None:
        return err, None, None, 0

    if not os.path.exists(target):
        print(f"Target not found: {target}", file=sys.stderr)
        return 1, None, None, 0

    target = os.path.abspath(target)
    target_dir: str = os.path.dirname(target)
    sys.path.insert(0, target_dir)

    root: str = os.getcwd()

    def run_trace() -> Tuple[Tracer, TracerData, int]:
        _tracer: Tracer = Tracer(root, ignore_patterns=ignore_patterns)
        _tracer.start()
        script_exit: int = 0
        try:
            runpy.run_path(target, run_name="__main__")
        except SystemExit as exc:
            # The script called sys.exit(). Reporting and exports must still
            # run; the script's own exit code is surfaced at the very end.
            if exc.code is None:
                script_exit = 0
            elif isinstance(exc.code, int):
                script_exit = exc.code
            else:  # sys.exit("message") prints to stderr and exits 1
                print(exc.code, file=sys.stderr)
                script_exit = 1
        finally:
            _tracer.stop()
        return _tracer, _tracer.get_trace_data(), script_exit

    data, tracer, script_exit = _aggregate_repeated_runs(args.repeat, run_trace)
    return None, data, tracer, script_exit


def _run_target() -> int:
    parser: ArgumentParser = ArgumentParser(
        prog=_MODULE_NAME,
        description="OracleTrace - Lightweight execution tracer for Python projects",
        epilog="Subcommands:\n  run  Run a command (pytest, python script.py, python -m module) with tracing. See 'oracletrace run --help'.",
        parents=[_BASE_PARSER],
    )
    parser.add_argument("target", help="Python script to trace")
    parser.add_argument(
        "--version",
        action="version",
        help="Print version information then exit with a zero code",
        version=f"%(prog)s {version(_MODULE_NAME)}",
    )

    args: Namespace = parser.parse_args()

    err = _validate_baseline_sources(args)
    if err is not None:
        return err

    err, data, tracer, script_exit = _trace_script(args.target, args)
    if err is not None:
        return err

    assert data is not None
    exit_code = _finalize_trace_data(data, tracer, args, target=args.target)
    return exit_code if exit_code is not None else script_exit


def _run_baseline_command(argv: List[str]) -> int:
    parser: ArgumentParser = ArgumentParser(
        prog=f"{_MODULE_NAME} baseline",
        description="Create and compare OracleTrace baseline files",
    )
    subparsers = parser.add_subparsers(dest="baseline_command", required=True)

    save_parser = subparsers.add_parser(
        "save",
        parents=[_BASELINE_SAVE_PARSER],
        help="Trace a Python script and save the result as a baseline JSON file",
    )
    save_parser.add_argument("target", help="Python script to trace")
    save_parser.add_argument("output", help="Baseline JSON file to write")

    compare_parser = subparsers.add_parser(
        "compare",
        help="Compare two saved OracleTrace JSON files",
    )
    compare_parser.add_argument("baseline", help="Baseline JSON file")
    compare_parser.add_argument("current", help="Current trace JSON file")
    compare_parser.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="Exit with a non-zero code when regression exceeds threshold.",
    )
    compare_parser.add_argument(
        "--threshold",
        type=float,
        default=5.0,
        help="Regression threshold percentage used with --fail-on-regression.",
    )
    compare_parser.add_argument(
        "--only-regressions",
        action="store_true",
        help="Hide functions which didn't run slower than baseline.",
    )

    args: Namespace = parser.parse_args(argv)

    if args.baseline_command == "compare":
        return _compare_files(args)

    args.json = args.output
    err, data, tracer, script_exit = _trace_script(args.target, args)
    if err is not None:
        return err

    assert data is not None
    _export_results(data, args)
    print(f"Baseline saved: {os.path.abspath(args.output)}")
    if tracer is not None:
        tracer.show_results(args.top)
    return script_exit


def _run_command(argv: List[str]) -> int:
    parser: ArgumentParser = ArgumentParser(
        prog=f"{_MODULE_NAME} run",
        description="Run a command with OracleTrace tracing",
        parents=[_BASE_PARSER],
    )
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="Command to run. Supported: pytest, python <script.py>, "
        "python -m <module>, <script.py>. "
        "Use -- to separate oracletrace options from the command.",
    )

    parsed: Namespace = parser.parse_args(argv)

    if parsed.command and parsed.command[0] == "--":
        parsed.command = parsed.command[1:]

    if not parsed.command:
        print(
            "error: no command specified. "
            "Usage: oracletrace run [options] -- <command> [args...]",
            file=sys.stderr,
        )
        return 1

    err = _validate_baseline_sources(parsed)
    if err is not None:
        return err

    top, err = _validate_top(parsed.top)
    if err is not None:
        return err
    parsed.top = top

    repeat, err = _validate_repeat(parsed.repeat)
    if err is not None:
        return err
    parsed.repeat = repeat

    ignore_patterns, err = _compile_ignore_patterns(parsed.ignore)
    if err is not None:
        return err

    root: str = os.getcwd()

    def run_once() -> Tuple[Tracer, TracerData, int]:
        _tracer: Tracer = Tracer(root, ignore_patterns=ignore_patterns)
        _tracer.start()
        try:
            cmd_exit: int = execute_command(parsed.command)
        finally:
            _tracer.stop()
        return _tracer, _tracer.get_trace_data(), cmd_exit

    try:
        data, tracer, program_exit = _aggregate_repeated_runs(parsed.repeat, run_once)
    except UnsupportedCommandError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    exit_code = _finalize_trace_data(data, tracer, parsed, command=parsed.command)
    return exit_code if exit_code is not None else program_exit


if __name__ == "__main__":
    sys.exit(main())
