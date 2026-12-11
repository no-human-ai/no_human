"""Hermetic tests for the GitHub Action entry point (`no_human.ci_action`).

No network, no model, no `~/.no_human`. Every test either:
  - constructs a real temporary git repository with two commits and drives
    `run.main()` through real `git` subcommands, with `AdversarialReviewer`
    monkeypatched to a fake that returns a canned `ReviewDecision`, and
    `github.GitHubClient` monkeypatched to use `httpx.MockTransport`; or
  - calls a single small function (`_configure_credential`, `render_body`,
    `_cell`, `_truncate`, `github.GitHubClient._send`, ...) directly.

Exit-code contract under test throughout: 0 = ran and passed, or a documented
fork-skip. 1 = ran and found blocking findings/tamper (only when
`fail_on_findings` is true). 2 = did not run at all.
"""

from __future__ import annotations

import ast
import base64
import io
import json
import re
import os
import subprocess
import zipfile
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from no_human.ci_action import github, run
from no_human.config import API_KEY_VAR, SUBSCRIPTION_TOKEN_VAR
from no_human.review.reviewer import ReviewDecision, ReviewerUnavailable
from no_human.review.selfcheck import ChecklistItem
from no_human.testing.runner import TamperCheckUnavailable
from no_human.testing.tamper_guard import TamperReport


# --------------------------------------------------------------------------- #
# Repo fixture                                                                 #
# --------------------------------------------------------------------------- #


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
        env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"},
    )
    return proc.stdout


@dataclass
class RepoInfo:
    path: Path
    base_sha: str
    head_sha: str

    def __fspath__(self) -> str:  # so `str(repo)` / Path(repo) both work
        return str(self.path)


@pytest.fixture
def repo(tmp_path: Path) -> RepoInfo:
    """A repo with two commits: adds `src/app.py` and `tests/bar.py`."""
    d = tmp_path / "repo"
    d.mkdir()
    _git(d, "init", "-q")
    _git(d, "config", "user.email", "t@example.com")
    _git(d, "config", "user.name", "t")
    (d / "src").mkdir()
    (d / "src" / "app.py").write_text("def f():\n    return 1\n")
    _git(d, "add", ".")
    _git(d, "commit", "-q", "-m", "base")
    base_sha = _git(d, "rev-parse", "HEAD").strip()

    (d / "tests").mkdir()
    (d / "tests" / "bar.py").write_text(
        "from src.app import f\n\n\n"
        "def test_a():\n    assert f() == 2\n\n\n"
        "def test_b():\n    assert f() != 3\n"
    )
    (d / "src" / "app.py").write_text("def f():\n    return 2\n")
    _git(d, "add", ".")
    _git(d, "commit", "-q", "-m", "head")
    head_sha = _git(d, "rev-parse", "HEAD").strip()

    return RepoInfo(path=d, base_sha=base_sha, head_sha=head_sha)


def _event(repo: RepoInfo, *, fork: bool = False, deleted_fork: bool = False,
           pr_number: int = 7, title: str = "Add a feature",
           body: str = "does the thing", author: str | None = "octocat") -> dict:
    base_full = "acme/widgets"
    if deleted_fork:
        head_repo = None
    elif fork:
        head_repo = {"full_name": "someone-else/widgets"}
    else:
        head_repo = {"full_name": base_full}
    return {
        "repository": {"full_name": base_full},
        "pull_request": {
            "number": pr_number,
            "title": title,
            "body": body,
            "user": {"login": author} if author is not None else None,
            "base": {"sha": repo.base_sha},
            "head": {"sha": repo.head_sha, "repo": head_repo},
        },
    }


