"""Tests for the decomposer module + `hermes kanban decompose` CLI surface.

The auxiliary LLM client is mocked — no network calls. Tests exercise the
prompt plumbing, response parsing, DB writes (via the real DB helper),
and the assignee-fallback logic.
"""

from __future__ import annotations

import json as jsonlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_decompose as decomp


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _fake_aux_response(content: str):
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    return resp


def _mock_client_returning(content: str):
    client = MagicMock()
    client.chat.completions.create = MagicMock(return_value=_fake_aux_response(content))
    return client


def _patch_aux_client(content: str, *, model: str = "test-model"):
    # decompose_task now routes through call_llm (see #35566) — mock it at
    # the source module so task config, extra_body, and retries stay out of
    # unit-test scope.
    return patch(
        "agent.auxiliary_client.call_llm",
        return_value=_fake_aux_response(content),
    )


def _patch_list_profiles(names: list[str]):
    """Pretend the named profiles exist. The decomposer uses
    profiles_mod.list_profiles() to build the roster + valid-set, and
    profiles_mod.profile_exists() to resolve orchestrator/default."""
    from types import SimpleNamespace
    fake_profiles = [
        SimpleNamespace(
            name=n, is_default=(i == 0), description=f"desc for {n}",
            description_auto=False, model="m", provider="p", skill_count=1,
        )
        for i, n in enumerate(names)
    ]
    return [
        patch("hermes_cli.profiles.list_profiles", return_value=fake_profiles),
        patch("hermes_cli.profiles.profile_exists", side_effect=lambda x: x in names),
        patch("hermes_cli.profiles.get_active_profile_name", return_value=names[0] if names else "default"),
    ]


