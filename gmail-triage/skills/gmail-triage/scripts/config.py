"""Configuration loading, validation, and EMAIL_TRIAGE_ROOT resolution."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_LOOKBACK = "01:00:00"
DEFAULT_TRIAGED_LABEL = "agy-triaged"
DEFAULT_FAILED_LABEL = "agy-triage-failed"
DEFAULT_BASE_QUERY = "-in:trash -in:spam"
DEFAULT_TIMEZONE = "Asia/Taipei"

_LOOKBACK_RE = re.compile(r"^(\d+):([0-5]\d):([0-5]\d)$")
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_RULE_ROOT_RE = re.compile(
    r"(?:^|\s)[`'\"]?EMAIL_TRIAGE_ROOT[`'\"]?\s*[:=]\s*[`'\"]?([^\s`'\"#]+)[`'\"]?",
    re.MULTILINE,
)


def expand_path(raw: str | os.PathLike[str]) -> str:
    text = str(raw).strip()
    if text.startswith("file://"):
        text = text[len("file://") :]
    return os.path.expanduser(os.path.expandvars(text))


def app_data_dir() -> Path:
    raw = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if raw:
        return Path(expand_path(raw))
    return Path.home() / ".gemini" / "antigravity"


def default_plugin_data_dir() -> Path:
    raw = os.environ.get("PLUGIN_DATA", "").strip()
    if raw:
        return Path(expand_path(raw))
    return app_data_dir() / "plugin_data" / "gmail-triage"


def parse_lookback(value: str) -> int:
    """Parse an HH:MM:SS lookback duration string into total seconds."""
    if not isinstance(value, str):
        raise ValueError(f"lookback must be an 'HH:MM:SS' string, got {type(value).__name__}")
    m = _LOOKBACK_RE.match(value.strip())
    if not m:
        raise ValueError(
            f"Invalid lookback format {value!r}; expected 'HH:MM:SS' (e.g. '01:00:00')"
        )
    hours, minutes, seconds = int(m.group(1)), int(m.group(2)), int(m.group(3))
    total = hours * 3600 + minutes * 60 + seconds
    if total <= 0:
        raise ValueError("lookback duration must be greater than 00:00:00")
    return total


def _find_workspace_root(start: Path) -> Path:
    cur = start.resolve()
    for candidate in [cur, *cur.parents]:
        if (candidate / ".agents").is_dir() or (candidate / ".git").exists():
            return candidate
    return cur


def _extract_root_from_rule_file(rule_file: Path, workspace_root: Path) -> Path | None:
    if not rule_file.is_file():
        return None
    try:
        text = rule_file.read_text(encoding="utf-8")
    except OSError:
        return None
    m = _RULE_ROOT_RE.search(text)
    if not m:
        return None
    raw = m.group(1).strip().rstrip(",;.")
    if not raw or raw.startswith("<"):
        return None
    p = Path(expand_path(raw))
    if not p.is_absolute():
        p = (workspace_root / p).resolve()
    return p


def resolve_triage_root(
    cli_root: str | None = None, cwd: str | os.PathLike[str] | None = None
) -> Path:
    """Resolve EMAIL_TRIAGE_ROOT using documented precedence."""
    if cli_root and str(cli_root).strip():
        return Path(expand_path(cli_root)).resolve()

    env_root = os.environ.get("EMAIL_TRIAGE_ROOT", "").strip()
    if env_root:
        return Path(expand_path(env_root)).resolve()

    start = Path(expand_path(cwd)) if cwd else Path.cwd()
    ws_root = _find_workspace_root(start)

    for rel in (
        ".agents/rules/gmail-triage.md",
        ".agents/rules/email-triage.md",
    ):
        found = _extract_root_from_rule_file(ws_root / rel, ws_root)
        if found is not None:
            return found

    ws_default = ws_root / "email-triage"
    if (ws_default / "triage.json").is_file():
        return ws_default.resolve()

    return default_plugin_data_dir().resolve()


@dataclass
class SummaryConfig:
    enabled: bool = True
    schedule_times: list[str] = field(default_factory=lambda: ["09:00", "21:00"])
    timezone: str = DEFAULT_TIMEZONE
    interval_hours: float | None = None
    delivery: str = "gmail"  # "gmail" | "conversation_only"
    to: str = "self"
    subject_prefix: str = "[Gmail Triage Summary]"
    notify_empty: bool = True
    include_unmatched_overview: bool = False
    instruction_md: str | None = None


@dataclass
class PostActions:
    add_labels: list[str] = field(default_factory=list)
    remove_labels: list[str] = field(default_factory=list)
    mark_read: bool = False
    archive: bool = False


@dataclass
class MatchCriteria:
    from_patterns: list[str] = field(default_factory=list)
    to_patterns: list[str] = field(default_factory=list)
    cc_patterns: list[str] = field(default_factory=list)
    subject_patterns: list[str] = field(default_factory=list)
    has_attachment: bool | None = None
    attachment_filename: list[str] = field(default_factory=list)
    has_label: list[str] = field(default_factory=list)
    exclude_label: list[str] = field(default_factory=list)
    body_regex: list[str] = field(default_factory=list)
    gmail_query: str = ""


@dataclass
class TriageRule:
    id: str
    name: str
    enabled: bool = True
    priority: int = 100
    match: MatchCriteria = field(default_factory=MatchCriteria)
    instruction: str | None = None
    instruction_md: str | None = None
    model: str | None = None
    continue_matching: bool = False
    post_actions: PostActions = field(default_factory=PostActions)


@dataclass
class TriageConfig:
    root: Path
    version: int = 1
    triaged_label: str = DEFAULT_TRIAGED_LABEL
    failed_label: str = DEFAULT_FAILED_LABEL
    account: str | None = None
    lookback: str = DEFAULT_LOOKBACK
    max_messages_per_run: int = 30
    base_query: str = DEFAULT_BASE_QUERY
    default_model: str | None = "flash"
    max_concurrency: int = 3
    worker_timeout_seconds: int = 300
    max_retries: int = 3
    match_policy: str = "first"  # "first" | "all"
    log_empty_runs: bool = True
    summary: SummaryConfig = field(default_factory=SummaryConfig)
    rules: list[TriageRule] = field(default_factory=list)

    @property
    def lookback_seconds(self) -> int:
        return parse_lookback(self.lookback)

    @property
    def config_path(self) -> Path:
        return self.root / "triage.json"


def _as_str_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        return [val] if val.strip() else []
    if isinstance(val, list):
        return [str(x) for x in val if isinstance(x, (str, int, float)) and str(x).strip()]
    raise ValueError(f"Expected string or list of strings, got {type(val).__name__}")


def _parse_match(raw: dict[str, Any]) -> MatchCriteria:
    if not isinstance(raw, dict):
        raise ValueError("'match' must be a JSON object")
    subject_raw = raw.get("subject") if "subject" in raw else raw.get("title")
    has_att_raw = raw.get("has_attachment")
    if has_att_raw is None and "has:attachment" in raw:
        has_att_raw = raw.get("has:attachment")
    if has_att_raw is not None and not isinstance(has_att_raw, bool):
        raise ValueError("'match.has_attachment' must be a boolean")
    return MatchCriteria(
        from_patterns=_as_str_list(raw.get("from")),
        to_patterns=_as_str_list(raw.get("to")),
        cc_patterns=_as_str_list(raw.get("cc")),
        subject_patterns=_as_str_list(subject_raw),
        has_attachment=has_att_raw,
        attachment_filename=_as_str_list(raw.get("attachment_filename")),
        has_label=_as_str_list(raw.get("has_label")),
        exclude_label=_as_str_list(raw.get("exclude_label")),
        body_regex=_as_str_list(raw.get("body_regex")),
        gmail_query=str(raw.get("gmail_query") or "").strip(),
    )


def _parse_post_actions(raw: Any) -> PostActions:
    if not raw:
        return PostActions()
    if not isinstance(raw, dict):
        raise ValueError("'post_actions' must be a JSON object")
    return PostActions(
        add_labels=_as_str_list(raw.get("add_labels")),
        remove_labels=_as_str_list(raw.get("remove_labels")),
        mark_read=bool(raw.get("mark_read", False)),
        archive=bool(raw.get("archive", False)),
    )


def _parse_summary(raw: Any) -> SummaryConfig:
    if not raw:
        return SummaryConfig()
    if not isinstance(raw, dict):
        raise ValueError("'summary' must be a JSON object")
    sched_raw = raw.get("schedule_times")
    if sched_raw is None:
        schedule_times = ["09:00", "21:00"] if raw.get("interval_hours") is None else []
    else:
        schedule_times = _as_str_list(sched_raw)
    interval_raw = raw.get("interval_hours")
    interval_hours = float(interval_raw) if interval_raw is not None else None
    return SummaryConfig(
        enabled=bool(raw.get("enabled", True)),
        schedule_times=schedule_times,
        timezone=str(raw.get("timezone") or DEFAULT_TIMEZONE).strip(),
        interval_hours=interval_hours,
        delivery=str(raw.get("delivery") or "gmail").strip().lower(),
        to=str(raw.get("to") or "self").strip(),
        subject_prefix=str(raw.get("subject_prefix") or "[Gmail Triage Summary]").strip(),
        notify_empty=bool(raw.get("notify_empty", True)),
        include_unmatched_overview=bool(raw.get("include_unmatched_overview", False)),
        instruction_md=str(raw["instruction_md"]).strip()
        if raw.get("instruction_md")
        else None,
    )


def load_config(root: Path) -> TriageConfig:
    cfg_path = root / "triage.json"
    if not cfg_path.is_file():
        raise FileNotFoundError(
            f"triage.json not found at {cfg_path}. Run `triage_engine.py init --root {root}` first."
        )
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("triage.json must contain a top-level JSON object")

    lookback = str(raw.get("lookback") or DEFAULT_LOOKBACK).strip()
    parse_lookback(lookback)

    rules_raw = raw.get("rules") or []
    if not isinstance(rules_raw, list):
        raise ValueError("'rules' in triage.json must be a JSON array")

    rules: list[TriageRule] = []
    for idx, item in enumerate(rules_raw):
        if not isinstance(item, dict):
            raise ValueError(f"Rule #{idx + 1} must be a JSON object")
        rule_id = str(item.get("id") or "").strip()
        if not rule_id:
            raise ValueError(f"Rule #{idx + 1} is missing required field 'id'")
        name = str(item.get("name") or rule_id).strip()
        instruction = str(item["instruction"]).strip() if item.get("instruction") else None
        instruction_md = (
            str(item["instruction_md"]).strip() if item.get("instruction_md") else None
        )
        rules.append(
            TriageRule(
                id=rule_id,
                name=name,
                enabled=bool(item.get("enabled", True)),
                priority=int(item.get("priority", 100)),
                match=_parse_match(item.get("match") or {}),
                instruction=instruction,
                instruction_md=instruction_md,
                model=str(item["model"]).strip() if item.get("model") else None,
                continue_matching=bool(item.get("continue", False)),
                post_actions=_parse_post_actions(item.get("post_actions")),
            )
        )

    return TriageConfig(
        root=root,
        version=int(raw.get("version", 1)),
        triaged_label=str(raw.get("triaged_label") or DEFAULT_TRIAGED_LABEL).strip(),
        failed_label=str(raw.get("failed_label") or DEFAULT_FAILED_LABEL).strip(),
        account=str(raw["account"]).strip() if raw.get("account") else None,
        lookback=lookback,
        max_messages_per_run=max(1, int(raw.get("max_messages_per_run", 30))),
        base_query=str(raw.get("base_query") or DEFAULT_BASE_QUERY).strip(),
        default_model=str(raw["default_model"]).strip() if raw.get("default_model") else None,
        max_concurrency=max(1, int(raw.get("max_concurrency", 3))),
        worker_timeout_seconds=max(30, int(raw.get("worker_timeout_seconds", 300))),
        max_retries=max(1, int(raw.get("max_retries", 3))),
        match_policy=str(raw.get("match_policy") or "first").strip().lower(),
        log_empty_runs=bool(raw.get("log_empty_runs", True)),
        summary=_parse_summary(raw.get("summary")),
        rules=rules,
    )


def resolve_instruction_text(root: Path, rule: TriageRule) -> str:
    parts: list[str] = []
    if rule.instruction_md:
        md_path = Path(expand_path(rule.instruction_md))
        if not md_path.is_absolute():
            md_path = (root / md_path).resolve()
        if not md_path.is_file():
            raise FileNotFoundError(
                f"Rule '{rule.id}' instruction_md not found: {md_path}"
            )
        parts.append(md_path.read_text(encoding="utf-8").strip())
    if rule.instruction:
        parts.append(rule.instruction.strip())
    if not parts:
        raise ValueError(
            f"Rule '{rule.id}' must define either 'instruction' or 'instruction_md'"
        )
    return "\n\n".join(parts)


def validate_pattern_syntax(pattern: str) -> str | None:
    """Return an error string if regex syntax is invalid, otherwise None."""
    text = pattern.strip()
    if text.startswith("regex:"):
        expr = text[len("regex:") :]
        try:
            re.compile(expr)
        except re.error as exc:
            return f"Invalid regex {pattern!r}: {exc}"
        return None
    if len(text) >= 2 and text.startswith("/"):
        last_slash = text.rfind("/")
        if last_slash > 0:
            expr = text[1:last_slash]
            flags = text[last_slash + 1 :]
            if all(ch in "imsx" for ch in flags):
                try:
                    re.compile(expr)
                except re.error as exc:
                    return f"Invalid regex {pattern!r}: {exc}"
    return None


def validate_config(root: Path) -> tuple[TriageConfig | None, list[str]]:
    errors: list[str] = []
    try:
        cfg = load_config(root)
    except Exception as exc:
        return None, [str(exc)]

    if cfg.match_policy not in ("first", "all"):
        errors.append(
            f"match_policy must be 'first' or 'all', got {cfg.match_policy!r}"
        )

    # Validate summary settings
    try:
        ZoneInfo(cfg.summary.timezone)
    except ZoneInfoNotFoundError:
        errors.append(f"Invalid summary.timezone: {cfg.summary.timezone!r}")

    if cfg.summary.delivery not in ("gmail", "conversation_only"):
        errors.append(
            f"summary.delivery must be 'gmail' or 'conversation_only', got {cfg.summary.delivery!r}"
        )

    for t in cfg.summary.schedule_times:
        if not _HHMM_RE.match(t):
            errors.append(
                f"Invalid summary.schedule_times entry {t!r}; expected 24-hour 'HH:MM'"
            )

    if cfg.summary.interval_hours is not None and cfg.summary.interval_hours <= 0:
        errors.append("summary.interval_hours must be > 0")

    if cfg.summary.instruction_md:
        sp = Path(expand_path(cfg.summary.instruction_md))
        if not sp.is_absolute():
            sp = (root / sp).resolve()
        if not sp.is_file():
            errors.append(f"summary.instruction_md not found: {sp}")

    seen_ids: set[str] = set()
    for rule in cfg.rules:
        if rule.id in seen_ids:
            errors.append(f"Duplicate rule id: {rule.id!r}")
        seen_ids.add(rule.id)

        if not rule.instruction and not rule.instruction_md:
            errors.append(
                f"Rule {rule.id!r} must specify 'instruction' or 'instruction_md'"
            )
        if rule.instruction_md:
            mp = Path(expand_path(rule.instruction_md))
            if not mp.is_absolute():
                mp = (root / mp).resolve()
            if not mp.is_file():
                errors.append(f"Rule {rule.id!r} instruction_md not found: {mp}")

        m = rule.match
        has_any_matcher = any(
            [
                m.from_patterns,
                m.to_patterns,
                m.cc_patterns,
                m.subject_patterns,
                m.has_attachment is not None,
                m.attachment_filename,
                m.has_label,
                m.exclude_label,
                m.body_regex,
                bool(m.gmail_query),
            ]
        )
        if not has_any_matcher:
            errors.append(
                f"Rule {rule.id!r} has an empty 'match' block (at least one criterion is required)"
            )

        for group in (
            m.from_patterns,
            m.to_patterns,
            m.cc_patterns,
            m.subject_patterns,
            m.attachment_filename,
        ):
            for pat in group:
                err = validate_pattern_syntax(pat)
                if err:
                    errors.append(f"Rule {rule.id!r}: {err}")

        for rx in m.body_regex:
            try:
                re.compile(rx)
            except re.error as exc:
                errors.append(f"Rule {rule.id!r}: invalid body_regex {rx!r}: {exc}")

    return cfg, errors


def default_config_dict(timezone: str = DEFAULT_TIMEZONE) -> dict[str, Any]:
    return {
        "version": 1,
        "triaged_label": DEFAULT_TRIAGED_LABEL,
        "failed_label": DEFAULT_FAILED_LABEL,
        "account": None,
        "lookback": DEFAULT_LOOKBACK,
        "max_messages_per_run": 30,
        "base_query": DEFAULT_BASE_QUERY,
        "default_model": "flash",
        "max_concurrency": 3,
        "worker_timeout_seconds": 300,
        "max_retries": 3,
        "match_policy": "first",
        "log_empty_runs": True,
        "summary": {
            "enabled": True,
            "schedule_times": ["09:00", "21:00"],
            "timezone": timezone,
            "delivery": "gmail",
            "to": "self",
            "subject_prefix": "[Gmail Triage Summary]",
            "notify_empty": True,
            "include_unmatched_overview": False,
            "instruction_md": None,
        },
        "rules": [],
    }
