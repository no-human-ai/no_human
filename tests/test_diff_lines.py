"""A changed line that looks like a diff file header is still a change."""

from __future__ import annotations

import subprocess

from no_human.core.diff_lines import changed_diff_lines
from no_human.core.review_routing import _content_guard_reason


def _git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "core.autocrlf=false", *args],
        cwd=repo, capture_output=True, text=True, check=True, encoding="utf-8",
    ).stdout


def _real_diff(tmp_path, before: str, after: str) -> tuple[str, int]:
    """(`git diff` text, git's own added + deleted count) for one file."""
    _git(tmp_path, "init", "-q")
    f = tmp_path / "m.sql"
    f.write_bytes(before.encode())
    _git(tmp_path, "add", "m.sql")
    _git(tmp_path, "commit", "-qm", "base")
    f.write_bytes(after.encode())
    added, deleted, _ = _git(tmp_path, "diff", "--numstat").split("\t")
    return _git(tmp_path, "diff"), int(added) + int(deleted)


def test_count_agrees_with_git_numstat_on_header_lookalikes(tmp_path):
    diff, expected = _real_diff(
        tmp_path,
        "-- drop old index\n-- rebuild later\nSELECT 1;\n",
        "SELECT 1;\n++i;\n",
    )
    assert expected == 3
    assert list(changed_diff_lines(diff)) == [
        "--- drop old index", "--- rebuild later", "+++i;"]


def test_real_file_headers_are_never_counted():
    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n"
        "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-p\n+q\n"
    )
    assert list(changed_diff_lines(diff)) == ["-x", "+y", "-p", "+q"]


def test_guard_token_on_a_header_lookalike_line_forces_full_review(tmp_path):
    diff, _ = _real_diff(
        tmp_path, "-- never_push: main\nSELECT 1;\n", "SELECT 1;\n")
    assert "--- never_push: main" in diff
    assert _content_guard_reason(diff) is not None


def test_guard_token_in_a_real_header_path_is_still_ignored():
    diff = (
        "diff --git a/guard.py b/guard.py\n--- a/guard.py\n+++ b/guard.py\n"
        "@@ -1 +1 @@\n-x\n+y\n"
    )
    assert _content_guard_reason(diff) is None