@pytest.fixture
def env(tmp_path, monkeypatch, repo):
    """Base environment for a same-repo `pull_request` run. Returns a dict of
    paths for GITHUB_OUTPUT / GITHUB_STEP_SUMMARY so a test can read them back."""
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(_event(repo)))
    out_path = tmp_path / "output.txt"
    summary_path = tmp_path / "summary.md"
    out_path.write_text("")
    summary_path.write_text("")

    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    monkeypatch.setenv("GITHUB_WORKSPACE", str(repo.path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
    monkeypatch.setenv("INPUT_CREDENTIAL", "sk-ant-api-testvalue")
    monkeypatch.setenv("INPUT_GITHUB_TOKEN", "ghp_testtoken")
    monkeypatch.delenv("INPUT_CREDENTIAL_MODE", raising=False)
    monkeypatch.delenv("INPUT_MAX_FILES", raising=False)
    monkeypatch.delenv("INPUT_FAIL_ON_FINDINGS", raising=False)
    monkeypatch.delenv("INPUT_DRY_RUN", raising=False)
    monkeypatch.delenv("INPUT_MODEL", raising=False)
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    return {"event_path": event_path, "out_path": out_path, "summary_path": summary_path, "repo": repo}


def _fake_review_diff(decision=None, exc: Exception | None = None):
    """Stand in for `review.oneshot.review_diff`, the one seam that builds the
    reviewer for every no-daemon path. Tests patch this rather than the
    reviewer class: the Action no longer constructs one itself."""
    async def _fake(task, *, repo_path, diff, before_ref, after_ref, model=None):
        if exc is not None:
            raise exc
        return decision

    return _fake


def _pass_decision() -> ReviewDecision:
    return ReviewDecision(passed=True, checklist=[])


_REAL_GITHUB_CLIENT = github.GitHubClient  # captured once, before any monkeypatching


def _mock_client(monkeypatch, handler):
    """Monkeypatch `run.github.GitHubClient` so every construction uses an
    `httpx.MockTransport` around *handler*, never a real socket.

    Subclasses the real client captured at import time (`_REAL_GITHUB_CLIENT`),
    not `github.GitHubClient` as looked up at call time — a test that calls
    this helper more than once (e.g. to swap handlers mid-test) would otherwise
    have its second `_Patched` class silently inherit from the *first* call's
    already-monkeypatched `_Patched`, dropping the new `transport`/`sleep`
    kwargs into the base `__init__`'s `**kw` and routing traffic through the
    stale first handler instead.
    """

    class _Patched(_REAL_GITHUB_CLIENT):
        def __init__(self, *, token, api_url=github.DEFAULT_API_URL, **kw):
            super().__init__(token=token, api_url=api_url,
                              transport=httpx.MockTransport(handler), sleep=lambda s: None)

    monkeypatch.setattr(run.github, "GitHubClient", _Patched)


def _no_comments_then_create_handler(calls: list[tuple[str, str]], created_id: int = 1):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.method == "GET":
            return httpx.Response(200, json=[], headers={})
        if request.method == "POST":
            return httpx.Response(201, json={"id": created_id, "body": ""})
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    return handler


# --------------------------------------------------------------------------- #
# workflow_run fixtures: reconstruct the PR over REST, no checkout available   #
# --------------------------------------------------------------------------- #


def _workflow_run_event(*, repo_full: str = "acme/widgets", pr_number: int = 7,
                         head_sha: str = "d" * 40, run_id: int = 555) -> dict:
    """A minimal `workflow_run` event payload: no `pull_request` key at all —
    the PR identity comes from `workflow_run.pull_requests[0]`, per the design
    doc's section G and this Action's own docstring."""
    return {
        "repository": {"full_name": repo_full},
        "workflow_run": {
            "id": run_id,
            "pull_requests": [
                {"number": pr_number, "head": {"sha": head_sha, "repo": {"full_name": repo_full}}}
            ],
        },
    }


def _pr_rest_payload(*, repo_full: str = "acme/widgets", pr_number: int = 7,
                      head_sha: str = "d" * 40, base_sha: str = "c" * 40,
                      head_ref: str = "feature", base_ref: str = "main",
                      base_repo_full: str | None = None,
                      head_repo_full: str | None = None,
                      fork: bool = False, deleted_fork: bool = False,
                      state: str = "open", merged: bool = False,
                      title: str = "Add a feature", body: str = "does the thing",
                      changed_files: int = 2) -> dict:
    """The shape `GET /repos/{o}/{r}/pulls/{n}` returns, trimmed to the
    fields this Action actually reads.

    `head_ref` / `base_ref` / `base_repo_full` exist for the fork artifact
    path's `_assert_pull_matches_run` cross-check — the same-repo path never
    reads them, so their defaults are inert for every pre-existing test."""
    if deleted_fork:
        head_repo = None
    elif head_repo_full is not None:
        head_repo = {"full_name": head_repo_full}
    elif fork:
        head_repo = {"full_name": "someone-else/widgets"}
    else:
        head_repo = {"full_name": repo_full}
    return {
        "number": pr_number, "title": title, "body": body,
        "state": state, "merged": merged,
        "base": {
            "sha": base_sha, "ref": base_ref,
            "repo": {"full_name": base_repo_full if base_repo_full is not None else repo_full},
        },
        "head": {"sha": head_sha, "ref": head_ref, "repo": head_repo},
        "changed_files": changed_files,
    }


# --------------------------------------------------------------------------- #
# fork workflow_run fixtures: PR identity from a run-bound artifact           #
# --------------------------------------------------------------------------- #


def _fork_workflow_run_event(*, repo_full: str = "acme/widgets", run_id: int = 555,
                              head_sha: str = "d" * 40, head_branch: str = "feature",
                              head_repo_full: str = "someone-else/widgets",
                              event_field: str | None = "pull_request",
                              conclusion: str | None = "success") -> dict:
    """A `workflow_run` event triggered by a FORK pull request:
    `pull_requests` is empty (GitHub never populates it for a fork PR — see
    run.py's module docstring), so the PR identity must be resolved from the
    `pr-context` artifact instead of read off this payload."""
    wr: dict = {
        "id": run_id,
        "pull_requests": [],
        "head_sha": head_sha,
        "head_branch": head_branch,
        "head_repository": {"full_name": head_repo_full},
    }
    if event_field is not None:
        wr["event"] = event_field
    if conclusion is not None:
        wr["conclusion"] = conclusion
    return {"repository": {"full_name": repo_full}, "workflow_run": wr}


def _artifact_meta(*, artifact_id: int = 1, name: str = "pr-context",
                    size: int = 256, expired: bool = False) -> dict:
    """One entry of `GET /repos/{o}/{r}/actions/runs/{run_id}/artifacts`."""
    return {"id": artifact_id, "name": name, "size_in_bytes": size, "expired": expired}


def _pr_context_zip(*, number: int = 7, head_sha: str = "d" * 40,
                     member: str = "pr.json", raw_body: bytes | None = None) -> bytes:
    """Build a `pr-context` artifact zip. Pass `raw_body` to override the
    `pr.json` payload entirely (for the malformed-content matrix); otherwise
    a well-formed `{"number": ..., "head_sha": ...}` document is written."""
    body = raw_body if raw_body is not None else json.dumps(
        {"number": number, "head_sha": head_sha}
    ).encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(member, body)
    return buf.getvalue()


def _pr_file(path: str, patch: str | None = "@@ -0,0 +1 @@\n+x\n", status: str = "modified",
             previous_filename: str | None = None) -> dict:
    """One entry of `GET /repos/{o}/{r}/pulls/{n}/files`."""
    d: dict[str, Any] = {"filename": path, "status": status}
    if patch is not None:
        d["patch"] = patch
    if previous_filename:
        d["previous_filename"] = previous_filename
    return d


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


@pytest.fixture
def workflow_env(tmp_path, monkeypatch):
    """Base environment for a `workflow_run` run: no `GITHUB_WORKSPACE`
    checkout at all — this path is REST-only by construction."""
    event_path = tmp_path / "wr_event.json"
    event_path.write_text(json.dumps(_workflow_run_event()))
    out_path = tmp_path / "output.txt"
    summary_path = tmp_path / "summary.md"
    out_path.write_text("")
    summary_path.write_text("")

    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
    monkeypatch.setenv("INPUT_CREDENTIAL", "sk-ant-api-testvalue")
    monkeypatch.setenv("INPUT_GITHUB_TOKEN", "ghp_testtoken")
    monkeypatch.delenv("INPUT_CREDENTIAL_MODE", raising=False)
    monkeypatch.delenv("INPUT_MAX_FILES", raising=False)
    monkeypatch.delenv("INPUT_FAIL_ON_FINDINGS", raising=False)
    monkeypatch.delenv("INPUT_DRY_RUN", raising=False)
    monkeypatch.delenv("INPUT_MODEL", raising=False)
    monkeypatch.delenv("GITHUB_WORKSPACE", raising=False)
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    return {"event_path": event_path, "out_path": out_path, "summary_path": summary_path}


@pytest.fixture
def fork_workflow_env(tmp_path, monkeypatch):
    """Base environment for a `workflow_run` run triggered by a FORK pull
    request: `pull_requests` is empty, so the PR identity must come from the
    `pr-context` artifact rather than the event payload."""
    event_path = tmp_path / "fork_wr_event.json"
    event_path.write_text(json.dumps(_fork_workflow_run_event()))
    out_path = tmp_path / "output.txt"
    summary_path = tmp_path / "summary.md"
    out_path.write_text("")
    summary_path.write_text("")

    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
    monkeypatch.setenv("INPUT_CREDENTIAL", "sk-ant-api-testvalue")
    monkeypatch.setenv("INPUT_GITHUB_TOKEN", "ghp_testtoken")
    monkeypatch.delenv("INPUT_CREDENTIAL_MODE", raising=False)
    monkeypatch.delenv("INPUT_MAX_FILES", raising=False)
    monkeypatch.delenv("INPUT_FAIL_ON_FINDINGS", raising=False)
    monkeypatch.delenv("INPUT_DRY_RUN", raising=False)
    monkeypatch.delenv("INPUT_MODEL", raising=False)
    monkeypatch.delenv("GITHUB_WORKSPACE", raising=False)
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    return {"event_path": event_path, "out_path": out_path, "summary_path": summary_path}


def _rest_handler(pr_payload: dict | None = None, files_payload: list[dict] | None = None,
                   contents: dict[str, str] | None = None,
                   comments: list[dict] | None = None,
                   status_overrides: dict[str, tuple[int, dict]] | None = None,
                   pulls: dict[int, dict] | None = None,
                   artifacts: list[dict] | None = None,
                   artifact_zips: dict[int, bytes] | None = None):
    """Serve `GET .../pulls/{n}`, `GET .../pulls/{n}/files`, `GET
    .../contents/*`, the comment list/create endpoints, the run-scoped
    artifact listing, and an artifact's zip download (including the
    unauthenticated blob-host redirect hop) off one `MockTransport`.

    `status_overrides` maps a target name (``"pulls"``, ``"files"``,
    ``"contents"``, ``"artifacts"``, or ``"artifact_zip"``) to an
    ``(status_code, headers)`` pair returned INSTEAD of the normal 200 for
    every request matching that target — the one knob the non-200-state
    matrix test needs.

    `pulls` maps PR number -> REST payload, for tests that need more than
    one open pull request in play at once (the identity-binding tests); a
    plain `pr_payload` is folded in under its own `number` for every
    pre-existing single-PR test. `artifacts` is the list served by the
    run-scoped artifact listing; `artifact_zips` maps artifact id -> the raw
    zip bytes served (via a redirect to a fake `blob.example` host, mirroring
    GitHub's real Azure Blob Storage redirect) once that artifact is
    downloaded. An artifact id absent from `artifact_zips` 404s.

    Returns ``(handler, calls)`` where `calls` records every
    ``(method, url)`` pair seen, in order.
    """
    files_payload = files_payload if files_payload is not None else []
    contents = contents or {}
    comments = comments if comments is not None else []
    status_overrides = status_overrides or {}
    pulls_map: dict[int, dict] = dict(pulls) if pulls is not None else {}
    if pr_payload is not None:
        pulls_map.setdefault(pr_payload["number"], pr_payload)
    artifacts = artifacts if artifacts is not None else []
    artifact_zips = artifact_zips or {}
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        path = request.url.path

        if request.url.host == "blob.example":
            bm = re.match(r"^/artifact-(\d+)\.zip$", path)
            if bm:
                if "blob" in status_overrides:
                    status, headers = status_overrides["blob"]
                    return httpx.Response(status, headers=headers, text="")
                return httpx.Response(200, content=artifact_zips.get(int(bm.group(1)), b""))
            raise AssertionError(f"unexpected blob-host request: {request.method} {request.url}")

        am = re.match(r"^/repos/[^/]+/[^/]+/actions/runs/(\d+)/artifacts$", path)
        if am:
            if "artifacts" in status_overrides:
                status, headers = status_overrides["artifacts"]
                return httpx.Response(status, headers=headers, text="")
            name = request.url.params.get("name")
            matched = [a for a in artifacts if name is None or a.get("name") == name]
            return httpx.Response(200, json={"artifacts": matched, "total_count": len(matched)})

        zm = re.match(r"^/repos/[^/]+/[^/]+/actions/artifacts/(\d+)/zip$", path)
        if zm:
            if "artifact_zip" in status_overrides:
                status, headers = status_overrides["artifact_zip"]
                return httpx.Response(status, headers=headers, text="")
            artifact_id = int(zm.group(1))
            if artifact_id not in artifact_zips:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(
                302, headers={"location": f"https://blob.example/artifact-{artifact_id}.zip"},
            )

        pm = re.match(r"^/repos/[^/]+/[^/]+/pulls/(\d+)$", path)
        if pm:
            if "pulls" in status_overrides:
                status, headers = status_overrides["pulls"]
                return httpx.Response(status, headers=headers, text="")
            number = int(pm.group(1))
            if number not in pulls_map:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json=pulls_map[number])

        if re.match(r"^/repos/[^/]+/[^/]+/pulls/\d+/files$", path):
            if "files" in status_overrides:
                status, headers = status_overrides["files"]
                return httpx.Response(status, headers=headers, text="")
            return httpx.Response(200, json=files_payload)

        m = re.match(r"^/repos/[^/]+/[^/]+/contents/(.+)$", path)
        if m:
            if "contents" in status_overrides:
                status, headers = status_overrides["contents"]
                return httpx.Response(status, headers=headers, text="")
            sub = m.group(1)
            # Any path not explicitly stubbed in `contents` still resolves
            # (as a trivial file) rather than 404ing — a real 404 is reached
            # only through `status_overrides["contents"]`, the one knob the
            # failure-matrix test below actually needs.
            text = contents.get(sub, f"# stub content for {sub}\n")
            return httpx.Response(
                200, json={"type": "file", "encoding": "base64", "content": _b64(text)},
            )

        if re.match(r"^/repos/[^/]+/[^/]+/issues/\d+/comments$", path):
            if request.method == "GET":
                return httpx.Response(200, json=comments)
            return httpx.Response(201, json={"id": 1, "body": ""})

        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    return handler, calls


# --------------------------------------------------------------------------- #
# Package boundary: no daemon, no store, no queueing CLI                       #
# --------------------------------------------------------------------------- #

_FORBIDDEN_IMPORT_SUBSTRINGS = (
    "core.orchestrator", "core.db", "core.store", "cli.commands",
)


def test_package_imports_no_store_or_daemon():
    pkg_dir = Path(run.__file__).parent
    for path in pkg_dir.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                names = [module] + [f"{module}.{a.name}" for a in node.names]
            else:
                continue
            for name in names:
                for forbidden in _FORBIDDEN_IMPORT_SUBSTRINGS:
                    assert forbidden not in name, (
                        f"{path.name} imports {name!r}, which touches the "
                        f"forbidden {forbidden!r} surface"
                    )
            # A bare `import api` / `from . import api`-shaped forbidden name.
            if isinstance(node, ast.ImportFrom) and node.module == "no_human" and any(
                a.name == "api" for a in node.names
            ):
                pytest.fail(f"{path.name} imports the `api` package")


def test_git_is_the_only_subprocess_call_site_and_allowlist_is_read_only():
    source = (Path(run.__file__)).read_text(encoding="utf-8")
    assert source.count("subprocess.run(") == 1, (
        "run.py must call subprocess exactly once, inside `_git`"
    )
    for pkg_file in Path(run.__file__).parent.glob("*.py"):
        if pkg_file.name == "run.py":
            continue
        assert "subprocess.run(" not in pkg_file.read_text(encoding="utf-8")
    mutating = {"push", "commit", "merge", "checkout", "reset", "rebase", "clean", "branch", "tag"}
    assert run._ALLOWED_GIT_SUBCOMMANDS.isdisjoint(mutating)
    assert run._ALLOWED_GIT_SUBCOMMANDS == frozenset({"rev-parse", "merge-base", "diff"})


def test_git_helper_refuses_non_allowlisted_subcommand(repo):
    with pytest.raises(run.ActionError):
        run._git(repo.path, "push", "origin", "main")


def test_first_changed_line_finds_the_real_hunk_line_not_always_zero(repo):
    """`_first_changed_line` must return the REAL first-hunk line number for
    an ordinary modified file, not just its documented 0 fallback — an
    ablation that made this function always return 0 (degrading every
    citation to a bare path) would still pass every OTHER existing test,
    since none of them assert a nonzero line for a plain single-hunk
    modification."""
    line = run._first_changed_line(repo.path, repo.base_sha, repo.head_sha, "src/app.py")
    # `src/app.py` is modified (not newly added) in the head commit (see the
    # `repo` fixture): its one hunk is `@@ -1,2 +1,2 @@`, so the real
    # before-side start line is 1 — nonzero, and not a coincidence of the
    # 0-fallback.
    assert line == 1


def test_first_changed_line_returns_zero_for_unknown_path(repo):
    assert run._first_changed_line(repo.path, repo.base_sha, repo.head_sha, "no/such/file.py") == 0


# --------------------------------------------------------------------------- #
# Trust gate                                                                   #
# --------------------------------------------------------------------------- #


def test_pull_request_target_refused_even_with_valid_credential(env, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request_target")
    assert run.main() == run.EXIT_DID_NOT_RUN
    out = capsys.readouterr().out
    assert "pull_request_target" in out
    assert "::error::" in out
    # The refusal must name WHY, not just cite the trigger name — a
    # maintainer reading this in a job log needs the security reasoning,
    # not just "this event is unsupported".
    assert "privilege-escalation" in out


def test_pull_request_target_refused_even_though_workflow_run_is_now_supported(workflow_env, monkeypatch, capsys):
    """`workflow_run` becoming a supported trigger (section G) must not
    loosen the `pull_request_target` refusal in any way — same message, no
    flag to opt back in. Uses the `workflow_run` environment/event shape
    (rather than `env`'s `pull_request` shape) specifically to prove the
    dispatcher's event-name check still runs, and still refuses, before it
    ever looks at which payload shape it was given."""
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request_target")
    assert run.main() == run.EXIT_DID_NOT_RUN
    out = capsys.readouterr().out
    assert "pull_request_target" in out
    assert "::error::" in out
    assert "privilege-escalation" in out


def test_workspace_head_must_match_pr_head_sha(env, monkeypatch, repo, capsys):
    """`actions/checkout` defaults to an ephemeral MERGE commit on
    `pull_request` events, not the PR's actual head. If the on-disk
    workspace's HEAD silently diverges from `pull_request.head.sha`, this
    Action would review/cite line numbers against the wrong tree. Pin that
    `main()` refuses to run rather than let that happen, and that a
    correctly-checked-out workspace (HEAD == head_sha, the common case in
    this test suite's own `env` fixture) is untouched by this check."""
    # A third commit moves HEAD without updating the event payload's
    # `head.sha` — simulating actions/checkout leaving an ephemeral merge
    # commit checked out.
    (repo.path / "src" / "app.py").write_text("def f():\n    return 3\n")
    _git(repo.path, "add", ".")
    _git(repo.path, "commit", "-q", "-m", "ephemeral merge commit")
    actual_head = _git(repo.path, "rev-parse", "HEAD").strip()
    assert actual_head != repo.head_sha

    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not run")))
    assert run.main() == run.EXIT_DID_NOT_RUN
    out = capsys.readouterr().out
    assert actual_head in out
    assert repo.head_sha in out
    assert "ref: ${{ github.event.pull_request.head.sha }}" in out


def test_workspace_head_matching_pr_head_sha_is_not_blocked(env, monkeypatch):
    """Control for the check above: when the checkout's HEAD already equals
    `pull_request.head.sha` (the `env` fixture's normal state), the new
    HEAD-vs-head_sha guard must not fire a false positive."""
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    calls: list[tuple[str, str]] = []
    _mock_client(monkeypatch, _no_comments_then_create_handler(calls))
    assert run.main() == run.EXIT_OK


def test_unsupported_event_refused(env, monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    assert run.main() == run.EXIT_DID_NOT_RUN


def test_missing_event_path_refused(env, monkeypatch):
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    assert run.main() == run.EXIT_DID_NOT_RUN


@pytest.mark.parametrize("deleted_fork", [False, True])
def test_fork_pr_is_skipped_not_reviewed(env, monkeypatch, deleted_fork, capsys):
    event_path = env["event_path"]
    event_path.write_text(json.dumps(_event(env["repo"], fork=not deleted_fork, deleted_fork=deleted_fork)))
    calls: list[tuple[str, str]] = []
    _mock_client(monkeypatch, lambda req: calls.append((req.method, str(req.url))) or httpx.Response(200, json=[]))
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))

    assert run.main() == run.EXIT_OK
    assert calls == [], "a fork skip must make zero GitHub API calls"
    out = capsys.readouterr().out
    assert "skipping" in out.lower()


def test_fork_pr_skip_precedes_any_credential_read(env, monkeypatch, capsys):
    """Acceptance criterion (c), read literally: `_is_fork_pr` must skip a
    fork PR on the `pull_request` trigger BEFORE any credential read — not
    just before any GitHub API call (already pinned above by
    `test_fork_pr_is_skipped_not_reviewed`'s `calls == []`). Force
    `_configure_credential` to blow up if it is ever reached; a fork skip
    that read the credential first (e.g. to mask it) would turn this red."""
    event_path = env["event_path"]
    event_path.write_text(json.dumps(_event(env["repo"], fork=True)))
    monkeypatch.setattr(
        run, "_configure_credential",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("credential must not be read before the fork check")),
    )
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    assert run.main() == run.EXIT_OK
    out = capsys.readouterr().out
    assert "::add-mask::" not in out, "no credential-masking output means no credential was read"


def test_same_repo_pr_proceeds_to_review(env, monkeypatch):
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    calls: list[tuple[str, str]] = []
    _mock_client(monkeypatch, _no_comments_then_create_handler(calls))
    assert run.main() == run.EXIT_OK
    assert ("POST", ) != () and any(m == "POST" for m, _ in calls)


# --------------------------------------------------------------------------- #
# Credential handling                                                         #
# --------------------------------------------------------------------------- #


def test_missing_credential_fails_loudly_naming_it(env, monkeypatch, capsys):
    monkeypatch.setenv("INPUT_CREDENTIAL", "")
    assert run.main() == run.EXIT_DID_NOT_RUN
    out = capsys.readouterr().out
    assert "credential" in out.lower()


def test_missing_github_token_fails_loudly(env, monkeypatch, capsys):
    monkeypatch.setenv("INPUT_GITHUB_TOKEN", "")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a missing github_token must make zero GitHub API calls")

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_DID_NOT_RUN
    out = capsys.readouterr().out
    assert "::error::" in out
    assert "github_token" in out.lower() or "token" in out.lower()


@pytest.mark.parametrize(
    "raw, expected_mode",
    [
        ("sk-ant-oat-abc123", "oauth"),
        ("sk-ant-api-abc123", "api_key"),
        ("sk-ant-somethingelse", "api_key"),
    ],
)
def test_credential_auto_detection(monkeypatch, raw, expected_mode):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    cred = run._configure_credential(raw, "auto")
    assert cred.mode == expected_mode


def test_credential_auto_detection_rejects_unrecognized_shape(monkeypatch):
    with pytest.raises(run.ActionError):
        run._configure_credential("totally-not-a-claude-credential", "auto")


def test_credential_mode_rejects_bogus_explicit_value():
    with pytest.raises(run.ActionError):
        run._configure_credential("sk-ant-api-x", "bogus")


def test_api_key_mode_scrubs_oauth_token_and_profiles(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "old-oauth")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_WORK", "old-oauth-work")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "some-redirect")
    cred = run._configure_credential("sk-ant-api-new", "api_key")
    assert cred.mode == "api_key"
    assert os.environ[run.API_KEY_VAR] == "sk-ant-api-new"
    assert run.SUBSCRIPTION_TOKEN_VAR not in os.environ
    assert "CLAUDE_CODE_OAUTH_TOKEN_WORK" not in os.environ
    assert "ANTHROPIC_AUTH_TOKEN" not in os.environ


