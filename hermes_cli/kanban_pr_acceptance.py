"""Exact-head acceptance for explicitly declared PR and merge-request tasks.

Network work happens outside SQLite transactions. The lifecycle owner persists
receipts only after rechecking the captured run/status/contract under its lock.

``gh`` runs as the card's assignee profile (``profile_home``), not the ambient
login: :func:`_gh_env` resolves that profile's own credentials/config for the
subprocess — a multi-profile host's default ``gh`` login cannot read another
org's private repos (#122689).

GitLab acceptance reads the head pipelines through the GitLab REST API with the
``GITLAB_TOKEN`` from ``~/.hermes/.env``, because no per-profile GitLab login
exists to resolve.
"""
from __future__ import annotations

import json
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_PR = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)")
_MR = re.compile(r"https://gitlab\.evroc\.dev/([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)/-/merge_requests/([1-9][0-9]*)")
# REST root for the MR read; a seam because _MR already pins the one host accepted.
_GITLAB_API = "https://gitlab.evroc.dev/api/v4"


def _parse_pr_url(url: str) -> dict | None:
    """Normalized reference the CI-check step branches on: platform, hostname,
    owner, repo, number. GitHub is owner/repo; a GitLab project nests under
    group paths, so owner is one or more segments (engineering/team-ai) and
    owner/repo is the GitLab project path."""
    if (match := _PR.fullmatch(url)):
        owner, name = match[1].split("/")
        return {"platform": "github", "hostname": "github.com", "owner": owner, "repo": name, "number": int(match[2])}
    if (match := _MR.fullmatch(url)):
        *owner, name = match[1].split("/")
        return {"platform": "gitlab", "hostname": "gitlab.evroc.dev", "owner": "/".join(owner), "repo": name, "number": int(match[2])}
    return None


def validate_contract(value: str | None) -> str:
    if value is None or value == "local-only":
        return "local-only"
    if not isinstance(value, str) or not (_REPO.fullmatch(value) or _parse_pr_url(value)):
        raise ValueError("completion_contract must be local-only, OWNER/REPO, or an exact GitHub PR or GitLab merge request URL")
    return value


def _api(endpoint: str, *, query: str | None = None, paginate: bool = False,
         profile_home: str | None = None):
    command = ["gh", "api", endpoint, "--hostname", "github.com"]
    if query is not None:
        command += ["-f", "query=" + query]
    if paginate:
        command += ["--paginate", "--slurp"]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=30,
                                check=True, env=_gh_env(profile_home))
    except subprocess.CalledProcessError as exc:
        # 401/403/404 = the login cannot see this repository (wrong profile identity
        # or missing grant), not a transient API failure. Persist only the status
        # code + endpoint, never gh's stderr (credentials/host details).
        denied = re.search(r"HTTP (40[134])", exc.stderr or "")
        if denied:
            raise _GateAuthError(f"HTTP {denied[1]} on {endpoint.split('?')[0]}") from None
        if exc.returncode == 4:  # gh's authentication-required exit: this profile has no login
            raise _GateAuthError(f"gh has no login for {endpoint.split('?')[0]}") from None
        raise
    value = json.loads(result.stdout)
    if isinstance(value, dict) and value.get("errors"):
        raise ValueError("GitHub returned incomplete GraphQL evidence")
    return value


class _GateAuthError(RuntimeError):
    """gh was refused at HTTP 401/403/404 (or GraphQL returned no repository):
    this profile's login cannot see the repo — an identity problem to fix, not
    an infrastructure blip to retry."""


# Every key gh can read a login from, github.com and GitHub Enterprise alike. All of them are
# dropped from the launcher's env for a routed child; only _GH_GITHUB_LOGIN_KEYS come back.
_GH_LOGIN_KEYS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "GH_HOST",
    "GH_CONFIG_DIR",
)
# Every call here targets github.com (`--hostname github.com`, github.com PR URLs), where gh
# ignores the enterprise token vars and GH_HOST. So only these are re-added from the profile, and
# only these prove a login: an enterprise-only profile must still get the fail-closed pin below,
# or gh falls through to the launcher's ~/.config/gh/hosts.yml for github.com.
_GH_GITHUB_LOGIN_KEYS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR")
# Not a login, but gh cannot reach github.com without them where the profile's .env sets them
# (a proxy in .env is documented; a routed child loses the launcher's .env copy).
_GH_TRANSPORT_KEYS = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "https_proxy",
                      "http_proxy", "all_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR")


