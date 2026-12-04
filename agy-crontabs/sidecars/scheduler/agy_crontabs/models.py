"""Configuration schemas, path resolution, workspace .agents inspector, and state stores."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .cron import parse_cron, resolve_zone

PLUGIN_NAME = "agy-crontabs"
GLOBAL_CONFIG_FILENAME = "config.json"
DEFAULT_CRONTAB_REL = "crontab.json"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

DEFAULT_GLOBAL_CONFIG: dict[str, Any] = {
    "defaults": {
        "timezone": None,
        "model": None,
    },
    "workspaces": [],
}


# --------------------------------------------------------------------------- #
# Path & URI helpers
# --------------------------------------------------------------------------- #


def _home() -> str:
    return os.environ.get("HOME") or os.path.expanduser("~")


def expand_path(value: str | os.PathLike[str] | None, base: str | os.PathLike[str] | None = None) -> str:
    """Expand ``file://``, ``~``, ``$HOME``, and environment variables into an absolute path."""
    if value is None:
        return ""
    raw = str(value).strip()
    if not raw:
        return ""
    if raw.startswith("file://"):
        parsed = urlparse(raw)
        raw = unquote(parsed.path or "")
        if parsed.netloc and parsed.netloc not in ("", "localhost"):
            raw = f"//{parsed.netloc}{raw}"
    home = _home()
    raw = raw.replace("${HOME}", home)
    if raw == "$HOME" or raw.startswith("$HOME/"):
        raw = home + raw[len("$HOME") :]
    raw = os.path.expandvars(raw)
    if raw == "~" or raw.startswith("~/"):
        raw = home + raw[1:]
    else:
        raw = os.path.expanduser(raw)
    if not os.path.isabs(raw):
        base_dir = expand_path(base) if base else os.getcwd()
        raw = os.path.join(base_dir, raw)
    return os.path.normpath(raw)


def path_to_file_uri(path: str) -> str:
    resolved = expand_path(path)
    return Path(resolved).as_uri() if resolved else ""


def app_data_dir() -> Path:
    """Locate Antigravity's app data directory (e.g., ~/.gemini/antigravity)."""
    explicit = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if explicit:
        return Path(expand_path(explicit))
    exe_data = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip()
    if exe_data:
        cur = Path(expand_path(exe_data))
        for parent in (cur, *cur.parents):
            if parent.name == "sidecar_data":
                return parent.parent
    gemini_dir = os.environ.get("ANTIGRAVITY_GEMINI_DIR", "").strip() or os.path.join(_home(), ".gemini")
    return Path(expand_path(gemini_dir)) / "antigravity"


def data_dir() -> Path:
    """Sidecar-private runtime data directory (state.json, runs.jsonl)."""
    env = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip()
    if env:
        d = Path(expand_path(env))
    else:
        d = app_data_dir() / "sidecar_data" / PLUGIN_NAME / "scheduler" / "data"
    d.mkdir(parents=True, exist_ok=True)
    return d


def resolve_global_config_path() -> tuple[Path, str]:
    """Resolve the global plugin configuration JSON path and its source label."""
    explicit = os.environ.get("AGY_CRONTABS_CONFIG", "").strip()
    if explicit:
        return Path(expand_path(explicit)), "AGY_CRONTABS_CONFIG"
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        return Path(expand_path(plugin_data)) / GLOBAL_CONFIG_FILENAME, "PLUGIN_DATA"
    return app_data_dir() / "plugin_data" / PLUGIN_NAME / GLOBAL_CONFIG_FILENAME, "plugin_data"


# --------------------------------------------------------------------------- #
# Atomic JSON & timestamp helpers
# --------------------------------------------------------------------------- #


def read_json(path: str | os.PathLike[str], default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except FileNotFoundError:
        return default
    if not text.strip():
        return default
    return json.loads(text)


def write_json_atomic(path: str | os.PathLike[str], data: Any, mode: int | None = None) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    existing_mode: int | None = None
    try:
        existing_mode = p.stat().st_mode & 0o777
    except FileNotFoundError:
        pass
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        final_mode = mode if mode is not None else (existing_mode if existing_mode is not None else 0o644)
        os.chmod(tmp, final_mode)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def file_mtime(path: str | os.PathLike[str]) -> float | None:
    try:
        return os.stat(path).st_mtime_ns / 1e9
    except OSError:
        return None


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if dt else None


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "y")
    return default


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def job_key(workspace_name: str, job_name: str) -> str:
    return f"{workspace_name}::{job_name}"