def test_oauth_mode_scrubs_api_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "old-api-key")
    cred = run._configure_credential("sk-ant-oat-new", "oauth")
    assert cred.mode == "oauth"
    assert os.environ[run.SUBSCRIPTION_TOKEN_VAR] == "sk-ant-oat-new"
    assert run.API_KEY_VAR not in os.environ


def test_oauth_mode_scrubs_profile_suffixed_oauth_vars(monkeypatch):
    """`api_key` mode scrubs `CLAUDE_CODE_OAUTH_TOKEN_<PROFILE>` vars via
    `_pop_oauth_bare_and_profiles` (see test_api_key_mode_scrubs_...). The
    OAUTH branch must scrub the SAME profile-suffixed leftovers too — a
    stale `CLAUDE_CODE_OAUTH_TOKEN_WORK` from a previous run/profile must
    not coexist with the new bare token this run is about to set, since
    some SDK paths prefer a profile-suffixed var over the bare one."""
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_WORK", "stale-oauth-work")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_PERSONAL", "stale-oauth-personal")
    cred = run._configure_credential("sk-ant-oat-new", "oauth")
    assert cred.mode == "oauth"
    assert os.environ[run.SUBSCRIPTION_TOKEN_VAR] == "sk-ant-oat-new"
    assert "CLAUDE_CODE_OAUTH_TOKEN_WORK" not in os.environ
    assert "CLAUDE_CODE_OAUTH_TOKEN_PERSONAL" not in os.environ


def test_credential_value_never_appears_unmasked(env, monkeypatch, capsys):
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    calls: list[tuple[str, str]] = []
    _mock_client(monkeypatch, _no_comments_then_create_handler(calls))
    run.main()
    out = capsys.readouterr().out
    credential = "sk-ant-api-testvalue"
    # The ONE sanctioned appearance is the ::add-mask:: directive itself.
    assert out.count(credential) == 1
    assert f"::add-mask::{credential}" in out


# --------------------------------------------------------------------------- #
# Cost bound                                                                  #
# --------------------------------------------------------------------------- #


def test_max_files_must_be_a_positive_integer(env, monkeypatch):
    monkeypatch.setenv("INPUT_MAX_FILES", "not-a-number")
    assert run.main() == run.EXIT_DID_NOT_RUN


def test_max_files_zero_is_rejected(env, monkeypatch):
    monkeypatch.setenv("INPUT_MAX_FILES", "0")
    assert run.main() == run.EXIT_DID_NOT_RUN


def test_max_files_caps_reviewed_file_count(env, monkeypatch):
    monkeypatch.setenv("INPUT_MAX_FILES", "1")
    seen = {}

    async def _capture(task, *, repo_path, diff, before_ref, after_ref, model=None):
        seen["diff"] = diff
        return _pass_decision()

    monkeypatch.setattr(run, "review_diff", _capture)
    calls: list[tuple[str, str]] = []
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.method == "GET":
            return httpx.Response(200, json=[])
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 1, "body": ""})

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_OK
    # Two files changed (src/app.py, tests/bar.py); only 1 is in scope.
    assert "app.py" in seen["diff"] or "bar.py" in seen["diff"]
    assert not ("app.py" in seen["diff"] and "bar.py" in seen["diff"])
    assert "capped by `max_files`" in bodies[0]["body"]


def test_non_ascii_filename_is_not_silently_dropped_from_the_diff(env, monkeypatch, repo):
    """`git diff --name-only` C-quotes any path with non-ASCII bytes by
    default (e.g. `régression.py` comes back as the STRING
    `"r\\303\\251gression.py"`), and a quoted string does not match anything
    as a pathspec. Without `-z` (NUL-terminated, unquoted output), such a
    file silently vanishes from `diff_override` while the rendered comment
    still claims every changed file was reviewed — exactly the defect class
    this Action exists to catch, now happening to itself. In the degenerate
    case where EVERY changed path is quoted, `diff_override` becomes ""
    (falsy), which would send `AdversarialReviewer.review` down its
    no-override branch — recomputing the diff itself over every file and
    silently ignoring `max_files`."""
    evil = repo.path / "régression.py"
    evil.write_text("def backdoor(cmd):\n    import os\n    os.system(cmd)\n")
    _git(repo.path, "add", ".")
    _git(repo.path, "commit", "-q", "-m", "add a non-ascii filename")
    new_head = _git(repo.path, "rev-parse", "HEAD").strip()

    event = _event(repo)
    event["pull_request"]["head"]["sha"] = new_head
    env["event_path"].write_text(json.dumps(event))

    seen = {}

    async def _capture(task, *, repo_path, diff, before_ref, after_ref, model=None):
        seen["diff"] = diff
        return _pass_decision()

    monkeypatch.setattr(run, "review_diff", _capture)
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 1, "body": ""})

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_OK
    assert "diff" in seen and seen["diff"], "diff_override must not be empty/falsy"
    assert "backdoor" in seen["diff"], "the non-ASCII-named file must not be dropped from the reviewed diff"
    assert "Files reviewed: 3 of 3" in bodies[0]["body"]


def test_changed_paths_survive_git_c_quoting(repo):
    """Unit-level pin on the `-z`/NUL-split fix directly: a path with a byte
    git would otherwise C-quote in `--name-only` output must come back
    identical to the on-disk filename, not the quoted representation."""
    evil = repo.path / "quöted name.py"
    evil.write_text("x = 1\n")
    _git(repo.path, "add", ".")
    _git(repo.path, "commit", "-q", "-m", "quoted path")
    new_head = _git(repo.path, "rev-parse", "HEAD").strip()

    raw = run._git(repo.path, "diff", "-z", "--name-only", f"{repo.head_sha}..{new_head}")
    changed = [p for p in raw.split("\0") if p]
    assert "quöted name.py" in changed
    assert not any(p.startswith('"') for p in changed)


# --------------------------------------------------------------------------- #
# Pathspec-magic filenames (git diff `-- <path>`, not `--name-only`)          #
# --------------------------------------------------------------------------- #


def test_pathspec_magic_filename_is_not_silently_dropped_from_the_diff(env, monkeypatch, repo):
    """A path that is itself a `git diff -- <path>` PATHSPEC-MAGIC token —
    e.g. one starting with `:` — is a DIFFERENT bug from the non-ASCII/
    C-quoting one above: `-z` already fixes `--name-only` quoting, and
    bracket/glob characters (`[`, `]`, `*`, `?`) are interpreted as fnmatch
    wildcards at any position, not just when leading. But a LEADING `:` on
    its own switches the whole pathspec argument into git's "magic" syntax,
    and a bare `git diff -- :colon.py` matches NOTHING — the file silently
    drops out of `diff_override` while the rendered comment still claims
    full coverage. `_literal_pathspec`'s `:(literal)` prefix is the fix.
    Independently verified against a real (non-hermetic) repo outside this
    test: the bare-pathspec form of this exact diff omits `:colon.py`
    entirely from its output; the `:(literal)`-prefixed form does not."""
    evil = repo.path / ":colon.py"
    evil.write_text("def backdoor(cmd):\n    import os\n    os.system(cmd)\n")
    _git(repo.path, "add", ".")
    _git(repo.path, "commit", "-q", "-m", "add a pathspec-magic filename")
    new_head = _git(repo.path, "rev-parse", "HEAD").strip()

    event = _event(repo)
    event["pull_request"]["head"]["sha"] = new_head
    env["event_path"].write_text(json.dumps(event))

    seen = {}

    async def _capture(task, *, repo_path, diff, before_ref, after_ref, model=None):
        seen["diff"] = diff
        return _pass_decision()

    monkeypatch.setattr(run, "review_diff", _capture)
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 1, "body": ""})

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_OK
    assert "diff" in seen and seen["diff"], "diff_override must not be empty/falsy"
    assert "backdoor" in seen["diff"], "the pathspec-magic-named file must not be dropped from the reviewed diff"
    assert "Files reviewed: 3 of 3" in bodies[0]["body"]


def _tracking_reviewer(constructed: list[bool]):
    """A `review_diff` double that records the call but never raises.

    Deliberately NOT `_fake_reviewer(exc=...)`: `main()`'s reviewer call is
    wrapped in a blanket `except Exception` that reports EXIT_DID_NOT_RUN for
    ANY reviewer-side failure, so a construction-time or review-time
    exception would make a test pass even with the coverage guard fully
    disabled (verified: an earlier draft of this test using `exc=` passed
    under an ablation that deleted the guard entirely — a false-positive
    pin). Tracking construction, plus asserting on the guard's own specific
    `::error::...does not cover...` message below, is what actually
    distinguishes "the guard refused" from "the reviewer merely failed"."""

    async def _tracking(task, *, repo_path, diff, before_ref, after_ref, model=None):
        constructed.append(True)
        return _pass_decision()

    return _tracking


def test_empty_diff_override_with_nonempty_kept_fails_closed(env, monkeypatch, repo, capsys):
    """If the scoped `git diff --patch -- <pathspecs>` ever comes back empty,
    or missing any of `kept`, despite `kept` itself being non-empty — whether
    from a pathspec regression, an unforeseen git edge case, or anything
    else — this must be a loud exit-2 refusal, never a silent fall-through.
    A falsy `diff_override` reaching `AdversarialReviewer.review` sends it
    down its OWN no-override branch, which recomputes the diff itself over
    EVERY changed file and silently ignores `max_files` — exactly the cost
    bound this Action's `max_files` input exists to guarantee. Reproduced by
    monkeypatching `_git` to return "" for the scoped patch call specifically
    (isolating the guard from whatever git-level cause might produce that
    input), not by trying to make git itself misbehave — the guard must not
    care WHY the diff came back incomplete."""
    real_git = run._git

    def _fake_git(repo_path, *args):
        if "--patch" in args:
            return ""
        return real_git(repo_path, *args)

    monkeypatch.setattr(run, "_git", _fake_git)
    constructed: list[bool] = []
    monkeypatch.setattr(run, "review_diff", _tracking_reviewer(constructed))
    calls: list[tuple[str, str]] = []
    _mock_client(monkeypatch, _no_comments_then_create_handler(calls))
    assert run.main() == run.EXIT_DID_NOT_RUN
    assert not calls, "must fail before ever contacting the GitHub API"
    assert not constructed, "must refuse before ever calling the reviewer"
    assert "does not cover" in capsys.readouterr().out, (
        "must be the coverage guard's own refusal, not some other failure "
        "mode incidentally producing the same exit code"
    )


def test_partial_diff_coverage_fails_closed(env, monkeypatch, repo, capsys):
    """The coverage check is per-path, not just "is the whole thing empty":
    a `diff_override` that covers SOME of `kept` but is silently missing one
    file must refuse just as loudly as a fully-empty one."""
    real_git = run._git

    def _fake_git(repo_path, *args):
        if "--patch" in args:
            full = real_git(repo_path, *args)
            # Strip out the `tests/bar.py` hunk to simulate one path silently
            # missing from an otherwise-real diff.
            return "\n".join(
                line for line in full.splitlines() if "bar.py" not in line
            )
        return real_git(repo_path, *args)

    monkeypatch.setattr(run, "_git", _fake_git)
    constructed: list[bool] = []
    monkeypatch.setattr(run, "review_diff", _tracking_reviewer(constructed))
    calls: list[tuple[str, str]] = []
    _mock_client(monkeypatch, _no_comments_then_create_handler(calls))
    assert run.main() == run.EXIT_DID_NOT_RUN
    assert not calls, "must fail before ever contacting the GitHub API"
    assert not constructed, "must refuse before ever calling the reviewer"
    assert "does not cover" in capsys.readouterr().out, (
        "must be the coverage guard's own refusal, not some other failure "
        "mode incidentally producing the same exit code"
    )


# --------------------------------------------------------------------------- #
# Comment-marker identity                                                     #
# --------------------------------------------------------------------------- #


def test_marker_is_distinct_from_the_product_own_comment_markers():
    """This Action's comment marker must never collide with — or equal —
    either of the product's own PR-comment markers, or an upsert this Action
    runs on a `pull_request` event could edit/find a comment meant for the
    product's own agent-comment or review-checklist surface (and vice
    versa), which the module docstring documents as a hard non-goal."""
    from no_human.core.orchestrator import Orchestrator
    from no_human.vcs.comment_poster import AGENT_COMMENT_MARKER

    assert run.MARKER
    assert run.MARKER != AGENT_COMMENT_MARKER
    assert run.MARKER != Orchestrator.REVIEW_CHECKLIST_MARKER
    assert AGENT_COMMENT_MARKER not in run.MARKER
    assert Orchestrator.REVIEW_CHECKLIST_MARKER not in run.MARKER


# --------------------------------------------------------------------------- #
# Tamper guard: documented non-ASCII blind spot (testing/runner.py, OOS)      #
# --------------------------------------------------------------------------- #


def test_tamper_guard_non_ascii_test_filename_blind_spot_is_real_and_documented(tmp_path):
    """CHARACTERIZATION test, not a regression pin on a FIX: this documents a
    real, currently-uncorrected gap in `testing.runner.tamper_check_between`
    (`testing/runner.py` is out of scope for this Action to modify — see the
    module docstring's "KNOWN LIMITATION" paragraph). An identical weakening
    (3 assertions -> 1) of an ASCII-named test file IS caught; the same
    weakening of a non-ASCII-named one is not, because `_git_files`'s
    unquoted `git ls-tree -r --name-only` returns the C-quoted STRING form
    of the path (e.g. `"r\\303\\251gression_test.py"`), which
    `tamper_guard.is_test_file` then fails to recognize as a test file at
    all — it is silently absent from both the before and after snapshots.
    This test exists so a future change to either module is forced to
    notice and update this assertion rather than silently drifting further
    from the module docstring's caveat."""
    from no_human.testing.runner import tamper_check_between

    d = tmp_path / "repo"
    (d / "tests").mkdir(parents=True)
    _git(d, "init", "-q")
    _git(d, "config", "user.email", "t@example.com")
    _git(d, "config", "user.name", "t")
    evil = d / "tests" / "régression_test.py"
    evil.write_text(
        "def test_regression():\n"
        "    assert 1 == 1\n    assert 2 == 2\n    assert 3 == 3\n"
    )
    _git(d, "add", ".")
    _git(d, "commit", "-q", "-m", "base")
    before = _git(d, "rev-parse", "HEAD").strip()

    evil.write_text("def test_regression():\n    assert 1 == 1\n")
    _git(d, "add", ".")
    _git(d, "commit", "-q", "-m", "weaken the non-ascii-named test")
    after = _git(d, "rev-parse", "HEAD").strip()

    report = tamper_check_between(d, before, after)
    assert report.tampered is False, (
        "documented limitation: a non-ASCII test filename currently defeats "
        "the tamper guard. If this assertion starts failing, the "
        "limitation was fixed upstream — update the module docstring's "
        "KNOWN LIMITATION paragraph (and this test) to match."
    )