def _gh_env(profile_home: str | None) -> dict[str, str] | None:
    """Child env for ``gh``: the card's profile identity when one is resolvable.

    The completion boundary runs in the worker (assignee), the CLI, or a
    reviewer/dispatcher turn, so an ambient ``gh`` login is whichever process
    happened to call it (#122689). gh needs only its own login, so the env keeps
    the provider scrub — ``served_profile_child_env(inherit_credentials=False)``,
    its "caller re-adds the few keys the child needs" contract — and re-adds
    exactly gh's github.com login keys (``_GH_GITHUB_LOGIN_KEYS``) from the target profile's own secret scope
    instead of overlaying the whole scope (#134669: the gh child never needs
    the assignee's provider keys or adapter secrets).
    ``None`` keeps the ambient env — unassigned cards behave exactly as before.
    """
    if not profile_home:
        return None
    from agent.secret_scope import build_profile_secret_scope
    from tools.environments.local import _is_routed_home, hermes_subprocess_env, served_profile_child_env
    base = hermes_subprocess_env(inherit_credentials=False)
    routed = _is_routed_home(profile_home)
    if routed:
        # The launcher's own gh login must not reach the child: GH_TOKEN/GITHUB_TOKEN are
        # already scrubbed by hermes_subprocess_env, but the enterprise trio (GH_HOST,
        # GH_/GITHUB_ENTERPRISE_TOKEN) is on no strip list, and a surviving ambient token
        # would reach the child (#122689, the GHE case). The target's own github.com login keys
        # are re-added from its secret scope below.
        for key in _GH_LOGIN_KEYS:
            base.pop(key, None)
    env = served_profile_child_env(base=base, target_home=profile_home, inherit_credentials=False)
    scope = build_profile_secret_scope(Path(profile_home))
    env.update((key, scope[key]) for key in _GH_GITHUB_LOGIN_KEYS if scope.get(key))
    env.update((key, scope[key]) for key in _GH_TRANSPORT_KEYS if key in scope)  # NO_PROXY= clears
    if routed and not (env.keys() & set(_GH_GITHUB_LOGIN_KEYS)):
        # HOME/XDG_CONFIG_HOME are still the launch process's: without a login of its own the
        # child would fall through to ~/.config/gh/hosts.yml — the ambient login. Pin gh's config
        # to a profile-owned dir so it fails "not logged in" (exit 4 -> auth) instead.
        env["GH_CONFIG_DIR"] = str(Path(profile_home) / "gh")
    return env


def _assignee_profile_home(assignee: str | None) -> str | None:
    """Home whose ``gh`` login must read the contract repo — the assignee's, resolved
    exactly as the dispatcher resolves the worker's home — or None (unassigned) so the
    ambient login is used. An assigned card whose profile cannot be resolved is an
    identity failure (``auth``), never a silent fall-through to the ambient login."""
    if not assignee:
        return None
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    try:
        return resolve_profile_env(normalize_profile_name(assignee))
    except (FileNotFoundError, ValueError):
        raise _GateAuthError(f"assignee profile {assignee!r} cannot be resolved") from None