# --------------------------------------------------------------------------- #
# Global Plugin Configuration (config.json)
# --------------------------------------------------------------------------- #


@dataclass
class Defaults:
    timezone: str | None = None
    model: str | None = None

    @classmethod
    def from_raw(cls, raw: Any) -> "Defaults":
        d = raw if isinstance(raw, dict) else {}
        return cls(
            timezone=_opt_str(d.get("timezone")),
            model=_opt_str(d.get("model")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {"timezone": self.timezone, "model": self.model}


@dataclass
class WorkspaceSpec:
    name: str
    uri: str
    crontab: str = DEFAULT_CRONTAB_REL
    enabled: bool = True
    project_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    KNOWN = ("name", "workspace", "uri", "workspace_uri", "path", "crontab", "workspace_crontab_json", "enabled", "project_id")

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "WorkspaceSpec":
        uri_raw = raw.get("uri") or raw.get("workspace_uri") or raw.get("path") or ""
        uri_str = str(uri_raw).strip()
        name_raw = raw.get("name") or raw.get("workspace") or ""
        name_str = str(name_raw).strip() or (os.path.basename(expand_path(uri_str)) if uri_str else "")
        crontab_raw = raw.get("crontab") or raw.get("workspace_crontab_json") or DEFAULT_CRONTAB_REL
        crontab_str = str(crontab_raw).strip() or DEFAULT_CRONTAB_REL
        return cls(
            name=name_str,
            uri=uri_str,
            crontab=crontab_str,
            enabled=_as_bool(raw.get("enabled"), True),
            project_id=_opt_str(raw.get("project_id")),
            extra={k: v for k, v in raw.items() if k not in cls.KNOWN},
        )

    @property
    def resolved_dir(self) -> str:
        return expand_path(self.uri) if self.uri else ""

    @property
    def normalized_uri(self) -> str:
        return path_to_file_uri(self.resolved_dir) if self.resolved_dir else ""

    @property
    def resolved_crontab_path(self) -> str:
        base = self.resolved_dir
        if not base:
            return ""
        return expand_path(self.crontab or DEFAULT_CRONTAB_REL, base=base)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "uri": self.uri,
            "crontab": self.crontab or DEFAULT_CRONTAB_REL,
            "enabled": self.enabled,
        }
        if self.project_id:
            out["project_id"] = self.project_id
        out.update(self.extra)
        return out


@dataclass
class GlobalConfig:
    defaults: Defaults = field(default_factory=Defaults)
    workspaces: list[WorkspaceSpec] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def find(self, name: str) -> WorkspaceSpec | None:
        for ws in self.workspaces:
            if ws.name == name:
                return ws
        return None

    def to_dict(self) -> dict[str, Any]:
        out = dict(self.extra)
        out["defaults"] = self.defaults.to_dict()
        out["workspaces"] = [w.to_dict() for w in self.workspaces]
        return out


def parse_global_config(raw: Any) -> GlobalConfig:
    if raw is None:
        return GlobalConfig()
    if isinstance(raw, list):
        return GlobalConfig(workspaces=[WorkspaceSpec.from_raw(it) for it in raw if isinstance(it, dict)])
    if not isinstance(raw, dict):
        raise ValueError("global config.json must be a JSON object")
    items = raw.get("workspaces")
    if items is None:
        items = []
    if not isinstance(items, list):
        raise ValueError("'workspaces' in global config.json must be a JSON array")
    extra = {k: v for k, v in raw.items() if k not in ("defaults", "workspaces")}
    return GlobalConfig(
        defaults=Defaults.from_raw(raw.get("defaults")),
        workspaces=[WorkspaceSpec.from_raw(it) for it in items if isinstance(it, dict)],
        extra=extra,
    )


def load_global_config(path: str | os.PathLike[str], create: bool = True) -> GlobalConfig:
    p = Path(path)
    if not p.exists():
        if create:
            write_json_atomic(p, DEFAULT_GLOBAL_CONFIG)
        return parse_global_config(DEFAULT_GLOBAL_CONFIG)
    return parse_global_config(read_json(p, default=None))


def save_global_config(path: str | os.PathLike[str], cfg: GlobalConfig) -> None:
    write_json_atomic(path, cfg.to_dict())


# --------------------------------------------------------------------------- #
# Workspace Crontab (<workspace>/crontab.json)
# --------------------------------------------------------------------------- #


@dataclass
class CronJob:
    name: str
    cron: str = ""
    reuse_conversation: bool = False
    instruction_md: str = ""
    enabled: bool = True
    model: str | None = None
    conversation_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    KNOWN = ("name", "cron", "reuse_conversation", "instruction_md", "enabled", "model", "conversation_id")

    @classmethod
    def from_raw(cls, raw: Any) -> "CronJob":
        if not isinstance(raw, dict):
            raise ValueError("each cronjob entry must be a JSON object")
        name = str(raw.get("name") or "").strip()
        if not name:
            raise ValueError("cronjob entry is missing required 'name'")
        return cls(
            name=name,
            cron=str(raw.get("cron") or "").strip(),
            reuse_conversation=_as_bool(raw.get("reuse_conversation"), False),
            instruction_md=str(raw.get("instruction_md") or "").strip(),
            enabled=_as_bool(raw.get("enabled"), True),
            model=_opt_str(raw.get("model")),
            conversation_id=_opt_str(raw.get("conversation_id")),
            extra={k: v for k, v in raw.items() if k not in cls.KNOWN},
        )

    def resolved_instruction_path(self, workspace_dir: str) -> str:
        if not self.instruction_md or not workspace_dir:
            return ""
        return expand_path(self.instruction_md, base=workspace_dir)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "cron": self.cron,
            "reuse_conversation": self.reuse_conversation,
            "instruction_md": self.instruction_md,
            "enabled": self.enabled,
        }
        if self.model is not None:
            out["model"] = self.model
        if self.conversation_id:
            out["conversation_id"] = self.conversation_id
        out.update(self.extra)
        return out


