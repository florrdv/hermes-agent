"""`hermes kanban comment --reopen` and the dispatcher's view of a comment-reopened done card."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_reopen as kbr


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _completed_task() -> str:
    """A done card with a just-completed run, i.e. inside the recent_success window."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="x", assignee="worker")
        run = kb.claim_task(conn, tid)
        assert kb.complete_task(conn, tid, result="ok", expected_run_id=run.current_run_id)
    return tid


def test_comment_reopened_done_card_is_not_held_as_recent_success(kanban_home):
    tid = _completed_task()
    with kbc.connect() as conn:
        with kb.write_txn(conn):  # what a plain done->ready flip with no requeue event looks like
            conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,))
        assert kbd.check_respawn_guard(conn, tid) == "recent_success"
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (tid,))

        assert kbr.reopen_on_comment(conn, tid)
        assert kb.get_task(conn, tid).status == "ready"
        assert kbd.check_respawn_guard(conn, tid) is None


def test_cli_comment_reopen_flag_reopens_done_card(kanban_home):
    tid = _completed_task()
    out = kc.run_slash(f"comment {tid} --reopen 'use the other API'")
    assert "reopened → ready" in out
    with kbc.connect() as conn:
        assert kb.get_task(conn, tid).status == "ready"
        assert [c.body for c in kb.list_comments(conn, tid)] == ["use the other API"]


def test_cli_comment_without_flag_never_reopens(kanban_home):
    tid = _completed_task()
    with kbc.connect() as conn:
        blocked = kb.create_task(conn, title="b", assignee="worker")
        assert kb.block_task(conn, blocked, reason="need input")
    for task_id, status in ((tid, "done"), (blocked, "blocked")):
        out = kc.run_slash(f"comment {task_id} 'fyi'")
        assert "reopened" not in out
        with kbc.connect() as conn:
            assert kb.get_task(conn, task_id).status == status


def test_cli_comment_reopen_leaves_running_card_alone(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="r", assignee="worker")
        assert kb.claim_task(conn, tid) is not None
    out = kc.run_slash(f"comment {tid} --reopen 'live note'")
    assert "reopened" not in out
    with kbc.connect() as conn:
        assert kb.get_task(conn, tid).status == "running"