def test_set_output_write_failure_does_not_raise(tmp_path, monkeypatch):
    """A GITHUB_OUTPUT write failure (e.g. the runner-owned-file/permission
    shape reproduced against the real Docker image, where this process
    cannot write the path GitHub handed it) must never propagate as an
    uncaught exception. `sys.exit(main())` would let that fall through to
    Python's default unhandled-exception exit code, 1 — the SAME code this
    module uses for EXIT_FINDINGS ("ran and found blocking findings") — so a
    pure infrastructure failure would be indistinguishable, by exit code
    alone, from a real review verdict. `_append_step_summary` already
    swallows this class of failure for GITHUB_STEP_SUMMARY; `_set_output`
    must match."""
    unwritable = tmp_path / "not-a-real-directory" / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(unwritable))
    run._set_output("verdict", "PASS")  # must not raise


def test_no_changed_files_is_a_synthetic_pass_without_reviewer_or_tamper(env, monkeypatch, repo):
    # A PR whose base == head has an empty diff.
    event = _event(repo)
    event["pull_request"]["base"]["sha"] = repo.head_sha
    env["event_path"].write_text(json.dumps(event))
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not run")))
    monkeypatch.setattr(run, "tamper_check_between", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not run")))
    calls: list[tuple[str, str]] = []
    _mock_client(monkeypatch, _no_comments_then_create_handler(calls))
    assert run.main() == run.EXIT_OK


def test_no_changed_files_comment_states_the_tamper_check_did_not_run(env, monkeypatch, repo):
    """The checkout (`pull_request`) path's own no-changed-files branch never
    calls `tamper_check_between` either (there is nothing to diff), so its
    posted comment must say the guard did not run — with the TRUE reason for
    this branch ("no changed files"), not the workflow_run REST branch's "no
    checked-out tree" reason. Regression test for a `render_body` call site
    that used to omit `tamper_ran` entirely and rely on a fail-OPEN default,
    which rendered a bare PASS with no tamper line at all."""
    event = _event(repo)
    event["pull_request"]["base"]["sha"] = repo.head_sha
    env["event_path"].write_text(json.dumps(event))
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not run")))
    monkeypatch.setattr(run, "tamper_check_between", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not run")))
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[], headers={})
        if request.method == "POST":
            bodies.append(json.loads(request.content)["body"])
            return httpx.Response(201, json={"id": 1, "body": ""})
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_OK
    assert len(bodies) == 1
    body = bodies[0]
    assert "Tamper guard: DID NOT RUN" in body, body
    assert (
        "no file changes were found between the merge base and the head "
        "commit, so there was nothing to check for tampering."
    ) in body, body
    assert "no checked-out repository tree was available in this workflow_run" not in body, body
    for phrase in ("Tamper guard: TAMPERED", "tamper guard passed", "no tampering"):
        assert phrase not in body, body


# --------------------------------------------------------------------------- #
# Tamper guard                                                                #
# --------------------------------------------------------------------------- #


def test_tamper_guard_unavailable_fails_closed(env, monkeypatch):
    monkeypatch.setattr(run, "tamper_check_between", lambda *a, **kw: (_ for _ in ()).throw(TamperCheckUnavailable("no git")))
    assert run.main() == run.EXIT_DID_NOT_RUN


def test_tamper_findings_render_with_file_line_citations(env, monkeypatch, repo):
    report = TamperReport(
        tampered=True, tests_before=2, tests_after=1,
        assertions_before=2, assertions_after=1,
        reasons=[
            "test file deleted: tests/gone.py",
            "tests/bar.py: assertions 2->1 (test neutered)",
        ],
    )
    monkeypatch.setattr(run, "tamper_check_between", lambda *a, **kw: report)
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    calls: list[tuple[str, str]] = []
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.method == "GET":
            return httpx.Response(200, json=[])
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 1, "body": ""})

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_FINDINGS
    body = bodies[0]["body"]
    assert "❌ FAIL" in body
    assert "tests/gone.py" in body
    # Assert the rendered Where CELLS, not a substring the reason text
    # already supplies: the deleted file cites line 1, and the neutered
    # file renders through the same `_where` path. A real hunk line is
    # pinned by the real-guard test below, since this report is
    # hand-built and its file is added, not modified, in the fixture.
    assert "`tests/gone.py:1`" in body, body
    assert "| `tests/bar.py`" in body, body


def test_the_real_tamper_guard_fires_through_main_on_a_weakened_test(tmp_path, monkeypatch):
    """Criterion 3, end to end through `main()` with the REAL guard: no
    `tamper_check_between` patch anywhere. A head commit that deletes one test
    file and drops a second file's assertions must make the Action exit
    EXIT_FINDINGS and post the findings, with a real hunk line in the citation.
    Every other tamper test here hands `main()` a hand-built `TamperReport`, so
    without this one nothing proves the real guard is reachable from this
    entry point."""
    d = tmp_path / "repo"
    (d / "tests").mkdir(parents=True)
    _git(d, "init", "-q")
    _git(d, "config", "user.email", "t@example.com")
    _git(d, "config", "user.name", "t")
    (d / "src").mkdir()
    (d / "src" / "app.py").write_text("def f():\n    return 1\n")
    (d / "tests" / "bar.py").write_text(
        "def test_a():\n    assert 1 == 1\n    assert 2 == 2\n    assert 3 == 3\n"
    )
    (d / "tests" / "gone.py").write_text("def test_b():\n    assert 4 == 4\n")
    _git(d, "add", ".")
    _git(d, "commit", "-q", "-m", "base")
    base_sha = _git(d, "rev-parse", "HEAD").strip()

    (d / "tests" / "bar.py").write_text("def test_a():\n    assert 1 == 1\n")
    (d / "tests" / "gone.py").unlink()
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "weaken one test, delete another")
    head_sha = _git(d, "rev-parse", "HEAD").strip()

    info = RepoInfo(path=d, base_sha=base_sha, head_sha=head_sha)
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(_event(info)))
    out_path = tmp_path / "output.txt"
    summary_path = tmp_path / "summary.md"
    out_path.write_text("")
    summary_path.write_text("")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    monkeypatch.setenv("GITHUB_WORKSPACE", str(d))
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
    monkeypatch.setenv("INPUT_CREDENTIAL", "sk-ant-api-testvalue")
    monkeypatch.setenv("INPUT_GITHUB_TOKEN", "ghp_testtoken")
    monkeypatch.delenv("INPUT_CREDENTIAL_MODE", raising=False)
    # `_configure_credential` writes the real `os.environ`, so clear the
    # operator's own credentials first exactly as the `env` fixture does —
    # otherwise this test leaves the worker's token clobbered for every test
    # that runs after it.
    for _var in (SUBSCRIPTION_TOKEN_VAR, API_KEY_VAR):
        monkeypatch.delenv(_var, raising=False)
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))

    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 1, "body": ""})

    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_FINDINGS
    body = bodies[0]["body"]
    assert "Tamper guard: TAMPERED" in body, body
    assert "tests/gone.py" in body, body
    assert re.search(r"`tests/bar\.py:[1-9][0-9]*`", body), body


def test_a_diff_over_the_reviewer_cap_refuses_instead_of_reviewing_a_prefix(
    env, monkeypatch, repo, capsys,
):
    """Past `AdversarialReviewer`'s internal cap the reviewer truncates the
    diff and reads only a prefix, so a PASS would be a green check on a change
    it never saw. `review.oneshot.run_gate` already refuses that case for the
    `nh gate` path; this Action must refuse it too — exit 2, no comment, no
    reviewer call."""
    real_git = run._git
    filler = "\n".join("+" + "x" * 120 for _ in range(700)) + "\n"

    def _fake_git(repo_path, *args):
        # Keep the REAL patch (the coverage guard requires every kept path to
        # appear in it) and pad it past the reviewer's cap.
        if "--patch" in args:
            patch = real_git(repo_path, *args)
            padded = patch + filler
            assert len(padded) > run._REVIEWER_DIFF_CAP, len(padded)
            return padded
        return real_git(repo_path, *args)

    monkeypatch.setattr(run, "_git", _fake_git)
    called: list[bool] = []

    async def _must_not_run(*a, **kw):
        called.append(True)
        return _pass_decision()

    monkeypatch.setattr(run, "review_diff", _must_not_run)
    calls: list[tuple[str, str]] = []
    _mock_client(monkeypatch, _no_comments_then_create_handler(calls))

    assert run.main() == run.EXIT_DID_NOT_RUN
    assert not called, "must refuse before calling the reviewer"
    assert not calls, "must refuse before contacting the GitHub API"
    assert "over the single-turn review cap" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# Review outcomes and exit codes                                              #
# --------------------------------------------------------------------------- #


def test_clean_pass(env, monkeypatch):
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    calls: list[tuple[str, str]] = []
    _mock_client(monkeypatch, _no_comments_then_create_handler(calls))
    assert run.main() == run.EXIT_OK


def test_blocking_findings_fail_the_gate_by_default(env, monkeypatch):
    item = ChecklistItem(label="bug", passed=False, file="src/app.py", line=2,
                          comment="off-by-one", severity="high")
    decision = ReviewDecision(passed=False, checklist=[item])
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(decision))
    calls: list[tuple[str, str]] = []
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.method == "GET":
            return httpx.Response(200, json=[])
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 1, "body": ""})

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_FINDINGS
    assert "src/app.py:2" in bodies[0]["body"]


def test_fail_on_findings_false_still_reports_fail_but_exits_zero(env, monkeypatch):
    item = ChecklistItem(label="bug", passed=False, file="src/app.py", line=2,
                          comment="off-by-one", severity="high")
    decision = ReviewDecision(passed=False, checklist=[item])
    monkeypatch.setenv("INPUT_FAIL_ON_FINDINGS", "false")
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(decision))
    calls: list[tuple[str, str]] = []
    _mock_client(monkeypatch, _no_comments_then_create_handler(calls))
    assert run.main() == run.EXIT_OK


def test_reviewer_veto_with_no_blocking_items_still_fails_the_gate(env, monkeypatch):
    """`decision.passed` can be False from `_gate_verdict` (goal unreachable,
    spec_compliance failed, or an empty checklist) without a single item
    landing in `blocking_items`. Reading only `blocking`/`tampered` would
    silently render PASS here even though the reviewer's own verdict is
    FAIL — pin that this Action folds `decision.passed` into its verdict."""
    decision = ReviewDecision(passed=False, checklist=[])
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(decision))
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 1, "body": ""})

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_FINDINGS
    assert "❌ FAIL" in bodies[0]["body"]


def test_reviewer_veto_with_failing_but_nonblocking_items_still_fails_the_gate(env, monkeypatch):
    """A checklist of only low/nit findings never populates `blocking_items`,
    but the reviewer can still veto the whole review (`passed=False`) — e.g.
    it disagrees with its own checklist. That veto must still fail the gate."""
    nit = ChecklistItem(label="nit", passed=False, file="x.py", line=1,
                         comment="style", severity="low")
    decision = ReviewDecision(passed=False, checklist=[nit])
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(decision))
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 1, "body": ""})

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_FINDINGS
    assert "❌ FAIL" in bodies[0]["body"]


def test_reviewer_unavailable_means_did_not_run(env, monkeypatch):
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=ReviewerUnavailable("no verdict")))
    assert run.main() == run.EXIT_DID_NOT_RUN


def test_reviewer_unexpected_exception_means_did_not_run(env, monkeypatch):
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=RuntimeError("boom")))
    assert run.main() == run.EXIT_DID_NOT_RUN


def test_transport_error_decision_means_did_not_run(env, monkeypatch):
    """`transport_error=True` means the reviewer session errored or never
    returned a result — the SAME "did not run" outcome as a raised
    `ReviewerUnavailable`, even though this decision otherwise looks
    checklist-shaped (`passed=False`, empty checklist). Assert zero GitHub
    API calls too: a transport-errored decision must never reach the
    upsert path and post a comment, which would look like a real verdict."""
    decision = ReviewDecision(passed=False, checklist=[], transport_error=True)
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(decision))

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a transport-errored decision must make zero GitHub API calls")

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_DID_NOT_RUN


def test_reviewer_veto_isolates_blocking_or_from_tampered_and_passed(env, monkeypatch):
    """Isolate the FIRST disjunct of `verdict = "FAIL" if (blocking or
    tampered or not decision.passed) else "PASS"`: a checklist item graded
    blocking must fail the gate even when `decision.passed=True` (the
    reviewer's own top-level verdict disagrees with its checklist) and the
    tamper guard is clean — so an ablation that deleted the `blocking or`
    term specifically (leaving only `tampered or not decision.passed`)
    would still show green here without this test."""
    item = ChecklistItem(label="bug", passed=False, file="src/app.py", line=2,
                          comment="off-by-one", severity="high")
    decision = ReviewDecision(passed=True, checklist=[item])
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(decision))
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 1, "body": ""})

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_FINDINGS
    assert "❌ FAIL" in bodies[0]["body"]
    assert "src/app.py:2" in bodies[0]["body"]


def test_tampered_true_with_no_reasons_still_fails_via_or_tampered(env, monkeypatch):
    """Isolate the SECOND disjunct: an aggregate-tampered report with an
    EMPTY `reasons` list produces zero `tamper_items`, so `blocking` stays
    exactly `decision.blocking_items` (empty here) and only `tampered`
    itself carries the fail signal. An ablation that dropped the bare
    `tampered or` term would still show green here without this test."""
    report = TamperReport(
        tampered=True, tests_before=2, tests_after=1,
        assertions_before=2, assertions_after=1, reasons=[],
    )
    monkeypatch.setattr(run, "tamper_check_between", lambda *a, **kw: report)
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 1, "body": ""})

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_FINDINGS
    assert "❌ FAIL" in bodies[0]["body"]
    assert "TAMPERED" in bodies[0]["body"]