def collect_acceptance(contract: str, published_pr: str | None,
                       assignee: str | None = None) -> dict:
    receipt = {"ok": False, "classification": "missing", "head_sha": None,
               "pr_url": published_pr, "checks": [],
               "recovery": "Fix required failures, rerun infrastructure checks or wait, then retry completion. "
                           "Use kanban_block if human input is needed; receipts remain on the task event log."}
    try:
        declared = _parse_pr_url(contract)
        url = contract if declared else published_pr
        pr = declared or _parse_pr_url(url or "")
        slug = declared is None
        # A slug names no host, so it reads github.com only; GitLab work re-mints
        # the exact merge request URL (t_9f0fa96b).
        cross = slug and bool(pr) and pr["platform"] != "github"
        if (not pr or cross or (slug and f"{pr['owner']}/{pr['repo']}" != contract)
                or (declared and published_pr and published_pr != contract)):
            if cross:
                receipt["detail"] = ("An OWNER/REPO contract reads github.com only. Ask an operator "
                                     "to change this card's completion contract to the exact "
                                     "gitlab.evroc.dev merge request URL.")
            else:
                receipt["detail"] = "Supply metadata.published_pr matching the persisted completion contract."
            return receipt
        receipt["pr_url"] = url
        if pr["platform"] == "gitlab":
            # GitLab auth is one host token from ~/.hermes/.env, so an unresolvable
            # assignee profile (a gh identity problem) must not block the read.
            try:
                return _collect_gitlab(receipt, pr)
            except _GateAuthError as exc:
                receipt.update(classification="auth",
                               detail=f"GitLab refused the acceptance read ({exc}); fix the "
                                      "GITLAB_TOKEN in ~/.hermes/.env or its access to the "
                                      "project, then retry completion.")
                return receipt
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                # Fail closed like the GitHub read; never persist the response body.
                receipt.update(classification="infra",
                               detail="GitLab acceptance evidence unavailable or incomplete; "
                                      "check network access to gitlab.evroc.dev and retry.")
                return receipt
        profile_home = _assignee_profile_home(assignee)
        owner, name, number = pr["owner"], pr["repo"], pr["number"]
        repo = f"{owner}/{name}"
        query = f'{{repository(owner:{json.dumps(owner)},name:{json.dumps(name)}){{pullRequest(number:{number:d}){{headRefOid baseRefName state\n            baseRef{{branchProtectionRule{{requiredStatusChecks{{context app{{databaseId}}}}}}}}}}}}}}'
        repository = _api("graphql", query=query, profile_home=profile_home)["data"]["repository"]
        if repository is None:
            # A private repo the login cannot read resolves to null, not an error.
            raise _GateAuthError(f"HTTP 404 on graphql {repo}")
        pr = repository["pullRequest"]
        sha, branch = pr["headRefOid"], pr["baseRefName"]
        receipt["head_sha"] = sha
        if not re.fullmatch(r"[0-9a-f]{40}", sha) or pr["state"] not in {"OPEN", "MERGED"}:
            raise ValueError("PR is closed or current head is unavailable")
        protection = (pr.get("baseRef") or {}).get("branchProtectionRule") or {}
        required = {(r["context"], (r.get("app") or {}).get("databaseId")) for r in protection.get("requiredStatusChecks", [])}
        rules = _api(f"repos/{repo}/rules/branches/{quote(branch, safe='')}?per_page=100",
                     paginate=True, profile_home=profile_home)
        for page in rules:
            for rule in page:
                if rule["type"] == "required_status_checks":
                    required.update((r["context"], r.get("integration_id"))
                                    for r in rule["parameters"]["required_status_checks"])
        receipt["required"] = [{"context": c, "app_id": a} for c, a in sorted(required, key=str)]
        if not required:
            receipt["detail"] = "No repository-required checks are configured; explicitly use a local-only contract for non-CI tasks."
            return receipt
        pages = _api(f"repos/{repo}/commits/{sha}/check-runs?per_page=100&filter=latest",
                     paginate=True, profile_home=profile_home)
        runs = [run for page in pages for run in page["check_runs"]]
        if len({r["id"] for r in runs}) != pages[0]["total_count"]:
            raise ValueError("Incomplete check-run pagination")
        statuses = [{**s, "sha": sha} for page in _api(f"repos/{repo}/commits/{sha}/statuses?per_page=100",
                                                       paginate=True, profile_home=profile_home) for s in page]
        outcomes = []
        for context, app_id in sorted(required, key=str):
            matching = [r for r in runs if r["name"] == context and
                        (app_id in (None, -1) or r["app"]["id"] == app_id)]
            # Status APIs expose an actor, not the originating integration ID.
            observed = [s for s in statuses if s["context"] == context]
            latest = max(observed, key=lambda s: s["id"]) if observed else None
            selected = matching + ([latest] if latest and app_id in (None, -1) else [])
            if not selected:
                if latest and app_id is not None and app_id != -1:
                    outcomes.append(_record_unverifiable_status(receipt, latest, sha, app_id))
                else:
                    outcomes.append("missing")
                    receipt["checks"].append({"name": context, "classification": "missing", "head_sha": sha})
            for check in selected:
                is_run = "conclusion" in check
                outcome = check.get("conclusion") if is_run else check["state"]
                classification = _classify(check, sha, outcome, is_run)
                outcomes.append(classification)
                receipt["checks"].append({"name": context, "id": check["id"],
                    "url": check.get("html_url") or check.get("target_url"),
                    "head_sha": check.get("head_sha", check.get("sha")),
                    "classification": classification, "conclusion": outcome})
        # Re-read after all pages: old-head successes are never transferable.
        current = _api(f"repos/{repo}/pulls/{number}", profile_home=profile_home)
        if current["head"]["sha"] != sha or current["base"]["ref"] != branch or (current["state"] == "closed" and not current.get("merged")):
            receipt.update(classification="stale", detail="PR head/base changed while collecting evidence; retry.")
            return receipt
        receipt["classification"] = next((x for x in outcomes if x != "success"), "missing" if not outcomes else "success")
        receipt["ok"] = receipt["classification"] == "success"
        return receipt
    except _GateAuthError as exc:
        login = f"assignee profile {assignee!r}'s gh login" if assignee else "the ambient gh login"
        receipt.update(classification="auth",
                       detail=f"GitHub refused the acceptance read ({exc}) as {login}; "
                              "fix that profile's GitHub credentials/access to the repository, then retry completion.")
        return receipt
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, IndexError):
        # Never persist gh stderr (credentials/host details); the failed phase is actionable.
        receipt.update(classification="infra", detail="GitHub acceptance evidence unavailable or incomplete; check gh authentication/API access and retry.")
        return receipt