@dataclass
class WorkspaceCrontab:
    timezone: str | None = None
    jobs: list[CronJob] = field(default_factory=list)
    bare_list: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def to_json_data(self) -> Any:
        job_dicts = [j.to_dict() for j in self.jobs]
        if self.bare_list and not self.timezone and not self.extra:
            return job_dicts
        out = dict(self.extra)
        if self.timezone is not None:
            out["timezone"] = self.timezone
        out["jobs"] = job_dicts
        return out


def parse_workspace_crontab(raw: Any) -> tuple[WorkspaceCrontab, list[str]]:
    """Parse ``{"timezone"?, "jobs": [...]}`` or a bare ``[...]`` list of cronjobs."""
    errors: list[str] = []
    if raw is None:
        return WorkspaceCrontab(), errors

    bare_list = False
    tz: str | None = None
    extra: dict[str, Any] = {}

    if isinstance(raw, list):
        raw_jobs = raw
        bare_list = True
    elif isinstance(raw, dict):
        tz = _opt_str(raw.get("timezone"))
        if tz:
            try:
                resolve_zone(tz)
            except ValueError as exc:
                errors.append(str(exc))
        raw_jobs = raw.get("jobs")
        if raw_jobs is None:
            raw_jobs = []
        if not isinstance(raw_jobs, list):
            raise ValueError("'jobs' in workspace crontab.json must be a JSON array")
        extra = {k: v for k, v in raw.items() if k not in ("timezone", "jobs")}
    else:
        raise ValueError("workspace crontab.json must be a JSON object with 'jobs' or a JSON array")

    jobs: list[CronJob] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw_jobs):
        try:
            job = CronJob.from_raw(item)
        except ValueError as exc:
            errors.append(f"jobs[{idx}]: {exc}")
            continue
        if job.name in seen:
            errors.append(f"duplicate job name {job.name!r}")
            continue
        seen.add(job.name)
        jobs.append(job)

    return WorkspaceCrontab(timezone=tz, jobs=jobs, bare_list=bare_list, extra=extra), errors


