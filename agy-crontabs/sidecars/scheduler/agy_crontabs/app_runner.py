"""Antigravity App execution backend: workspace projectId resolution, ConversationService, and agentapi."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .models import app_data_dir, expand_path, path_to_file_uri


class AppBackendUnavailable(RuntimeError):
    """Raised when the Antigravity App Language Server environment is unavailable."""


class RunnerError(RuntimeError):
    """Raised when launching or messaging an App conversation fails."""


@dataclass
class RunRequest:
    workspace: str
    job_name: str
    workspace_dir: str
    instruction_text: str
    instruction_path: str = ""
    reuse: bool = False
    conversation_id: str | None = None
    pinned_conversation: bool = False
    project_id_override: str | None = None
    model: str | None = None
    title: str = ""


@dataclass
class RunOutcome:
    status: str  # "success" | "skipped"
    conversation_id: str | None
    project_id: str
    reused: bool = False
    message: str = ""


class AppRunner:
    """Executes scheduled jobs inside the target workspace's Antigravity App project."""

    CONV_SERVICE = "product.v1.ConversationService"
    LS_SERVICE = "exa.language_server_pb.LanguageServerService"

    def __init__(
        self,
        ls_address: str | None = None,
        csrf_token: str | None = None,
        projects_dir: str | os.PathLike[str] | None = None,
        agentapi_cmd: list[str] | None = None,
        http_timeout: float = 30.0,
        agentapi_timeout: float = 120.0,
        poll_initial_delay: float = 0.8,
        poll_max_delay: float = 3.0,
        poll_timeout: float = 300.0,
    ):
        self._ls_address = ls_address
        self._csrf_token = csrf_token
        self._projects_dir = projects_dir
        self._agentapi_cmd = agentapi_cmd
        self.http_timeout = http_timeout
        self.agentapi_timeout = agentapi_timeout
        self.poll_initial_delay = poll_initial_delay
        self.poll_max_delay = poll_max_delay
        self.poll_timeout = poll_timeout

    @property
    def ls_address(self) -> str:
        addr = (self._ls_address or os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")).strip()
        return addr.rstrip("/")

    @property
    def csrf_token(self) -> str:
        return (self._csrf_token or os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")).strip()

    @property
    def projects_dir(self) -> Path:
        if self._projects_dir is not None:
            return Path(expand_path(self._projects_dir))
        override = os.environ.get("AGY_CRONTABS_PROJECTS_DIR", "").strip()
        if override:
            return Path(expand_path(override))
        gemini_dir = os.environ.get("ANTIGRAVITY_GEMINI_DIR", "").strip() or "~/.gemini"
        config_rel = os.environ.get("ANTIGRAVITY_CONFIG_REL_DIR", "").strip() or "config"
        return Path(expand_path(gemini_dir)) / config_rel / "projects"

    def is_connected(self) -> bool:
        return bool(self.ls_address and self.csrf_token)

    def resolve_agentapi_cmd(self) -> list[str]:
        if self._agentapi_cmd:
            return list(self._agentapi_cmd)
        override = os.environ.get("AGY_CRONTABS_AGENTAPI", "").strip()
        if override:
            return [expand_path(override)]
        exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip()
        if exe:
            return [exe] if os.path.basename(exe).startswith("agentapi") else [exe, "agentapi"]
        found = shutil.which("agentapi")
        if found:
            return [found]
        bundled = app_data_dir() / "bin" / "agentapi"
        if bundled.is_file():
            return [str(bundled)]
        raise RunnerError("agentapi executable not found (expected ANTIGRAVITY_AGENTAPI_EXE or agentapi on PATH)")

    # ------------------------------------------------------------------ #
    # Transport helpers
    # ------------------------------------------------------------------ #

    def _post_sync(self, url: str, body: dict[str, Any], headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
        payload_bytes = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=payload_bytes, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.http_timeout) as resp:  # noqa: S310 (loopback LS)
                raw = resp.read().decode("utf-8") or "{}"
                return resp.status, json.loads(raw)
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read().decode("utf-8", "replace")
            finally:
                exc.close()
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"message": raw}
            return exc.code, parsed if isinstance(parsed, dict) else {"message": raw}

    async def rpc(self, service: str, method: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if not self.is_connected():
            raise AppBackendUnavailable(
                "Antigravity App Language Server not connected (missing ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN)"
            )
        addr = self.ls_address
        base = addr if addr.startswith(("http://", "https://")) else f"http://{addr}"
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": self.csrf_token,
            "x-codeium-csrf-token": self.csrf_token,
        }
        return await asyncio.to_thread(self._post_sync, f"{base}/{service}/{method}", body, headers)

    async def exec_agentapi(self, args: list[str], project_id: str | None = None) -> tuple[int, str, str]:
        cmd = self.resolve_agentapi_cmd() + args
        env = dict(os.environ)
        if project_id:
            env["ANTIGRAVITY_PROJECT_ID"] = project_id
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
            env=env,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=self.agentapi_timeout)
        except asyncio.TimeoutError as exc:
            proc.kill()
            raise RunnerError(f"agentapi {args[0] if args else ''} timed out after {self.agentapi_timeout}s") from exc
        return proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    # ------------------------------------------------------------------ #
    # Workspace -> App projectId resolution
    # ------------------------------------------------------------------ #

    @staticmethod
    def _project_folders(project: dict[str, Any]) -> list[str]:
        resources = ((project.get("projectResources") or {}).get("resources")) or []
        folders: list[str] = []
        for item in resources:
            if isinstance(item, dict) and item.get("folderUri"):
                folders.append(expand_path(str(item["folderUri"])))
        return folders

    def _read_local_projects(self) -> list[dict[str, Any]]:
        d = self.projects_dir
        if not d.is_dir():
            return []
        projects: list[dict[str, Any]] = []
        for f in sorted(d.glob("*.json")):
            try:
                raw = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(raw, dict):
                raw.setdefault("id", f.stem)
                projects.append(raw)
        return projects

    @staticmethod
    def _match_workspace_project(projects: list[dict[str, Any]], workspace_dir: str) -> str | None:
        if not workspace_dir:
            return None
        target = os.path.realpath(expand_path(workspace_dir))
        ancestor_match: tuple[int, str] | None = None
        for proj in projects:
            # Skip sidecar-internal synthetic project manifests so we bind to the real workspace project.
            if not isinstance(proj, dict) or proj.get("sidecar") or not proj.get("id"):
                continue
            pid = str(proj["id"])
            for folder in AppRunner._project_folders(proj):
                real = os.path.realpath(folder)
                if real == target:
                    return pid
                if target.startswith(real.rstrip(os.sep) + os.sep):
                    if ancestor_match is None or len(real) > ancestor_match[0]:
                        ancestor_match = (len(real), pid)
        return ancestor_match[1] if ancestor_match else None

    def peek_project_id(self, workspace_dir: str, explicit_project_id: str | None = None) -> str | None:
        """Non-mutating lookup of a workspace's App projectId for status views."""
        if explicit_project_id:
            return explicit_project_id
        return self._match_workspace_project(self._read_local_projects(), workspace_dir)

    async def resolve_project_id(self, workspace_dir: str, explicit_project_id: str | None = None) -> str:
        """Resolve or create the Antigravity App projectId for ``workspace_dir``."""
        found = self.peek_project_id(workspace_dir, explicit_project_id)
        if found:
            return found

        ws = expand_path(workspace_dir)
        body = {
            "project": {
                "name": os.path.basename(ws) or ws,
                "projectResources": {
                    "resources": [{"folderUri": path_to_file_uri(ws)}],
                },
            }
        }
        status, payload = await self.rpc(self.LS_SERVICE, "CreateProject", body)
        if status == 200 and isinstance(payload, dict):
            proj = payload.get("project") if isinstance(payload.get("project"), dict) else payload
            pid = proj.get("id") or payload.get("projectId")
            if pid:
                return str(pid)

        raise RunnerError(
            f"Could not resolve Antigravity App projectId for workspace {workspace_dir!r}. "
            "Open the workspace folder once in the Antigravity App or set 'project_id' in config.json."
        )

    # ------------------------------------------------------------------ #
    # Conversation lifecycle
    # ------------------------------------------------------------------ #

    @staticmethod
    def _deep_get(obj: Any, key: str) -> Any:
        if isinstance(obj, dict):
            if key in obj:
                return obj[key]
            for val in obj.values():
                hit = AppRunner._deep_get(val, key)
                if hit is not None:
                    return hit
        elif isinstance(obj, list):
            for val in obj:
                hit = AppRunner._deep_get(val, key)
                if hit is not None:
                    return hit
        return None

    async def conversation_state(self, conversation_id: str) -> str:
        """Return ``'running'`` | ``'idle'`` | ``'missing'`` | ``'unknown'``."""
        try:
            status, payload = await self.rpc(
                self.CONV_SERVICE,
                "GetConversation",
                {"conversationId": conversation_id},
            )
        except AppBackendUnavailable:
            raise
        except Exception:
            status, payload = 0, {}

        code = str(payload.get("code") or "").lower() if isinstance(payload, dict) else ""
        if status == 404 or code == "not_found":
            return "missing"
        if status == 200:
            run_state = str(self._deep_get(payload, "runState") or "")
            if run_state in ("RUN_STATE_RUNNING", "RUN_STATE_CANCELLING"):
                return "running"
            return "idle"

        # Fallback to agentapi get-conversation-metadata
        try:
            rc, out, err = await self.exec_agentapi(["get-conversation-metadata", conversation_id])
        except Exception:
            return "unknown"
        combined = out + err
        if rc != 0:
            return "missing" if ("not found" in combined.lower() or "not_found" in combined.lower()) else "unknown"
        if "RUN_STATE_RUNNING" in combined or "RUN_STATE_CANCELLING" in combined:
            return "running"
        return "idle"

    async def create_conversation(self, project_id: str, req: RunRequest) -> str:
        title = req.title or f"[cron] {req.workspace}/{req.job_name}"
        body: dict[str, Any] = {
            "projectId": project_id,
            "title": title,
            "tags": ["agy-crontabs", req.workspace, req.job_name],
            "prompt": [{"text": req.instruction_text}],
        }
        if req.model:
            body["model"] = req.model

        status, payload = await self.rpc(self.CONV_SERVICE, "CreateConversation", body)
        if status == 200 and isinstance(payload, dict):
            conv = payload.get("conversation") if isinstance(payload.get("conversation"), dict) else {}
            conv_id = conv.get("id") or payload.get("conversationId") or self._deep_get(payload, "conversationId")
            if conv_id:
                return str(conv_id)

        # Fallback: agentapi new-conversation with ANTIGRAVITY_PROJECT_ID set
        args = ["new-conversation", f"--title={title}"]
        if req.model:
            args.append(f"--model={req.model}")
        args.append(req.instruction_text)
        rc, out, err = await self.exec_agentapi(args, project_id=project_id)
        if rc != 0:
            msg = payload.get("message") if isinstance(payload, dict) and payload.get("message") else (err or out).strip()
            raise RunnerError(f"Failed to start conversation (HTTP {status} / exit {rc}): {str(msg)[:400]}")
        try:
            parsed = json.loads(out) if out.strip() else {}
            conv_id = self._deep_get(parsed, "conversationId") or self._deep_get(parsed, "conversation_id") or parsed.get("id")
        except ValueError:
            conv_id = None
        if not conv_id:
            raise RunnerError(f"Conversation started but no conversationId was returned: {out[:300]}")
        return str(conv_id)

    async def send_message(self, project_id: str, conversation_id: str, req: RunRequest) -> None:
        title = req.title or f"[cron] {req.workspace}/{req.job_name}"
        # Keep argument order identical to sidecar_sdk's sendMessage helper.
        args = ["send-message", "--title", title, conversation_id, req.instruction_text]
        rc, out, err = await self.exec_agentapi(args, project_id=project_id)
        if rc != 0:
            raise RunnerError(f"agentapi send-message failed (exit {rc}): {(err or out).strip()[:500]}")

    async def _wait_until_turn_settles(self, conversation_id: str) -> bool:
        """Poll conversation runState until idle or ``poll_timeout`` expires.

        Returns True if observed idle, False if still running when poll window ended.
        """
        if self.poll_timeout <= 0:
            return True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.poll_timeout
        delay = max(0.01, self.poll_initial_delay)
        while True:
            now = loop.time()
            if now >= deadline:
                return False
            await asyncio.sleep(min(delay, deadline - now))
            try:
                state = await self.conversation_state(conversation_id)
            except Exception:
                return True
            if state != "running":
                return True
            delay = min(self.poll_max_delay, delay * 1.5)

    async def run(self, req: RunRequest) -> RunOutcome:
        if not self.is_connected():
            raise AppBackendUnavailable(
                "App backend requires running inside Antigravity App (ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN)"
            )

        project_id = await self.resolve_project_id(req.workspace_dir, req.project_id_override)

        if req.reuse and req.conversation_id:
            state = await self.conversation_state(req.conversation_id)
            if state == "running":
                return RunOutcome(
                    status="skipped",
                    conversation_id=req.conversation_id,
                    project_id=project_id,
                    reused=True,
                    message=f"Skipped: conversation {req.conversation_id} is still running its previous turn",
                )
            if state == "missing":
                if req.pinned_conversation:
                    raise RunnerError(f"Pinned conversation {req.conversation_id!r} no longer exists")
                # Stored state.json conversation was deleted by user; self-heal by creating a fresh thread.
            else:
                await self.send_message(project_id, req.conversation_id, req)
                settled = await self._wait_until_turn_settles(req.conversation_id)
                suffix = "" if settled else " (turn still running after poll window)"
                return RunOutcome(
                    status="success",
                    conversation_id=req.conversation_id,
                    project_id=project_id,
                    reused=True,
                    message=f"Sent scheduled turn to conversation {req.conversation_id}{suffix}",
                )

        conv_id = await self.create_conversation(project_id, req)
        settled = await self._wait_until_turn_settles(conv_id)
        suffix = "" if settled else " (turn still running after poll window)"
        return RunOutcome(
            status="success",
            conversation_id=conv_id,
            project_id=project_id,
            reused=False,
            message=f"Started conversation {conv_id} in workspace project {project_id}{suffix}",
        )