def test_decompose_with_fanout_creates_children(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ship a feature", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "test split",
        "tasks": [
            {"title": "research", "body": "look it up", "assignee": "researcher", "parents": []},
            {"title": "build", "body": "code it", "assignee": "engineer", "parents": [0]},
        ],
    })

    patches = _patch_list_profiles(["orchestrator", "researcher", "engineer"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    assert outcome.fanout is True
    assert outcome.child_ids and len(outcome.child_ids) == 2

    with kbc.connect() as conn:
        root = kb.get_task(conn, tid)
        c0 = kb.get_task(conn, outcome.child_ids[0])
        c1 = kb.get_task(conn, outcome.child_ids[1])
    assert root.status == "todo"
    assert c0.status == "ready"
    assert c1.status == "todo"
    assert c0.assignee == "researcher"
    assert c1.assignee == "engineer"


def test_decompose_fanout_children_inherit_root_assignee_when_unrouted(kanban_home):
    """Unrouted children fall back to the ROOT task's assignee, not
    the decomposer's active profile (#114294). The active profile here is ``private``
    (an incognito profile with no credentials), so the old fallback spawned
    workers that deadlocked on capability blockers."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ship it", assignee="zdr", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "test split",
        "tasks": [
            {"title": "research", "body": "look it up", "assignee": "made_up", "parents": []},
            {"title": "build", "body": "code it", "assignee": None, "parents": [0]},
        ],
    })

    # get_active_profile_name() is mocked to names[0] = "private" — the
    # global default chain would resolve there without kanban.default_assignee.
    patches = _patch_list_profiles(["private", "zdr"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        root = kb.get_task(conn, tid)
        c0 = kb.get_task(conn, outcome.child_ids[0])
        c1 = kb.get_task(conn, outcome.child_ids[1])
    assert c0.assignee == "zdr"
    assert c1.assignee == "zdr"
    # Same class for the root: no ``orchestrator_profile`` must not hand the
    # orchestration card to the dispatcher's own (here: incognito) profile.
    assert root.assignee == "zdr"


def test_decompose_explicit_default_assignee_wins_over_root_assignee(kanban_home):
    """An explicitly configured ``kanban.default_assignee`` stays
    authoritative for unroutable children; the root task's assignee only
    fills in when no explicit default is set (explicit config → card
    assignee → active profile)."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ship it", assignee="engineer", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "test split",
        "tasks": [
            {"title": "research", "body": "look it up", "assignee": "made_up", "parents": []},
            {"title": "build", "body": "code it", "assignee": None, "parents": [0]},
        ],
    })

    patches = _patch_list_profiles(["engineer", "docs", "private"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={"kanban": {"default_assignee": "docs"}},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        c0 = kb.get_task(conn, outcome.child_ids[0])
        c1 = kb.get_task(conn, outcome.child_ids[1])
    assert c0.assignee == "docs"
    assert c1.assignee == "docs"


def test_decompose_fanout_false_invalid_llm_assignee_uses_default(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="route me safely", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": False,
        "rationale": "single unit",
        "title": "Tightened title",
        "body": "Route to fallback.",
        "assignee": "made_up",
    })

    patches = _patch_list_profiles(["orchestrator", "fallback"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={"kanban": {"default_assignee": "fallback"}},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
    assert task is not None
    assert task.assignee == "fallback"


def test_load_routing_falls_back_to_defaults_when_config_unreadable(kanban_home, monkeypatch):
    """decompose_task promises ok=False on expected failures; a config read that raises (missing
    profile home, HomeInitializationError) must not escape _load_routing as an exception."""
    from hermes_cli import config as config_mod

    def _boom():
        raise FileNotFoundError("profile home is gone")

    monkeypatch.setattr(config_mod, "load_config_readonly", _boom)
    routing = decomp._load_routing()
    assert routing.default_assignee == "default" and routing.auto_promote is True


def test_decompose_returns_false_when_task_not_triage(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="x")  # ready, not triage

    patches = _patch_list_profiles(["orchestrator"])
    for p in patches:
        p.start()
    try:
        outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()
    assert outcome.ok is False


def test_decompose_refuses_a_board_listed_in_auto_decompose_skip_boards(kanban_home, monkeypatch):
    """A board in ``kanban.auto_decompose_skip_boards`` never decomposes, on any
    surface. 2026-12-17: the auto tick swept a desk board's minted intent records
    and the dispatcher ran the slices as real work."""
    kb.create_board("ai-intents")
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "ai-intents")
    with kbc.connect() as conn:
        tid = kb.create_task(
            conn, title="desk lane",
            body="INTENT: The kanban auto-decomposer never races the desk lane mint",
            triage=True,
        )

    patches = _patch_list_profiles(["orchestrator"])
    for p in patches:
        p.start()
    try:
        with patch("agent.auxiliary_client.call_llm") as llm, patch(
            "hermes_cli.config.load_config_readonly",
            return_value={"kanban": {"auto_decompose_skip_boards": ["ai-intents"]}},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok is False
    assert "auto_decompose_skip_boards" in outcome.reason
    assert "ai-intents" in outcome.reason
    llm.assert_not_called()  # the guard spends no auxiliary tokens
    with kbc.connect() as conn:
        assert kb.get_task(conn, tid).status == "triage"  # guard left the record unsliced


def test_decompose_refuses_an_intent_record_body(kanban_home):
    """Line 1 ``INTENT:`` without a lane id is the intent record: desk-owned
    and never sliced, even on a board the skip list does not name."""
    with kbc.connect() as conn:
        tid = kb.create_task(
            conn, title="desk lane",
            body="INTENT: The kanban auto-decomposer never races the desk lane mint",
            triage=True,
        )

    patches = _patch_list_profiles(["orchestrator"])
    for p in patches:
        p.start()
    try:
        with patch("agent.auxiliary_client.call_llm") as llm:
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok is False
    assert "intent record" in outcome.reason
    llm.assert_not_called()
    with kbc.connect() as conn:
        assert kb.get_task(conn, tid).status == "triage"


def test_decompose_refuses_prose_that_mimics_a_lane_id(kanban_home):
    """Line 1 prose that merely starts like an id ("INTENT: t_deadline
    slipping") is the intent record, not a stamp: the stamp arm trusts only
    real kanban id anatomy (t_ + 8-or-more lowercase hex), so lookalike desk
    prose cannot be sliced by mimicking the stamp shape."""
    mimics = [
        "INTENT: t_deadline slipping is not a lane id",
        "INTENT: t_shirt inventory rollout",
        "INTENT: t_1eet check",
    ]
    tids = []
    with kbc.connect() as conn:
        for body in mimics:
            tids.append(kb.create_task(conn, title="desk lane", body=body, triage=True))

    patches = _patch_list_profiles(["orchestrator"])
    for p in patches:
        p.start()
    try:
        for tid in tids:
            with patch("agent.auxiliary_client.call_llm") as llm:
                outcome = decomp.decompose_task(tid, author="me")
            assert outcome.ok is False, outcome.reason
            assert "intent record" in outcome.reason
            llm.assert_not_called()
    finally:
        for p in patches:
            p.stop()

    with kbc.connect() as conn:
        for tid in tids:
            assert kb.get_task(conn, tid).status == "triage"


def test_decompose_fanout_slices_carry_the_intent_stamp_and_link_to_the_root(kanban_home):
    """Line 1 ``INTENT: t_<id>`` stamps a work card; every slice carries the
    stamp on line 1, verbatim, and the graph write links each slice under the
    root."""
    stamp = "INTENT: t_1a2b3c4d"
    with kbc.connect() as conn:
        tid = kb.create_task(
            conn, title="worker lane", body=stamp + "\nTask: land the guard.", triage=True,
        )

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "two slices",
        "tasks": [
            {"title": "research", "body": "find the desk path", "assignee": "researcher", "parents": []},
            {"title": "build", "body": "code it", "assignee": "engineer", "parents": [0]},
        ],
    })

    patches = _patch_list_profiles(["orchestrator", "researcher", "engineer"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    assert len(outcome.child_ids) == 2
    with kbc.connect() as conn:
        c0 = kb.get_task(conn, outcome.child_ids[0])
        c1 = kb.get_task(conn, outcome.child_ids[1])
        links = {
            (row["parent_id"], row["child_id"])
            for row in conn.execute(
                "SELECT parent_id, child_id FROM task_links WHERE parent_id = ? OR child_id = ?",
                (tid, tid),
            )
        }
    assert c0.body.split("\n", 1)[0] == stamp
    assert c1.body.split("\n", 1)[0] == stamp
    # The root waits on every slice: each child holds its slice -> root edge.
    assert (c0.id, tid) in links and (c1.id, tid) in links


def test_decompose_single_keeps_the_intent_stamp_on_line1(kanban_home):
    """``fanout=false`` keeps the stamp too: the promoted body keeps the
    parent's line 1 at its top."""
    stamp = "INTENT: t_1a2b3c4d"
    with kbc.connect() as conn:
        tid = kb.create_task(
            conn, title="worker lane", body=stamp + "\nTask: land the guard.", triage=True,
        )

    llm_payload = jsonlib.dumps({
        "fanout": False,
        "rationale": "single unit",
        "title": "Tightened title",
        "body": "Goal: land the guard.",
        "assignee": None,
    })

    patches = _patch_list_profiles(["orchestrator"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
    assert task is not None
    # A childless promotee lands ready, not todo; the stamp is the contract here.
    assert task.status != "triage"
    assert task.body.split("\n", 1)[0] == stamp