def validate_job(job: CronJob, effective_tz: str | None = None) -> str | None:
    if not NAME_RE.match(job.name):
        return f"invalid job name {job.name!r} (use letters, digits, '.', '_', '-')"
    if not job.cron:
        return "missing 'cron'"
    try:
        parse_cron(job.cron, effective_tz)
    except ValueError as exc:
        return str(exc)
    if not job.instruction_md:
        return "missing 'instruction_md'"
    return None


# --------------------------------------------------------------------------- #
# Workspace .agents/ Read-Only Inspector (for UI visibility)
# --------------------------------------------------------------------------- #


def inspect_workspace_agents(workspace_dir: str) -> dict[str, Any]:
    """Summarize ``<workspace>/.agents`` customizations loaded natively by the App."""
    summary: dict[str, Any] = {
        "has_agents_dir": False,
        "rules": [],
        "skills": [],
        "plugins": [],
        "mcp_servers": [],
        "hooks": False,
        "agents": [],
    }
    if not workspace_dir or not os.path.isdir(workspace_dir):
        return summary

    root = Path(workspace_dir)
    for root_doc in ("AGENTS.md", "GEMINI.md"):
        if (root / root_doc).is_file():
            summary["rules"].append(root_doc)

    agents_dir = None
    for candidate in (".agents", ".agent", "_agents", "_agent"):
        d = root / candidate
        if d.is_dir():
            agents_dir = d
            break
    if agents_dir is None:
        return summary

    summary["has_agents_dir"] = True

    rules_dir = agents_dir / "rules"
    if rules_dir.is_dir():
        for f in sorted(rules_dir.glob("*.md")):
            summary["rules"].append(f"{agents_dir.name}/rules/{f.name}")

    skills_dir = agents_dir / "skills"
    if skills_dir.is_dir():
        for s in sorted(skills_dir.iterdir()):
            if s.is_dir() and (s / "SKILL.md").is_file():
                summary["skills"].append(s.name)

    subagents_dir = agents_dir / "agents"
    if subagents_dir.is_dir():
        for a in sorted(subagents_dir.glob("*.md")):
            summary["agents"].append(a.stem)

    plugins_dir = agents_dir / "plugins"
    if plugins_dir.is_dir():
        for p in sorted(plugins_dir.iterdir()):
            if p.is_dir() and (p / "plugin.json").is_file():
                try:
                    manifest = read_json(p / "plugin.json", default={}) or {}
                    if isinstance(manifest, dict) and manifest.get("disabled") is True:
                        continue
                    summary["plugins"].append(str(manifest.get("name") or p.name))
                except Exception:
                    summary["plugins"].append(p.name)

    mcp_file = agents_dir / "mcp_config.json"
    if mcp_file.is_file():
        try:
            mcp_data = read_json(mcp_file, default={}) or {}
            servers = mcp_data.get("mcpServers") if isinstance(mcp_data, dict) else {}
            if isinstance(servers, dict):
                summary["mcp_servers"] = sorted(str(k) for k in servers.keys())
        except Exception:
            pass

    if (agents_dir / "hooks.json").is_file():
        summary["hooks"] = True

    return summary


# --------------------------------------------------------------------------- #
# Out-of-Tree Runtime Stores ($ANTIGRAVITY_EXECUTABLE_DATA_DIR)
# --------------------------------------------------------------------------- #