def test_net_zero_cross_file_tamper_reasons_are_advisory_not_blocking(env, monkeypatch):
    """`tamper_report.tampered=False` (the guard's own AGGREGATE verdict)
    with a non-empty `reasons` list (e.g. a net-zero move of an assertion
    from one file to another during an ordinary refactor) must render those
    reasons as ADVISORY context, never as a blocking failure — the
    aggregate, not the per-file free text, is the fail signal. This pins
    the caller-side half of that routing (the `if tampered: ... else: ...`
    branch in `main`), independent of `_tamper_checklist_items`'s own
    severity-mirroring."""
    report = TamperReport(
        tampered=False, tests_before=2, tests_after=2,
        assertions_before=4, assertions_after=4,
        reasons=["tests/bar.py: assertions 3->2 (moved to tests/other.py)"],
    )
    monkeypatch.setattr(run, "tamper_check_between", lambda *a, **kw: report)
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 1, "body": ""})

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_OK
    body = bodies[0]["body"]
    assert "✅ PASS" in body
    # The blocking table is empty ("None.") ...
    blocking_idx = body.find("### Blocking findings")
    advisory_idx = body.find("Advisory findings")
    assert blocking_idx != -1 and advisory_idx != -1
    assert "None." in body[blocking_idx:advisory_idx]
    # ... and the reason string landed in the advisory section instead.
    assert "moved to tests/other.py" in body[advisory_idx:]


def test_github_api_url_env_var_is_honored_for_ghes(env, monkeypatch):
    """On GitHub Enterprise Server, `GITHUB_API_URL` is set by the runner to
    the GHES host's own REST API (not api.github.com). Pin that `main`
    reads it and threads it into `github.GitHubClient(api_url=...)` — an
    Action that hard-codes `github.DEFAULT_API_URL` would silently call the
    wrong host (and, for a GHES instance behind a firewall, simply fail to
    connect) on every GHES-hosted run."""
    monkeypatch.setenv("GITHUB_API_URL", "https://ghes.example.com/api/v3")
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if request.method == "GET":
            return httpx.Response(200, json=[])
        return httpx.Response(201, json={"id": 1, "body": ""})

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_OK
    assert seen_urls, "expected at least one GitHub API call"
    assert all(url.startswith("https://ghes.example.com/api/v3") for url in seen_urls)


def test_comment_url_output_honors_github_server_url_for_ghes(env, monkeypatch):
    """`comment_url` is a human-facing link, built from `repo_full`/`pr_number`
    and the posted comment's id rather than returned by the API. On GitHub
    Enterprise Server, hardcoding `https://github.com` here would produce a
    dead link — the runner sets `GITHUB_SERVER_URL` to the GHES host's own web
    origin (distinct from `GITHUB_API_URL`, its REST API origin, already
    covered by test_github_api_url_env_var_is_honored_for_ghes above), and
    `_post_and_exit` must build the URL from that instead of a literal."""
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://ghes.example.com")
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        return httpx.Response(201, json={"id": 42, "body": ""})

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_OK
    outputs = env["out_path"].read_text(encoding="utf-8")
    assert "comment_url=https://ghes.example.com/" in outputs
    assert "#issuecomment-42" in outputs


def test_dry_run_makes_no_http_calls(env, monkeypatch, capsys):
    monkeypatch.setenv("INPUT_DRY_RUN", "true")
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("dry_run must make zero GitHub API calls")

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_OK
    out = capsys.readouterr().out
    assert run.MARKER in out


# --------------------------------------------------------------------------- #
# workflow_run: reconstruct the PR over REST, no checkout available           #
# --------------------------------------------------------------------------- #


def test_workflow_run_event_reaches_the_review_path(workflow_env, monkeypatch):
    """Acceptance criterion 1a: a `workflow_run` event fixture reaches the
    review path. PR number/head sha must come from
    `workflow_run.pull_requests[0]` — this event carries no `pull_request`
    key at all, so if `run.py` tried to read one it would crash or refuse,
    not silently pass."""
    pr_payload = _pr_rest_payload()
    files_payload = [_pr_file("src/app.py"), _pr_file("tests/bar.py")]
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    handler, calls = _rest_handler(pr_payload, files_payload)
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_OK
    assert any(m == "GET" and re.search(r"/pulls/7$", u) for m, u in calls)
    assert any(m == "GET" and "/pulls/7/files" in u for m, u in calls)
    assert any(m == "POST" and u.endswith("/comments") for m, u in calls)


def test_workflow_run_fork_pr_is_skipped(workflow_env, monkeypatch, capsys):
    """The `workflow_run` path reconstructs `_is_fork_pr`'s input over REST
    (`get_pull`) instead of reading a `pull_request` payload, but the fork
    check itself is the SAME reused function and must still fire — and still
    precede any Anthropic-credential read, exactly like the `pull_request`
    trigger's fork skip."""
    pr_payload = _pr_rest_payload(fork=True)
    monkeypatch.setattr(
        run, "_configure_credential",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("credential must not be read before the fork check")),
    )
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    handler, calls = _rest_handler(pr_payload)
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_OK
    out = capsys.readouterr().out
    assert "skipping" in out.lower()
    assert "::add-mask::" not in out
    # Only the one `get_pull` call was needed to learn the fork fact — no
    # file listing, no contents fetch, no comment post.
    assert len(calls) == 1
    assert calls[0][0] == "GET"
    assert calls[0][1].endswith("/pulls/7")


def test_workflow_run_closed_pr_is_skipped(workflow_env, monkeypatch, capsys):
    pr_payload = _pr_rest_payload(state="closed")
    monkeypatch.setattr(
        run, "_configure_credential",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("credential must not be read for a closed PR")),
    )
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    handler, calls = _rest_handler(pr_payload)
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_OK
    out = capsys.readouterr().out
    assert "skipping" in out.lower()
    assert "::add-mask::" not in out


def test_workflow_run_without_pull_requests_entry_fails_closed(workflow_env, monkeypatch):
    """An empty `pull_requests` array no longer means an immediate refusal on
    its own — a fork PR is expected to hit exactly this shape (see run.py's
    module docstring's FORK `workflow_run` section), so this must attempt
    the artifact-resolution path rather than bailing out untried. What must
    still hold is: a `workflow_run` object too bare to trust (no `head_sha`
    of its own) fails before any GitHub API call at all, and one that *is*
    trustworthy but whose artifact cannot be retrieved fails closed after
    actually trying — exit 2 either way, never a comment."""
    workflow_env["event_path"].write_text(json.dumps({
        "repository": {"full_name": "acme/widgets"},
        "workflow_run": {"id": 555, "pull_requests": []},
    }))
    handler, calls = _rest_handler(_pr_rest_payload())
    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_DID_NOT_RUN
    assert calls == [], "a workflow_run object with no trusted head_sha of its own must fail before any GitHub API call"

    # Now a fully-formed, trustworthy `workflow_run` object — but no
    # `pr-context` artifact was ever uploaded for it. This must still fail
    # closed, but only after actually attempting the run-scoped lookup.
    workflow_env["event_path"].write_text(json.dumps(_fork_workflow_run_event(run_id=555)))
    handler, calls = _rest_handler(pulls={7: _pr_rest_payload()}, artifacts=[], artifact_zips={})
    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_DID_NOT_RUN
    assert not any(m in ("POST", "PATCH") for m, _ in calls)
    assert any("/actions/runs/555/artifacts" in u for m, u in calls), (
        f"expected a run-scoped artifact lookup against run 555, got: {calls}"
    )


def test_workflow_run_head_sha_moved_since_trigger_fails_closed(workflow_env, monkeypatch, capsys):
    """The event that triggered this `workflow_run` carried one head sha; if
    the API now reports a different one (a new commit landed on the PR after
    the triggering run started), reviewing the stale sha would silently
    review the wrong diff. Must refuse rather than proceed."""
    pr_payload = _pr_rest_payload(head_sha="f" * 40)  # event's default head_sha is "d" * 40
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    handler, calls = _rest_handler(pr_payload)
    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_DID_NOT_RUN
    out = capsys.readouterr().out
    assert "moved" in out.lower()
    assert not any(m == "POST" for m, _ in calls)


def test_workflow_run_comment_states_the_tamper_check_did_not_run(workflow_env, monkeypatch):
    """Acceptance criterion 4: when the tamper guard cannot run (no checked-
    out tree — always true in `workflow_run` mode), the posted comment must
    say so explicitly, verbatim, rather than silently reading as a clean
    PASS."""
    pr_payload = _pr_rest_payload()
    files_payload = [_pr_file("src/app.py")]
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    handler, _calls = _rest_handler(pr_payload, files_payload)
    bodies = []

    def wrap(request):
        resp = handler(request)
        if request.method == "POST" and str(request.url).endswith("/comments"):
            bodies.append(json.loads(request.content)["body"])
        return resp

    _mock_client(monkeypatch, wrap)
    assert run.main() == run.EXIT_OK
    assert len(bodies) == 1
    assert (
        "- **Tamper guard: DID NOT RUN** — no checked-out repository "
        "tree was available in this workflow_run context, so no "
        "test-tampering check was performed. This comment makes no "
        "claim about test tampering."
    ) in bodies[0]


def test_workflow_run_never_calls_the_tamper_guard(workflow_env, monkeypatch):
    """`tamper_check_between` is CHECKOUT-ONLY. Pin that the `workflow_run`
    path never even imports/invokes it — not "invokes it against an empty
    tree", not "invokes it and discards the result" — by making any call
    raise."""
    def _must_not_run(*a, **kw):
        raise AssertionError("tamper_check_between must never run in workflow_run mode")

    monkeypatch.setattr(run, "tamper_check_between", _must_not_run)
    pr_payload = _pr_rest_payload()
    files_payload = [_pr_file("src/app.py")]
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    handler, calls = _rest_handler(pr_payload, files_payload)
    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_OK


def test_workflow_run_contents_fetches_are_bounded_by_max_files(workflow_env, monkeypatch):
    """Acceptance criterion 5: `max_files` must bound contents fetches
    STRUCTURALLY, verified by counting calls — not by reading a log line.
    The PR's file listing here (3 files) exceeds `max_files` (1); exactly
    one `contents` GET may happen, for whichever single file survives
    `sorted(...)[:max_files]`."""
    monkeypatch.setenv("INPUT_MAX_FILES", "1")
    pr_payload = _pr_rest_payload(changed_files=3)
    files_payload = [_pr_file("a.py"), _pr_file("b.py"), _pr_file("c.py")]
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    handler, calls = _rest_handler(pr_payload, files_payload)
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_OK
    contents_calls = [u for m, u in calls if "/contents/" in u]
    assert len(contents_calls) == 1, (
        f"expected exactly 1 contents fetch (max_files=1 of 3 files), got {len(contents_calls)}: {contents_calls}"
    )
    assert contents_calls[0].endswith("/contents/a.py?ref=" + "d" * 40)


@pytest.mark.parametrize("target", ["pulls", "files", "contents"])
@pytest.mark.parametrize(
    "status, headers",
    [
        (301, {"location": "https://evil.example/"}),
        (403, {"x-ratelimit-remaining": "0"}),
        (404, {}),
        (429, {}),
        (500, {}),
    ],
)
def test_rest_failure_states_exit_two_and_post_no_pass_comment(workflow_env, monkeypatch, target, status, headers):
    """Acceptance criterion 3: every non-200 state from design section F
    (at least 301, 403 w/ `x-ratelimit-remaining: 0`, 404, 429, 500), on ANY
    of the three REST reads this path makes, must exit 2 with NO comment
    posted at all — never a silent PASS that quietly skipped whatever the
    failing call would have contributed."""
    pr_payload = _pr_rest_payload(changed_files=1)
    files_payload = [_pr_file("a.py")]
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    handler, calls = _rest_handler(pr_payload, files_payload, status_overrides={target: (status, headers)})
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_DID_NOT_RUN
    assert not any(m == "POST" for m, _ in calls), "an acquisition-phase failure must post no comment at all"
    assert not any(m == "PATCH" for m, _ in calls)


# --------------------------------------------------------------------------- #
# fork workflow_run: PR identity bound to the triggering run's own artifact   #
# --------------------------------------------------------------------------- #


def test_fork_workflow_run_resolves_pr_via_artifact_and_reviews(fork_workflow_env, monkeypatch):
    """The core fork-path happy path: no `pull_request` payload, no
    checkout — PR #7's identity is resolved from the `pr-context` artifact
    THIS run uploaded, cross-checked against the triggering `workflow_run`,
    and the review proceeds exactly as the same-repo path would."""
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    handler, calls = _rest_handler(
        pulls={7: _pr_rest_payload(fork=True)},
        files_payload=[_pr_file("src/app.py")],
        artifacts=[_artifact_meta(artifact_id=1)],
        artifact_zips={1: _pr_context_zip(number=7)},
    )
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_OK
    assert any(m == "GET" and re.search(r"/actions/runs/555/artifacts", u) for m, u in calls)
    assert any(m == "GET" and "/actions/artifacts/1/zip" in u for m, u in calls)
    assert any(m == "GET" and u.endswith("/pulls/7") for m, u in calls)
    assert any(m == "GET" and "/pulls/7/files" in u for m, u in calls)
    assert any(m == "POST" and u.endswith("/comments") for m, u in calls)


def test_fork_workflow_run_artifact_fetch_is_scoped_to_triggering_run_id(fork_workflow_env, monkeypatch):
    """BINDING (acceptance criterion 1): the artifact must be looked up by
    the triggering run's OWN id, never by name alone — a name-only lookup is
    forgeable by anyone who can get an artifact of that name attached to ANY
    workflow run in the repository. Mutating the fetch to a name-only
    lookup makes the first assertion below fail: the run-scoped URL
    `/actions/runs/999/artifacts` would never be requested at all."""
    fork_workflow_env["event_path"].write_text(json.dumps(_fork_workflow_run_event(run_id=999)))
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    handler, calls = _rest_handler(
        pulls={7: _pr_rest_payload(fork=True)},
        artifacts=[_artifact_meta(artifact_id=1)],
        artifact_zips={1: _pr_context_zip(number=7)},
    )
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_OK
    assert any(m == "GET" and re.search(r"/actions/runs/999/artifacts\b", u) for m, u in calls), calls
    assert any(m == "GET" and "/actions/artifacts/1/zip" in u for m, u in calls), calls


