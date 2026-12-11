"""Task claims, not caller-supplied launch policy, authorize Kanban execution."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_claim_freezes_task_policy_and_rejects_forgery(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect
    from gateway.session_contract import Principal
    from hermes_state_runtime import RuntimeStoreError
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    monkeypatch.delenv('HERMES_DELEGATED_CHILD', raising=False)
    monkeypatch.setattr('hermes_cli.profiles.resolve_profile_env', lambda name: str(tmp_path) if name == 'default' else str(tmp_path / name))
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / 'pyproject.toml').write_text('[project]\nname = "task"\n')  # a code worktree
    from contextlib import closing
    kb.create_board('owned')  # explicit creation; connect() never creates a board (#43243)
    with closing(connect(board='owned')) as conn:
        task_id = kb.create_task(conn, title='Owned acceptance', body='Goal criteria', assignee='default',
            workspace_kind='dir', workspace_path=str(workspace), skills=['owned-skill'], goal_mode=True,
            goal_max_turns=3, model_override='loop-model', provider_override='custom')
        kb.recompute_ready(conn)
        task = kb.claim_task(conn, task_id)
    actor = Principal('owner', str(tmp_path), frozenset({'session:create'}), 'transport')
    connection = SimpleNamespace(authority=SimpleNamespace(profile_id=str(tmp_path)), actor=actor, native_owner=True)
    params = dict(board='owned', task_id=task.id, run_id=task.current_run_id, claim_lock=task.claim_lock)
    from gateway.session_kanban import build_kanban_policy
    config = {'model': {'default': 'loop-model', 'provider': 'custom'}, 'platform_toolsets': {'cli': ['terminal', 'file']},
              'agent': {'coding_context': 'focus'}}  # the worktree must not collapse a worker into the coding posture
    policy, _secrets = build_kanban_policy(connection, params, config)
    context = json.loads(policy.kanban_json)
    assert policy.source == 'kanban' and policy.cwd == str(workspace)
    assert policy.model == task.model_override and policy.provider == task.provider_override
    assert {'kanban', 'terminal', 'file'} <= set(policy.toolsets)
    assert context['task_id'] == task.id and context['run_id'] == task.current_run_id
    assert context['board'] == 'owned' and context['claim_lock'] == task.claim_lock
    assert context['skills'] == ['owned-skill'] and context['goal_mode'] and context['goal_max_turns'] == 3
    assert context['accept_hooks'] is True and 'Goal criteria' in context['goal_text']
    for changed in ({'run_id': task.current_run_id + 1}, {'board': 'foreign'}, {'claim_lock': 'forged'}, {'cwd': '/tmp'}):
        with pytest.raises(RuntimeStoreError):
            build_kanban_policy(connection, params | changed, config)
    connection.native_owner = False
    with pytest.raises(RuntimeStoreError, match='permission_denied'):
        build_kanban_policy(connection, params, config)
    from gateway.session_policy import build_policy
    with pytest.raises(RuntimeStoreError, match='invalid_params'):
        build_policy({'source': 'kanban', 'cwd': str(workspace)}, config)


@pytest.mark.parametrize('mode', ['complete', 'timeout', 'rate_limit', 'billing', 'crash'])
def test_real_dispatcher_lifecycle(tmp_path, mode):
    import os
    import subprocess
    import sys
    repo = Path(__file__).resolve().parents[2]
    from tests.gateway.fixtures.local_recovery_probe import child_env
    env = child_env()
    env.update(HOME=str(tmp_path / 'home'), USERPROFILE=str(tmp_path / 'home'), HERMES_HOME=str(tmp_path / 'state'), PYTHONPATH=str(repo), KANBAN_PROBE_MODE=mode)
    result = subprocess.run([sys.executable, str(Path(__file__).parent / 'fixtures' / 'kanban_owner_probe.py')],
        env=env, cwd=repo, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=150, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads((tmp_path / 'state' / 'receipt.json').read_text())
    print(json.dumps(receipt))
    if mode != 'complete':
        assert receipt['task_status'] == 'ready'
        return
    assert receipt['task_status'] == 'done' and receipt['source'] == 'kanban'
    assert receipt['tools'] and receipt['task_context'] and receipt['skill_context'] and receipt['hook_effect']
    assert receipt['admissions'] == 1 and receipt['retry_same_session']
    assert receipt['goal_continuation'] and receipt['stable_prefix']
    print(json.dumps(receipt))


@pytest.mark.parametrize('pin_spelled_through_symlink', [
    pytest.param(False, id='real-dir'),
    pytest.param(True, marks=pytest.mark.require_symlinks, id='symlinked'),
])
def test_worker_context_root_matches_provisioned_workspace_under_pin(tmp_path, monkeypatch, pin_spelled_through_symlink):
    """The worker's `HERMES_KANBAN_WORKSPACES_ROOT` must name the root the
    dispatcher provisioned the workspace from, spelled the same way.

    Every dispatch shape resolves the root env-pin-first (inside
    ``pin_first_board_resolution`` or slugless), so with a gateway-unit
    ``HERMES_KANBAN_WORKSPACES_ROOT`` pin the workspace lands under the pin
    root. ``build_kanban_policy`` resolved ``workspaces_root(board=...)`` with
    explicit-board semantics, which ignore the ambient pin, and handed the
    worker a root that did not contain its own scratch dir. The worker kernel
    then treated the dispatcher-default workspace as unmanaged and
    ``kanban_complete`` returned ok with zero ``task_attachments`` rows while
    the declared deliverables died with the workspace (t_9f0c56cd: three
    declared artifacts, tool ok, ``attachments: []``). The root must also keep
    the pin's raw spelling: ``_managed_scratch_path_info`` matches the override
    lexically as configured, so a rebind resolved through a symlinked pin
    fails the lexical check for the raw-spelled workspace just the same.
    """
    from contextlib import closing
    from hermes_cli import kanban_db as kb, kanban_db_workspace as kbw
    from hermes_cli.kanban_db_connect import connect
    from gateway.session_contract import Principal
    from hermes_cli.kanban_db_workspace import _managed_scratch_path_info
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    monkeypatch.delenv('HERMES_DELEGATED_CHILD', raising=False)
    monkeypatch.setattr('hermes_cli.profiles.resolve_profile_env', lambda name: str(tmp_path) if name == 'default' else str(tmp_path / name))
    pin_root = tmp_path / 'kanban-workspaces'  # gateway-unit HERMES_KANBAN_WORKSPACES_ROOT
    if pin_spelled_through_symlink:
        real_root = tmp_path / 'real-workspaces'
        real_root.mkdir()
        pin_root.symlink_to(real_root, target_is_directory=True)
    monkeypatch.setenv('HERMES_KANBAN_WORKSPACES_ROOT', str(pin_root))
    kb.create_board('owned')  # explicit creation; connect() never creates a board (#43243)
    with closing(connect(board='owned')) as conn:
        tid = kb.create_task(conn, title='pinned scratch', assignee='default')
        kb.recompute_ready(conn)
        # Claim + provision exactly like the dispatch tick: pin-first.
        with kb.pin_first_board_resolution():
            task = kb.claim_task(conn, tid)
            ws = kbw.resolve_workspace(task, board='owned')
        kbw.set_workspace_path(conn, tid, str(ws))
        deliverable = ws / 'report.txt'
        deliverable.write_text('the deliverable\n')
    assert str(ws.parent) == str(pin_root), 'dispatch provisions under the pinned root'

    actor = Principal('owner', str(tmp_path), frozenset({'session:create'}), 'transport')
    connection = SimpleNamespace(authority=SimpleNamespace(profile_id=str(tmp_path)), actor=actor, native_owner=True)
    params = dict(board='owned', task_id=tid, run_id=task.current_run_id, claim_lock=task.claim_lock)
    from gateway.session_kanban import build_kanban_policy
    config = {'model': {'default': 'loop-model', 'provider': 'custom'},
              'platform_toolsets': {'cli': ['terminal', 'file']}}
    policy, _secrets = build_kanban_policy(connection, params, config)
    context = json.loads(policy.kanban_json)
    assert context['workspaces_root'] == str(pin_root), (
        'the session rebind must carry the root the workspace was provisioned from, '
        'in the pin spelling _managed_scratch_path_info matches lexically')

    # bind_worker_context applies context['workspaces_root'] as the worker env
    # pin; under that pin the kernel must recognize its own scratch dir,
    # stage every declared artifact, and clean the managed dir up.
    monkeypatch.setenv('HERMES_KANBAN_WORKSPACES_ROOT', context['workspaces_root'])
    assert _managed_scratch_path_info(ws)[0] is True
    with closing(connect(board='owned')) as conn:
        assert kb.complete_task(conn, tid, summary='pinned scratch done',
                                 metadata={'artifacts': [str(deliverable)]}) is True
        rows = kb.list_attachments(conn, tid)
        assert len(rows) == 1, 'one task_attachments row per declared path'
        assert rows[0].filename == 'report.txt'
        assert Path(rows[0].stored_path).read_text() == 'the deliverable\n'
    assert not ws.exists(), 'managed dispatcher-default workspace is cleaned at completion'


def test_late_launcher_cannot_stamp_replacement_claim(tmp_path, monkeypatch):
    from contextlib import closing
    from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch
    from hermes_cli.kanban_db_connect import connect
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    monkeypatch.delenv('HERMES_DELEGATED_CHILD', raising=False)
    kb.create_board('owned')  # explicit creation; connect() never creates a board (#43243)
    with closing(connect(board='owned')) as conn:
        tid = kb.create_task(conn, title='Owned race', assignee='default')
        old = kb.claim_task(conn, tid)
        kb.block_task(conn, tid, reason='replace claim', expected_run_id=old.current_run_id)
        kb.unblock_task(conn, tid)
        new = kb.claim_task(conn, tid)
        dispatch._set_worker_pid(conn, tid, 424242, run_id=old.current_run_id, claim_lock=old.claim_lock)
        assert kb.get_task(conn, tid).worker_pid is None
        assert conn.execute('SELECT worker_pid FROM task_runs WHERE id=?', (new.current_run_id,)).fetchone()[0] is None


def test_claim_reclaimed_before_admission_marker_is_refused(tmp_path, monkeypatch):
    """A claim that stops being current between policy/session creation and the marker
    transaction is refused: no owner_admitted row, no resume, no submit."""
    import asyncio
    from contextlib import closing
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect
    from gateway.session_contract import Principal
    from hermes_state_runtime import RuntimeStoreError
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    monkeypatch.delenv('HERMES_DELEGATED_CHILD', raising=False)
    monkeypatch.setattr('hermes_cli.profiles.resolve_profile_env', lambda name: str(tmp_path) if name == 'default' else str(tmp_path / name))
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    kb.create_board('owned')  # explicit creation; connect() never creates a board (#43243)
    with closing(connect(board='owned')) as conn:
        task_id = kb.create_task(conn, title='Owned race', assignee='default', workspace_kind='dir', workspace_path=str(workspace))
        kb.recompute_ready(conn)
        old = kb.claim_task(conn, task_id)
    config = {'model': {'default': 'loop-model', 'provider': 'custom'}, 'platform_toolsets': {'cli': ['terminal']}}
    monkeypatch.setattr('gateway.run._load_gateway_config', lambda: config)
    calls = []
    def create_local_session(authority, actor, params, *, trusted_policy=None, trusted_secrets=None):
        # Another process reclaims the task while the owner session is being created.
        with closing(connect(board='owned')) as conn:
            kb.block_task(conn, task_id, reason='replace claim', expected_run_id=old.current_run_id)
            kb.unblock_task(conn, task_id)
            kb.claim_task(conn, task_id)
        return SimpleNamespace(session_id='owner-session', profile_id=str(tmp_path))
    monkeypatch.setattr('gateway.session_local.create_local_session', create_local_session)
    async def submit(actor, submission):
        calls.append(('submit', submission))
    async def resume(ref, params):
        calls.append(('resume', ref))
    db = SimpleNamespace(get_session=lambda sid: None, db_path=str(tmp_path / 'state.db'))
    authority = SimpleNamespace(profile_id=str(tmp_path), db=db, submit=submit)
    actor = Principal('owner', str(tmp_path), frozenset({'session:create'}), 'transport')
    connection = SimpleNamespace(authority=authority, actor=actor, native_owner=True, resume=resume)
    params = dict(board='owned', task_id=task_id, run_id=old.current_run_id, claim_lock=old.claim_lock)
    from gateway.session_kanban import run_task
    with pytest.raises(RuntimeStoreError, match='stale_kanban_claim'):
        asyncio.run(run_task(connection, params))
    assert calls == []
    with closing(connect(board='owned')) as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='owner_admitted'", (task_id,)).fetchone()[0] == 0


def test_policy_reads_the_pinned_db_not_the_per_board_file(tmp_path, monkeypatch):
    """The claim tick resolves the board DB pin-first, so the policy must
    read the pinned DB, not the per-board file.

    The gateway's claim tick wraps dispatch in pin_first_board_resolution,
    so on a host whose gateway unit pins HERMES_KANBAN_DB the task, its run
    and its claim lock live in the pinned file. build_kanban_policy resolved
    the DB with explicit-board semantics, which ignore the ambient pin, so
    it read a per-board file the claim never touched: get_task was None and
    every worker session adoption refused (stale_kanban_claim) on any
    DB-pinned host. The 4-key form is accepted by build_kanban_policy's own
    params validation: the claim tick resolves pin-first, so this fallback must
    too — a pin host that receives it reads a per-board file the claim never
    touched.
    """
    from contextlib import closing
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect
    from gateway.session_contract import Principal
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('HERMES_DELEGATED_CHILD', raising=False)
    monkeypatch.setattr('hermes_cli.profiles.resolve_profile_env', lambda name: str(tmp_path) if name == 'default' else str(tmp_path / name))
    pinned_db = tmp_path / 'pinned' / 'board.db'  # non-canonical board file
    monkeypatch.setenv('HERMES_KANBAN_DB', str(pinned_db))
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    kb.create_board('owned')  # canonical per-board DB: schema, no tasks
    with kb.pin_first_board_resolution():
        kb.create_board('owned')  # schema at the pinned file
        with closing(connect(board='owned')) as conn:
            task_id = kb.create_task(conn, title='Pinned claim', assignee='default',
                workspace_kind='dir', workspace_path=str(workspace))
            kb.recompute_ready(conn)
            task = kb.claim_task(conn, task_id)
    assert task is not None
    actor = Principal('owner', str(tmp_path), frozenset({'session:create'}), 'transport')
    connection = SimpleNamespace(authority=SimpleNamespace(profile_id=str(tmp_path)), actor=actor, native_owner=True)
    params = dict(board='owned', task_id=task.id, run_id=task.current_run_id, claim_lock=task.claim_lock)
    from gateway.session_kanban import build_kanban_policy
    config = {'model': {'default': 'loop-model', 'provider': 'custom'}, 'platform_toolsets': {'cli': ['terminal', 'file']}}
    policy, _secrets = build_kanban_policy(connection, params, config)
    context = json.loads(policy.kanban_json)
    assert context['db'] == str(pinned_db.resolve())
    assert context['db'] != str((tmp_path / 'kanban' / 'boards' / 'owned' / 'kanban.db').resolve())
