"""Unit tests for the gmail-triage plugin engine and completion hook."""

from __future__ import annotations

import base64
import datetime
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = SCRIPTS_DIR.parent.parent.parent
HOOKS_DIR = PLUGIN_ROOT / "hooks"
for p in (str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from config import (
    MatchCriteria,
    TriageRule,
    default_config_dict,
    load_config,
    parse_lookback,
    resolve_triage_root,
    validate_config,
)
from logger import (
    RunLogData,
    claim_in_flight,
    compute_latest_schedule_slot,
    evaluate_summary_due,
    load_in_flight,
    load_state,
    log_path_for,
    release_in_flight,
    save_state,
    write_run_log,
)
from agentapi_runner import AgentApiRunner
from matcher import evaluate_message, parse_gmail_message, pattern_matches
import asyncio
import summary_hook


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


class TestConfigAndLookback(unittest.TestCase):
    def test_parse_lookback_valid(self) -> None:
        self.assertEqual(parse_lookback("01:00:00"), 3600)
        self.assertEqual(parse_lookback("00:30:00"), 1800)
        self.assertEqual(parse_lookback("48:15:05"), 48 * 3600 + 15 * 60 + 5)

    def test_parse_lookback_invalid(self) -> None:
        for bad in ("", "1h", "00:00:00", "01:60:00", "01:00:99", "-01:00:00"):
            with self.assertRaises(ValueError):
                parse_lookback(bad)

    def test_resolve_triage_root_from_workspace_rule(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            rule = ws / ".agents" / "rules" / "gmail-triage.md"
            rule.parent.mkdir(parents=True)
            rule.write_text("EMAIL_TRIAGE_ROOT: email-triage\n", encoding="utf-8")
            old_env = os.environ.pop("EMAIL_TRIAGE_ROOT", None)
            try:
                resolved = resolve_triage_root(cwd=ws)
                self.assertEqual(resolved, (ws / "email-triage").resolve())
            finally:
                if old_env is not None:
                    os.environ["EMAIL_TRIAGE_ROOT"] = old_env

    def test_validate_config_catches_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = default_config_dict()
            cfg["rules"] = [
                {
                    "id": "r1",
                    "match": {"subject": "/[unclosed/i"},
                    "instruction_md": "instructions/missing.md",
                }
            ]
            (root / "triage.json").write_text(json.dumps(cfg), encoding="utf-8")
            _, errors = validate_config(root)
            self.assertTrue(any("missing.md" in e for e in errors))
            self.assertTrue(any("Invalid regex" in e for e in errors))


class TestMatcher(unittest.TestCase):
    def _sample_raw_message(self) -> dict:
        return {
            "id": "msg_123",
            "threadId": "thr_456",
            "internalDate": str(int(datetime.datetime(2026, 11, 27, 2, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)),
            "labelIds": ["INBOX", "Label_Finance"],
            "snippet": "Your monthly e-statement is attached.",
            "payload": {
                "mimeType": "multipart/mixed",
                "headers": [
                    {"name": "From", "value": "Cathay Bank <ebill@cathaybk.com.tw>"},
                    {"name": "To", "value": "user@example.com"},
                    {"name": "Subject", "value": "國泰世華銀行 2026/11 電子帳單"},
                ],
                "parts": [
                    {
                        "mimeType": "text/plain",
                        "body": {"data": _b64("Dear customer, please see attached PDF statement.")},
                    },
                    {
                        "filename": "202611_statement.pdf",
                        "mimeType": "application/pdf",
                        "body": {"attachmentId": "ATT_999", "size": 45120},
                    },
                ],
            },
        }

    def test_pattern_matching_modes(self) -> None:
        self.assertTrue(pattern_matches("*@cathaybk.com.tw", "ebill@cathaybk.com.tw"))
        self.assertTrue(pattern_matches("/電子帳單|statement/i", "國泰世華 電子帳單"))
        self.assertTrue(pattern_matches("regex:2026/\\d{2}", "2026/11 電子帳單"))
        self.assertTrue(pattern_matches("glob:*.pdf", "202611_STATEMENT.PDF"))
        self.assertTrue(pattern_matches("cathaybk", "ebill@cathaybk.com.tw"))
        self.assertFalse(pattern_matches("/^Flight/", "Hotel confirmation"))

    def test_parse_and_match_rule(self) -> None:
        msg = parse_gmail_message(self._sample_raw_message(), {"Label_Finance": "Finance"})
        self.assertTrue(msg.has_attachment)
        self.assertEqual(len(msg.attachments), 1)
        self.assertEqual(msg.attachments[0].filename, "202611_statement.pdf")
        self.assertEqual(msg.attachments[0].attachment_id, "ATT_999")

        rule_bank = TriageRule(
            id="bank-stmt",
            name="Bank Statement",
            priority=10,
            match=MatchCriteria(
                from_patterns=["*@cathaybk.com.tw"],
                subject_patterns=["/(電子帳單|Statement)/i"],
                has_attachment=True,
                attachment_filename=["*.pdf"],
            ),
            instruction="Decrypt statement.",
        )
        rule_other = TriageRule(
            id="flight",
            name="Flight",
            priority=5,
            match=MatchCriteria(subject_patterns=["*Boarding Pass*"]),
            instruction="Update travel docs.",
        )

        hits = evaluate_message(msg, [rule_bank, rule_other], match_policy="first")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0][0].id, "bank-stmt")


class TestLoggingAndSummarySchedule(unittest.TestCase):
    def test_empty_run_always_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tz = ZoneInfo("Asia/Taipei")
            now = datetime.datetime(2026, 11, 27, 10, 30, 0, tzinfo=tz)
            run = RunLogData(
                run_id="2026-11-27_10-30-00",
                started_at=now,
                lookback="01:00:00",
                window_start_label="2026-11-27 09:30:00 CST",
                scanned_count=5,
                matched_count=0,
                succeeded_count=0,
                failed_count=0,
                skipped_count=5,
            )
            out_path = write_run_log(root, run)
            self.assertEqual(out_path, root / "logs" / "2026-11-27" / "2026-11-27_10-30-00.md")
            text = out_path.read_text(encoding="utf-8")
            self.assertIn("`0 / 5` emails triaged", text)
            self.assertIn("No emails matched any enabled triage rules.", text)

    def test_twice_daily_9am_9pm_schedule(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "triage.json").write_text(
                json.dumps(default_config_dict("Asia/Taipei")), encoding="utf-8"
            )
            cfg = load_config(root)
            tz = ZoneInfo("Asia/Taipei")

            # Install at 10:30 AM -> sets baseline to 09:00, not due immediately
            t1 = datetime.datetime(2026, 11, 27, 10, 30, 0, tzinfo=tz)
            st = load_state(root)
            res1 = evaluate_summary_due(cfg, st, now=t1)
            self.assertFalse(res1["due"])
            self.assertEqual(
                res1["baseline_slot"],
                datetime.datetime(2026, 11, 27, 9, 0, 0, tzinfo=tz).isoformat(),
            )

            # Still before 21:00 -> not due
            t2 = datetime.datetime(2026, 11, 27, 20, 30, 0, tzinfo=tz)
            res2 = evaluate_summary_due(cfg, load_state(root), now=t2)
            self.assertFalse(res2["due"])

            # Write a log at 15:00 and check at 21:00 -> due!
            log_dt = datetime.datetime(2026, 11, 27, 15, 0, 0, tzinfo=tz)
            p = log_path_for(root, log_dt)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("# log\n", encoding="utf-8")

            t3 = datetime.datetime(2026, 11, 27, 21, 0, 5, tzinfo=tz)
            res3 = evaluate_summary_due(cfg, load_state(root), now=t3)
            self.assertTrue(res3["due"])
            self.assertEqual(res3["delivery"], "gmail")
            self.assertEqual(res3["log_files"], [str(p)])

            # After marking 21:00 complete, 21:30 is not due, next morning 09:00 is due!
            st = load_state(root)
            st["last_summary_slot"] = res3["slot"]
            st["last_summary_at"] = t3.isoformat()
            save_state(root, st)

            t4 = datetime.datetime(2026, 11, 27, 21, 30, 0, tzinfo=tz)
            self.assertFalse(evaluate_summary_due(cfg, load_state(root), now=t4)["due"])

            t5 = datetime.datetime(2026, 11, 28, 9, 0, 1, tzinfo=tz)
            res5 = evaluate_summary_due(cfg, load_state(root), now=t5)
            self.assertTrue(res5["due"])

    def test_latest_slot_before_9am_is_previous_21pm(self) -> None:
        tz = ZoneInfo("Asia/Taipei")
        now = datetime.datetime(2026, 11, 27, 8, 30, 0, tzinfo=tz)
        slot = compute_latest_schedule_slot(["09:00", "21:00"], now)
        self.assertEqual(slot, datetime.datetime(2026, 11, 26, 21, 0, 0, tzinfo=tz))


class TestSummaryHook(unittest.TestCase):
    def test_hook_fast_exit_and_continuation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            triage_root = Path(tmp) / "email-triage"
            triage_root.mkdir()
            (triage_root / "triage.json").write_text(
                json.dumps(default_config_dict("Asia/Taipei")), encoding="utf-8"
            )
            # Force state to an old slot so Stop hook sees due=True
            tz = ZoneInfo("Asia/Taipei")
            old_slot = (datetime.datetime.now(tz) - datetime.timedelta(days=2)).isoformat()
            save_state(triage_root, {"last_summary_slot": old_slot, "last_summary_at": old_slot})

            old_pd = os.environ.get("PLUGIN_DATA")
            os.environ["PLUGIN_DATA"] = str(plugin_data)
            try:
                # 1. Unrelated conversation fast-exits
                out_unrelated = summary_hook.handle_payload(
                    {
                        "hookEventName": "Stop",
                        "conversationId": "unrelated-conv",
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": False,
                    }
                )
                self.assertEqual(out_unrelated, {})

                # 2. PostToolUse records triage conversation
                summary_hook.handle_payload(
                    {
                        "hookEventName": "PostToolUse",
                        "conversationId": "cron-conv-1",
                        "toolCall": {
                            "name": "invoke_subagent",
                            "args": {
                                "TypeName": "gmail-triage-runner",
                                "Prompt": f"Run triage with EMAIL_TRIAGE_ROOT={triage_root}",
                            },
                        },
                    }
                )

                # 3. Stop with continuationActive=True must not loop
                out_loop = summary_hook.handle_payload(
                    {
                        "hookEventName": "Stop",
                        "conversationId": "cron-conv-1",
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": True,
                    }
                )
                self.assertEqual(out_loop, {})

                # 3b. Stop with fullyIdle=False must wait and NOT consume the session
                out_busy = summary_hook.handle_payload(
                    {
                        "hookEventName": "Stop",
                        "conversationId": "cron-conv-1",
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": False,
                        "fullyIdle": False,
                    }
                )
                self.assertEqual(out_busy, {})

                # 4. Stop with continuationActive=False and fullyIdle=True triggers continuation
                out_due = summary_hook.handle_payload(
                    {
                        "hookEventName": "Stop",
                        "conversationId": "cron-conv-1",
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": False,
                        "fullyIdle": True,
                    }
                )
                self.assertEqual(out_due.get("decision"), "continue")
                self.assertIn("send-summary", out_due.get("reason", ""))
                self.assertIn("mark-summarized", out_due.get("reason", ""))

                # 5. Second Stop on same conversation does not re-trigger (session consumed)
                out_second = summary_hook.handle_payload(
                    {
                        "hookEventName": "Stop",
                        "conversationId": "cron-conv-1",
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": False,
                        "fullyIdle": True,
                    }
                )
                self.assertEqual(out_second, {})
            finally:
                if old_pd is None:
                    os.environ.pop("PLUGIN_DATA", None)
                else:
                    os.environ["PLUGIN_DATA"] = old_pd


class TestConcurrencyAndDuplicateProtection(unittest.TestCase):
    def test_in_flight_leases_prevent_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claimed1, skipped1 = claim_in_flight(
                root, ["m1::r1", "m2::r1"], run_id="run-A", ttl_seconds=300, now_epoch=1000.0
            )
            self.assertEqual(claimed1, ["m1::r1", "m2::r1"])
            self.assertEqual(skipped1, [])

            # Overlapping run cannot claim m1::r1 while lease is active
            claimed2, skipped2 = claim_in_flight(
                root, ["m1::r1", "m3::r1"], run_id="run-B", ttl_seconds=300, now_epoch=1050.0
            )
            self.assertEqual(claimed2, ["m3::r1"])
            self.assertEqual(skipped2, ["m1::r1"])

            # Releasing run-A frees m1::r1 and m2::r1 without touching run-B's m3::r1
            release_in_flight(root, ["m1::r1", "m2::r1", "m3::r1"], run_id="run-A", now_epoch=1060.0)
            active = load_in_flight(root, now_epoch=1060.0)
            self.assertEqual(list(active.keys()), ["m3::r1"])

            # Expired leases are pruned automatically
            self.assertEqual(load_in_flight(root, now_epoch=2000.0), {})

    def test_create_conversation_parses_nested_id_without_duplicate_fallback(self) -> None:
        runner = AgentApiRunner(ls_address="127.0.0.1:9999", csrf_token="tok")
        fallback_called = False

        async def fake_rpc(service, method, body):
            return 200, {"conversation": {"id": "07418e1d-64c3-4e15-b50d-299132199714"}}

        async def fake_exec(args, *, project_id=None, timeout=120.0):
            nonlocal fallback_called
            fallback_called = True
            return 0, "3cfe3f47-7e54-4eeb-9b3b-94abfa3e9ec1", ""

        runner.rpc = fake_rpc  # type: ignore[method-assign]
        runner.exec_agentapi = fake_exec  # type: ignore[method-assign]

        cid = asyncio.run(
            runner.launch_conversation(
                project_id="proj-1", title="t", prompt="p", tags=["gmail-triage"]
            )
        )
        self.assertEqual(cid, "07418e1d-64c3-4e15-b50d-299132199714")
        self.assertFalse(fallback_called)

    def test_create_conversation_http_200_unparseable_refuses_duplicate_fallback(self) -> None:
        runner = AgentApiRunner(ls_address="127.0.0.1:9999", csrf_token="tok")
        fallback_called = False

        async def fake_rpc(service, method, body):
            return 200, {"unexpected": "shape"}

        async def fake_exec(args, *, project_id=None, timeout=120.0):
            nonlocal fallback_called
            fallback_called = True
            return 0, "3cfe3f47-7e54-4eeb-9b3b-94abfa3e9ec1", ""

        runner.rpc = fake_rpc  # type: ignore[method-assign]
        runner.exec_agentapi = fake_exec  # type: ignore[method-assign]

        with self.assertRaises(RuntimeError):
            asyncio.run(
                runner.launch_conversation(
                    project_id="proj-1", title="t", prompt="p", tags=["gmail-triage"]
                )
            )
        self.assertFalse(fallback_called)


if __name__ == "__main__":
    unittest.main()
