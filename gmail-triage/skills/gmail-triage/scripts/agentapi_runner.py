"""Antigravity App worker execution via ConversationService + agentapi.

Binds every triage executor conversation to the real workspace projectId so
workers inherit full workspace context (rules, skills, plugins, and MCP servers)
while keeping the polling/matching subagent completely isolated.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from config import TriageRule, app_data_dir, expand_path
from matcher import EmailMessage

CONV_SERVICE = "product.v1.ConversationService"
LS_SERVICE = "exa.language_server_pb.LanguageServerService"
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


@dataclass
class WorkerResult:
    status: str  # "success" | "failed" | "timeout"
    summary: str
    actions: list[str] = field(default_factory=list)
    follow_up_needed: bool = False
    conversation_id: str | None = None
    error: str = ""


def _path_to_file_uri(path: str) -> str:
    abs_path = os.path.abspath(expand_path(path))
    return "file://" + urllib.parse.quote(abs_path)


def build_worker_prompt(
    *,
    msg: EmailMessage,
    rule: TriageRule,
    instruction_text: str,
    workspace_dir: Path,
    result_file: Path,
    account: str | None = None,
) -> str:
    """Build a self-contained prompt for the workspace-aware triage executor."""
    if msg.attachments:
        att_lines = "\n".join(
            f"  - `{a.filename}` (mime: `{a.mime_type}`, size: {a.size} bytes, attachmentId: `{a.attachment_id}`)"
            for a in msg.attachments
        )
    else:
        att_lines = "  - (none)"

    body_preview = msg.body_text.strip()
    if len(body_preview) > 12000:
        body_preview = body_preview[:12000] + "\n...[truncated; use `gmail readonly get` if needed]..."

    account_hint = (
        f"\n- **Gmail Account**: Prefix `gmail` CLI commands with `AGY_ACCOUNT={account}`."
        if account
        else ""
    )

    return f"""# Gmail Triage Execution — Rule `{rule.id}` ({rule.name})

You are a workspace-aware email triage executor operating in `{workspace_dir}`.
You have full access to this workspace's rules, skills, plugins, and files.

## Matched Email Metadata
- **Message ID**: `{msg.id}`
- **Thread ID**: `{msg.thread_id}`
- **From**: {msg.from_header}
- **To**: {msg.to_header}
- **CC**: {msg.cc_header or "(none)"}
- **Date**: {msg.received_iso}
- **Subject**: {msg.subject}
- **Labels**: {", ".join(msg.label_names) or "(none)"}{account_hint}
- **Attachments (metadata only — NOT downloaded automatically)**:
{att_lines}

## Email Body
```text
{body_preview}
```

## Triage Rule Instructions (`{rule.id}`)

{instruction_text}

## Execution Rules & Output Contract

1. **Run fully unattended**: Never call `ask_question` or wait for user confirmation.
2. **Attachments**: Attachments have **not** been downloaded for you. Decide based on the rule instructions above whether to download them (for example via `gmail readonly download-attachment {msg.id} <ATTACHMENT_ID> <DEST>` or a relevant workspace skill).
3. **Labeling is handled automatically**: Do **not** manually add the `agy-triaged` label; the triage engine applies it automatically when you report `status: "success"`.
4. **Write your structured JSON result** to `{result_file}` before finishing:
   ```json
   {{
     "status": "success",
     "summary": "Concise 1-3 sentence summary of what you did or extracted.",
     "actions": ["Action 1", "Action 2"],
     "follow_up_needed": false
   }}
   ```
   Use `"status": "failed"` and explain the reason in `"summary"` if the triage instruction could not be completed.
