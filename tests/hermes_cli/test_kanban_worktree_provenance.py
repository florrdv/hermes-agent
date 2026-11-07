"""Worktree teardown only removes kanban's own ``<repo>/.worktrees/<task-id>``.

``_resolve_worktree_workspace`` adopts pre-existing linked worktrees (an
explicit ``--workspace worktree:<path>`` whose branch matches, and the legacy
reuse of a different-branch checkout). Completion, archive, the deferred
parent sweep and ``kanban gc`` used to ``git worktree remove`` any of those
once clean and pushed, deleting a user's long-lived worktree. Only the
canonical kanban-managed path is removable now, and only the auto-generated
``wt/<task-id>`` branch is deleted with it.
"""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import kanban_ops


def _git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A project repo with a remote whose history is fully pushed."""
    origin = tmp_path / "origin.git"
    _git("init", "--bare", str(origin))
    project = tmp_path / "project"
    _git("clone", str(origin), str(project))
    _git("-C", str(project), "config", "user.email", "t@example.com")
    _git("-C", str(project), "config", "user.name", "t")
    (project / "README.md").write_text("hello\n", encoding="utf-8")
    _git("-C", str(project), "add", "README.md")
    _git("-C", str(project), "commit", "-m", "init")
    _git("-C", str(project), "push", "origin", "HEAD")
    return project


def _user_worktree(repo: Path, path: Path, branch: str) -> Path:
    """A user's own clean, pushed linked worktree, created outside kanban."""
    _git("-C", str(repo), "worktree", "add", "-b", branch, str(path), "HEAD")
    _git("-C", str(path), "push", "-u", "origin", branch)
    return path


def _branch_exists(repo: Path, branch: str) -> bool:
    return bool(_git("-C", str(repo), "branch", "--list", branch).strip())


def _worktree_task(conn, workspace_path: Path, branch: str | None = None) -> str:
    """Create a worktree task and materialize it the way the dispatcher does."""
    tid = kb.create_task(
        conn, title="wt", assignee="worker",
        workspace_kind="worktree", workspace_path=str(workspace_path),
        branch_name=branch,
    )
    task = kb.get_task(conn, tid)
    path, resolved_branch = kbw._resolve_worktree_workspace(task)
    kbw.set_workspace_path(conn, tid, path)
    kbw.set_branch_name(conn, tid, resolved_branch)
    _git("-C", str(path), "push", "-u", "origin", resolved_branch)
    return tid


def _complete(conn, tid: str) -> None:
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    assert kb.claim_task(conn, tid, claimer="worker") is not None
    assert kb.complete_task(conn, tid, summary="done")


@pytest.mark.parametrize("inside_repo", [False, True])
def test_adopted_user_worktree_survives_completion(
    kanban_home: Path, repo: Path, tmp_path: Path, inside_repo: bool
) -> None:
    """--workspace worktree:<existing worktree> with a matching branch adopts
    the user's tree; completing the card must not delete it or its branch."""
    location = repo / ".worktrees" / "user-long" if inside_repo else tmp_path / "userwt"
    userwt = _user_worktree(repo, location, "wt/user-long")
    with kbc.connect_closing() as conn:
        tid = _worktree_task(conn, userwt, branch="wt/user-long")
        assert Path(kb.get_task(conn, tid).workspace_path) == userwt.resolve()
        _complete(conn, tid)
    assert (userwt / "README.md").is_file()
    assert _branch_exists(repo, "wt/user-long")


def test_legacy_reuse_of_other_branch_worktree_survives(
    kanban_home: Path, repo: Path, tmp_path: Path
) -> None:
    """A worktree on a different branch with no repo to anchor a fallback on is
    reused as-is (legacy path); it is still the user's, so it is preserved."""
    userwt = _user_worktree(repo, tmp_path / "userwt", "feature/x")
    with kbc.connect_closing() as conn:
        tid = _worktree_task(conn, userwt)
        assert kb.get_task(conn, tid).branch_name == "feature/x"
        _complete(conn, tid)
    assert (userwt / "README.md").is_file()
    assert _branch_exists(repo, "feature/x")


def test_canonical_worktree_and_auto_branch_removed(kanban_home: Path, repo: Path) -> None:
    with kbc.connect_closing() as conn:
        tid = _worktree_task(conn, repo)
        wt = Path(kb.get_task(conn, tid).workspace_path)
        assert wt == (repo / ".worktrees" / tid).resolve()
        _complete(conn, tid)
    assert not wt.exists()
    assert not _branch_exists(repo, f"wt/{tid}")


@pytest.mark.parametrize("branch", ["wt/custom-name", "feature/x"])
def test_canonical_worktree_removed_but_custom_branch_kept(
    kanban_home: Path, repo: Path, branch: str
) -> None:
    with kbc.connect_closing() as conn:
        tid = _worktree_task(conn, repo, branch=branch)
        wt = Path(kb.get_task(conn, tid).workspace_path)
        _complete(conn, tid)
    assert not wt.exists()
    assert _branch_exists(repo, branch)


def test_canonical_worktree_with_unpushed_work_preserved(kanban_home: Path, repo: Path) -> None:
    with kbc.connect_closing() as conn:
        tid = _worktree_task(conn, repo)
        wt = Path(kb.get_task(conn, tid).workspace_path)
        (wt / "work.txt").write_text("not pushed\n", encoding="utf-8")
        _git("-C", str(wt), "add", "work.txt")
        _git("-C", str(wt), "commit", "-m", "local")
        _complete(conn, tid)
    assert (wt / "work.txt").is_file()
    assert _branch_exists(repo, f"wt/{tid}")


def _gc_args() -> argparse.Namespace:
    return argparse.Namespace(event_retention_days=0, log_retention_days=0)


def test_gc_preserves_adopted_worktree_and_reaps_canonical(
    kanban_home: Path, repo: Path, tmp_path: Path
) -> None:
    """``kanban gc`` (the backstop for archived rows that escaped the archive
    hook) applies the same ownership rule."""
    userwt = _user_worktree(repo, tmp_path / "userwt", "wt/user-long")
    with kbc.connect_closing() as conn:
        adopted = _worktree_task(conn, userwt, branch="wt/user-long")
        canonical = _worktree_task(conn, repo)
        canonical_wt = Path(kb.get_task(conn, canonical).workspace_path)
        # Archive without the hook, as a row that escaped it would be.
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET status='archived' WHERE id IN (?, ?)", (adopted, canonical)
            )
    assert kanban_ops._cmd_gc(_gc_args()) == 0
    assert (userwt / "README.md").is_file()
    assert _branch_exists(repo, "wt/user-long")
    assert not canonical_wt.exists()
    assert not _branch_exists(repo, f"wt/{canonical}")
