"""The interactive auto route (``cli._run_auto``): what it promises the
executor about each request.

This route is the only caller for which a reply may legitimately need no
tool call — its system prefix tells the model "for questions or
explanations: answer directly". Those tests pin that the route says so.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from wells import cli, config


@pytest.fixture(autouse=True)
def _restore_run_summary():
    """_run_auto overwrites the session's run summary; don't leak it."""
    memory = cli._REPL_STATE["memory"]
    before = memory.last_run_summary
    yield
    memory.last_run_summary = before


def _run_auto_capturing(text: str, workspace: Path) -> dict:
    captured: dict = {}

    def _fake_run_executor(**kwargs):
        captured.update(kwargs)
        from wells.executor import ExecutorResult

        return ExecutorResult(summary="ok", stopped_reason="done", streamed=True)

    with (
        patch("wells.executor.run_executor", side_effect=_fake_run_executor),
        patch("wells.repomap.repo_map_block", return_value=""),
        patch.object(cli, "_save_undo_checkpoint"),
        patch.object(cli, "_enforce_liabilities", return_value=True),
        patch.object(cli, "console"),
        patch("wells.sessions.save_session"),
        patch("wells.sessions.session_from_final_state", return_value={}),
        patch("wells.sessions.new_session_id", return_value="x"),
    ):
        cli._run_auto(text, {}, [])
    return captured


@pytest.mark.parametrize("text", ["hi", "what can you do?", "fix the login bug"])
def test_run_auto_declares_every_turn_conversational(tmp_path: Path, monkeypatch, text: str):
    """Regression for the 2026-12-09 "hi" report: the route told the MODEL to
    answer questions directly but never told the EXECUTOR, which coached a
    correct text-only greeting back onto the tool protocol. The route must
    declare the turn conversational — for every message, since it can't know
    up front whether a reply will need a tool call."""
    monkeypatch.setattr(config, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(config, "INDEX_AUTO_UPDATE", False)

    captured = _run_auto_capturing(text, tmp_path)

    assert captured["conversational"] is True


def test_run_auto_hands_over_the_users_undecorated_words(tmp_path: Path, monkeypatch):
    """The executor's ``task`` is decorated — previous-run summary, pinned
    files — so the route passes the user's own message separately. A
    question asked right after a task must not be able to write over a file
    that only the *previous* run's summary names."""
    monkeypatch.setattr(config, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(config, "INDEX_AUTO_UPDATE", False)
    cli._REPL_STATE["memory"].last_run_summary = (
        "Goal: fix parse() in parser.py\nResult: fixed"
    )

    captured = _run_auto_capturing("how do I reverse a list?", tmp_path)

    # The decoration is still there (the model needs the context)...
    assert "parser.py" in captured["task"]
    # ...but the executor is told which words are actually the user's.
    assert captured["request"] == "how do I reverse a list?"
