"""The added and removed lines of a unified diff, told apart from file headers.

``line.startswith("---")`` alone cannot tell. A DELETED line whose own content
begins with ``--`` (a SQL or Lua comment, a CLI flag) renders as ``--- ...``,
and an ADDED line beginning with ``++`` renders as ``+++...``. The real
``---``/``+++`` pair only appears between ``diff --git`` and that file's first
``@@``, so position decides, not spelling. Same rule as
``review/lint_evidence.py::parse_changed_lines``; the board's copy is
``web/src/diffLines.js``.
"""

from __future__ import annotations

from collections.abc import Iterator


def changed_diff_lines(diff_text: str) -> Iterator[str]:
    """Every added or removed line of `diff_text`, ``+``/``-`` marker included.

    Splits on ``\\n`` only: ``str.splitlines`` also breaks on form feeds and
    other separators that are ordinary content inside a changed line.
    """
    in_header = True
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            in_header = True
        elif line.startswith("@@"):
            in_header = False
        elif in_header and line.startswith(("+++", "---")):
            continue
        elif line.startswith(("+", "-")):
            yield line
