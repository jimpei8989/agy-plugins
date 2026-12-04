"""Unit and mock Language Server integration tests for agy-crontabs."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

# Make package importable directly from sidecars/scheduler/
SCHEDULER_ROOT = Path(__file__).resolve().parent.parent
if str(SCHEDULER_ROOT) not in sys.path:
    sys.path.insert(0, str(SCHEDULER_ROOT))

from agy_crontabs.app_runner import AppRunner
from agy_crontabs.cron import parse_cron
from agy_crontabs.models import inspect_workspace_agents, parse_workspace_crontab, read_json, write_json_atomic
from agy_crontabs.scheduler import Scheduler
from agy_crontabs.server import SidecarHttpServer


class CronParserTests(unittest.TestCase):
    def test_cron_tz_weekday_next_after(self) -> None:
        spec = parse_cron("CRON_TZ=Asia/Taipei 30 9 * * 1-5")
        self.assertEqual(spec.tz_name, "Asia/Taipei")
        # Friday 2026-11-27 09:30 Asia/Taipei -> next weekday match is Monday 2026-11-30 09:30
        fri = datetime(2026, 11, 27, 9, 30, tzinfo=ZoneInfo("Asia/Taipei"))
        nxt = spec.next_after(fri)
        self.assertEqual(nxt, datetime(2026, 11, 30, 9, 30, tzinfo=ZoneInfo("Asia/Taipei")))

    def test_sunday_zero_and_seven_and_macros(self) -> None:
        s0 = parse_cron("0 8 * * 0", default_tz="UTC")
        s7 = parse_cron("0 8 * * 7", default_tz="UTC")
        s_sun = parse_cron("0 8 * * sun", default_tz="UTC")
        self.assertEqual(s0.dows, frozenset({0}))
        self.assertEqual(s7.dows, frozenset({0}))
        self.assertEqual(s_sun.dows, frozenset({0}))

        hourly = parse_cron("@hourly", default_tz="UTC")
        base = datetime(2026, 11, 26, 12, 19, 45, tzinfo=timezone.utc)
        self.assertEqual(hourly.next_after(base), datetime(2026, 11, 26, 13, 0, tzinfo=timezone.utc))

    def test_dst_spring_forward_skips_nonexistent_hour(self) -> None:
        # In America/New_York on 2026-03-08, 02:00 jumps to 03:00 (02:30 does not exist).
        spec = parse_cron("CRON_TZ=America/New_York 30 2 * * *")
        before_gap = datetime(2026, 3, 8, 1, 59, tzinfo=ZoneInfo("America/New_York"))
        nxt = spec.next_after(before_gap)
        self.assertEqual(nxt, datetime(2026, 3, 9, 2, 30, tzinfo=ZoneInfo("America/New_York")))

    def test_invalid_cron_rejected(self) -> None:
        for bad in ("", "* * *", "60 * * * *", "* 25 * * *", "CRON_TZ=Mars/Olympus 0 9 * * *"):
            with self.assertRaises(ValueError, msg=bad):
                parse_cron(bad, default_tz="UTC")


class FakeLanguageServer:
    """Thread-backed loopback HTTP server mocking Antigravity Language Server RPCs."""

    def __init__(self, csrf_token: str = "test-csrf"):
        self.csrf_token = csrf_token
        self.created_conversations: list[dict] = []
        self.updated_conversations: list[dict] = []
        self.created_projects: list[dict] = []
        self.conversations: dict[str, dict] = {}
        self.source_metadata: dict[str, dict | None] = {}
        self._counter = 0
        self._lock = threading.Lock()

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                if self.headers.get("x-antigravity-csrf-token") != outer.csrf_token:
                    self._reply(403, {"message": "bad csrf"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")

                with outer._lock:
                    if self.path.endswith("/CreateProject"):
                        outer._counter += 1
                        pid = f"created-proj-{outer._counter}"
                        outer.created_projects.append(body)
                        self._reply(200, {"project": {"id": pid}})
                        return

                    if self.path.endswith("/CreateConversation"):
                        outer._counter += 1
                        cid = f"conv-uuid-{outer._counter:04d}"
                        outer.created_conversations.append(body)
                        outer.conversations[cid] = {
                            "id": cid,
                            "metadata": {"projectId": body.get("projectId")},
                            "annotations": {"title": body.get("title", "")},
                            "state": {"runState": "RUN_STATE_IDLE"},
                        }
                        outer.source_metadata[cid] = None
                        self._reply(200, {"conversation": outer.conversations[cid]})
                        return

                    if self.path.endswith("/UpdateConversation"):
                        cid = body.get("conversationId", "")
                        conv = outer.conversations.get(cid)
                        if not conv:
                            self._reply(404, {"code": "not_found", "message": "not found"})
                            return
                        outer.updated_conversations.append(body)
                        ann = conv.setdefault("annotations", {})
                        if isinstance(body.get("annotations"), dict):
                            ann.update(body["annotations"])
                        self._reply(200, conv)
                        return

                    if self.path.endswith("/GetConversation"):
                        cid = body.get("conversationId", "")
                        conv = outer.conversations.get(cid)
                        if not conv:
                            self._reply(404, {"code": "not_found", "message": "not found"})
                        else:
                            self._reply(200, conv)
                        return

                    # Internal test-only endpoints used by fake_agentapi.py to simulate real agentapi behavior.
                    if self.path == "/_test/agentapi/new-conversation":
                        outer._counter += 1
                        cid = f"conv-uuid-{outer._counter:04d}"
                        sidecar_id = body.get("sidecarId")
                        outer.conversations[cid] = {
                            "id": cid,
                            "metadata": {"projectId": body.get("projectId")},
                            "annotations": {"title": body.get("title", "")},
                            "state": {"runState": "RUN_STATE_IDLE"},
                        }
                        outer.source_metadata[cid] = (
                            {"sidecar": {"sidecarId": sidecar_id}} if sidecar_id else None
                        )
                        self._reply(200, {"response": {"newConversation": {"conversationId": cid}}})
                        return

                    if self.path == "/_test/agentapi/get-conversation-metadata":
                        cid = body.get("conversationId", "")
                        conv = outer.conversations.get(cid)
                        if not conv:
                            self._reply(
                                200,
                                {
                                    "response": {},
                                    "error": f"rpc error: code = NotFound desc = not_found: trajectory not found: {cid}",
                                },
                            )
                            return
                        self._reply(
                            200,
                            {
                                "response": {
                                    "conversationMetadata": {
                                        "metadata": {
                                            "projectId": (conv.get("metadata") or {}).get("projectId", ""),
                                            "sourceMetadata": outer.source_metadata.get(cid),
                                        }
                                    }
                                }
                            },
                        )
                        return

                self._reply(404, {"message": "unknown rpc"})

            def _reply(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"127.0.0.1:{self._httpd.server_port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()

    def register_conversation(
        self,
        cid: str,
        project_id: str,
        owner_sidecar_id: str | None = None,
        run_state: str = "RUN_STATE_IDLE",
    ) -> None:
        with self._lock:
            self.conversations[cid] = {
                "id": cid,
                "metadata": {"projectId": project_id},
                "annotations": {},
                "state": {"runState": run_state},
            }
            self.source_metadata[cid] = (
                {"sidecar": {"sidecarId": owner_sidecar_id}} if owner_sidecar_id else None
            )

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class SchedulerAndServerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fake_ls = FakeLanguageServer()

        # Prepare fake agentapi script that mirrors real new-conversation / get-conversation-metadata / send-message.
        self.agentapi_log = self.root / "agentapi_calls.jsonl"
        self.agentapi_script = self.root / "fake_agentapi.py"
        self.agentapi_script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys, urllib.request\n"
            f"log_path = {str(self.agentapi_log)!r}\n"
            f"ls_addr = {self.fake_ls.address!r}\n"
            f"csrf = {self.fake_ls.csrf_token!r}\n"
            "args = sys.argv[1:]\n"
            "with open(log_path, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'args': args, 'project_id': os.environ.get('ANTIGRAVITY_PROJECT_ID')}) + '\\n')\n"
            "def post(path, body):\n"
            "    req = urllib.request.Request(\n"
            "        f'http://{ls_addr}{path}',\n"
            "        data=json.dumps(body).encode('utf-8'),\n"
            "        headers={'Content-Type': 'application/json', 'x-antigravity-csrf-token': csrf},\n"
            "        method='POST',\n"
            "    )\n"
            "    with urllib.request.urlopen(req, timeout=5.0) as resp:\n"
            "        return json.loads(resp.read().decode('utf-8'))\n"
            "cmd = args[0] if args else ''\n"
            "if cmd == 'new-conversation':\n"
            "    title = ''\n"
            "    for a in args[1:]:\n"
            "        if a == '--':\n"
            "            break\n"
            "        if a.startswith('--title='):\n"
            "            title = a.split('=', 1)[1]\n"
            "    res = post('/_test/agentapi/new-conversation', {\n"
            "        'projectId': os.environ.get('ANTIGRAVITY_PROJECT_ID', ''),\n"
            "        'title': title,\n"
            "        'sidecarId': 'agy-crontabs/scheduler',\n"
            "    })\n"
            "    print(json.dumps(res))\n"
            "elif cmd == 'get-conversation-metadata':\n"
            "    cid = args[1] if len(args) > 1 else ''\n"
            "    print(json.dumps(post('/_test/agentapi/get-conversation-metadata', {'conversationId': cid})))\n"
            "else:\n"
            "    print(json.dumps({'response': {}}))\n",
            encoding="utf-8",
        )
        os.chmod(self.agentapi_script, 0o755)

        # Prepare projects dir with one sidecar manifest (must be skipped!) and one real workspace manifest.
        self.projects_dir = self.root / "projects"
        self.projects_dir.mkdir()
        self.ws_dir = self.root / "my-workspace"
        (self.ws_dir / ".agents" / "skills" / "demo-skill").mkdir(parents=True)
        (self.ws_dir / ".agents" / "skills" / "demo-skill" / "SKILL.md").write_text("---\nname: demo\n---\n", encoding="utf-8")
        (self.ws_dir / ".agents" / "rules").mkdir(parents=True)
        (self.ws_dir / ".agents" / "rules" / "style.md").write_text("# Rule\n", encoding="utf-8")
        (self.ws_dir / "automations").mkdir(parents=True)
        (self.ws_dir / "automations" / "pulse.md").write_text("Check workspace status concisely.\n", encoding="utf-8")
        (self.ws_dir / "automations" / "fresh.md").write_text("Generate daily standalone report.\n", encoding="utf-8")

        write_json_atomic(
            self.projects_dir / "sidecar-proj.json",
            {
                "id": "wrong-sidecar-project-id",
                "projectResources": {"resources": [{"folderUri": self.ws_dir.as_uri()}]},
                "sidecar": {"sidecarId": "some-sidecar"},
            },
        )
        write_json_atomic(
            self.projects_dir / "real-ws-proj.json",
            {
                "id": "real-workspace-project-id",
                "projectResources": {"resources": [{"folderUri": self.ws_dir.as_uri()}]},
            },
        )

        self.crontab_path = self.ws_dir / "crontab.json"
        write_json_atomic(
            self.crontab_path,
            {
                "timezone": "Asia/Taipei",
                "jobs": [
                    {
                        "name": "lightweight-pulse",
                        "cron": "*/15 * * * *",
                        "reuse_conversation": True,
                        "instruction_md": "automations/pulse.md",
                    },
                    {
                        "name": "daily-report",
                        "cron": "0 9 * * *",
                        "reuse_conversation": False,
                        "instruction_md": "automations/fresh.md",
                    },
                ],
            },
        )

        self.global_cfg = self.root / "global_config.json"
        write_json_atomic(
            self.global_cfg,
            {
                "defaults": {"timezone": "UTC", "model": None},
                "workspaces": [
                    {
                        "name": "main-ws",
                        "uri": self.ws_dir.as_uri(),
                        "crontab": "crontab.json",
                        "enabled": True,
                    }
                ],
            },
        )

        self.data_dir = self.root / "sidecar_data"
        self.runner = AppRunner(
            ls_address=self.fake_ls.address,
            csrf_token=self.fake_ls.csrf_token,
            projects_dir=self.projects_dir,
            agentapi_cmd=[sys.executable, str(self.agentapi_script)],
            sidecar_id="agy-crontabs/scheduler",
            poll_initial_delay=0.01,
            poll_max_delay=0.02,
            poll_timeout=0.5,
        )
        self.scheduler = Scheduler(
            config_path=self.global_cfg,
            data_path=self.data_dir,
            runner=self.runner,
        )

    async def asyncTearDown(self) -> None:
        await self.scheduler.shutdown()
        self.fake_ls.close()
        self.tmp.cleanup()

    async def _wait_jobs(self) -> None:
        if self.scheduler._tasks:
            await asyncio.gather(*list(self.scheduler._tasks))

    def test_workspace_agents_inspector(self) -> None:
        info = inspect_workspace_agents(str(self.ws_dir))
        self.assertTrue(info["has_agents_dir"])
        self.assertEqual(info["skills"], ["demo-skill"])
        self.assertEqual(info["rules"], [".agents/rules/style.md"])

    async def test_fresh_vs_reused_conversation_and_git_clean_crontab(self) -> None:
        crontab_before = self.crontab_path.read_text(encoding="utf-8")

        # 1st run of reuse_conversation=True -> creates sidecar-owned conversation via agentapi new-conversation
        self.scheduler.trigger("main-ws", "lightweight-pulse", trigger="cron")
        await self._wait_jobs()

        last1 = self.scheduler.history.last_for("main-ws", "lightweight-pulse")
        self.assertIsNotNone(last1)
        assert last1 is not None
        self.assertEqual(last1["status"], "success")
        self.assertFalse(last1["reused_conversation"])
        self.assertEqual(last1["project_id"], "real-workspace-project-id")
        conv1 = last1["conversation_id"]
        self.assertEqual(conv1, "conv-uuid-0001")
        # Never bypasses agentapi via unowned ConversationService/CreateConversation
        self.assertEqual(self.fake_ls.created_conversations, [])
        self.assertEqual(
            self.fake_ls.source_metadata[conv1],
            {"sidecar": {"sidecarId": "agy-crontabs/scheduler"}},
        )
        # Best-effort tags applied via UpdateConversation
        self.assertEqual(len(self.fake_ls.updated_conversations), 1)
        self.assertEqual(
            self.fake_ls.updated_conversations[0]["annotations"]["tags"],
            ["agy-crontabs", "main-ws", "lightweight-pulse"],
        )

        # Workspace crontab.json on disk must NOT be modified!
        self.assertEqual(self.crontab_path.read_text(encoding="utf-8"), crontab_before)

        # 2nd run of reuse_conversation=True -> verifies ownership & reuses conv-uuid-0001 via agentapi send-message
        self.scheduler.trigger("main-ws", "lightweight-pulse", trigger="cron")
        await self._wait_jobs()

        last2 = self.scheduler.history.last_for("main-ws", "lightweight-pulse")
        assert last2 is not None
        self.assertEqual(last2["status"], "success")
        self.assertTrue(last2["reused_conversation"])
        self.assertEqual(last2["conversation_id"], conv1)

        calls = [json.loads(line) for line in self.agentapi_log.read_text(encoding="utf-8").splitlines()]
        new_calls = [c for c in calls if c["args"][0] == "new-conversation"]
        send_calls = [c for c in calls if c["args"][0] == "send-message"]
        meta_calls = [c for c in calls if c["args"][0] == "get-conversation-metadata"]
        self.assertEqual(len(new_calls), 1)
        self.assertEqual(new_calls[0]["project_id"], "real-workspace-project-id")
        self.assertIn("--", new_calls[0]["args"])
        self.assertEqual(len(meta_calls), 1)
        self.assertEqual(len(send_calls), 1)
        self.assertEqual(send_calls[0]["project_id"], "real-workspace-project-id")
        self.assertIn(conv1, send_calls[0]["args"])

        # If user deletes conv-uuid-0001 in App, next run self-heals with a fresh sidecar-owned conversation
        self.fake_ls.conversations.pop(conv1)
        self.scheduler.trigger("main-ws", "lightweight-pulse", trigger="cron")
        await self._wait_jobs()
        last3 = self.scheduler.history.last_for("main-ws", "lightweight-pulse")
        assert last3 is not None
        self.assertEqual(last3["status"], "success")
        self.assertFalse(last3["reused_conversation"])
        self.assertEqual(last3["conversation_id"], "conv-uuid-0002")

        # Fresh job (reuse_conversation=False) always creates a new sidecar-owned conversation
        self.scheduler.trigger("main-ws", "daily-report", trigger="cron")
        await self._wait_jobs()
        self.scheduler.trigger("main-ws", "daily-report", trigger="cron")
        await self._wait_jobs()
        runs = self.scheduler.history.list(workspace="main-ws", job_name="daily-report")
        self.assertEqual(len(runs), 2)
        self.assertNotEqual(runs[0]["conversation_id"], runs[1]["conversation_id"])
        for run in runs:
            self.assertEqual(
                self.fake_ls.source_metadata[run["conversation_id"]],
                {"sidecar": {"sidecarId": "agy-crontabs/scheduler"}},
            )

    async def test_unowned_existing_conversation_reset_on_run(self) -> None:
        # Legacy conversation created without sidecar ownership (sourceMetadata: null)
        legacy_cid = "legacy-unowned-conv"
        self.fake_ls.register_conversation(legacy_cid, "real-workspace-project-id", owner_sidecar_id=None)
        self.scheduler.state.set_conversation(
            "main-ws",
            "lightweight-pulse",
            legacy_cid,
            workspace_uri=self.ws_dir.as_uri(),
            project_id="real-workspace-project-id",
        )

        self.scheduler.trigger("main-ws", "lightweight-pulse", trigger="cron")
        await self._wait_jobs()

        last = self.scheduler.history.last_for("main-ws", "lightweight-pulse")
        assert last is not None
        self.assertEqual(last["status"], "success")
        self.assertFalse(last["reused_conversation"])
        self.assertNotEqual(last["conversation_id"], legacy_cid)
        self.assertIn("Reset conversation", last["message"] or "")
        self.assertEqual(
            self.scheduler.state.get_conversation("main-ws", "lightweight-pulse"),
            last["conversation_id"],
        )
        # Ensure send-message was never sent to the legacy unowned conversation
        calls = [json.loads(line) for line in self.agentapi_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([c for c in calls if c["args"][0] == "send-message"], [])

    async def test_other_sidecar_owned_conversation_reset_on_run(self) -> None:
        foreign_cid = "foreign-sidecar-conv"
        self.fake_ls.register_conversation(
            foreign_cid, "real-workspace-project-id", owner_sidecar_id="other-plugin/worker"
        )
        self.scheduler.state.set_conversation(
            "main-ws",
            "lightweight-pulse",
            foreign_cid,
            workspace_uri=self.ws_dir.as_uri(),
            project_id="real-workspace-project-id",
        )

        self.scheduler.trigger("main-ws", "lightweight-pulse", trigger="cron")
        await self._wait_jobs()

        last = self.scheduler.history.last_for("main-ws", "lightweight-pulse")
        assert last is not None
        self.assertEqual(last["status"], "success")
        self.assertFalse(last["reused_conversation"])
        self.assertNotEqual(last["conversation_id"], foreign_cid)
        self.assertIn("other-plugin/worker", last["message"] or "")

    async def test_startup_reconcile_conversation_owners(self) -> None:
        self.fake_ls.register_conversation("owned-ok", "real-workspace-project-id", owner_sidecar_id="agy-crontabs/scheduler")
        self.fake_ls.register_conversation("unowned-legacy", "real-workspace-project-id", owner_sidecar_id=None)
        self.fake_ls.register_conversation("foreign-owned", "real-workspace-project-id", owner_sidecar_id="another/sidecar")

        self.scheduler.state.set_conversation("main-ws", "job-owned", "owned-ok", workspace_uri=self.ws_dir.as_uri())
        self.scheduler.state.set_conversation("main-ws", "job-legacy", "unowned-legacy", workspace_uri=self.ws_dir.as_uri())
        self.scheduler.state.set_conversation("main-ws", "job-foreign", "foreign-owned", workspace_uri=self.ws_dir.as_uri())
        self.scheduler.state.set_conversation("main-ws", "job-missing", "gone-uuid", workspace_uri=self.ws_dir.as_uri())

        resets = await self.scheduler.reconcile_conversation_owners()
        reset_keys = {r["key"] for r in resets}
        self.assertEqual(reset_keys, {"main-ws::job-legacy", "main-ws::job-foreign", "main-ws::job-missing"})

        # Only the properly owned conversation remains persisted in state.json
        self.assertEqual(self.scheduler.state.get_conversation("main-ws", "job-owned"), "owned-ok")
        self.assertIsNone(self.scheduler.state.get_conversation("main-ws", "job-legacy"))
        self.assertIsNone(self.scheduler.state.get_conversation("main-ws", "job-foreign"))
        self.assertIsNone(self.scheduler.state.get_conversation("main-ws", "job-missing"))

    async def test_pinned_unowned_conversation_errors_without_mutating_crontab(self) -> None:
        unowned_pin = "pinned-unowned-uuid"
        self.fake_ls.register_conversation(unowned_pin, "real-workspace-project-id", owner_sidecar_id=None)
        write_json_atomic(
            self.crontab_path,
            {
                "timezone": "Asia/Taipei",
                "jobs": [
                    {
                        "name": "pinned-job",
                        "cron": "*/15 * * * *",
                        "reuse_conversation": True,
                        "conversation_id": unowned_pin,
                        "instruction_md": "automations/pulse.md",
                    }
                ],
            },
        )
        crontab_before = self.crontab_path.read_text(encoding="utf-8")
        self.scheduler.reload(force=True)

        self.scheduler.trigger("main-ws", "pinned-job", trigger="manual")
        await self._wait_jobs()

        last = self.scheduler.history.last_for("main-ws", "pinned-job")
        assert last is not None
        self.assertEqual(last["status"], "error")
        self.assertIn("not owned by sidecar", last["error"] or "")
        self.assertEqual(self.crontab_path.read_text(encoding="utf-8"), crontab_before)

    async def test_prompt_starting_with_dashes_uses_double_dash_separator(self) -> None:
        (self.ws_dir / "automations" / "fresh.md").write_text("---\nmeta: 1\n---\nRun report.\n", encoding="utf-8")
        self.scheduler.trigger("main-ws", "daily-report", trigger="manual")
        await self._wait_jobs()

        last = self.scheduler.history.last_for("main-ws", "daily-report")
        assert last is not None
        self.assertEqual(last["status"], "success")
        calls = [json.loads(line) for line in self.agentapi_log.read_text(encoding="utf-8").splitlines()]
        new_call = [c for c in calls if c["args"][0] == "new-conversation"][0]
        sep_idx = new_call["args"].index("--")
        self.assertTrue(new_call["args"][sep_idx + 1].startswith("---\n"))

    def test_sidecar_id_resolution_from_env(self) -> None:
        orig = {
            k: os.environ.get(k)
            for k in ("ANTIGRAVITY_SIDECAR_ID", "ANTIGRAVITY_SOURCE_METADATA", "ANTIGRAVITY_EXECUTABLE_DATA_DIR")
        }
        try:
            for k in orig:
                os.environ.pop(k, None)
            self.assertEqual(AppRunner().sidecar_id, "agy-crontabs/scheduler")

            os.environ["ANTIGRAVITY_EXECUTABLE_DATA_DIR"] = "/tmp/app/sidecar_data/my-plug/my-sidecar/data"
            self.assertEqual(AppRunner().sidecar_id, "my-plug/my-sidecar")

            os.environ["ANTIGRAVITY_SOURCE_METADATA"] = json.dumps({"sidecar": {"sidecarId": "meta-plug/worker"}})
            self.assertEqual(AppRunner().sidecar_id, "meta-plug/worker")

            os.environ["ANTIGRAVITY_SIDECAR_ID"] = "explicit-plug/runner"
            self.assertEqual(AppRunner().sidecar_id, "explicit-plug/runner")
        finally:
            for k, v in orig.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    async def test_skip_when_reused_conversation_busy(self) -> None:
        # Establish initial conversation
        self.scheduler.trigger("main-ws", "lightweight-pulse", trigger="cron")
        await self._wait_jobs()
        cid = self.scheduler.state.get_conversation("main-ws", "lightweight-pulse")
        assert cid is not None

        # Mark conversation as actively running in Language Server
        self.fake_ls.conversations[cid]["state"]["runState"] = "RUN_STATE_RUNNING"
        self.scheduler.trigger("main-ws", "lightweight-pulse", trigger="cron")
        await self._wait_jobs()

        last = self.scheduler.history.last_for("main-ws", "lightweight-pulse")
        assert last is not None
        self.assertEqual(last["status"], "skipped")
        self.assertEqual(last["conversation_id"], cid)

    @staticmethod
    def _http_call(
        url: str,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, str]:
        req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, exc.read().decode("utf-8", "replace")
            finally:
                exc.close()

    async def test_http_ui_server_auth_and_crud(self) -> None:
        srv = SidecarHttpServer(self.scheduler, port=0, ui_token="secret-ui-token")
        await srv.start()
        try:
            base = f"http://127.0.0.1:{srv.bound_port}"

            # Shell HTML and /preload.js load without headers
            st, html = await asyncio.to_thread(self._http_call, f"{base}/")
            self.assertEqual(st, 200)
            self.assertIn("Crontabs", html)

            st, _ = await asyncio.to_thread(self._http_call, f"{base}/preload.js")
            self.assertEqual(st, 200)

            # /api/state without token -> 401
            st, _ = await asyncio.to_thread(self._http_call, f"{base}/api/state")
            self.assertEqual(st, 401)

            # /api/state with X-Sidecar-Token -> 200
            st, raw_snap = await asyncio.to_thread(
                self._http_call,
                f"{base}/api/state",
                "GET",
                {"X-Sidecar-Token": "secret-ui-token"},
            )
            self.assertEqual(st, 200)
            snap = json.loads(raw_snap)
            self.assertEqual(snap["workspaces"][0]["name"], "main-ws")
            self.assertEqual(len(snap["workspaces"][0]["jobs"]), 2)

            # Add a new job via POST /api/jobs
            add_body = json.dumps(
                {
                    "workspace": "main-ws",
                    "job": {
                        "name": "weekly-cleanup",
                        "cron": "0 18 * * 5",
                        "reuse_conversation": False,
                        "instruction_md": "automations/cleanup.md",
                    },
                    "instruction_content": "Clean temporary notes.",
                }
            ).encode("utf-8")
            st, raw_resp = await asyncio.to_thread(
                self._http_call,
                f"{base}/api/jobs",
                "POST",
                {"Content-Type": "application/json", "X-Sidecar-Token": "secret-ui-token"},
                add_body,
            )
            self.assertEqual(st, 200)
            resp = json.loads(raw_resp)
            self.assertEqual(resp["job"]["name"], "weekly-cleanup")

            parsed, errs = parse_workspace_crontab(read_json(self.crontab_path))
            self.assertEqual(errs, [])
            self.assertEqual([j.name for j in parsed.jobs], ["lightweight-pulse", "daily-report", "weekly-cleanup"])
            self.assertTrue((self.ws_dir / "automations" / "cleanup.md").is_file())
        finally:
            await srv.close()


if __name__ == "__main__":
    unittest.main()
