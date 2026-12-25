"""Automatic Git baseline retrieval and generation for OracleTrace.

Resolves a branch or commit reference to a commit SHA, checks a local cache
stored under ``<git-common-dir>/oracletrace/baselines/`` (so the working tree
stays clean), and automatically generates the baseline trace in a detached
temporary ``git worktree`` when no cached baseline exists yet.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from json import JSONDecodeError
from pathlib import Path
from typing import List, Optional, Sequence

from .tracer import TracerData


class GitBaselineError(Exception):
    """Raised when a Git baseline cannot be resolved or generated."""


def _run_git(args: Sequence[str], cwd: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise GitBaselineError("git executable not found on PATH.") from exc


def get_repo_root(cwd: str) -> str:
    """Return the absolute path to the Git repository root containing ``cwd``."""
    proc = _run_git(["rev-parse", "--show-toplevel"], cwd=cwd)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise GitBaselineError(
            f"Not inside a Git repository: {cwd}. "
            "Git baseline flags require a Git working tree."
        )
    return os.path.realpath(proc.stdout.strip())


def get_git_common_dir(repo_root: str) -> str:
    """Return the resolved ``--git-common-dir`` path for cache storage."""
    proc = _run_git(["rev-parse", "--git-common-dir"], cwd=repo_root)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise GitBaselineError("Could not determine Git common directory.")
    raw = proc.stdout.strip()
    if os.path.isabs(raw):
        return os.path.realpath(raw)
    return os.path.realpath(os.path.join(repo_root, raw))


def resolve_git_ref(
    repo_root: str,
    *,
    branch: Optional[str] = None,
    commit: Optional[str] = None,
) -> str:
    """Resolve a branch name or commit-ish to a full 40-character commit SHA."""
    if branch and commit:
        raise GitBaselineError(
            "Specify only one of --get-baseline-from-branch or --get-baseline-from-commit."
        )

    if branch is not None:
        ref = branch.strip()
        if not ref or ref.startswith("-"):
            raise GitBaselineError(f"Invalid Git branch name: {branch!r}")
        candidates = [
            f"refs/heads/{ref}^{{commit}}",
            f"refs/remotes/origin/{ref}^{{commit}}",
            f"{ref}^{{commit}}",
        ]
        for candidate in candidates:
            proc = _run_git(["rev-parse", "--verify", "--quiet", candidate], cwd=repo_root)
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        raise GitBaselineError(f"Git branch not found: {branch}")

    if commit is not None:
        ref = commit.strip()
        if not ref or ref.startswith("-"):
            raise GitBaselineError(f"Invalid Git commit reference: {commit!r}")
        proc = _run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo_root)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
        raise GitBaselineError(f"Git commit not found: {commit}")

    raise GitBaselineError("No Git branch or commit specified.")


def _cache_file_path(
    git_common_dir: str,
    commit_sha: str,
    *,
    mode: str,
    rel_cwd: str,
    target: Optional[str] = None,
    command: Optional[Sequence[str]] = None,
    ignore_patterns: Optional[Sequence[str]] = None,
    repeat: int = 1,
) -> Path:
    payload = {
        "mode": mode,
        "rel_cwd": rel_cwd,
        "target": target,
        "command": list(command) if command is not None else None,
        "ignore": list(ignore_patterns) if ignore_patterns else [],
        "repeat": repeat,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    return Path(git_common_dir) / "oracletrace" / "baselines" / f"{commit_sha}_{digest}.json"


def _load_cached_trace(cache_path: Path) -> Optional[TracerData]:
    if not cache_path.is_file():
        return None
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        return TracerData.from_dict(loaded)
    except (OSError, JSONDecodeError, KeyError, TypeError, ValueError):
        return None


def _build_subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    package_parent = str(Path(__file__).resolve().parent.parent)
    existing = env.get("PYTHONPATH", "")
    parts = [p for p in existing.split(os.pathsep) if p] if existing else []
    if package_parent not in parts:
        env["PYTHONPATH"] = os.pathsep.join([package_parent, *parts])
    return env


def _map_target_into_worktree(
    target: str,
    cwd: str,
    repo_root: str,
    worktree_root: str,
) -> str:
    abs_target = os.path.realpath(os.path.join(cwd, target))
    try:
        inside_repo = os.path.commonpath([repo_root, abs_target]) == repo_root
    except ValueError:
        inside_repo = False

    if not inside_repo:
        return abs_target

    rel_from_repo = os.path.relpath(abs_target, repo_root)
    mapped = os.path.join(worktree_root, rel_from_repo)
    if not os.path.exists(mapped):
        raise GitBaselineError(
            f"Target script '{rel_from_repo}' does not exist in the baseline revision."
        )
    return mapped


def get_baseline_from_git(
    *,
    cwd: str,
    branch: Optional[str] = None,
    commit: Optional[str] = None,
    target: Optional[str] = None,
    command: Optional[Sequence[str]] = None,
    ignore_patterns: Optional[Sequence[str]] = None,
    repeat: int = 1,
) -> TracerData:
    """Retrieve a cached baseline trace for a Git ref, generating it if absent.

    When generating a baseline, checks out ``commit_sha`` into a temporary
    detached ``git worktree`` (leaving the caller's working tree untouched) and
    executes OracleTrace inside that worktree to produce the baseline JSON.
    """
    if (target is None) == (command is None):
        raise GitBaselineError("Exactly one of target or command must be provided.")

    real_cwd = os.path.realpath(cwd)
    repo_root = get_repo_root(real_cwd)
    commit_sha = resolve_git_ref(repo_root, branch=branch, commit=commit)
    git_common_dir = get_git_common_dir(repo_root)

    rel_cwd = os.path.relpath(real_cwd, repo_root)
    mode = "target" if target is not None else "run"
    cache_target: Optional[str] = None
    if target is not None:
        abs_target = os.path.realpath(os.path.join(real_cwd, target))
        try:
            if os.path.commonpath([repo_root, abs_target]) == repo_root:
                cache_target = os.path.relpath(abs_target, repo_root)
            else:
                cache_target = abs_target
        except ValueError:
            cache_target = abs_target

    cache_path = _cache_file_path(
        git_common_dir,
        commit_sha,
        mode=mode,
        rel_cwd=rel_cwd,
        target=cache_target,
        command=command,
        ignore_patterns=ignore_patterns,
        repeat=repeat,
    )

    cached = _load_cached_trace(cache_path)
    if cached is not None:
        return cached

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="oracletrace-git-baseline-") as tmp_dir:
        worktree_path = os.path.join(tmp_dir, "worktree")
        output_json = os.path.join(tmp_dir, "baseline.json")

        add_proc = _run_git(
            ["worktree", "add", "--detach", worktree_path, commit_sha],
            cwd=repo_root,
        )
        if add_proc.returncode != 0:
            detail = (add_proc.stderr or add_proc.stdout).strip()
            raise GitBaselineError(
                f"Failed to create temporary git worktree for {commit_sha[:12]}: {detail}"
            )

        try:
            worktree_cwd = (
                worktree_path
                if rel_cwd == "."
                else os.path.join(worktree_path, rel_cwd)
            )
            if not os.path.isdir(worktree_cwd):
                raise GitBaselineError(
                    f"Working directory '{rel_cwd}' does not exist in commit {commit_sha[:12]}."
                )

            cmd: List[str] = [sys.executable, "-m", "oracletrace"]
            if target is not None:
                mapped_target = _map_target_into_worktree(
                    target, real_cwd, repo_root, worktree_path
                )
                cmd.extend([mapped_target, "--json", output_json])
                if repeat > 1:
                    cmd.extend(["--repeat", str(repeat)])
                if ignore_patterns:
                    cmd.append("--ignore")
                    cmd.extend(ignore_patterns)
            else:
                assert command is not None
                cmd.extend(["run", "--json", output_json])
                if repeat > 1:
                    cmd.extend(["--repeat", str(repeat)])
                if ignore_patterns:
                    cmd.append("--ignore")
                    cmd.extend(ignore_patterns)
                cmd.append("--")
                cmd.extend(command)

            run_proc = subprocess.run(
                cmd,
                cwd=worktree_cwd,
                env=_build_subprocess_env(),
                capture_output=True,
                text=True,
                check=False,
            )
            if not os.path.isfile(output_json):
                detail = (run_proc.stderr or run_proc.stdout).strip()
                raise GitBaselineError(
                    f"Failed to generate baseline trace for {commit_sha[:12]} "
                    f"(exit code {run_proc.returncode}): {detail}"
                )

            try:
                with open(output_json, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                baseline_data = TracerData.from_dict(loaded)
            except (OSError, JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                raise GitBaselineError(
                    f"Generated baseline trace for {commit_sha[:12]} is invalid: {exc}"
                ) from exc

            # Persist atomically into the local cache.
            tmp_cache = cache_path.with_suffix(f".{os.getpid()}.tmp")
            try:
                with open(tmp_cache, "w", encoding="utf-8") as f:
                    json.dump(loaded, f, indent=4)
                os.replace(tmp_cache, cache_path)
            except OSError:
                if tmp_cache.exists():
                    try:
                        tmp_cache.unlink()
                    except OSError:
                        pass

            return baseline_data
        finally:
            _run_git(["worktree", "remove", "--force", worktree_path], cwd=repo_root)
