"""Async multi-workspace crontab scheduler with mtime hot-reloading and skip-on-overlap."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .app_runner import AppBackendUnavailable, AppRunner, RunRequest, RunnerError
from .cron import CronSpec, host_timezone_name, parse_cron, resolve_zone
from .models import (
    CronJob,
    DEFAULT_CRONTAB_REL,
    Defaults,
    GlobalConfig,
    NAME_RE,
    RunHistory,
    StateStore,
    WorkspaceCrontab,
    WorkspaceSpec,
    data_dir as default_data_dir,
    expand_path,
    file_mtime,
    inspect_workspace_agents,
    iso,
    job_key,
    load_global_config,
    now_utc,
    parse_workspace_crontab,
    read_json,
    resolve_global_config_path,
    save_global_config,
    validate_job,
    write_json_atomic,
)

log = logging.getLogger("agy_crontabs")


class NotFoundError(KeyError):
    pass


class ValidationError(ValueError):
    pass


@dataclass
class LoadedJob:
    job: CronJob
    spec: CronSpec | None
    validation_error: str | None


@dataclass
class LoadedWorkspace:
    spec: WorkspaceSpec
    exists: bool
    crontab_exists: bool
    crontab: WorkspaceCrontab
    errors: list[str] = field(default_factory=list)
    jobs: dict[str, LoadedJob] = field(default_factory=dict)


class Scheduler:
    """Supervises global config.json + per-workspace crontab.json schedules."""

    def __init__(
        self,
        config_path: str | os.PathLike[str] | None = None,
        data_path: str | os.PathLike[str] | None = None,
        runner: AppRunner | None = None,
        tick_seconds: float = 1.0,
    ):
        if config_path is not None:
            self.config_path, self.config_source = Path(expand_path(config_path)), "explicit"
        else:
            self.config_path, self.config_source = resolve_global_config_path()
        self.data_dir = Path(expand_path(data_path)) if data_path is not None else default_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.state = StateStore(self.data_dir / "state.json")
        self.history = RunHistory(self.data_dir / "runs.jsonl")
        self.runner = runner or AppRunner()
        self.tick_seconds = tick_seconds

        self._lock = threading.RLock()
        self._mtimes: dict[str, float | None] = {}
        self._next_fire: dict[str, datetime] = {}
        self._cron_sig: dict[str, str] = {}
        self._running: set[str] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._stop_event: asyncio.Event | None = None

        self.config = GlobalConfig()
        self.workspaces: list[LoadedWorkspace] = []
        self.config_error: str | None = None
        self.reload(force=True)

    # ------------------------------------------------------------------ #
    # Hot reload & schedule calculation
    # ------------------------------------------------------------------ #

    def _watched_files(self) -> list[str]:
        files = [str(self.config_path)]
        for ws in self.config.workspaces:
            if ws.resolved_crontab_path:
                files.append(ws.resolved_crontab_path)
        return files

    def _current_mtimes(self) -> dict[str, float | None]:
        return {p: file_mtime(p) for p in self._watched_files()}

    def reload(self, force: bool = False) -> bool:
        with self._lock:
            if not force and self._current_mtimes() == self._mtimes:
                return False
            try:
                self.config = load_global_config(self.config_path, create=True)
                self.config_error = None
            except Exception as exc:
                self.config_error = f"{type(exc).__name__}: {exc}"
                log.error("Failed to parse global config %s: %s", self.config_path, exc)

            loaded: list[LoadedWorkspace] = []
            for spec in self.config.workspaces:
                loaded.append(self._load_workspace(spec))
            self.workspaces = loaded
            self._mtimes = self._current_mtimes()
            self._recompute_schedules()
            return True

    def _effective_tz(self, ws_crontab: WorkspaceCrontab) -> str | None:
        return ws_crontab.timezone or self.config.defaults.timezone

    def _load_workspace(self, spec: WorkspaceSpec) -> LoadedWorkspace:
        ws_dir = spec.resolved_dir
        cron_path = spec.resolved_crontab_path
        exists = bool(ws_dir) and os.path.isdir(ws_dir)
        crontab_exists = bool(cron_path) and os.path.isfile(cron_path)
        lw = LoadedWorkspace(
            spec=spec,
            exists=exists,
            crontab_exists=crontab_exists,
            crontab=WorkspaceCrontab(),
        )
        if not spec.name or not NAME_RE.match(spec.name):
            lw.errors.append(f"invalid workspace name {spec.name!r}")
        if not spec.uri:
            lw.errors.append("missing workspace 'uri'")
            return lw
        if not exists:
            lw.errors.append(f"workspace directory not found: {ws_dir}")
        if not crontab_exists:
            return lw

        try:
            raw = read_json(cron_path, default=None)
            crontab, parse_errs = parse_workspace_crontab(raw)
        except Exception as exc:
            lw.errors.append(f"invalid crontab JSON ({cron_path}): {exc}")
            return lw

        lw.crontab = crontab
        lw.errors.extend(parse_errs)
        eff_tz = self._effective_tz(crontab)

        for job in crontab.jobs:
            err = validate_job(job, eff_tz)
            cron_spec: CronSpec | None = None
            if err is None:
                try:
                    cron_spec = parse_cron(job.cron, eff_tz)
                except ValueError as exc:
                    err = str(exc)
            lw.jobs[job.name] = LoadedJob(job=job, spec=cron_spec, validation_error=err)
        return lw

    def _recompute_schedules(self) -> None:
        now = now_utc()
        active_keys: set[str] = set()
        for lw in self.workspaces:
            if not lw.spec.enabled or not lw.exists:
                continue
            for jname, lj in lw.jobs.items():
                if not lj.job.enabled or lj.spec is None or lj.validation_error:
                    continue
                key = job_key(lw.spec.name, jname)
                active_keys.add(key)
                sig = f"{lj.spec.expr}|{lj.spec.tz_name}"
                if key not in self._next_fire or self._cron_sig.get(key) != sig:
                    self._next_fire[key] = lj.spec.next_after(now)
                    self._cron_sig[key] = sig
        for stale in list(self._next_fire.keys()):
            if stale not in active_keys:
                self._next_fire.pop(stale, None)
                self._cron_sig.pop(stale, None)

    def find_workspace(self, workspace_name: str) -> LoadedWorkspace:
        with self._lock:
            for lw in self.workspaces:
                if lw.spec.name == workspace_name:
                    return lw
        raise NotFoundError(f"workspace {workspace_name!r} is not registered")

    def find_job(self, workspace_name: str, job_name: str) -> tuple[LoadedWorkspace, LoadedJob]:
        with self._lock:
            lw = self.find_workspace(workspace_name)
            lj = lw.jobs.get(job_name)
            if lj is None:
                raise NotFoundError(f"job {job_name!r} not found in workspace {workspace_name!r}")
            return lw, lj

    # ------------------------------------------------------------------ #
    # Execution & overlap handling
    # ------------------------------------------------------------------ #

    def is_running(self, workspace_name: str, job_name: str) -> bool:
        return job_key(workspace_name, job_name) in self._running

    def active_conversation_id(self, lw: LoadedWorkspace, job: CronJob) -> str | None:
        if not job.reuse_conversation:
            return None
        if job.conversation_id:
            return job.conversation_id
        return self.state.get_conversation(lw.spec.name, job.name, lw.spec.normalized_uri)

    def trigger(self, workspace_name: str, job_name: str, trigger: str = "manual") -> dict[str, Any]:
        """Dispatch a job asynchronously on the running event loop; skips if already in-flight."""
        lw, lj = self.find_job(workspace_name, job_name)
        key = job_key(workspace_name, job_name)
        ws_dir = lw.spec.resolved_dir
        inst_path = lj.job.resolved_instruction_path(ws_dir)

        rec = RunHistory.new_record(
            workspace=workspace_name,
            job_name=job_name,
            trigger=trigger,
            started_at=iso(now_utc()),
            status="running",
            instruction_path=inst_path,
        )

        if not lw.exists:
            rec.update(
                status="error",
                error=f"workspace directory does not exist: {ws_dir}",
                finished_at=rec["started_at"],
                duration_ms=0,
            )
            self.history.finish(rec)
            return rec

        if lj.validation_error:
            rec.update(
                status="error",
                error=f"invalid job configuration: {lj.validation_error}",
                finished_at=rec["started_at"],
                duration_ms=0,
            )
            self.history.finish(rec)
            return rec

        if key in self._running:
            rec.update(
                status="skipped",
                message="Skipped: previous execution of this job is still running",
                error="previous execution of this job is still running",
                finished_at=rec["started_at"],
                duration_ms=0,
            )
            self.history.finish(rec)
            log.info("Skipping %s (%s): previous execution still in flight", key, trigger)
            return rec

        self._running.add(key)
        self.history.start(rec)
        task = asyncio.create_task(self._execute_job(key, lw, lj.job, rec))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return rec

    async def _execute_job(
        self,
        key: str,
        lw: LoadedWorkspace,
        job: CronJob,
        rec: dict[str, Any],
    ) -> None:
        t0 = time.monotonic()
        ws_dir = lw.spec.resolved_dir
        ws_uri = lw.spec.normalized_uri
        inst_path = job.resolved_instruction_path(ws_dir)
        try:
            if not inst_path or not os.path.isfile(inst_path):
                raise FileNotFoundError(f"instruction_md file not found: {inst_path or job.instruction_md}")
            instruction_text = Path(inst_path).read_text(encoding="utf-8").strip()
            if not instruction_text:
                raise ValueError(f"instruction_md file is empty: {inst_path}")

            target_conv: str | None = None
            pinned = False
            if job.reuse_conversation:
                if job.conversation_id:
                    target_conv = job.conversation_id
                    pinned = True
                else:
                    target_conv = self.state.get_conversation(lw.spec.name, job.name, ws_uri)
            else:
                # Ensure switching reuse_conversation -> false drops any stale stored thread.
                self.state.clear_conversation(lw.spec.name, job.name)

            req = RunRequest(
                workspace=lw.spec.name,
                job_name=job.name,
                workspace_dir=ws_dir,
                instruction_text=instruction_text,
                instruction_path=inst_path,
                reuse=job.reuse_conversation,
                conversation_id=target_conv,
                pinned_conversation=pinned,
                project_id_override=lw.spec.project_id,
                model=job.model or self.config.defaults.model,
                title=f"[cron] {lw.spec.name}/{job.name}",
            )
            on_reset = (
                (lambda: self.state.clear_conversation(lw.spec.name, job.name))
                if (job.reuse_conversation and target_conv and not pinned)
                else None
            )
            outcome = await self.runner.run(req, on_reset=on_reset)

            if outcome.status == "success" and job.reuse_conversation and outcome.conversation_id and not pinned:
                self.state.set_conversation(
                    lw.spec.name,
                    job.name,
                    outcome.conversation_id,
                    workspace_uri=ws_uri,
                    project_id=outcome.project_id,
                )

            rec.update(
                status=outcome.status,
                conversation_id=outcome.conversation_id,
                project_id=outcome.project_id,
                reused_conversation=outcome.reused,
                message=outcome.message,
                error=outcome.message if outcome.status == "skipped" else None,
            )
        except (AppBackendUnavailable, RunnerError, OSError, ValueError) as exc:
            log.warning("Job %s failed: %s", key, exc)
            rec.update(status="error", error=str(exc))
        except Exception as exc:
            log.exception("Unexpected error in job %s", key)
            rec.update(status="error", error=f"{type(exc).__name__}: {exc}")
        finally:
            rec["duration_ms"] = int((time.monotonic() - t0) * 1000)
            rec["finished_at"] = iso(now_utc())
            self._running.discard(key)
            self.history.finish(rec)

    # ------------------------------------------------------------------ #
    # Scheduler background loop
    # ------------------------------------------------------------------ #

    def tick_once(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Evaluate mtimes and fire any jobs whose scheduled instant has arrived."""
        self.reload(force=False)
        current = now or now_utc()
        fired: list[tuple[str, str]] = []

        with self._lock:
            for lw in self.workspaces:
                if not lw.spec.enabled or not lw.exists:
                    continue
                for jname, lj in lw.jobs.items():
                    if not lj.job.enabled or lj.spec is None or lj.validation_error:
                        continue
                    key = job_key(lw.spec.name, jname)
                    due = self._next_fire.get(key)
                    if due is not None and current >= due:
                        self._next_fire[key] = lj.spec.next_after(current)
                        fired.append((lw.spec.name, jname))

        records: list[dict[str, Any]] = []
        for ws_name, jname in fired:
            try:
                records.append(self.trigger(ws_name, jname, trigger="cron"))
            except Exception as exc:
                log.error("Failed triggering %s/%s: %s", ws_name, jname, exc)
        return records

    async def reconcile_conversation_owners(self) -> list[dict[str, Any]]:
        """Inspect stored reused conversations and reset any not owned by this sidecar plugin."""
        if not self.runner.is_connected():
            return []
        resets: list[dict[str, Any]] = []
        stored = self.state.snapshot()
        expected = self.runner.sidecar_id
        for key, entry in stored.items():
            if key in self._running:
                continue
            cid = str((entry or {}).get("conversation_id") or "").strip() if isinstance(entry, dict) else ""
            if not cid:
                continue
            check = await self.runner.get_conversation_owner(cid)
            reason: str | None = None
            if check.status == "missing":
                reason = "missing"
            elif check.status == "ok" and not self.runner.is_owned_by_plugin(check.owner_sidecar_id):
                reason = f"owner mismatch ({check.owner_sidecar_id or 'none'} != {expected})"
            if reason is not None:
                if self.state.clear_key(key):
                    ws_name, _, jname = key.partition("::")
                    log.info(
                        "Reset stored conversation %s for %s (%s)",
                        cid,
                        key,
                        reason,
                    )
                    resets.append(
                        {
                            "key": key,
                            "workspace": ws_name,
                            "job_name": jname,
                            "conversation_id": cid,
                            "owner": check.owner_sidecar_id,
                            "expected_owner": expected,
                            "reason": reason,
                        }
                    )
        return resets

    async def run_forever(self) -> None:
        self._stop_event = asyncio.Event()
        log.info("Scheduler started (global config: %s, sidecar: %s)", self.config_path, self.runner.sidecar_id)
        if self.runner.is_connected():
            try:
                await self.reconcile_conversation_owners()
            except Exception:
                log.exception("Initial conversation ownership reconciliation failed")
        while not self._stop_event.is_set():
            try:
                self.tick_once()
            except Exception:
                log.exception("Scheduler tick error")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.tick_seconds)
            except asyncio.TimeoutError:
                pass

    async def shutdown(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # ------------------------------------------------------------------ #
    # Mutations & UI snapshot APIs
    # ------------------------------------------------------------------ #

    def update_defaults(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cfg = load_global_config(self.config_path, create=True)
            if "timezone" in patch:
                tz = (str(patch["timezone"]).strip() if patch["timezone"] else "") or None
                if tz:
                    resolve_zone(tz)
                cfg.defaults.timezone = tz
            if "model" in patch:
                cfg.defaults.model = (str(patch["model"]).strip() if patch["model"] else "") or None
            save_global_config(self.config_path, cfg)
            self.reload(force=True)
            return self.config.defaults.to_dict()

    def upsert_workspace(self, payload: dict[str, Any]) -> dict[str, Any]:
        spec = WorkspaceSpec.from_raw(payload)
        if not spec.name or not NAME_RE.match(spec.name):
            raise ValidationError(f"invalid workspace name {spec.name!r}")
        if not spec.uri:
            raise ValidationError("workspace 'uri' is required")

        with self._lock:
            cfg = load_global_config(self.config_path, create=True)
            replaced = False
            for idx, existing in enumerate(cfg.workspaces):
                if existing.name == spec.name:
                    cfg.workspaces[idx] = spec
                    replaced = True
                    break
            if not replaced:
                cfg.workspaces.append(spec)
            save_global_config(self.config_path, cfg)

            # Ensure <workspace>/crontab.json exists if workspace directory exists and user asked to initialize it.
            ws_dir = spec.resolved_dir
            cron_path = spec.resolved_crontab_path
            if payload.get("init_crontab", True) and ws_dir and os.path.isdir(ws_dir) and cron_path and not os.path.exists(cron_path):
                write_json_atomic(cron_path, {"jobs": []})

            self.reload(force=True)
            return spec.to_dict()

    def delete_workspace(self, workspace_name: str) -> None:
        with self._lock:
            cfg = load_global_config(self.config_path, create=True)
            before = len(cfg.workspaces)
            cfg.workspaces = [w for w in cfg.workspaces if w.name != workspace_name]
            if len(cfg.workspaces) == before:
                raise NotFoundError(f"workspace {workspace_name!r} is not registered")
            save_global_config(self.config_path, cfg)
            self.reload(force=True)

    def upsert_job(
        self,
        workspace_name: str,
        job_payload: dict[str, Any],
        instruction_content: str | None = None,
        previous_name: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            lw = self.find_workspace(workspace_name)
            ws_dir = lw.spec.resolved_dir
            if not ws_dir or not os.path.isdir(ws_dir):
                raise ValidationError(f"workspace directory not found: {ws_dir}")

            job = CronJob.from_raw(job_payload)
            eff_tz = self._effective_tz(lw.crontab)
            err = validate_job(job, eff_tz)
            if err:
                raise ValidationError(err)

            cron_path = lw.spec.resolved_crontab_path
            if os.path.isfile(cron_path):
                crontab, _ = parse_workspace_crontab(read_json(cron_path, default=None))
            else:
                crontab = WorkspaceCrontab()

            target_old = (previous_name or job.name).strip()
            if target_old != job.name and any(j.name == job.name for j in crontab.jobs):
                raise ValidationError(f"job {job.name!r} already exists in workspace {workspace_name!r}")

            updated = False
            for idx, existing in enumerate(crontab.jobs):
                if existing.name == target_old:
                    crontab.jobs[idx] = job
                    updated = True
                    break
            if not updated:
                crontab.jobs.append(job)

            if instruction_content is not None:
                inst_path = Path(job.resolved_instruction_path(ws_dir))
                inst_path.parent.mkdir(parents=True, exist_ok=True)
                content = instruction_content if instruction_content.endswith("\n") else instruction_content + "\n"
                inst_path.write_text(content, encoding="utf-8")

            write_json_atomic(cron_path, crontab.to_json_data())
            if target_old != job.name:
                self.state.clear_conversation(workspace_name, target_old)
            if not job.reuse_conversation:
                self.state.clear_conversation(workspace_name, job.name)

            self.reload(force=True)
            return job.to_dict()

    def delete_job(self, workspace_name: str, job_name: str) -> None:
        with self._lock:
            lw = self.find_workspace(workspace_name)
            cron_path = lw.spec.resolved_crontab_path
            if not os.path.isfile(cron_path):
                raise NotFoundError(f"crontab file not found: {cron_path}")
            crontab, _ = parse_workspace_crontab(read_json(cron_path, default=None))
            before = len(crontab.jobs)
            crontab.jobs = [j for j in crontab.jobs if j.name != job_name]
            if len(crontab.jobs) == before:
                raise NotFoundError(f"job {job_name!r} not found in workspace {workspace_name!r}")
            write_json_atomic(cron_path, crontab.to_json_data())
            self.state.clear_conversation(workspace_name, job_name)
            self.reload(force=True)

    def read_instruction(self, workspace_name: str, job_name: str) -> dict[str, Any]:
        lw, lj = self.find_job(workspace_name, job_name)
        path = lj.job.resolved_instruction_path(lw.spec.resolved_dir)
        exists = bool(path) and os.path.isfile(path)
        content = Path(path).read_text(encoding="utf-8") if exists else ""
        return {
            "workspace": workspace_name,
            "job_name": job_name,
            "instruction_md": lj.job.instruction_md,
            "resolved_path": path,
            "exists": exists,
            "content": content,
        }

    def reset_conversation(self, workspace_name: str, job_name: str) -> bool:
        self.find_job(workspace_name, job_name)
        return self.state.clear_conversation(workspace_name, job_name)

    def snapshot(self) -> dict[str, Any]:
        self.reload(force=False)
        with self._lock:
            workspaces_out: list[dict[str, Any]] = []
            for lw in self.workspaces:
                ws_dir = lw.spec.resolved_dir
                agents_info = inspect_workspace_agents(ws_dir) if lw.exists else None
                resolved_pid = self.runner.peek_project_id(ws_dir, lw.spec.project_id) if lw.exists else lw.spec.project_id
                jobs_out: list[dict[str, Any]] = []
                for jname, lj in lw.jobs.items():
                    key = job_key(lw.spec.name, jname)
                    inst_path = lj.job.resolved_instruction_path(ws_dir)
                    jobs_out.append(
                        {
                            **lj.job.to_dict(),
                            "timezone": lj.spec.tz_name if lj.spec else (self._effective_tz(lw.crontab) or host_timezone_name()),
                            "next_run": iso(self._next_fire.get(key)),
                            "is_running": key in self._running,
                            "active_conversation_id": self.active_conversation_id(lw, lj.job),
                            "pinned_conversation": bool(lj.job.conversation_id),
                            "instruction_resolved_path": inst_path,
                            "instruction_exists": bool(inst_path) and os.path.isfile(inst_path),
                            "validation_error": lj.validation_error,
                            "last_run": self.history.last_for(lw.spec.name, jname),
                        }
                    )
                workspaces_out.append(
                    {
                        "name": lw.spec.name,
                        "uri": lw.spec.uri,
                        "normalized_uri": lw.spec.normalized_uri,
                        "resolved_dir": ws_dir,
                        "crontab": lw.spec.crontab or DEFAULT_CRONTAB_REL,
                        "resolved_crontab_path": lw.spec.resolved_crontab_path,
                        "enabled": lw.spec.enabled,
                        "project_id": resolved_pid,
                        "exists": lw.exists,
                        "crontab_exists": lw.crontab_exists,
                        "timezone": lw.crontab.timezone,
                        "errors": list(lw.errors),
                        "agents": agents_info,
                        "jobs": jobs_out,
                    }
                )

            return {
                "plugin": "agy-crontabs",
                "sidecar_id": self.runner.sidecar_id,
                "app_ls_connected": self.runner.is_connected(),
                "host_timezone": host_timezone_name(),
                "config_path": str(self.config_path),
                "config_source": self.config_source,
                "config_error": self.config_error,
                "data_dir": str(self.data_dir),
                "defaults": self.config.defaults.to_dict(),
                "workspaces": workspaces_out,
                "recent_runs": self.history.list(limit=40),
            }