"""


class AgentApiRunner:
    """Dispatches workspace-bound worker conversations and polls until completion."""

    def __init__(
        self,
        *,
        ls_address: str | None = None,
        csrf_token: str | None = None,
        project_id: str | None = None,
        http_timeout: float = 30.0,
        poll_initial_delay: float = 1.0,
        poll_max_delay: float = 4.0,
    ):
        self._ls_address = ls_address
        self._csrf_token = csrf_token
        self._project_id = project_id
        self.http_timeout = http_timeout
        self.poll_initial_delay = poll_initial_delay
        self.poll_max_delay = poll_max_delay

    @property
    def ls_address(self) -> str:
        addr = (self._ls_address or os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")).strip()
        return addr.rstrip("/")

    @property
    def csrf_token(self) -> str:
        return (self._csrf_token or os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")).strip()

    @property
    def projects_dir(self) -> Path:
        gemini_dir = os.environ.get("ANTIGRAVITY_GEMINI_DIR", "").strip() or "~/.gemini"
        config_rel = os.environ.get("ANTIGRAVITY_CONFIG_REL_DIR", "").strip() or "config"
        return Path(expand_path(gemini_dir)) / config_rel / "projects"

    def resolve_agentapi_cmd(self) -> list[str]:
        exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip()
        if exe:
            return [exe] if os.path.basename(exe).startswith("agentapi") else [exe, "agentapi"]
        found = shutil.which("agentapi")
        if found:
            return [found]
        bundled = app_data_dir() / "bin" / "agentapi"
        if bundled.is_file():
            return [str(bundled)]
        raise RuntimeError("`agentapi` executable not found on PATH or in Antigravity bin dir")

    def _post_sync(
        self, url: str, body: dict[str, Any], headers: dict[str, str]
    ) -> tuple[int, dict[str, Any]]:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.http_timeout) as resp:  # noqa: S310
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
        if not (self.ls_address and self.csrf_token):
            raise RuntimeError(
                "Antigravity Language Server environment unavailable (missing ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN)"
            )
        base = (
            self.ls_address
            if self.ls_address.startswith(("http://", "https://"))
            else f"http://{self.ls_address}"
        )
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": self.csrf_token,
            "x-codeium-csrf-token": self.csrf_token,
        }
        return await asyncio.to_thread(self._post_sync, f"{base}/{service}/{method}", body, headers)

    async def exec_agentapi(
        self, args: list[str], *, project_id: str | None = None, timeout: float = 120.0
    ) -> tuple[int, str, str]:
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
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            proc.kill()
            raise RuntimeError(f"agentapi timed out after {timeout}s") from exc
        return proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    def _match_local_project(self, workspace_dir: Path) -> str | None:
        if not self.projects_dir.is_dir():
            return None
        target = os.path.realpath(str(workspace_dir))
        ancestor_match: tuple[int, str] | None = None
        for f in sorted(self.projects_dir.glob("*.json")):
            try:
                proj = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(proj, dict) or proj.get("sidecar"):
                continue
            pid = str(proj.get("id") or f.stem)
            resources = ((proj.get("projectResources") or {}).get("resources")) or []
            for item in resources:
                if not isinstance(item, dict) or not item.get("folderUri"):
                    continue
                real = os.path.realpath(expand_path(str(item["folderUri"])))
                if real == target:
                    return pid
                if target.startswith(real.rstrip(os.sep) + os.sep):
                    if ancestor_match is None or len(real) > ancestor_match[0]:
                        ancestor_match = (len(real), pid)
        return ancestor_match[1] if ancestor_match else None

    async def resolve_project_id(self, workspace_dir: Path) -> str:
        if self._project_id:
            return self._project_id
        env_pid = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
        if env_pid:
            return env_pid
        matched = self._match_local_project(workspace_dir)
        if matched:
            return matched

        body = {
            "project": {
                "name": workspace_dir.name or str(workspace_dir),
                "projectResources": {
                    "resources": [{"folderUri": _path_to_file_uri(str(workspace_dir))}],
                },
            }
        }
        status, payload = await self.rpc(LS_SERVICE, "CreateProject", body)
        if status == 200 and isinstance(payload, dict):
            proj = payload.get("project") if isinstance(payload.get("project"), dict) else payload
            pid = proj.get("id") or payload.get("projectId")
            if pid:
                return str(pid)
        raise RuntimeError(f"Could not resolve Antigravity projectId for workspace {workspace_dir}")

    @staticmethod
    def _deep_get(obj: Any, key: str) -> Any:
        if isinstance(obj, dict):
            if key in obj:
                return obj[key]
            for v in obj.values():
                hit = AgentApiRunner._deep_get(v, key)
                if hit is not None:
                    return hit
        elif isinstance(obj, list):
            for v in obj:
                hit = AgentApiRunner._deep_get(v, key)
                if hit is not None:
                    return hit
        return None

    async def launch_conversation(
        self,
        *,
        project_id: str,
        title: str,
        prompt: str,
        tags: list[str],
        model: str | None = None,
    ) -> str:
        """Start a workspace-bound conversation via ConversationService or agentapi CLI.

        Never falls through to `agentapi new-conversation` after an HTTP 200
        `CreateConversation` response so a parse mismatch can never launch a
        duplicate worker conversation.
        """
        if self.ls_address and self.csrf_token:
            body: dict[str, Any] = {
                "projectId": project_id,
                "title": title,
                "tags": tags,
                "prompt": [{"text": prompt}],
            }
            if model:
                body["model"] = model
            status, payload = await self.rpc(CONV_SERVICE, "CreateConversation", body)
            if status == 200 and isinstance(payload, dict):
                conv = payload.get("conversation")
                conv_dict = conv if isinstance(conv, dict) else {}
                cid = (
                    conv_dict.get("id")
                    or conv_dict.get("conversationId")
                    or payload.get("conversationId")
                    or payload.get("id")
                    or self._deep_get(payload, "conversationId")
                    or self._deep_get(payload, "id")
                )
                if cid:
                    return str(cid)
                raise RuntimeError(
                    "CreateConversation returned HTTP 200 but conversation ID could not be parsed "
                    f"(refusing to launch duplicate fallback): {json.dumps(payload)[:300]}"
                )
            # Only fall back to agentapi CLI when CreateConversation did NOT succeed.

        # Fallback to agentapi CLI
        args = ["new-conversation", f"--title={title}"]
        if model:
            args.append(f"--model={model}")
        args.append(prompt)
        rc, out, err = await self.exec_agentapi(args, project_id=project_id)
        if rc != 0:
            raise RuntimeError(f"agentapi new-conversation failed (rc={rc}): {(err or out).strip()}")
        m = _UUID_RE.search(out + "\n" + err)
        if not m:
            raise RuntimeError(
                f"Could not extract conversation UUID from agentapi output: {(out + err).strip()[:300]}"
            )
        return m.group(0)

    async def conversation_state(self, conversation_id: str) -> str:
        if self.ls_address and self.csrf_token:
            try:
                status, payload = await self.rpc(
                    CONV_SERVICE, "GetConversation", {"conversationId": conversation_id}
                )
                if status == 200 and isinstance(payload, dict):
                    run_state = str(self._deep_get(payload, "runState") or "")
                    if run_state in ("RUN_STATE_RUNNING", "RUN_STATE_CANCELLING"):
                        return "running"
                    return "idle"
            except Exception:
                pass

        rc, out, err = await self.exec_agentapi(["get-conversation-metadata", conversation_id])
        combined = out + err
        if rc != 0:
            return "unknown"
        if "RUN_STATE_RUNNING" in combined or "RUN_STATE_CANCELLING" in combined:
            return "running"
        return "idle"

    async def wait_for_idle(self, conversation_id: str, timeout_seconds: int) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        delay = self.poll_initial_delay
        # Brief initial pause so ConversationService transitions into RUNNING
        await asyncio.sleep(min(1.5, delay))
        while asyncio.get_running_loop().time() < deadline:
            state = await self.conversation_state(conversation_id)
            if state == "idle":
                return True
            await asyncio.sleep(delay)
            delay = min(self.poll_max_delay, delay * 1.4)
        return False

    @staticmethod
    def _read_transcript_fallback(conversation_id: str) -> str | None:
        transcript = (
            app_data_dir()
            / "brain"
            / conversation_id
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )
        if not transcript.is_file():
            return None
        last_text: str | None = None
        try:
            for line in transcript.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                role = str(entry.get("role") or entry.get("author") or "").lower()
                text = entry.get("text") or entry.get("content")
                if isinstance(text, str) and text.strip() and role in ("assistant", "model", ""):
                    last_text = text.strip()
        except OSError:
            return None
        return last_text

    async def execute_rule(
        self,
        *,
        msg: EmailMessage,
        rule: TriageRule,
        instruction_text: str,
        workspace_dir: Path,
        result_file: Path,
        model: str | None,
        timeout_seconds: int,
        account: str | None = None,
    ) -> WorkerResult:
        result_file.parent.mkdir(parents=True, exist_ok=True)
        if result_file.exists():
            try:
                result_file.unlink()
            except OSError:
                pass

        prompt = build_worker_prompt(
            msg=msg,
            rule=rule,
            instruction_text=instruction_text,
            workspace_dir=workspace_dir,
            result_file=result_file,
            account=account,
        )
        short_subj = (msg.subject or "(no subject)").strip()[:60]
        title = f"[triage] {rule.id}: {short_subj}"

        try:
            project_id = await self.resolve_project_id(workspace_dir)
            conv_id = await self.launch_conversation(
                project_id=project_id,
                title=title,
                prompt=prompt,
                tags=["gmail-triage", rule.id],
                model=model,
            )
        except Exception as exc:
            return WorkerResult(
                status="failed",
                summary=f"Failed to launch triage worker: {exc}",
                error=str(exc),
            )

        finished = await self.wait_for_idle(conv_id, timeout_seconds)
        if not finished:
            return WorkerResult(
                status="timeout",
                summary=f"Triage worker timed out after {timeout_seconds}s.",
                conversation_id=conv_id,
                error=f"timeout after {timeout_seconds}s",
            )

        # Preferred path: structured JSON written by the worker
        if result_file.is_file():
            try:
                raw = json.loads(result_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    st = str(raw.get("status") or "success").strip().lower()
                    if st not in ("success", "failed"):
                        st = "success"
                    actions = [
                        str(a) for a in (raw.get("actions") or []) if str(a).strip()
                    ]
                    return WorkerResult(
                        status=st,
                        summary=str(raw.get("summary") or "Completed.").strip(),
                        actions=actions,
                        follow_up_needed=bool(raw.get("follow_up_needed", False)),
                        conversation_id=conv_id,
                    )
            except Exception as exc:
                return WorkerResult(
                    status="failed",
                    summary=f"Worker wrote malformed result JSON: {exc}",
                    conversation_id=conv_id,
                    error=str(exc),
                )

        # Fallback: extract last assistant message from transcript.jsonl
        fallback_text = self._read_transcript_fallback(conv_id)
        if fallback_text:
            snippet = fallback_text[:600]
            return WorkerResult(
                status="success",
                summary=snippet,
                conversation_id=conv_id,
            )

        return WorkerResult(
            status="failed",
            summary="Worker finished without writing a result file or readable transcript output.",
            conversation_id=conv_id,
            error="missing worker result",
        )