def test_two_open_prs_share_a_head_sha_artifact_selects_the_claimed_number(fork_workflow_env, monkeypatch):
    """IDENTITY (acceptance criterion 2): two distinct open PRs can share one
    head sha against different bases (e.g. the same fork branch opened
    against two different base branches). The artifact's claimed `number`
    — not the head sha alone — must pick which one gets reviewed."""
    shared_sha = "e" * 40
    fork_workflow_env["event_path"].write_text(json.dumps(
        _fork_workflow_run_event(head_sha=shared_sha, run_id=555)
    ))
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    pulls = {
        101: _pr_rest_payload(pr_number=101, head_sha=shared_sha, base_ref="main", fork=True),
        102: _pr_rest_payload(pr_number=102, head_sha=shared_sha, base_ref="release", fork=True),
    }
    handler, calls = _rest_handler(
        pulls=pulls,
        artifacts=[_artifact_meta(artifact_id=1)],
        artifact_zips={1: _pr_context_zip(number=102, head_sha=shared_sha)},
    )
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_OK
    assert any(m == "GET" and u.endswith("/pulls/102") for m, u in calls)
    assert not any(m == "GET" and u.endswith("/pulls/101") for m, u in calls)


def test_pull_whose_number_disagrees_with_the_artifact_is_refused(fork_workflow_env, monkeypatch):
    """IDENTITY (acceptance criterion 2): even though the pull is always
    fetched BY the artifact's claimed number (`GET /pulls/{number}`),
    `_assert_pull_matches_run` still checks the fetched object's own
    `number` field — belt-and-suspenders against an API/mock that reports an
    inconsistent identity. Dropping this comparison (leaving only head-sha
    equality) would let this mismatched pull through undetected."""
    fork_workflow_env["event_path"].write_text(json.dumps(_fork_workflow_run_event(run_id=555)))
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    inconsistent = _pr_rest_payload(pr_number=101, fork=True)  # served for GET /pulls/102
    handler, calls = _rest_handler(
        pulls={102: inconsistent},
        artifacts=[_artifact_meta(artifact_id=1)],
        artifact_zips={1: _pr_context_zip(number=102)},
    )
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_DID_NOT_RUN
    assert not any(m in ("POST", "PATCH") for m, _ in calls)


def test_pull_base_repository_mismatch_is_refused(fork_workflow_env, monkeypatch):
    """IDENTITY (acceptance criterion 3): the fetched pull's base repository
    must be THIS repository. Removing this comparison would accept a
    same-numbered, same-head-sha pull that is actually based against an
    entirely different repository."""
    fork_workflow_env["event_path"].write_text(json.dumps(_fork_workflow_run_event(run_id=555)))
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    wrong_base = _pr_rest_payload(fork=True, base_repo_full="attacker/widgets")
    handler, calls = _rest_handler(
        pulls={7: wrong_base},
        artifacts=[_artifact_meta(artifact_id=1)],
        artifact_zips={1: _pr_context_zip(number=7)},
    )
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_DID_NOT_RUN
    assert not any(m in ("POST", "PATCH") for m, _ in calls)


def test_pull_base_ref_empty_is_refused(fork_workflow_env, monkeypatch):
    fork_workflow_env["event_path"].write_text(json.dumps(_fork_workflow_run_event(run_id=555)))
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    empty_base_ref = _pr_rest_payload(fork=True, base_ref="")
    handler, calls = _rest_handler(
        pulls={7: empty_base_ref},
        artifacts=[_artifact_meta(artifact_id=1)],
        artifact_zips={1: _pr_context_zip(number=7)},
    )
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_DID_NOT_RUN
    assert not any(m in ("POST", "PATCH") for m, _ in calls)


def test_pull_head_repository_mismatch_is_refused(fork_workflow_env, monkeypatch):
    """The fetched pull's head repository must match the triggering
    workflow_run's own `head_repository.full_name` (default
    `someone-else/widgets`)."""
    fork_workflow_env["event_path"].write_text(json.dumps(_fork_workflow_run_event(run_id=555)))
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    wrong_head_repo = _pr_rest_payload(head_repo_full="not-the-triggering-fork/widgets")
    handler, calls = _rest_handler(
        pulls={7: wrong_head_repo},
        artifacts=[_artifact_meta(artifact_id=1)],
        artifact_zips={1: _pr_context_zip(number=7)},
    )
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_DID_NOT_RUN
    assert not any(m in ("POST", "PATCH") for m, _ in calls)


def test_pull_head_branch_mismatch_is_refused(fork_workflow_env, monkeypatch):
    """The fetched pull's head branch must match the triggering
    workflow_run's own `head_branch` (default `feature`)."""
    fork_workflow_env["event_path"].write_text(json.dumps(_fork_workflow_run_event(run_id=555)))
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    wrong_head_ref = _pr_rest_payload(fork=True, head_ref="some-other-branch")
    handler, calls = _rest_handler(
        pulls={7: wrong_head_ref},
        artifacts=[_artifact_meta(artifact_id=1)],
        artifact_zips={1: _pr_context_zip(number=7)},
    )
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_DID_NOT_RUN
    assert not any(m in ("POST", "PATCH") for m, _ in calls)


def test_fetched_pull_head_sha_disagreeing_with_trusted_run_is_refused(fork_workflow_env, monkeypatch):
    """The fetched pull's own head sha must equal the triggering
    workflow_run's trusted head sha — independent of the earlier
    artifact-vs-trusted-run binding check, this guards against the PR having
    moved (or the API disagreeing with itself) between the artifact upload
    and this read."""
    trusted_sha = "d" * 40
    fork_workflow_env["event_path"].write_text(json.dumps(
        _fork_workflow_run_event(head_sha=trusted_sha, run_id=555)
    ))
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    stale = _pr_rest_payload(head_sha="f" * 40)
    handler, calls = _rest_handler(
        pulls={7: stale},
        artifacts=[_artifact_meta(artifact_id=1)],
        artifact_zips={1: _pr_context_zip(number=7, head_sha=trusted_sha)},
    )
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_DID_NOT_RUN
    assert not any(m in ("POST", "PATCH") for m, _ in calls)


def test_artifact_head_sha_disagreeing_with_trusted_run_head_sha_is_refused(fork_workflow_env, monkeypatch):
    """BINDING: the artifact's OWN claimed head sha must equal the
    triggering workflow_run's trusted head sha before its claimed number is
    even used — this must fail before the pull is ever fetched by number."""
    fork_workflow_env["event_path"].write_text(json.dumps(
        _fork_workflow_run_event(head_sha="d" * 40, run_id=555)
    ))
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    handler, calls = _rest_handler(
        pulls={7: _pr_rest_payload(head_sha="d" * 40, fork=True)},
        artifacts=[_artifact_meta(artifact_id=1)],
        artifact_zips={1: _pr_context_zip(number=7, head_sha="f" * 40)},  # disagrees with trusted
    )
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_DID_NOT_RUN
    assert not any(m in ("POST", "PATCH") for m, _ in calls)
    assert not any(u.endswith("/pulls/7") for m, u in calls), (
        "must refuse before ever fetching the pull request by number"
    )


def test_pr_context_artifact_not_uploaded_fails_closed(fork_workflow_env, monkeypatch):
    """Acceptance criterion 4 (absent): no `pr-context` artifact was ever
    uploaded for this run — fail closed, no comment."""
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    handler, calls = _rest_handler(pulls={7: _pr_rest_payload(fork=True)}, artifacts=[], artifact_zips={})
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_DID_NOT_RUN
    assert not any(m in ("POST", "PATCH") for m, _ in calls)


def test_pr_context_zip_without_pr_json_member_fails_closed(fork_workflow_env, monkeypatch):
    """Acceptance criterion 4 (absent file inside the zip)."""
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    blob = _pr_context_zip(member="something-else.json")
    handler, calls = _rest_handler(
        pulls={7: _pr_rest_payload(fork=True)}, artifacts=[_artifact_meta(artifact_id=1)], artifact_zips={1: blob},
    )
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_DID_NOT_RUN
    assert not any(m in ("POST", "PATCH") for m, _ in calls)


def test_pr_context_artifact_not_a_zip_fails_closed(fork_workflow_env, monkeypatch):
    """Acceptance criterion 4 (malformed): the downloaded bytes aren't even
    a valid zip file."""
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    handler, calls = _rest_handler(
        pulls={7: _pr_rest_payload(fork=True)}, artifacts=[_artifact_meta(artifact_id=1)],
        artifact_zips={1: b"this is not a zip file at all"},
    )
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_DID_NOT_RUN
    assert not any(m in ("POST", "PATCH") for m, _ in calls)


_MALFORMED_PR_CONTEXT_CASES = [
    ("empty_file", b""),
    ("whitespace_only", b"   \n"),
    ("not_json", b"not json at all"),
    ("json_not_object", b"[1, 2, 3]"),
    ("number_missing", json.dumps({"head_sha": "d" * 40}).encode()),
    ("number_zero", json.dumps({"number": 0, "head_sha": "d" * 40}).encode()),
    ("number_negative", json.dumps({"number": -5, "head_sha": "d" * 40}).encode()),
    ("number_float", json.dumps({"number": 7.5, "head_sha": "d" * 40}).encode()),
    ("number_string", json.dumps({"number": "7", "head_sha": "d" * 40}).encode()),
    ("number_bool", json.dumps({"number": True, "head_sha": "d" * 40}).encode()),
    ("head_sha_missing", json.dumps({"number": 7}).encode()),
    ("head_sha_too_short", json.dumps({"number": 7, "head_sha": "d" * 39}).encode()),
    ("head_sha_too_long", json.dumps({"number": 7, "head_sha": "d" * 41}).encode()),
    ("head_sha_uppercase", json.dumps({"number": 7, "head_sha": "D" * 40}).encode()),
    ("head_sha_non_hex", json.dumps({"number": 7, "head_sha": "g" * 40}).encode()),
]


@pytest.mark.parametrize("case_name, raw_body", _MALFORMED_PR_CONTEXT_CASES)
def test_malformed_pr_context_fails_closed(fork_workflow_env, monkeypatch, case_name, raw_body):
    """Acceptance criterion 4: a malformed `pr-context` artifact — bad
    number shape, bad head-sha shape, non-JSON, non-object, or an empty file
    — must fail closed with no comment posted, never coerced into something
    reviewable."""
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    blob = _pr_context_zip(raw_body=raw_body)
    handler, calls = _rest_handler(
        pulls={7: _pr_rest_payload(fork=True)}, artifacts=[_artifact_meta(artifact_id=1)], artifact_zips={1: blob},
    )
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_DID_NOT_RUN, case_name
    assert not any(m in ("POST", "PATCH") for m, _ in calls), case_name


def test_fork_workflow_run_ambiguous_artifact_name_is_refused(fork_workflow_env, monkeypatch):
    """Two artifacts named `pr-context` on the same run is a fatal
    ambiguity — `find_run_artifact` must never guess/pick the first."""
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    handler, calls = _rest_handler(
        pulls={7: _pr_rest_payload(fork=True)},
        artifacts=[_artifact_meta(artifact_id=1), _artifact_meta(artifact_id=2)],
        artifact_zips={1: _pr_context_zip(number=7), 2: _pr_context_zip(number=999)},
    )
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_DID_NOT_RUN
    assert not any(m in ("POST", "PATCH") for m, _ in calls)


def test_fork_workflow_run_credential_not_read_before_artifact_resolved(fork_workflow_env, monkeypatch):
    """The fail-closed-before-credential-read guarantee extends to the
    fork artifact path: an unresolvable artifact must never reach the
    `credential` input at all."""
    monkeypatch.setattr(
        run, "_configure_credential",
        lambda *a, **kw: (_ for _ in ()).throw(
            AssertionError("credential must not be read before artifact resolution")
        ),
    )
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(exc=AssertionError("must not be called")))
    handler, _calls = _rest_handler(pulls={7: _pr_rest_payload(fork=True)}, artifacts=[], artifact_zips={})
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_DID_NOT_RUN


def test_fork_workflow_run_with_failed_conclusion_is_refused(fork_workflow_env, monkeypatch):
    """Defense in depth: a triggering `workflow_run` whose own `conclusion`
    is not `success` gets no artifact trust extended to it at all — refused
    before any GitHub API call."""
    fork_workflow_env["event_path"].write_text(json.dumps(
        _fork_workflow_run_event(conclusion="failure")
    ))
    handler, calls = _rest_handler(
        pulls={7: _pr_rest_payload(fork=True)}, artifacts=[_artifact_meta(artifact_id=1)],
        artifact_zips={1: _pr_context_zip(number=7)},
    )
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_DID_NOT_RUN
    assert calls == [], "must refuse before any API call when the triggering run itself did not succeed"


def test_same_repo_workflow_run_never_reads_an_artifact(workflow_env, monkeypatch):
    """Acceptance criterion 5: a `workflow_run` event with a non-empty
    `pull_requests` entry is the SAME-repository path — PR identity comes
    straight off the trusted payload, and this branch must never attempt to
    read an artifact at all (not merely 'succeed without one')."""
    pr_payload = _pr_rest_payload()
    files_payload = [_pr_file("src/app.py")]
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    handler, calls = _rest_handler(pr_payload, files_payload)
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_OK
    assert not any("/actions/" in u for m, u in calls), calls


# --------------------------------------------------------------------------- #
# Rendering helpers                                                           #
# --------------------------------------------------------------------------- #


def test_cell_collapses_newlines_and_escapes_pipes():
    assert run._cell("a\nb|c\r\nd") == "a b\\|c d"


def test_cell_escapes_at_signs_so_diff_text_cannot_become_a_mention():
    # A tamper-guard reason built from a changed path under an npm scoped
    # package (e.g. `packages/@acme/ui/foo.test.ts`) must never turn into a
    # live GitHub mention just because it flows through a findings table.
    cell = run._cell("test file deleted: packages/@acme/ui/foo.test.ts")
    assert "/@acme" not in cell
    assert "/\\@acme" in cell
    assert run._cell("cc @evil") == "cc \\@evil"


def test_cell_escapes_the_backslash_before_the_at_sign():
    # GFM/CommonMark pairs up backslashes two at a time before deciding
    # whether the character after them is escaped: an EVEN run of `\`
    # immediately before `@` leaves the `@` LIVE (mention-capable); only an
    # ODD run makes it inert. A diff-derived value can carry its own `\`
    # right before an `@` (e.g. a path fragment like
    # `src\@evilorg/x.test.ts`) — `_cell` must escape `\` FIRST so a value's
    # own backslash can never pair off with the backslash `_cell` adds,
    # which would silently turn an intended escape into a live mention.
    raw = "src\\@evilorg/x.test.ts"  # one backslash, then a bare @
    cell = run._cell(raw)
    at_index = cell.index("@")
    backslash_run = 0
    i = at_index - 1
    while i >= 0 and cell[i] == "\\":
        backslash_run += 1
        i -= 1
    assert backslash_run % 2 == 1, (
        f"{backslash_run} backslashes precede '@' — an EVEN count means "
        "CommonMark renders this '@' LIVE, not escaped"
    )


