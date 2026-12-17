"""Tests for live auto-decompose settings resolution (issue #49638).

The gateway dispatcher used to capture ``kanban.auto_decompose`` once at boot,
so a user who flipped it to ``false`` to STOP runaway auto-decompose (which had
created and launched tasks they didn't intend) found the flag had no effect
without a full gateway restart. ``_resolve_auto_decompose_settings`` is now
called every tick, reading the current config.
"""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

from gateway import kanban_watchers_dispatcher as kwd
from gateway.kanban_watchers_common import (
    _auto_decompose_skip_boards,
    _resolve_auto_decompose_settings,
    _to_thread_process_service,
)


def test_disabled_when_flag_false():
    enabled, _per_tick = _resolve_auto_decompose_settings(
        lambda: {"kanban": {"auto_decompose": False}}
    )
    assert enabled is False


def test_skip_boards_read_live_and_normalized():
    """``kanban.auto_decompose_skip_boards`` is re-read per tick: slugs come
    back stripped, a lone slug reads as one board, and garbage or failed reads
    stay empty so only the decomposer's own guard remains standing."""
    read = _auto_decompose_skip_boards(
        lambda: {"kanban": {"auto_decompose_skip_boards": ["ai-intents", " ai-escalations ", "AI-INTENTS", ""]}}
    )
    assert read == frozenset({"ai-intents", "ai-escalations"})
    assert _auto_decompose_skip_boards(
        lambda: {"kanban": {"auto_decompose_skip_boards": "ai-intents"}}
    ) == frozenset({"ai-intents"})
    assert _auto_decompose_skip_boards(
        lambda: {"kanban": {"auto_decompose_skip_boards": 7}}
    ) == frozenset()

    def _mid_save():
        raise OSError("config.yaml is a half-written file")

    assert _auto_decompose_skip_boards(_mid_save) == frozenset()


def test_auto_decompose_tick_never_sweeps_a_listed_board(monkeypatch, tmp_path):
    """A listed board is not pinned, not listed, not decomposed, so a triage
    column of desk records cannot burn the per-tick budget."""
    settings = kwd._DispatcherSettings(60.0, None, None, 2, 0, True, None, None)
    dispatcher = kwd._KanbanDispatcher(SimpleNamespace(DEFAULT_BOARD="default"), settings)

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(kwd, "_board_slugs", lambda kb: ["default", "ai-intents"])

    import hermes_cli
    from hermes_cli import kanban_db as kb

    kb.create_board("ai-intents")
    seen = {}

    def fake_decompose(task_id, author=None):
        seen.setdefault("pinned", []).append(kb.get_current_board())
        return SimpleNamespace(ok=True, fanout=False, child_ids=None)

    fake = SimpleNamespace(list_triage_ids=lambda: ["t1"], decompose_task=fake_decompose)
    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_decompose", fake)
    monkeypatch.setattr(hermes_cli, "kanban_decompose", fake, raising=False)

    decomposed = asyncio.run(
        _to_thread_process_service(
            dispatcher.auto_decompose_tick, 5, frozenset({"ai-intents"})
        )
    )

    assert decomposed == 1
    assert seen["pinned"] == ["default"]  # ai-intents stays unswept
