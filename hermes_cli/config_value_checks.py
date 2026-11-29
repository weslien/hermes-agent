"""Value checks for single config sections (voice, timezone, quoted containers), run by
``hermes_cli.config.validate_config_structure`` for doctor and the startup warnings."""

from typing import Any

from hermes_cli.config_issues import ConfigIssue, _issue

import logging
import os
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


def require_parseable_user_config(*, ignore_user_config: bool = False) -> None:
    """Reject an existing invalid config before a non-interactive agent run.
    Interactive surfaces keep ``load_config()``'s recovery behavior so the operator can repair
    the file; a one-shot run has no such chance, and defaults there could silently pick a hosted
    provider and spend against ``.env`` credentials. Missing/empty files stay valid first-run
    states; ``--ignore-user-config`` / HERMES_IGNORE_USER_CONFIG=1 remain authoritative."""
    if ignore_user_config or os.environ.get("HERMES_IGNORE_USER_CONFIG") == "1":
        return

    from hermes_cli.config import get_config_path, InvalidUserConfigError, read_config_doc
    config_path = get_config_path()
    try:
        data = read_config_doc(config_path)
    except FileNotFoundError:
        return
    except Exception as exc:  # health: allow BLE001 -- read_config_doc can raise OSError, YAMLError, or ValueError; any read failure at this gate is treated as a parse error below
        parse_error = exc
    else:
        if data is None or isinstance(data, dict):
            # Every exclusive-membership section fails the run, so a pair key added to the
            # mapping is gated here automatically — load_config() refuses the same raw state
            # for every direct read too (see _reject_contradictory_membership_lists).
            # shortcut: hard gates judge the raw user file; `plugins validate` catches the
            # refusal in its report and also scans the merged config, so a managed pin vs a
            # user entry reaches it only; revisit when managed pair-key pins exist.
            findings = exclusive_membership_findings(data) if isinstance(data, dict) else []
            if findings:
                # Membership in enabled/disabled lists is exclusive: the run refuses, it
                # never silently prefers one side (#131980 follow-up).
                message = (
                    f"Hermes stopped because your settings file ({config_path}) is contradictory: "
                    + "; ".join(findings)
                    + ". Fix it with `hermes config edit`, or add --ignore-user-config to run "
                    "once without this check.")
                logger.error(message)
                raise InvalidUserConfigError(message)
            return
        parse_error = TypeError(f"top-level YAML value must be a mapping, got {type(data).__name__}")

    from hermes_cli.config_backups import backup_config
    from hermes_cli.config_read_errors import _yaml_error_location, _yaml_error_details
    backup_path = backup_config(config_path, "corrupt")
    where = _yaml_error_location(parse_error)
    message = (
        f"Hermes stopped because your settings file ({config_path}) has a formatting error"
        f"{f' at {where}' if where else ''}. Fix it with `hermes config edit` and check with "
        "`hermes config check`, or add --ignore-user-config to run once with default settings.")
    if backup_path is not None:
        message += f" A copy of the broken file is at {backup_path}."
    message += f" Details: {_yaml_error_details(parse_error)}"
    logger.error(message)
    raise InvalidUserConfigError(message) from parse_error


def _reject_contradictory_membership_lists(user_config: dict[str, Any]) -> None:
    """Every config read refuses a name in both an enabled and a disabled list (#131980 follow-up):
    membership is exclusive, nothing wins. Boot surfaces print the friendly message via
    ``require_parseable_user_config``; direct ``load_config()``/``load_config_readonly()`` callers
    get this raise. ``--ignore-user-config`` / HERMES_IGNORE_USER_CONFIG=1 keep the rescue path
    usable, and the discovery getters keep reading the raw file so the loader's ERROR backstop
    still has the conflict to report."""
    if os.environ.get("HERMES_IGNORE_USER_CONFIG") == "1":
        return
    findings = exclusive_membership_findings(user_config)
    if findings:
        message = "; ".join(findings)
        logger.error(message)
        from hermes_cli.config import InvalidUserConfigError
        raise InvalidUserConfigError(message)




def _validate_voice(config: dict[str, Any], issues: list[ConfigIssue]) -> None:
    voice_cfg = config.get("voice")
    if isinstance(voice_cfg, dict) and "auto_tts_mode" in voice_cfg:
        auto_tts_mode = voice_cfg.get("auto_tts_mode")
        normalized_mode = auto_tts_mode.strip().lower() if isinstance(auto_tts_mode, str) else None
        if normalized_mode not in {"all", "voice_only"}:
            _issue(issues, "error",
                   f"voice.auto_tts_mode must be 'all' or 'voice_only', got {auto_tts_mode!r}",
                   "Set voice.auto_tts_mode to all (audio with every reply) or "
                   "voice_only (audio only after voice input)")
    if not (isinstance(voice_cfg, dict) and "submit_mode" in voice_cfg):
        return
    submit_mode = voice_cfg.get("submit_mode")
    normalized = submit_mode.strip().lower() if isinstance(submit_mode, str) else None
    if normalized not in {"direct", "draft"}:
        _issue(issues, "error", f"voice.submit_mode must be 'direct' or 'draft', got {submit_mode!r}",
               "Set voice.submit_mode to direct (submit immediately) or draft (edit before sending)")