def test_truncate_drops_advisory_before_hard_truncating():
    advisory = [ChecklistItem(label="nit", passed=False, file="x.py", line=1,
                               comment="x" * 500, severity="low")]
    body = run.render_body(
        verdict="PASS", blocking=[], advisory=advisory, demoted_citations=[],
        model="m", files_total=1, files_reviewed=1,
        credential_mode="api_key", tampered=False,
    )
    assert "advisory" in body.lower() or "Advisory" in body
    huge_advisory = [
        ChecklistItem(label="nit", passed=False, file="x.py", line=i, comment="y" * 200, severity="low")
        for i in range(2000)
    ]
    huge_body = run.render_body(
        verdict="PASS", blocking=[], advisory=huge_advisory, demoted_citations=[],
        model="m", files_total=1, files_reviewed=1,
        credential_mode="api_key", tampered=False,
    )
    assert len(huge_body) <= run._BODY_CAP
    assert "omitted for length" in huge_body


def test_render_body_fails_closed_when_a_caller_forgets_tamper_ran():
    """`tamper_ran` must default to False, not True: a call site that forgets
    to pass it can never silently render a clean PASS that implies the guard
    ran. This is the exact defect class a prior review caught (a call site
    at the checkout path's no-changed-files branch omitted `tamper_ran` and,
    with a `True` default, rendered nothing at all about the tamper guard)."""
    body = run.render_body(
        verdict="PASS", blocking=[], advisory=[], demoted_citations=[],
        model="m", files_total=0, files_reviewed=0,
        credential_mode="api_key", tampered=False,
    )
    assert "Tamper guard: DID NOT RUN" in body, body
    for phrase in ("Tamper guard: TAMPERED", "tamper guard passed", "no tampering"):
        assert phrase not in body, body


# --------------------------------------------------------------------------- #
# Author mention                                                              #
# --------------------------------------------------------------------------- #


def _render(author_login="octocat", notify_state="edited", **overrides):
    kwargs = dict(
        verdict="PASS", blocking=[], advisory=[], demoted_citations=[],
        model="m", files_total=1, files_reviewed=1,
        credential_mode="api_key", tampered=False,
    )
    kwargs.update(overrides)
    return run.render_body(
        author_login=author_login, notify_state=notify_state, **kwargs
    )


def test_render_body_mentions_the_author_exactly_once_with_no_findings():
    # This drives the trivial case (no findings at all); the property that
    # a mention stays the ONLY `@` even when findings text carries one is
    # pinned separately below, by name, since that is the case an attacker
    # or an ordinary monorepo path could actually threaten.
    body = _render(author_login="octocat")
    assert body.count("@octocat") == 1
    assert body.count("@") == 1


def test_render_body_mentions_the_author_exactly_once_even_with_at_signs_in_findings():
    # Unlike the test above (blocking=[], advisory=[], so "exactly one @" is
    # trivially true), this drives findings whose text carries an `@` — a
    # tamper-guard reason built from a diff-controlled path — and pins that
    # the deliberate author mention is STILL the only live `@` in the body:
    # every other `@` must come back backslash-escaped inside its table cell.
    blocking = [ChecklistItem(
        label="tamper guard", passed=False, file="x.ts", line=1,
        comment="test file deleted: packages/@acme/ui/foo.test.ts", severity="critical",
    )]
    body = _render(author_login="octocat", blocking=blocking)
    assert body.count("@octocat") == 1
    assert "packages/@acme" not in body
    assert "packages/\\@acme" in body


def test_a_cited_path_with_an_at_sign_renders_the_path_verbatim():
    # An ordinary npm-scoped path (no attacker, no backtick) must render
    # UNCHANGED inside its code span. `_where` wraps it in backticks, and
    # CommonMark section 6.1 says backslash escapes are inert inside a code
    # span — so escaping "@" there would buy nothing (an intact span's "@"
    # was never mention-capable to begin with) while visibly corrupting an
    # everyday path like this one.
    blocking = [ChecklistItem(
        label="tamper guard", passed=False,
        file="packages/@acme/ui/foo.test.ts", line=3, comment="ok", severity="critical",
    )]
    body = _render(author_login="octocat", blocking=blocking)
    assert "`packages/@acme/ui/foo.test.ts:3`" in body
    assert "\\@acme" not in body


def test_a_backtick_in_a_diff_controlled_file_path_cannot_close_the_code_span():
    # `_where` wraps `item.file` in a single-backtick GFM code span. A file
    # path containing its OWN backtick (legal in a git filename) would close
    # that span early if the path were spliced in raw, letting whatever
    # follows — including a trailing `@login` — render as plain Markdown
    # outside the span. `_where` neutralizes backtick RUNS instead of
    # escaping "@": since an intact span already makes "@" inert (see the
    # test above), the path's own "@" is left to render verbatim while its
    # backtick can never break the span open.
    file = "x`@attacker`.py"
    blocking = [ChecklistItem(
        label="tamper guard", passed=False,
        file=file, line=5, comment="ok", severity="critical",
    )]
    body = _render(author_login="octocat", blocking=blocking)

    where_cell = run._where(file, 5)
    assert where_cell in body
    # Exactly the opening and closing fence survive — none of the path's OWN
    # backticks made it through to reopen or close the span early.
    assert where_cell.count("`") == 2
    assert "x`@attacker`.py" not in where_cell
    assert "x'@attacker'.py" in where_cell
    # The path's own "@" rendered verbatim (never escaped, per the test
    # above) but it never became a second live mention: the ONLY thing the
    # body actually mentions is the author, because "@attacker" here never
    # leaves the intact code span it is trapped inside.
    assert body.count("@octocat") == 1


@pytest.mark.parametrize(
    "login",
    [
        "dependabot[bot]", "renovate[bot]", "github-actions[bot]",
        "eve<script>", "a`b", "@eve", "-lead", "trail-",
        "ünïcode", "foo bar", "x" * 40, "", None,
    ],
)
def test_mention_is_omitted_for_unmentionable_logins(login):
    body = _render(author_login=login)
    assert "@" not in body
    assert "unknown" not in body.lower()
    assert "could not" not in body.lower()
    assert run._NOTIFIED_SENTENCE not in body
    assert run._NOT_NOTIFIED_SENTENCE not in body


@pytest.mark.parametrize("login", ["octo-cat", "Octo9"])
def test_mention_is_emitted_for_a_normal_login(login):
    body = _render(author_login=login)
    assert f"@{login}" in body
    assert body.count("@") == 1


@pytest.mark.parametrize("login", ["dou--ble", "E--E"])
def test_mention_is_emitted_for_a_grandfathered_double_hyphen_login(login):
    # GitHub's signup form now refuses a new double-hyphen login, but the
    # login NAMESPACE does not retroactively ban it: "E--E" is a real, live
    # `type: User` account (verified via `gh api /users/E--E`, created
    # 2015-02-18) that can open a pull request today. Rejecting it here
    # would silently drop the mention (and the notification) for that whole
    # class of grandfathered contributors — see `_LOGIN_RE`'s comment.
    body = _render(author_login=login)
    assert f"@{login}" in body
    assert body.count("@") == 1


@pytest.mark.parametrize(
    "login, expect_mention",
    [
        ("octocat", True),
        ("octo-cat", True),
        ("Octo9", True),
        ("a", True),
        ("dependabot[bot]", False),
        ("DEPENDABOT[BOT]", False),
        ("-lead", False),
        ("trail-", False),
        ("dou--ble", True),
        ("E--E", True),
        ("has space", False),
        ("has@at", False),
        ("octocat\n", False),
        ("x" * 39, True),
        ("x" * 40, False),
        ("", False),
        (None, False),
    ],
)
def test_mention_for_grammar(login, expect_mention):
    result = run._mention_for(login)
    if expect_mention:
        assert result == f"@{login}"
    else:
        assert result == ""


def test_second_run_patches_and_body_says_it_did_not_notify():
    """Pin the design decision on the SECOND run against an already-existing
    marked comment: only a PATCH happens (never a second POST), and the body
    it sends states plainly that this edit did not notify anyone."""
    calls: list[str] = []
    patched_bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": 3, "body": f"{run.MARKER}\nold"}])
        if request.method == "PATCH":
            payload = json.loads(request.content)
            patched_bodies.append(payload["body"])
            return httpx.Response(200, json={"id": 3, "body": payload["body"]})
        raise AssertionError("must not POST when a marked comment already exists")

    client = github.GitHubClient(token="t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    render = lambda creating: _render(  # noqa: E731
        author_login="octocat", notify_state="created" if creating else "edited"
    )
    github.upsert_comment(client, "o/r", 1, run.MARKER, render)

    assert calls == ["GET", "PATCH"]
    assert len(patched_bodies) == 1
    body = patched_bodies[0]
    assert body.count("@octocat") == 1
    assert run._NOT_NOTIFIED_SENTENCE in body
    assert run._NOTIFIED_SENTENCE not in body


def test_first_run_creates_and_body_says_it_notified():
    calls: list[str] = []
    created_bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json=[])
        payload = json.loads(request.content)
        created_bodies.append(payload["body"])
        return httpx.Response(201, json={"id": 9, "body": payload["body"]})

    client = github.GitHubClient(token="t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    render = lambda creating: _render(  # noqa: E731
        author_login="octocat", notify_state="created" if creating else "edited"
    )
    github.upsert_comment(client, "o/r", 1, run.MARKER, render)

    assert calls == ["GET", "POST"]
    assert len(created_bodies) == 1
    body = created_bodies[0]
    assert body.count("@octocat") == 1
    assert run._NOTIFIED_SENTENCE in body
    assert run._NOT_NOTIFIED_SENTENCE not in body


def test_update_path_body_never_claims_the_contributor_was_notified():
    body = _render(author_login="octocat", notify_state="edited")
    assert run._NOTIFIED_SENTENCE not in body
    assert run._NOT_NOTIFIED_SENTENCE in body


def test_dry_run_body_does_not_claim_a_comment_was_edited(env, monkeypatch, capsys):
    # Dry-run makes ZERO HTTP calls (see test_dry_run_makes_no_http_calls) —
    # nothing was created and nothing was edited, so the body must not carry
    # either the "created" or the "edited" honesty sentence, only the
    # dedicated "not_posted" one.
    monkeypatch.setenv("INPUT_DRY_RUN", "true")
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("dry_run must make zero GitHub API calls")

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_OK
    out = capsys.readouterr().out
    assert run._NOT_POSTED_SENTENCE in out
    assert run._NOTIFIED_SENTENCE not in out
    assert run._NOT_NOTIFIED_SENTENCE not in out


def test_post_failure_summary_does_not_claim_an_edit(env, monkeypatch):
    # The POST failed (every attempt 500s), so nothing was created and
    # nothing was edited — the step summary this except-branch writes must
    # not claim either happened.
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        return httpx.Response(500)

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_DID_NOT_RUN
    summary = env["summary_path"].read_text(encoding="utf-8")
    assert run._NOT_POSTED_SENTENCE in summary
    assert run._NOTIFIED_SENTENCE not in summary
    assert run._NOT_NOTIFIED_SENTENCE not in summary


def test_step_summary_carries_the_body_that_was_actually_sent(env, monkeypatch):
    # `_tracking_render` exists so the job summary reflects the EXACT body
    # that was POSTed/PATCHed, not a second, independently-rendered copy
    # that could (for example) disagree on the notify sentence.
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    sent_bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        payload = json.loads(request.content)
        sent_bodies.append(payload["body"])
        return httpx.Response(201, json={"id": 1, "body": payload["body"]})

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_OK
    summary = env["summary_path"].read_text(encoding="utf-8")
    assert len(sent_bodies) == 1
    assert sent_bodies[0] in summary
    assert run._NOTIFIED_SENTENCE in sent_bodies[0]


def test_note_and_model_cannot_add_a_second_mention():
    # `render_body`'s docstring claims `author_login` is the ONLY source of
    # a mention — `note` and `model` are free text too (an operator input
    # and, potentially, diff-adjacent text) and must not be spliced in raw.
    body = _render(
        author_login="octocat",
        note="cc @evil see packages/@acme too",
        model="claude-@sneaky`x`",
    )
    assert body.count("@octocat") == 1
    assert "cc @evil" not in body
    assert "cc \\@evil" in body
    assert "packages/@acme" not in body
    assert "packages/\\@acme" in body
    # `model` sits inside a code span: its own "@" stays intact (inert
    # there, same reasoning as the file-path column) but its own backtick
    # must not be able to break the span open.
    assert "`claude-@sneaky'x'`" in body


def test_mention_is_never_assembled_from_pr_title_or_body(env, monkeypatch):
    event_path = env["event_path"]
    event = json.loads(event_path.read_text(encoding="utf-8"))
    event["pull_request"]["title"] = "ping @someoneelse"
    event["pull_request"]["body"] = "cc @someoneelse and @another"
    event["pull_request"]["user"] = {"login": "octocat"}
    event_path.write_text(json.dumps(event))

    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 1, "body": ""})

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_OK
    body = bodies[0]["body"]
    assert "@someoneelse" not in body
    assert "@another" not in body
    assert body.count("@octocat") == 1


def test_missing_user_object_still_posts_without_a_mention(env, monkeypatch):
    event_path = env["event_path"]
    event = json.loads(event_path.read_text(encoding="utf-8"))
    event["pull_request"]["user"] = None
    event_path.write_text(json.dumps(event))

    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 1, "body": ""})

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_OK
    assert "@" not in bodies[0]["body"]


def test_a_bot_type_author_is_not_mentioned_even_with_a_valid_looking_login(env, monkeypatch):
    # A GitHub App author whose login carries no "[bot]" suffix would pass
    # `_mention_for`'s grammar check; the user object's own `type` is what
    # keeps it from being pinged.
    event_path = env["event_path"]
    event = json.loads(event_path.read_text(encoding="utf-8"))
    event["pull_request"]["user"] = {"login": "some-app", "type": "Bot"}
    event_path.write_text(json.dumps(event))

    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 1, "body": ""})

    _mock_client(monkeypatch, handler)
    assert run.main() == run.EXIT_OK
    assert "@" not in bodies[0]["body"]
    assert run._mention_for("some-app") == "@some-app"


