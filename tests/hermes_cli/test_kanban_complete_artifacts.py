"""``complete_task`` must land one ``task_attachments`` row per declared
scratch-workspace artifact, even when the workspace path sits outside a
recognized managed root.

The kernel's completion path used to gate artifact persistence on
``_managed_scratch_path_info`` — a cleanup-safety test — and silently returned
when it was False. A task whose scratch workspace lives under a root the check
does not recognize (a legacy ``kanban-workspaces`` root, or a path that drifted
from the current ``HERMES_KANBAN_WORKSPACES_ROOT`` override) completed ``ok``
with zero rows, so the declared deliverable died with the workspace. Recurred
t_c575ebeb (2026-11-11), t_3f4a64ee (2026-12-11)."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_db_workspace import _managed_scratch_path_info


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    with kbc.connect() as c:
        yield c


def _scratch_task_outside_managed_root(
    conn, tmp_path: Path, monkeypatch,
) -> tuple[str, Path]:
    """A scratch task whose workspace is a real dir OUTSIDE every managed root,
    so ``_managed_scratch_path_info`` returns ``(False, None)`` — the silent
    skip the defect was built on."""
    # Pin the override root to a sibling of the workspace so no managed root
    # can contain it.
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACES_ROOT", str(tmp_path / "managed-root"))
    ws = tmp_path / "unmanaged-ws"
    ws.mkdir()
    tid = kb.create_task(
        conn, title="deliverable", assignee="coder",
        workspace_kind="scratch", workspace_path=str(ws),
    )
    return tid, ws


def test_complete_stores_row_for_unmanaged_workspace_artifact(conn, tmp_path, monkeypatch):
    tid, ws = _scratch_task_outside_managed_root(conn, tmp_path, monkeypatch)
    # Reproduce the defect premise: the check the kernel used to gate on says
    # "not managed" for this task's own scratch workspace.
    assert _managed_scratch_path_info(ws) == (False, None)

    deliverable = ws / "report.md"
    deliverable.write_text("the deliverable content\n")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None

    ok = kb.complete_task(
        conn, tid, summary="shipped the deliverable",
        metadata={"artifacts": [str(deliverable)]},
    )
    assert ok is True

    rows = kb.list_attachments(conn, tid)
    assert len(rows) == 1, "one task_attachments row per declared path"
    assert rows[0].filename == "report.md"
    assert rows[0].uploaded_by == "kanban_complete"
    assert Path(rows[0].stored_path).exists()
    assert Path(rows[0].stored_path).read_text() == "the deliverable content\n"


def test_complete_stores_one_row_per_declared_artifact(conn, tmp_path, monkeypatch):
    tid, ws = _scratch_task_outside_managed_root(conn, tmp_path, monkeypatch)
    files = []
    for name in ("a.md", "b.md", "c.md"):
        p = ws / name
        p.write_text(f"content of {name}\n")
        files.append(p)
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None

    ok = kb.complete_task(
        conn, tid, summary="done",
        metadata={"artifacts": [str(p) for p in files]},
    )
    assert ok is True

    rows = kb.list_attachments(conn, tid)
    assert len(rows) == 3
    assert {r.filename for r in rows} == {"a.md", "b.md", "c.md"}
    for r in rows:
        assert Path(r.stored_path).exists()
        assert r.size > 0


def test_unmanaged_workspace_is_not_rmtreed(conn, tmp_path, monkeypatch):
    """The deliverable's source stays put: persistence copies, it never rmtree
    an unmanaged dir (the #28818 guard). The copy is the durable record."""
    tid, ws = _scratch_task_outside_managed_root(conn, tmp_path, monkeypatch)
    deliverable = ws / "report.md"
    deliverable.write_text("keep me\n")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    assert kb.complete_task(conn, tid, summary="done",
                            metadata={"artifacts": [str(deliverable)]}) is True
    assert deliverable.exists(), "unmanaged workspace must not be removed"
    assert len(kb.list_attachments(conn, tid)) == 1