def _validate_timezone(config: dict[str, Any], issues: list[ConfigIssue]) -> None:
    """``timezone`` must be an IANA name the runtime can load.

    ``hermes_time._get_zoneinfo()`` swallows an invalid name behind a single WARNING in the
    gateway log, then runs the agent clock AND every cron schedule on server-local time.
    Surface it here, where doctor and the startup check both look. Silent when the
    interpreter has no tz database at all (bare Windows without ``tzdata``) — nothing can be
    judged there.
    """
    if "timezone" not in config:
        return
    tz = config.get("timezone")
    hint = ("Use an IANA zone name such as America/New_York or Asia/Tokyo (see "
            "`timedatectl list-timezones`). With an invalid value the agent clock and cron "
            "schedules silently fall back to server-local time. HERMES_TIMEZONE overrides "
            "this key when set.")
    if tz is not None and not isinstance(tz, str):
        _issue(issues, "error", f"timezone must be an IANA zone name string, got {tz!r}", hint)
        return
    if not (isinstance(tz, str) and tz.strip()):
        return
    name = tz.strip()
    try:
        import zoneinfo
        zoneinfo.ZoneInfo("UTC")  # is a tz database available at all?
    except Exception:
        return
    try:
        zoneinfo.ZoneInfo(name)
    except Exception:
        _issue(issues, "error", f"timezone {name!r} is not a valid IANA zone name", hint)


def _container_slots() -> dict[str, str]:
    """Dotted key -> ``"list"``/``"mapping"`` for every slot the schema fixes to a container:
    ``DEFAULT_CONFIG`` (sections included) plus the known-container table for roots it omits."""
    from hermes_cli.config import _KNOWN_CONTAINER_TYPES, DEFAULT_CONFIG  # late: the facade imports this module
    slots: dict[str, str] = {}

    def walk(node: dict[str, Any], prefix: str) -> None:
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                slots[path] = "mapping"
                walk(value, path)
            elif isinstance(value, list):
                slots[path] = "list"

    walk(DEFAULT_CONFIG, "")
    slots.update(_KNOWN_CONTAINER_TYPES)
    return slots


def _validate_quoted_containers(config: dict[str, Any], issues: list[ConfigIssue]) -> None:
    """A container slot holding ONE quoted string (``enabled: '["a","b"]'``) is skipped by every
    isinstance-gated reader while ``config get`` echoes it back, so plugins silently unmount and
    exclusions silently lapse (#83308, #105706). Finding only — the file is never rewritten."""
    import shlex

    import hermes_yaml as yaml
    from hermes_cli.config import _SCALAR_AS_ONE_ITEM_LIST_KEYS, _looks_structured_value, cfg_get
    for key, kind in _container_slots().items():
        # ``parse_config_string_list`` readers accept the quoted form; nothing is ignored there.
        if key in _SCALAR_AS_ONE_ITEM_LIST_KEYS:
            continue
        value = cfg_get(config, *key.split("."))
        if not isinstance(value, str) or not _looks_structured_value(value):
            continue
        try:
            parsed = yaml.safe_load(value)
        except yaml.YAMLError:
            continue
        if isinstance(parsed, (list, dict)):
            _issue(issues, "warning",
                   f"{key} is the quoted string {value!r} — Hermes expects a YAML {kind} here "
                   "and every reader ignores the string",
                   f"Run: hermes config set {key} {shlex.quote(value)}  (stores a real {kind}), "
                   "or remove the quotes in config.yaml")


# Sections whose enabled/disabled list pair is exclusive membership — skills/toolsets join this
# mapping when they gain the same pair keys.
EXCLUSIVE_MEMBERSHIP_SECTIONS = {"plugins": "Plugin"}


def exclusive_membership_conflicts(section: Any) -> list[str]:
    """Names listed in both ``enabled`` and ``disabled`` of one section, sorted. Literal
    spellings only — alias-level overlaps stay the loader's judgment
    (``plugins_discovery.plugins_in_both_lists``)."""
    if not isinstance(section, dict):
        return []
    enabled, disabled = section.get("enabled"), section.get("disabled")
    if not (isinstance(enabled, list) and isinstance(disabled, list)):
        return []
    return sorted({v for v in enabled if isinstance(v, str)} & {v for v in disabled if isinstance(v, str)})


def exclusive_membership_error(name: str, section_key: str = "plugins", label: str = "Plugin") -> str:
    """The actionable message every surface prints for one dual-listed name."""
    return (f"{label} '{name}' is listed in both {section_key}.enabled and {section_key}.disabled; "
            "remove it from one list")


def exclusive_membership_findings(data: dict[str, Any]) -> list[str]:
    """All canonical dual-listing findings for every exclusive pair section in *data*."""
    return [exclusive_membership_error(name, section_key, label)
            for section_key, label in EXCLUSIVE_MEMBERSHIP_SECTIONS.items()
            for name in exclusive_membership_conflicts(data.get(section_key))]


def _validate_exclusive_membership(config: dict[str, Any], issues: list[ConfigIssue]) -> None:
    """The enabled/disabled pair is exclusive: a name in both fails validation instead of the
    loader silently preferring one side (#131980 follow-up). Finding only — the file is never
    rewritten."""
    for section_key, label in EXCLUSIVE_MEMBERSHIP_SECTIONS.items():
        for name in exclusive_membership_conflicts(config.get(section_key)):
            _issue(issues, "error", exclusive_membership_error(name, section_key, label),
                   f"Keep '{name}' in only one of the two lists in config.yaml")