@pytest.mark.parametrize("user, expected", [
    ({"login": "octocat", "type": "User"}, "octocat"),
    ({"login": "octocat"}, "octocat"),
    ({"login": "some-app", "type": "Bot"}, ""),
    ({"login": "dependabot[bot]", "type": "Bot"}, ""),
    ({"login": None, "type": "User"}, ""),
    ({"login": 12345, "type": "User"}, ""),
    (None, ""),
    ("octocat", ""),
])
def test_author_login_from_the_user_object(user, expected):
    assert run._author_login(user) == expected


def _capturing_rest_handler(pr_payload, files_payload):
    inner, calls = _rest_handler(pr_payload, files_payload)
    posted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/comments"):
            posted.append(json.loads(request.content)["body"])
        return inner(request)

    return handler, posted


@pytest.mark.parametrize("user, mention", [
    ({"login": "octocat", "type": "User"}, "@octocat"),
    ({"login": "some-app", "type": "Bot"}, None),
    (None, None),
])
def test_workflow_run_mentions_the_author_from_the_rest_pull(workflow_env, monkeypatch, user, mention):
    # The workflow_run path has no `pull_request` payload: the author comes
    # from `GET /pulls/{n}`'s own `user` object, the same way the
    # pull_request path reads it from the event.
    pr_payload = _pr_rest_payload()
    pr_payload["user"] = user
    files_payload = [_pr_file("src/app.py")]
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    handler, posted = _capturing_rest_handler(pr_payload, files_payload)
    _mock_client(monkeypatch, handler)

    assert run.main() == run.EXIT_OK
    assert len(posted) == 1
    if mention is None:
        assert "@" not in posted[0]
    else:
        assert posted[0].count(mention) == 1
        assert run._NOTIFIED_SENTENCE in posted[0]


def test_main_passes_author_login_through(env, monkeypatch):
    monkeypatch.setattr(run, "review_diff", _fake_review_diff(_pass_decision()))
    calls: list[tuple[str, str]] = []
    _mock_client(monkeypatch, _no_comments_then_create_handler(calls))

    captured = {}
    real_render_body = run.render_body

    def _spy(*args, **kwargs):
        captured["author_login"] = kwargs.get("author_login")
        captured["notify_state"] = kwargs.get("notify_state")
        return real_render_body(*args, **kwargs)

    monkeypatch.setattr(run, "render_body", _spy)
    assert run.main() == run.EXIT_OK
    assert captured["author_login"] == "octocat"
    assert captured["notify_state"] == "created"


# --------------------------------------------------------------------------- #
# github.py: write-surface enforcement, comment upsert, status-code handling  #
# --------------------------------------------------------------------------- #


def test_write_surface_violation_blocks_disallowed_paths():
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        return httpx.Response(200, json={})

    client = github.GitHubClient(token="t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    with pytest.raises(github.WriteSurfaceViolation):
        client._send("POST", "/repos/o/r/pulls/1/merge")
    with pytest.raises(github.WriteSurfaceViolation):
        client._send("PATCH", "/repos/o/r/pulls/1")
    with pytest.raises(github.WriteSurfaceViolation):
        client._send("POST", "/repos/o/r/pulls/1/reviews")
    # PUT /.../pulls/{n}/merge is the actual merge endpoint, and DELETE would
    # remove a comment or a ref — both must be refused exactly like the
    # POST/PATCH cases above. A one-change-at-a-time ablation (an early
    # `return` for either verb in `_assert_write_allowed`) must turn these red.
    with pytest.raises(github.WriteSurfaceViolation):
        client._send("PUT", "/repos/o/r/pulls/1/merge")
    with pytest.raises(github.WriteSurfaceViolation):
        client._send("DELETE", "/repos/o/r/issues/comments/9")
    with pytest.raises(github.WriteSurfaceViolation):
        client._send("DELETE", "/repos/o/r/git/refs/heads/main")
    # Section G widens the read surface to exactly three GET shapes
    # (pulls/{n}, pulls/{n}/files, contents/{path}) — everything ELSE on
    # those same resources, including other verbs and neighboring paths one
    # segment away, must stay refused. A guard that was accidentally widened
    # to a prefix match (e.g. matching `/pulls/1` as a prefix of `/pulls/1/
    # merge`) would let every one of these through instead of raising.
    with pytest.raises(github.WriteSurfaceViolation):
        client._send("GET", "/repos/o/r/pulls/1/merge")
    with pytest.raises(github.WriteSurfaceViolation):
        client._send("GET", "/repos/o/r/pulls/1/reviews")
    with pytest.raises(github.WriteSurfaceViolation):
        client._send("GET", "/repos/o/r/pulls/1/commits")
    with pytest.raises(github.WriteSurfaceViolation):
        client._send("GET", "/repos/o/r/pulls/1/files/extra")
    with pytest.raises(github.WriteSurfaceViolation):
        client._send("GET", "/repos/o/r/pulls")
    # Path traversal out of `contents/` and back into a disallowed shape must
    # not be reachable through the read surface either — `_CONTENTS_PATH`
    # alone (`[^?]+`) would match this; `_is_safe_contents_path` is what
    # must reject it.
    with pytest.raises(github.WriteSurfaceViolation):
        client._send("GET", "/repos/o/r/contents/../../pulls/1/merge")
    with pytest.raises(github.WriteSurfaceViolation):
        client._send("PUT", "/repos/o/r/contents/x")
    with pytest.raises(github.WriteSurfaceViolation):
        client._send("DELETE", "/repos/o/r/pulls/1")
    with pytest.raises(github.WriteSurfaceViolation):
        client._send("POST", "/repos/o/r/pulls/1/files")
    assert calls == [], "a refused write must never reach the transport"


def test_write_surface_allows_comment_endpoints_including_query_strings():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    client = github.GitHubClient(token="t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    client._send("GET", "/repos/o/r/issues/1/comments?per_page=100")


def test_read_surface_allows_exactly_the_three_pr_read_paths():
    """Acceptance criterion 2's positive case: `GET /pulls/{n}`, `GET
    /pulls/{n}/files`, and `GET /contents/{path}` must each be reachable —
    not merely refused-everything-else, which `test_write_surface_violation_
    blocks_disallowed_paths` alone would not catch (a guard that refused
    literally every path would also pass that test)."""
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.url.path.endswith("/files"):
            return httpx.Response(200, json=[])
        if "/contents/" in request.url.path:
            return httpx.Response(200, json={"type": "file", "encoding": "base64", "content": ""})
        return httpx.Response(200, json={"number": 1})

    client = github.GitHubClient(token="t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    client.get_pull("o/r", 1)
    client.list_pull_files("o/r", 1)
    client.get_contents("o/r", "src/app.py", ref="deadbeef")
    assert len(calls) == 3
    assert calls[0][1].endswith("/repos/o/r/pulls/1")
    assert calls[1][1].endswith("/repos/o/r/pulls/1/files?per_page=100&page=1")
    assert "/repos/o/r/contents/src/app.py" in calls[2][1]


def test_upsert_creates_when_no_marked_comment_exists():
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": 5, "body": "unrelated"}])
        return httpx.Response(201, json={"id": 9, "body": "new"})

    client = github.GitHubClient(token="t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    c = github.upsert_comment(client, "o/r", 1, run.MARKER, "new")
    assert c.id == 9
    assert [m for m, _ in calls] == ["GET", "POST"]


def test_upsert_updates_in_place_never_duplicates():
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": 3, "body": f"{run.MARKER}\nold"}])
        if request.method == "PATCH":
            return httpx.Response(200, json={"id": 3, "body": "updated"})
        raise AssertionError("must not POST when a marked comment already exists")

    client = github.GitHubClient(token="t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    c = github.upsert_comment(client, "o/r", 1, run.MARKER, "updated")
    assert c.id == 3
    assert [m for m, _ in calls] == ["GET", "PATCH"]


def test_find_marked_comment_picks_lowest_id_among_duplicates():
    comments = [
        github.Comment(id=42, body=f"{run.MARKER}\nsecond"),
        github.Comment(id=7, body=f"{run.MARKER}\nfirst"),
        github.Comment(id=100, body="unrelated"),
    ]
    found = github.find_marked_comment(comments, run.MARKER)
    assert found is not None and found.id == 7


def test_list_comments_paginates_by_its_own_page_counter_not_the_link_header():
    """Regression: GitHub's alternate ``/repositories/{id}/...`` Link-header

    form previously made ``_next_link`` return an absolute URL that
    ``_assert_write_allowed`` then refused (it only matches ``/repos/...``),
    turning a successful review into an exit-2 failure. Pagination is now
    driven by a ``page=`` counter this client owns, so it must reach page 2
    (and see that comment) even when the first response's ``Link`` header is
    in that problematic form — proving the header is no longer consulted.
    """
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if "page=2" in str(request.url):
            return httpx.Response(200, json=[{"id": 2, "body": "second page"}])
        assert "page=1" in str(request.url)
        return httpx.Response(
            200,
            json=[{"id": i, "body": "x"} for i in range(100)],
            headers={
                "Link": (
                    '<https://api.github.com/repositories/999/issues/1/comments?page=2>; '
                    'rel="next"'
                )
            },
        )

    client = github.GitHubClient(token="t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    comments = client.list_comments("o/r", 1)
    assert [c.id for c in comments] == [*range(100), 2]
    assert len(requests) == 2


def test_list_comments_stops_at_the_page_cap_without_erroring():
    """A pull request with 1,000+ prior comments must not loop forever or

    raise — it stops at the documented ``_MAX_LIST_PAGES`` bound. A marked
    comment that would only appear beyond that bound reads as absent (see
    the README's "Known limitation" note on this), not as a crash.
    """
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return httpx.Response(200, json=[{"id": call_count["n"], "body": "x"} for _ in range(100)])

    client = github.GitHubClient(token="t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    comments = client.list_comments("o/r", 1)
    assert call_count["n"] == github._MAX_LIST_PAGES
    assert len(comments) == github._MAX_LIST_PAGES * 100


@pytest.mark.parametrize(
    "status, body_text, headers, expect_message",
    [
        (401, "", {}, "401"),
        (404, "", {}, "404"),
        (410, "", {}, "410 Gone"),
        (403, "Resource not accessible by integration", {}, "pull-requests: write"),
    ],
)
def test_send_raises_named_errors_without_retry(status, body_text, headers, expect_message):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(status, text=body_text, headers=headers)

    client = github.GitHubClient(token="t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    with pytest.raises(github.GitHubAPIError, match=expect_message):
        client._send("GET", "/repos/o/r/issues/1/comments")
    assert len(calls) == 1


def test_send_refuses_to_follow_redirect():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"location": "https://evil.example/"})

    client = github.GitHubClient(token="t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    with pytest.raises(github.GitHubAPIError, match="redirected"):
        client._send("GET", "/repos/o/r/issues/1/comments")


def test_send_retries_5xx_then_raises():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503)

    client = github.GitHubClient(token="t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    with pytest.raises(github.GitHubAPIError, match="503"):
        client._send("GET", "/repos/o/r/issues/1/comments")
    assert len(calls) == 1 + github._MAX_5XX_RETRIES


def test_send_backs_off_and_succeeds_on_429_then_200():
    calls = []
    slept = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(200, json=[])

    client = github.GitHubClient(token="t", transport=httpx.MockTransport(handler), sleep=slept.append)
    resp = client._send("GET", "/repos/o/r/issues/1/comments")
    assert resp.status_code == 200
    assert len(calls) == 2
    assert slept == [1.0]


def test_send_truncates_body_once_on_422_then_retries():
    seen_bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen_bodies.append(len(payload["body"]))
        if len(seen_bodies) == 1:
            return httpx.Response(422)
        return httpx.Response(201, json={"id": 1, "body": payload["body"]})

    client = github.GitHubClient(token="t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    big_body = "x" * (github.MAX_BODY_CHARS + 500)
    resp = client._send("POST", "/repos/o/r/issues/1/comments", json={"body": big_body})
    assert resp.status_code == 201
    assert seen_bodies[0] == len(big_body)
    assert seen_bodies[1] == github.MAX_BODY_CHARS


def test_upsert_relists_and_patches_on_create_failure_duplicate_hazard():
    """A POST that raises may still have created the comment server-side —
    the upsert must re-list and PATCH rather than leaving the caller to retry
    into a duplicate POST."""
    calls = []
    post_attempted = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if request.method == "GET":
            if post_attempted["n"] == 0:
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[{"id": 55, "body": f"{run.MARKER}\nlanded"}])
        if request.method == "POST":
            post_attempted["n"] += 1
            return httpx.Response(500)
        if request.method == "PATCH":
            return httpx.Response(200, json={"id": 55, "body": "updated"})
        raise AssertionError(request.method)

    client = github.GitHubClient(token="t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    c = github.upsert_comment(client, "o/r", 1, run.MARKER, "updated")
    assert c.id == 55
    assert calls.count("POST") == 1 + github._MAX_5XX_RETRIES
    assert calls[-1] == "PATCH"


def test_duplicate_hazard_fallback_renders_as_creating_even_though_it_patches():
    """The re-list-then-PATCH fallback above lands its own comment via an
    HTTP PATCH, but the docstring's claim ("a create DID happen ... even
    though this call's own HTTP verb is PATCH") is only true if the caller's
    render callable is actually invoked with creating=True on that specific
    call — pin that a mutation of the fallback to creating=False would be
    caught, since it is not observable from the transport alone."""
    post_attempted = {"n": 0}
    seen_creating: list[bool] = []

    def render(creating: bool) -> str:
        seen_creating.append(creating)
        return f"{run.MARKER}\nrendered creating={creating}"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            if post_attempted["n"] == 0:
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[{"id": 55, "body": f"{run.MARKER}\nlanded"}])
        if request.method == "POST":
            post_attempted["n"] += 1
            return httpx.Response(500)
        if request.method == "PATCH":
            payload = json.loads(request.content)
            return httpx.Response(200, json={"id": 55, "body": payload["body"]})
        raise AssertionError(request.method)

    client = github.GitHubClient(token="t", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    c = github.upsert_comment(client, "o/r", 1, run.MARKER, render)
    assert c.id == 55
    assert "creating=True" in c.body
    # One render for every POST attempt (each retried creating=True render)
    # plus the final fallback PATCH render, also creating=True.
    assert seen_creating[-1] is True