class StateStore:
    """Persists active reused conversation IDs in ``state.json`` (mode 0600).

    Workspace ``crontab.json`` files are never mutated at runtime.
    """

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._conversations: dict[str, dict[str, Any]] = {}
        try:
            loaded = read_json(self.path, default=None)
            if isinstance(loaded, dict) and isinstance(loaded.get("conversations"), dict):
                self._conversations = dict(loaded["conversations"])
        except (OSError, json.JSONDecodeError):
            pass

    def _save(self) -> None:
        write_json_atomic(self.path, {"conversations": self._conversations}, mode=0o600)

    def get_conversation(self, workspace_name: str, job_name: str, workspace_uri: str = "") -> str | None:
        with self._lock:
            entry = self._conversations.get(job_key(workspace_name, job_name))
            if not isinstance(entry, dict):
                return None
            saved_uri = entry.get("workspace_uri") or ""
            if workspace_uri and saved_uri and saved_uri != workspace_uri:
                return None
            cid = str(entry.get("conversation_id") or "").strip()
            return cid or None

    def set_conversation(
        self,
        workspace_name: str,
        job_name: str,
        conversation_id: str,
        workspace_uri: str,
        project_id: str = "",
    ) -> None:
        key = job_key(workspace_name, job_name)
        now = iso(now_utc())
        with self._lock:
            prev = self._conversations.get(key)
            created_at = prev.get("created_at") if isinstance(prev, dict) and prev.get("created_at") else now
            self._conversations[key] = {
                "conversation_id": conversation_id,
                "workspace_uri": workspace_uri,
                "project_id": project_id,
                "created_at": created_at,
                "updated_at": now,
            }
            self._save()

    def clear_conversation(self, workspace_name: str, job_name: str) -> bool:
        return self.clear_key(job_key(workspace_name, job_name))

    def clear_key(self, key: str) -> bool:
        with self._lock:
            existed = self._conversations.pop(key, None) is not None
            if existed:
                self._save()
            return existed

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return json.loads(json.dumps(self._conversations))


RUN_FIELDS = (
    "run_id",
    "workspace",
    "job_name",
    "trigger",
    "started_at",
    "finished_at",
    "duration_ms",
    "status",
    "conversation_id",
    "project_id",
    "reused_conversation",
    "instruction_path",
    "message",
    "error",
)


class RunHistory:
    """Bounded append-only ``runs.jsonl`` plus active in-flight records."""

    def __init__(self, path: str | os.PathLike[str], max_records: int = 1000):
        self.path = Path(path)
        self.max_records = max_records
        self._lock = threading.Lock()
        self._records: list[dict[str, Any]] = []
        self._active: dict[str, dict[str, Any]] = {}
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(rec, dict):
                        self._records.append(rec)
        except FileNotFoundError:
            pass
        self._records = self._records[-self.max_records :]

    @staticmethod
    def new_record(**kwargs: Any) -> dict[str, Any]:
        rec: dict[str, Any] = {k: None for k in RUN_FIELDS}
        rec["run_id"] = uuid.uuid4().hex[:12]
        rec["reused_conversation"] = False
        rec.update(kwargs)
        return rec

    def start(self, rec: dict[str, Any]) -> None:
        with self._lock:
            self._active[rec["run_id"]] = dict(rec)

    def update_active(self, run_id: str, **fields: Any) -> None:
        with self._lock:
            if run_id in self._active:
                self._active[run_id].update(fields)

    def finish(self, rec: dict[str, Any]) -> None:
        with self._lock:
            self._active.pop(rec["run_id"], None)
            self._records.append(dict(rec))
            trimmed = len(self._records) > self.max_records
            if trimmed:
                self._records = self._records[-self.max_records :]
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if trimmed:
                with open(self.path, "w", encoding="utf-8") as fh:
                    for item in self._records:
                        fh.write(json.dumps(item, ensure_ascii=False) + "\n")
            else:
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def list(
        self,
        workspace: str | None = None,
        job_name: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self._lock:
            combined = list(self._records) + list(self._active.values())
        combined.sort(key=lambda r: r.get("started_at") or "", reverse=True)
        out: list[dict[str, Any]] = []
        for rec in combined:
            if workspace and rec.get("workspace") != workspace:
                continue
            if job_name and rec.get("job_name") != job_name:
                continue
            out.append(dict(rec))
            if len(out) >= max(1, limit):
                break
        return out

    def last_for(self, workspace: str, job_name: str) -> dict[str, Any] | None:
        items = self.list(workspace=workspace, job_name=job_name, limit=1)
        return items[0] if items else None
