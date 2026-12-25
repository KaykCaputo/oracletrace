"""Tests for automatic Git branch/commit baseline retrieval and comparison."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import List

import pytest

from oracletrace.cli import main
from oracletrace.git_baseline import (
    GitBaselineError,
    get_baseline_from_git,
    get_git_common_dir,
    resolve_git_ref,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


@pytest.fixture
def sample_git_repo(tmp_path: Path) -> dict[str, object]:
    """Create a temporary Git repo with a fast baseline branch and slower feature branch."""
    repo = tmp_path / "demo_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    script = repo / "app.py"
    script.write_text(
        "import time\n"
        "def work():\n"
        "    time.sleep(0.005)\n"
        "work()\n",
        encoding="utf-8",
    )
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "initial fast version")
    main_sha = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "-b", "feature/slower")
    script.write_text(
        "import time\n"
        "def work():\n"
        "    time.sleep(0.04)\n"
        "work()\n",
        encoding="utf-8",
    )
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "slower version")
    feature_sha = _git(repo, "rev-parse", "HEAD")

    return {
        "repo": repo,
        "script": script,
        "main_sha": main_sha,
        "feature_sha": feature_sha,
    }


def _run_cli(monkeypatch: pytest.MonkeyPatch, cwd: Path, argv: List[str]) -> int:
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(sys, "argv", ["oracletrace", *argv])
    return main()


def test_get_baseline_from_branch_generates_and_caches_without_dirtying_repo(
    sample_git_repo,
):
    repo: Path = sample_git_repo["repo"]
    main_sha: str = sample_git_repo["main_sha"]

    # Leave an uncommitted change in the working tree to prove worktree isolation.
    dirty_marker = repo / "untracked_note.txt"
    dirty_marker.write_text("do not touch", encoding="utf-8")

    baseline = get_baseline_from_git(cwd=str(repo), branch="main", target="app.py")
    func_names = [f.name for f in baseline.functions]
    assert any(name.endswith("app.py:work") for name in func_names)

    # Working tree still on feature/slower with untracked file untouched and no extra files.
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "feature/slower"
    assert dirty_marker.read_text(encoding="utf-8") == "do not touch"
    status_lines = _git(repo, "status", "--porcelain").splitlines()
    assert status_lines == ["?? untracked_note.txt"]

    # Cache file exists under .git/oracletrace/baselines/ and is reused on second call.
    common_dir = Path(get_git_common_dir(str(repo)))
    cached_files = list((common_dir / "oracletrace" / "baselines").glob(f"{main_sha}_*.json"))
    assert len(cached_files) == 1

    # Second call should load from cache without spawning a worktree.
    baseline_cached = get_baseline_from_git(cwd=str(repo), branch="main", target="app.py")
    assert baseline_cached.metadata == baseline.metadata
    assert [(f.name, f.total_time) for f in baseline_cached.functions] == [
        (f.name, f.total_time) for f in baseline.functions
    ]


def test_cli_get_baseline_from_branch_detects_regression_and_fails(
    sample_git_repo, monkeypatch, capsys
):
    repo: Path = sample_git_repo["repo"]

    rc = _run_cli(
        monkeypatch,
        repo,
        [
            "app.py",
            "--get-baseline-from-branch",
            "main",
            "--fail-on-regression",
            "--threshold",
            "20",
        ],
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert "performance regression above 20.00% detected" in captured.err


def test_cli_get_baseline_from_commit_supports_short_sha_and_run_subcommand(
    sample_git_repo, monkeypatch, capsys
):
    repo: Path = sample_git_repo["repo"]
    main_sha: str = sample_git_repo["main_sha"]

    rc = _run_cli(
        monkeypatch,
        repo,
        [
            "run",
            "--get-baseline-from-commit",
            main_sha[:7],
            "--fail-on-regression",
            "--threshold",
            "20",
            "--",
            "python",
            "app.py",
        ],
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert "performance regression above 20.00% detected" in captured.err


def test_cli_rejects_conflicting_baseline_flags(sample_git_repo, monkeypatch, capsys):
    repo: Path = sample_git_repo["repo"]
    rc = _run_cli(
        monkeypatch,
        repo,
        [
            "app.py",
            "--get-baseline-from-branch",
            "main",
            "--get-baseline-from-commit",
            "HEAD",
        ],
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "cannot combine" in captured.err

    rc2 = _run_cli(
        monkeypatch,
        repo,
        [
            "app.py",
            "--compare",
            "baseline.json",
            "--get-baseline-from-branch",
            "main",
        ],
    )
    captured2 = capsys.readouterr()
    assert rc2 == 1
    assert "cannot combine" in captured2.err


def test_git_baseline_errors_for_missing_ref_non_repo_and_missing_target(
    sample_git_repo, tmp_path, monkeypatch, capsys
):
    repo: Path = sample_git_repo["repo"]

    # 1. Missing branch
    rc = _run_cli(
        monkeypatch,
        repo,
        ["app.py", "--get-baseline-from-branch", "nonexistent-branch-xyz"],
    )
    assert rc == 1
    assert "Git branch not found" in capsys.readouterr().err

    # 2. Missing commit
    rc = _run_cli(
        monkeypatch,
        repo,
        ["app.py", "--get-baseline-from-commit", "deadbeefdeadbeef"],
    )
    assert rc == 1
    assert "Git commit not found" in capsys.readouterr().err

    # 3. Option-like ref rejected
    with pytest.raises(GitBaselineError, match="Invalid Git branch name"):
        resolve_git_ref(str(repo), branch="--exec=evil")

    # 4. Non-git directory
    non_repo = tmp_path / "not_a_repo"
    non_repo.mkdir()
    plain_script = non_repo / "plain.py"
    plain_script.write_text("x = 1\n", encoding="utf-8")
    rc = _run_cli(
        monkeypatch,
        non_repo,
        ["plain.py", "--get-baseline-from-branch", "main"],
    )
    assert rc == 1
    assert "Not inside a Git repository" in capsys.readouterr().err

    # 5. Script added only on feature branch (missing in baseline branch)
    new_only = repo / "new_only.py"
    new_only.write_text("def f():\n    return 1\nf()\n", encoding="utf-8")
    rc = _run_cli(
        monkeypatch,
        repo,
        ["new_only.py", "--get-baseline-from-branch", "main"],
    )
    assert rc == 1
    assert "does not exist in the baseline revision" in capsys.readouterr().err