def _record_unverifiable_status(receipt: dict, status: dict, sha: str, app_id: int) -> str:
    """Retain observed status evidence without treating an actor as an App."""
    classification = "unverifiable_app"
    receipt["checks"].append({
        "name": status["context"], "id": status["id"], "url": status.get("target_url"),
        "head_sha": sha, "classification": classification,
        "conclusion": status["state"], "required_app_id": app_id,
    })
    receipt["detail"] = (
        "A required context exists as a commit status, but GitHub's status API does not "
        "expose its originating GitHub App ID; the configured app pin cannot be verified."
    )
    receipt["recovery"] = (
        "Obtain authoritative GitHub App attribution before retrying completion; "
        "do not remove the source pin or force completion. Use kanban_block to retain "
        "the task and workspace while this native capability is unavailable."
    )
    return classification


def _classify(check: dict, sha: str, outcome: str | None, is_run: bool) -> str:
    if check.get("head_sha", check.get("sha")) != sha:
        return "stale"
    if is_run and check.get("status") != "completed":
        return "pending"
    if outcome is None:
        return "infra"
    return {"success": "success", "failure": "failure", "error": "infra", "pending": "pending"}.get(outcome, "infra")


# Pipeline-status buckets. Any status outside both (failed, canceled,
# startup_failure, unknown) fails closed as "failure", like _classify's default.
_GITLAB_GREEN = {"success", "passed"}
_GITLAB_RUNNING = {"created", "manual", "preparing", "pending", "running",
                   "scheduled", "waiting_for_resource"}


def _gitlab_api(endpoint: str, token: str):
    """GitLab REST twin of :func:`_api`: PRIVATE-TOKEN auth and the same auth
    split — 401/403/404 means this token cannot see the project or merge request,
    an identity problem to fix, not a blip to retry. Only the status code and
    endpoint path are persisted, never the response body or headers (credentials)."""
    request = urllib.request.Request(f"{_GITLAB_API}/{endpoint}",
                                     headers={"PRIVATE-TOKEN": token})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404):
            raise _GateAuthError(f"HTTP {exc.code} on {endpoint.split('?')[0]}") from None
        raise


