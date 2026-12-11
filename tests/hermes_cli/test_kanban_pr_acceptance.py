"""Two lifecycle invariants, using real SQLite and a local GitHub HTTP contract.

GitLab merge-request contracts pin the same invariant against a local GitLab
REST fake: state opened or merged plus green head-sha pipelines.
"""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_pr_acceptance as kpa
from hermes_cli.kanban_db_connect import connect


@pytest.fixture
def github(tmp_path, monkeypatch):
    state = {"conclusion": "success", "head": "a" * 40, "reads": 0, "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["requests"].append(self.path)
            sha = state["head"]
            if self.path == "/graphql":
                value = {"data": {"repository": {"pullRequest": {
                    "headRefOid": sha, "baseRefName": "main", "state": "OPEN",
                    "baseRef": {"branchProtectionRule": {"requiredStatusChecks": [
                        {"context": "required", "app": {"databaseId": 1}}]}}}}}}
            elif "/rules/branches/" in self.path:
                value = [[]]
            elif "/check-runs" in self.path:
                run = {"id": 42, "name": "required", "head_sha": sha,
                       "app": {"id": 1}, "status": "in_progress" if state["conclusion"] == "pending" else "completed", "conclusion": state["conclusion"],
                       "html_url": "https://github.com/acme/repo/actions/runs/42"}
                if state.get("stale"):
                    run["head_sha"] = "b" * 40
                runs = [] if state.get("missing") else [run]
                value = [{"total_count": 100 + len(runs), "check_runs": [
                    {**run, "id": 1000 + i, "name": "optional", "conclusion": "skipped"}
                    for i in range(100)]}, {"total_count": 100 + len(runs), "check_runs": runs}]
                if state.get("race"):
                    state["race"]()
                if state.get("head_change"):
                    state["head"] = "b" * 40
            elif "/statuses" in self.path:
                value = [[]]
            elif "/pulls/" in self.path:
                value = {"head": {"sha": sha}, "base": {"ref": "main"}, "state": "open"}
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    gh.write_text(f"#!{sys.executable}\nimport sys,urllib.request\n"
                  f"u='http://127.0.0.1:{server.server_port}/'+sys.argv[2]\n"
                  "print(urllib.request.urlopen(u).read().decode())\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    kb.init_db()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.platforms("linux")
def test_pr_completion_requires_current_required_evidence(github):
    with connect() as conn:
        for conclusion in ("failure", "pending", "cancelled", "timed_out", "action_required", "neutral", "skipped", None, "success"):
            github.update(conclusion=conclusion, head="a" * 40)
            tid = kb.create_task(conn, title="Publish", completion_contract="acme/repo")
            ok = kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
            assert ok is (conclusion == "success")
            task = kb.get_task(conn, tid)
            assert (task.status == "done") is ok
            receipts = [json.loads(r[0]) for r in conn.execute(
                "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,))]
            assert receipts and receipts[-1]["head_sha"] == "a" * 40
            if not ok:
                assert task.status in {"running", "ready", "blocked", "review"}
                assert "retry" in receipts[-1]["recovery"]
                assert receipts[-1]["checks"][0]["id"] == 42
        for fault in ("missing", "stale", "head_change"):
            github.update(conclusion="success", head="a" * 40)
            github[fault] = True
            tid = kb.create_task(conn, title=fault, completion_contract="acme/repo")
            assert not kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
            assert kb.get_task(conn, tid).status != "done"
            github.pop(fault)
        # Omission and a sibling repository cannot downgrade the stored declaration.
        tid = kb.create_task(conn, title="publish", completion_contract="acme/repo")
        assert not kb.complete_task(conn, tid, summary="local green")
        assert not kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/other/repo/pull/7"})
        before = len(github["requests"])
        local = kb.create_task(conn, title="local", completion_contract="local-only")
        assert kb.complete_task(conn, local, summary="https://github.com/acme/repo/pull/7 is background context")
        assert len(github["requests"]) == before


@pytest.mark.platforms("linux")
def test_acceptance_receipts_and_terminal_write_share_run_ownership(github):
    with connect() as conn:
        for conclusion in ("success", "failure"):
            tid = kb.create_task(conn, title="race", completion_contract="acme/repo")
            owner = kb.claim_task(conn, tid)
            run_id = owner.current_run_id
            def reclaim():
                with connect() as rival:
                    assert kb.block_task(rival, tid, reason="Reassigned during acceptance")
                    assert kb.unblock_task(rival, tid)
                    github["replacement"] = kb.claim_task(rival, tid).current_run_id
            github.update(conclusion=conclusion, race=reclaim)
            assert not kb.complete_task(conn, tid, result="done", expected_run_id=run_id,
                metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
            assert kb.get_task(conn, tid).current_run_id == github["replacement"]
            assert github["replacement"] != run_id
            assert kb.get_task(conn, tid).status != "done"
            assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0] == 0
            github.pop("race")


# --- #122689: acceptance must read the repo as the ASSIGNEE profile's gh login ---

@pytest.mark.platforms("posix")
def test_acceptance_runs_gh_as_the_assignee_profile(tmp_path, monkeypatch):
    """The gh child env carries the assignee's own GH credentials (its .env),
    never the ambient/launch residue, and an invisible repo is classified
    `auth` naming the repository — not a retryable `infra` failure."""
    from pathlib import Path

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("GH_TOKEN=b-token\n", encoding="utf-8")
    # Ambient residue that must NOT decide the login.
    monkeypatch.setenv("GH_TOKEN", "launch-token")
    monkeypatch.setenv("GH_CONFIG_DIR", "/nonexistent/launch/gh")

    env_dump = tmp_path / "gh_env.json"
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    gh.write_text(f"#!{sys.executable}\nimport json, os\n"
                  f"json.dump(dict(os.environ), open({str(env_dump)!r}, 'w'))\n"
                  "print(json.dumps({'data': {'repository': None}}))\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="as-b", completion_contract="acme/repo", assignee="b")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        assert kb.get_task(conn, tid).status != "done"
        receipts = [json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,))]
        assert receipts[-1]["classification"] == "auth"
        assert "acme/repo" in receipts[-1]["detail"]
    captured = json.loads(env_dump.read_text())
    assert captured["GH_TOKEN"] == "b-token"
    assert captured.get("GH_CONFIG_DIR") != "/nonexistent/launch/gh"
    assert "credentials" in (kb.get_task(conn, tid).last_failure_error or "")


@pytest.mark.platforms("posix")
def test_assignee_without_own_gh_login_never_falls_through_to_ambient_login(tmp_path, monkeypatch):
    """An assignee profile with no GH_TOKEN/GH_CONFIG_DIR of its own must not inherit the
    launch user's ~/.config/gh (HOME/XDG_CONFIG_HOME stay the launch process's): gh is pinned
    to a profile-owned config dir, its 'not logged in' exit is classified `auth` naming the profile."""
    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("", encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "launch-token")
    monkeypatch.setenv("GH_CONFIG_DIR", "/nonexistent/launch/gh")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "launch-xdg"))

    env_dump = tmp_path / "gh_env.json"
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    # Real gh: GH_CONFIG_DIR wins; a config dir without hosts.yml means "not logged in" (exit 4).
    gh.write_text(f"#!{sys.executable}\nimport json, os, pathlib, sys\n"
                  f"pathlib.Path({str(env_dump)!r}).write_text(json.dumps(dict(os.environ)), encoding='utf-8')\n"
                  "if 'GH_CONFIG_DIR' in os.environ and not os.path.exists(os.environ['GH_CONFIG_DIR']):\n"
                  "    sys.exit(4)\n"
                  "print(json.dumps({'data': {'repository': None}}))\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="as-b", completion_contract="acme/repo", assignee="b")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0])
    assert receipt["classification"] == "auth"
    assert "'b'" in receipt["detail"] and "no login" in receipt["detail"]
    captured = json.loads(env_dump.read_text(encoding="utf-8-sig"))
    assert captured["GH_CONFIG_DIR"] == str(assignee_home / "gh")
    assert "GH_TOKEN" not in captured and "GITHUB_TOKEN" not in captured


def test_assigned_card_with_unresolvable_profile_is_auth_not_ambient(tmp_path, monkeypatch):
    """A card assigned to a profile that no longer exists must not run gh as the completing
    process's ambient login: classification `auth` naming the profile, gh never invoked."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))  # any gh spawn would fail as infra
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="as-ghost", completion_contract="acme/repo", assignee="ghost")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0])
    assert receipt["classification"] == "auth"
    assert "'ghost'" in receipt["detail"] and "cannot be resolved" in receipt["detail"]


GL_URL = "https://gitlab.evroc.dev/engineering/team-ai/gl-repo/-/merge_requests/7"
GL_HEAD = "a" * 40


def _pipeline(pid, status, source, sha=GL_HEAD):
    return {"id": pid, "sha": sha, "status": status, "source": source,
            "web_url": f"https://gitlab.evroc.dev/pipelines/{pid}"}


@pytest.fixture
def gitlab(tmp_path, monkeypatch):
    """Local GitLab REST: one MR endpoint, one pipelines endpoint, PRIVATE-TOKEN
    auth asserted on every request. The token lives in the fake home's .env, so
    the real credential loader is the code under test here."""
    state = {"state": "merged", "sha": GL_HEAD, "pipelines": [], "mr_reads": 0,
             "code": None, "reread_sha": None, "requests": [], "tokens": []}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["requests"].append(self.path)
            state["tokens"].append(self.headers.get("PRIVATE-TOKEN"))
            if state["code"]:
                self.send_error(state["code"])
                return
            is_pipelines = self.path.endswith("/pipelines?per_page=100")
            if is_pipelines:
                value = [dict(p) for p in state["pipelines"]]
            else:
                state["mr_reads"] += 1
                sha = state.get("reread_sha") if state["mr_reads"] >= 2 else None
                value = {"state": state["state"], "sha": sha or state["sha"]}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(kpa, "_GITLAB_API",
                        f"http://127.0.0.1:{server.server_port}/api/v4")

    def no_gh(*args, **kwargs):
        raise AssertionError("a GitLab acceptance read spawned gh")

    monkeypatch.setattr(kpa.subprocess, "run", no_gh)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(parents=True)
    (tmp_path / "home" / ".env").write_text("GITLAB_TOKEN=glpat-test-token\n")
    kb.init_db()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.platforms("linux")
def test_gitlab_mr_completion_requires_green_head_pipelines(gitlab, monkeypatch):
    """Opened or merged plus green head evidence completes the card; everything
    else leaves it open with a specific pipeline reason."""
    green = [_pipeline(51, "success", "push"), _pipeline(52, "success", "merge_request_event")]
    scenarios = [
        ("merged-green", {"state": "merged", "pipelines": green}, "success", True, ""),
        ("opened-green", {"state": "opened",
                          "pipelines": [_pipeline(52, "success", "merge_request_event")]},
         "success", True, ""),
        ("skipped-is-no-verdict", {"pipelines": [_pipeline(51, "skipped", "push"), green[1]]},
         "success", True, ""),
        ("retry-replaces-its-own-source",
         {"pipelines": [_pipeline(51, "failed", "merge_request_event"), green[1]]},
         "success", True, ""),
        ("red-head-pipeline", {"pipelines": [_pipeline(51, "failed", "push")]},
         "failure", False, "Pipeline 51"),
        ("still-running", {"state": "opened", "pipelines": [_pipeline(51, "running", "merge_request_event")]},
         "pending", False, "Pipeline 51"),
        ("none-at-head-yet", {"state": "opened", "pipelines": [_pipeline(51, "success", "push", sha="b" * 40)]},
         "missing", False, "No pipeline has run for merge request head"),
        ("never-any-pipeline", {"state": "opened", "pipelines": []},
         "missing", False, "No pipeline has run for this merge request"),
        ("all-skipped", {"pipelines": [_pipeline(51, "skipped", "push")]},
         "missing", False, "Every pipeline for merge request head"),
        ("closed", {"state": "closed", "pipelines": green},
         "failure", False, "Merge request state is closed"),
        ("head-moved-while-collecting", {"reread_sha": "b" * 40, "pipelines": green},
         "stale", False, "changed while collecting evidence"),
        ("http-404", {"code": 404, "pipelines": green}, "auth", False, "HTTP 404"),
        ("http-500", {"code": 500, "pipelines": green}, "infra", False, "unavailable or incomplete"),
    ]
    with connect() as conn:
        for name, updates, classification, done, detail in scenarios:
            gitlab.update(state="merged", sha=GL_HEAD, pipelines=green, mr_reads=0,
                          code=None, reread_sha=None, tokens=[], requests=[])
            gitlab.update(updates)
            tid = kb.create_task(conn, title=name, completion_contract=GL_URL)
            ok = kb.complete_task(conn, tid, result="done", metadata={"published_pr": GL_URL})
            assert ok is done, name
            task = kb.get_task(conn, tid)
            assert task and (task.status == "done") is done, name
            receipt = json.loads(conn.execute(
                "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance' "
                "ORDER BY id DESC", (tid,)).fetchone()[0])
            assert receipt["classification"] == classification, name
            assert receipt["ok"] is done, name
            assert detail in receipt.get("detail", ""), (name, receipt.get("detail"))
            assert set(gitlab["tokens"]) == {"glpat-test-token"}, name
            assert gitlab["requests"][0] == ("/api/v4/projects/engineering%2Fteam-ai%2Fgl-repo"
                                             "/merge_requests/7"), name
        # The witnessed green case grades both sources' latest head pipelines.
        gitlab.update(mr_reads=0, code=None, reread_sha=None, state="merged", tokens=[],
                      requests=[], pipelines=green)
        tid = kb.create_task(conn, title="evidence rows", completion_contract=GL_URL)
        assert kb.complete_task(conn, tid, result="done", metadata={"published_pr": GL_URL})
        receipt = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance' "
            "ORDER BY id DESC", (tid,)).fetchone()[0])
        assert receipt["head_sha"] == GL_HEAD
        assert [(c["name"], c["source"], c["classification"]) for c in receipt["checks"]] == [
            ("pipeline 51", "push", "success"), ("pipeline 52", "merge_request_event", "success")]
        # A home with no configured token is an identity failure, not a blip, and
        # must not touch the network at all.
        monkeypatch.setattr("hermes_cli.config.get_env_value_prefer_dotenv", lambda _key: None)
        gitlab.update(mr_reads=0, requests=[], tokens=[])
        receipt = kpa.collect_acceptance(GL_URL, GL_URL)
        assert (receipt["ok"], receipt["classification"]) == (False, "auth")
        assert receipt["detail"] == ("GITLAB_TOKEN is not set in ~/.hermes/.env; set it, "
                                     "then retry completion.")
        assert gitlab["requests"] == []