def _collect_gitlab(receipt: dict, pr: dict) -> dict:
    """Head evidence for a GitLab merge request, mirroring the github.com
    check-run rule: state opened or merged, then every pipeline source's latest
    pipeline for the head SHA green. The token comes from the shared
    ``~/.hermes/.env`` credential loader because GitLab has no per-profile
    gh login to resolve."""
    from hermes_cli.config import get_env_value_prefer_dotenv
    token = get_env_value_prefer_dotenv("GITLAB_TOKEN")
    if not token:
        # gh parity: its exit-4 "no login" is auth, not a blip to retry.
        receipt.update(classification="auth",
                       detail="GITLAB_TOKEN is not set in ~/.hermes/.env; set it, "
                              "then retry completion.")
        return receipt
    project = quote(f"{pr['owner']}/{pr['repo']}", safe="")
    endpoint = f"projects/{project}/merge_requests/{pr['number']:d}"
    mr = _gitlab_api(endpoint, token)
    sha, state = mr["sha"], mr["state"]
    receipt["head_sha"] = sha
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("merge request head is unavailable")
    if state not in {"opened", "merged"}:
        receipt.update(classification="failure",
                       detail=f"Merge request state is {state}; only opened or merged "
                              "can pass acceptance.")
        return receipt
    pipelines = _gitlab_api(f"{endpoint}/pipelines?per_page=100", token)
    if len(pipelines) == 100:
        # Fail closed like the check-run census: one page must hold every pipeline.
        raise ValueError("Incomplete pipeline pagination")
    if not pipelines:
        receipt.update(classification="missing",
                       detail="No pipeline has run for this merge request; configure "
                              "project CI or use a local-only contract.")
        return receipt
    head = [p for p in pipelines if p.get("sha") == sha]
    if not head:
        receipt.update(classification="missing",
                       detail=f"No pipeline has run for merge request head {sha}; "
                              "retry when CI starts.")
        return receipt
    # One verdict per pipeline source at the head: a retry replaces its
    # predecessor at the same sha, while a distinct source (push vs
    # merge_request_event) is separate evidence.
    latest = {}
    for pipeline in sorted(head, key=lambda p: p["id"]):
        latest[pipeline.get("source") or f"pipeline-{pipeline['id']}"] = pipeline
    # A skipped pipeline carries no CI verdict; GitLab's merge gate skips them.
    evidence = [p for p in latest.values() if p.get("status") != "skipped"]
    if not evidence:
        receipt.update(classification="missing",
                       detail=f"Every pipeline for merge request head {sha} was "
                              "skipped; no CI evidence.")
        return receipt
    outcomes = []
    for pipeline in sorted(evidence, key=lambda p: p["id"]):
        status = pipeline.get("status")
        classification = ("success" if status in _GITLAB_GREEN else
                          "pending" if status in _GITLAB_RUNNING else "failure")
        outcomes.append(classification)
        receipt["checks"].append({"name": f"pipeline {pipeline['id']}",
                                  "source": pipeline.get("source"), "id": pipeline["id"],
                                  "url": pipeline.get("web_url"), "head_sha": sha,
                                  "classification": classification, "conclusion": status})
    # Re-read after the evidence: old-head successes are never transferable.
    current = _gitlab_api(endpoint, token)
    if current["sha"] != sha or current["state"] not in {"opened", "merged"}:
        receipt.update(classification="stale",
                       detail="Merge request head changed while collecting evidence; retry.")
        return receipt
    receipt["classification"] = ("failure" if "failure" in outcomes else
                                 "pending" if "pending" in outcomes else "success")
    if receipt["classification"] != "success":
        bad = next(c for c in receipt["checks"]
                   if c["classification"] == receipt["classification"])
        receipt["detail"] = (f"Pipeline {bad['id']} for head {sha} status is "
                             f"{bad['conclusion']}, not success.")
    receipt["ok"] = receipt["classification"] == "success"
    return receipt
