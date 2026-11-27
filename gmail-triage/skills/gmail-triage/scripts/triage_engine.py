#!/usr/bin/env python3
"""Gmail Triage Engine CLI — deterministic matching + workspace-aware agentapi execution."""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
import sys
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from agentapi_runner import AgentApiRunner, WorkerResult
from config import (
    DEFAULT_TIMEZONE,
    TriageConfig,
    TriageRule,
    default_config_dict,
    load_config,
    parse_lookback,
    resolve_instruction_text,
    resolve_triage_root,
    validate_config,
)
from gmail_client import GmailClient
from logger import (
    RunLogData,
    TriagedItemRecord,
    compute_next_schedule_slot,
    evaluate_summary_due,
    load_failures,
    load_state,
    save_failures,
    save_state,
    state_dir,
    write_run_log,
)
from matcher import EmailMessage, evaluate_message, parse_gmail_message


def _build_search_query(
    cfg: TriageConfig,
    *,
    after_epoch: int,
    include_triaged: bool = False,
    extra_query: str = "",
) -> str:
    parts: list[str] = []
    if cfg.base_query:
        parts.append(cfg.base_query)
    if not include_triaged and cfg.triaged_label:
        parts.append(f"-label:{cfg.triaged_label}")
    if after_epoch > 0:
        parts.append(f"after:{after_epoch}")
    if extra_query.strip():
        parts.append(extra_query.strip())
    return " ".join(parts)


def _apply_post_actions(
    gmail: GmailClient,
    msg_id: str,
    rule: TriageRule,
    name_to_id: dict[str, str],
) -> list[str]:
    applied: list[str] = []
    pa = rule.post_actions
    for lbl in pa.add_labels:
        lid = name_to_id.get(lbl.lower())
        if not lid:
            lid = gmail.ensure_label(lbl)
            name_to_id[lbl.lower()] = lid
        gmail.add_label(msg_id, lid)
        applied.append(f"added label '{lbl}'")
    for lbl in pa.remove_labels:
        lid = name_to_id.get(lbl.lower())
        if lid:
            gmail.remove_label(msg_id, lid)
            applied.append(f"removed label '{lbl}'")
    if pa.mark_read:
        gmail.mark_read(msg_id)
        applied.append("marked read")
    if pa.archive:
        gmail.archive_message(msg_id)
        applied.append("archived")
    return applied


def cmd_init(args: argparse.Namespace) -> int:
    root = resolve_triage_root(args.root)
    cfg_path = root / "triage.json"
    if cfg_path.exists() and not args.force:
        print(f"Already initialized: {cfg_path} (use --force to overwrite).")
        return 0

    for sub in ("instructions", "logs", "summaries", ".state"):
        (root / sub).mkdir(parents=True, exist_ok=True)

    tz = args.timezone or DEFAULT_TIMEZONE
    cfg_dict = default_config_dict(timezone=tz)
    cfg_path.write_text(
        json.dumps(cfg_dict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Initialized EMAIL_TRIAGE_ROOT at {root}")
    print(f"  - Config:       {cfg_path}")
    print(f"  - Instructions: {root / 'instructions'}")
    print(f"  - Logs:         {root / 'logs'}")
    print(f"  - Summaries:    {root / 'summaries'}")
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    root = resolve_triage_root(args.root)
    cfg, errors = validate_config(root)
    if errors:
        print(f"Validation FAILED for {root / 'triage.json'}:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    assert cfg is not None
    enabled_count = sum(1 for r in cfg.rules if r.enabled)
    print(
        f"Validation OK: {cfg.config_path} "
        f"(rules={len(cfg.rules)}, enabled={enabled_count}, lookback={cfg.lookback}, "
        f"triaged_label={cfg.triaged_label})"
    )
    return 0


def cmd_rules_list(args: argparse.Namespace) -> int:
    root = resolve_triage_root(args.root)
    cfg = load_config(root)
    ordered = sorted(enumerate(cfg.rules), key=lambda p: (p[1].priority, p[0]))
    if args.json:
        payload = [
            {
                "id": r.id,
                "name": r.name,
                "enabled": r.enabled,
                "priority": r.priority,
                "instruction_source": r.instruction_md or ("inline" if r.instruction else "none"),
                "model": r.model or cfg.default_model,
            }
            for _, r in ordered
        ]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if not ordered:
        print(f"No triage rules configured in {cfg.config_path}.")
        return 0

    print(f"Triage rules in {cfg.config_path} (match_policy={cfg.match_policy}):")
    for _, r in ordered:
        status = "enabled" if r.enabled else "disabled"
        src = r.instruction_md if r.instruction_md else "inline instruction"
        print(f"  - [{r.priority:>3}] {r.id} ({status}) — {r.name} [{src}]")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    root = resolve_triage_root(args.root)
    cfg_exists = (root / "triage.json").is_file()
    info: dict[str, Any] = {
        "email_triage_root": str(root),
        "initialized": cfg_exists,
    }
    if cfg_exists:
        cfg, errors = validate_config(root)
        info["valid"] = len(errors) == 0
        if errors:
            info["validation_errors"] = errors
        if cfg is not None:
            tz = ZoneInfo(cfg.summary.timezone)
            now_local = datetime.datetime.now(tz)
            st = load_state(root)
            fails = load_failures(root)
            next_slot = compute_next_schedule_slot(cfg.summary.schedule_times, now_local)
            info.update(
                {
                    "lookback": cfg.lookback,
                    "triaged_label": cfg.triaged_label,
                    "rules_total": len(cfg.rules),
                    "rules_enabled": sum(1 for r in cfg.rules if r.enabled),
                    "last_run_at": st.get("last_run_at"),
                    "last_summary_slot": st.get("last_summary_slot"),
                    "last_summary_at": st.get("last_summary_at"),
                    "next_summary_slot": next_slot.isoformat() if next_slot else None,
                    "summary_schedule_times": cfg.summary.schedule_times,
                    "summary_delivery": cfg.summary.delivery,
                    "pending_failures": len(fails),
                }
            )
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
    else:
        for k, v in info.items():
            print(f"{k}: {v}")
    return 0


def _fetch_candidate_messages(
    gmail: GmailClient,
    cfg: TriageConfig,
    *,
    lookback_str: str,
    max_results: int,
    include_triaged: bool = False,
    extra_query: str = "",
) -> tuple[list[EmailMessage], dict[str, str], dict[str, str], str]:
    tz = ZoneInfo(cfg.summary.timezone)
    now_local = datetime.datetime.now(tz)
    lookback_sec = parse_lookback(lookback_str)
    window_start = now_local - datetime.timedelta(seconds=lookback_sec)
    after_epoch = int(window_start.timestamp())

    name_to_id, id_to_name = gmail.get_label_maps()
    triaged_lid = name_to_id.get(cfg.triaged_label.lower())
    failed_lid = name_to_id.get(cfg.failed_label.lower()) if cfg.failed_label else None

    query = _build_search_query(
        cfg,
        after_epoch=after_epoch,
        include_triaged=include_triaged,
        extra_query=extra_query,
    )
    stubs = gmail.search_messages(query, max_results=max_results)

    messages: list[EmailMessage] = []
    seen: set[str] = set()
    for stub in stubs:
        mid = str(stub.get("id") or "")
        if not mid or mid in seen:
            continue
        seen.add(mid)
        raw = gmail.get_message(mid)
        msg = parse_gmail_message(raw, id_to_name)
        if not include_triaged:
            if triaged_lid and triaged_lid in msg.label_ids:
                continue
            if failed_lid and failed_lid in msg.label_ids:
                continue
        messages.append(msg)

    return messages, name_to_id, id_to_name, window_start.strftime("%Y-%m-%d %H:%M:%S %Z")


def cmd_test_rule(args: argparse.Namespace) -> int:
    root = resolve_triage_root(args.root)
    cfg, errors = validate_config(root)
    if errors or cfg is None:
        for e in errors:
            print(f"ERROR: {e}", file=sys.stderr)
        return 1

    if args.all:
        target_rules = [r for r in cfg.rules if r.enabled]
    else:
        target_rules = [r for r in cfg.rules if r.id == args.rule]
        if not target_rules:
            print(f"Rule {args.rule!r} not found in {cfg.config_path}", file=sys.stderr)
            return 1

    gmail = GmailClient(account=cfg.account)
    lookback_str = args.lookback or cfg.lookback
    max_results = args.max or cfg.max_messages_per_run
    extra_q = target_rules[0].match.gmail_query if len(target_rules) == 1 else ""

    messages, _, _, window_label = _fetch_candidate_messages(
        gmail,
        cfg,
        lookback_str=lookback_str,
        max_results=max_results,
        include_triaged=args.include_triaged,
        extra_query=extra_q,
    )

    hits: list[dict[str, Any]] = []
    for msg in messages:
        matched = evaluate_message(msg, target_rules, match_policy="all")
        for rule, reasons in matched:
            hits.append(
                {
                    "rule_id": rule.id,
                    "message_id": msg.id,
                    "received": msg.received_iso,
                    "from": msg.from_header,
                    "subject": msg.subject,
                    "attachments": [a.filename for a in msg.attachments],
                    "reasons": reasons,
                }
            )

    if args.json:
        print(
            json.dumps(
                {
                    "window_start": window_label,
                    "scanned": len(messages),
                    "matched": len(hits),
                    "hits": hits,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    print(
        f"Dry-run test (lookback={lookback_str}, since {window_label}): "
        f"scanned {len(messages)} messages, matched {len(hits)}."
    )
    for idx, h in enumerate(hits, start=1):
        att = f" | attachments={h['attachments']}" if h["attachments"] else ""
        print(
            f"  {idx}. [{h['rule_id']}] {h['subject']!r} from {h['from']} "
            f"({h['received']}){att} -> {', '.join(h['reasons'])}"
        )
    return 0


async def _run_triage_async(args: argparse.Namespace) -> int:
    root = resolve_triage_root(args.root)
    cfg, errors = validate_config(root)
    if errors or cfg is None:
        for e in errors:
            print(f"ERROR: {e}", file=sys.stderr)
        return 1

    tz = ZoneInfo(cfg.summary.timezone)
    started_at = datetime.datetime.now(tz)
    run_id = started_at.strftime("%Y-%m-%d_%H-%M-%S")
    workspace_dir = Path(args.workspace).expanduser().resolve() if args.workspace else Path.cwd().resolve()

    lookback_str = args.lookback or cfg.lookback
    max_results = args.max or cfg.max_messages_per_run
    gmail = GmailClient(account=cfg.account)
    st = load_state(root)
    failures = load_failures(root)

    # Ensure baseline summary slot is initialized on first run
    evaluate_summary_due(cfg, st, now=started_at, init_baseline_if_missing=True)

    # Ensure agy-triaged label exists ahead of live runs
    triaged_lid: str | None = None
    if not args.dry_run:
        triaged_lid = gmail.ensure_label(cfg.triaged_label)
        st["triaged_label_id"] = triaged_lid

    enabled_rules = [r for r in cfg.rules if r.enabled]
    messages, name_to_id, _, window_label = _fetch_candidate_messages(
        gmail,
        cfg,
        lookback_str=lookback_str,
        max_results=max_results,
        include_triaged=False,
    )

    # Collect per-rule matches
    work_items: list[tuple[EmailMessage, TriageRule, list[str]]] = []
    matched_msg_ids: set[str] = set()
    unmatched_brief: list[dict[str, str]] = []

    for msg in messages:
        fail_rec = failures.get(msg.id)
        if fail_rec and int(fail_rec.get("count", 0)) >= cfg.max_retries:
            continue

        matches = evaluate_message(msg, enabled_rules, match_policy=cfg.match_policy)
        if not matches:
            if cfg.summary.include_unmatched_overview:
                unmatched_brief.append(
                    {
                        "message_id": msg.id,
                        "received": msg.received_iso,
                        "sender": msg.from_header,
                        "subject": msg.subject,
                    }
                )
            continue

        matched_msg_ids.add(msg.id)
        for rule, reasons in matches:
            work_items.append((msg, rule, reasons))

    records: list[TriagedItemRecord] = []

    if args.dry_run:
        for msg, rule, reasons in work_items:
            records.append(
                TriagedItemRecord(
                    message_id=msg.id,
                    thread_id=msg.thread_id,
                    rule_id=rule.id,
                    rule_name=rule.name,
                    subject=msg.subject,
                    sender=msg.from_header,
                    received=msg.received_iso,
                    status="dry_run",
                    tagged=False,
                    summary="Dry run — matched rule; worker not launched and Gmail not modified.",
                    match_reasons=reasons,
                )
            )
    elif work_items:
        runner = AgentApiRunner()
        sem = asyncio.Semaphore(cfg.max_concurrency)

        async def _execute_one(
            msg: EmailMessage, rule: TriageRule, reasons: list[str]
        ) -> tuple[EmailMessage, TriageRule, list[str], WorkerResult]:
            async with sem:
                instruction_text = resolve_instruction_text(root, rule)
                result_file = state_dir(root) / "results" / run_id / f"{msg.id}_{rule.id}.json"
                res = await runner.execute_rule(
                    msg=msg,
                    rule=rule,
                    instruction_text=instruction_text,
                    workspace_dir=workspace_dir,
                    result_file=result_file,
                    model=rule.model or cfg.default_model,
                    timeout_seconds=cfg.worker_timeout_seconds,
                    account=cfg.account,
                )
                return msg, rule, reasons, res

        outcomes = await asyncio.gather(
            *(_execute_one(msg, rule, reasons) for msg, rule, reasons in work_items)
        )

        # Group results per message so agy-triaged is applied only when all matched rules succeed
        per_msg_all_ok: dict[str, bool] = {}
        for msg, _, _, res in outcomes:
            per_msg_all_ok[msg.id] = per_msg_all_ok.get(msg.id, True) and (res.status == "success")

        tagged_msgs: set[str] = set()
        for msg, rule, reasons, res in outcomes:
            tagged = False
            extra_actions = list(res.actions)
            if res.status == "success":
                try:
                    post_notes = _apply_post_actions(gmail, msg.id, rule, name_to_id)
                    extra_actions.extend(post_notes)
                except Exception as exc:
                    extra_actions.append(f"post_action warning: {exc}")

                if per_msg_all_ok.get(msg.id) and triaged_lid and msg.id not in tagged_msgs:
                    try:
                        gmail.add_label(msg.id, triaged_lid)
                        tagged_msgs.add(msg.id)
                        tagged = True
                        failures.pop(msg.id, None)
                    except Exception as exc:
                        res.status = "failed"
                        res.error = f"Failed to apply {cfg.triaged_label}: {exc}"
                elif msg.id in tagged_msgs:
                    tagged = True
            else:
                rec = failures.get(msg.id) or {"count": 0}
                rec["count"] = int(rec.get("count", 0)) + 1
                rec["last_error"] = res.error or res.summary
                rec["last_attempt"] = started_at.isoformat()
                failures[msg.id] = rec
                if rec["count"] >= cfg.max_retries and cfg.failed_label:
                    try:
                        flid = gmail.ensure_label(cfg.failed_label)
                        gmail.add_label(msg.id, flid)
                    except Exception:
                        pass

            records.append(
                TriagedItemRecord(
                    message_id=msg.id,
                    thread_id=msg.thread_id,
                    rule_id=rule.id,
                    rule_name=rule.name,
                    subject=msg.subject,
                    sender=msg.from_header,
                    received=msg.received_iso,
                    status=res.status,
                    tagged=tagged,
                    summary=res.summary,
                    actions=extra_actions,
                    conversation_id=res.conversation_id,
                    match_reasons=reasons,
                    follow_up_needed=res.follow_up_needed,
                    error=res.error,
                )
            )

    succeeded = sum(1 for r in records if r.status == "success")
    failed = sum(1 for r in records if r.status in ("failed", "timeout"))
    skipped = len(messages) - len(matched_msg_ids)

    run_log = RunLogData(
        run_id=run_id,
        started_at=started_at,
        lookback=lookback_str,
        window_start_label=window_label,
        scanned_count=len(messages),
        matched_count=len(matched_msg_ids),
        succeeded_count=succeeded,
        failed_count=failed,
        skipped_count=skipped,
        dry_run=bool(args.dry_run),
        items=records,
        unmatched_brief=unmatched_brief,
    )

    log_file: Path | None = None
    if cfg.log_empty_runs or len(records) > 0:
        log_file = write_run_log(root, run_log)

    if not args.dry_run:
        st["last_run_at"] = started_at.isoformat()
        st["last_run_log"] = str(log_file) if log_file else None
        save_state(root, st)
        save_failures(root, failures)

    triaged_headline = (
        f"{len(matched_msg_ids)} / {len(messages)} emails matched (dry run)"
        if args.dry_run
        else f"{succeeded} / {len(messages)} emails triaged"
    )
    summary_out = {
        "run_id": run_id,
        "dry_run": bool(args.dry_run),
        "email_triage_root": str(root),
        "lookback": lookback_str,
        "window_start": window_label,
        "triaged_summary": triaged_headline,
        "scanned": len(messages),
        "matched": len(matched_msg_ids),
        "succeeded": succeeded,
        "failed": failed,
        "skipped": skipped,
        "log_file": str(log_file) if log_file else None,
        "items": [
            {
                "rule_id": r.rule_id,
                "message_id": r.message_id,
                "subject": r.subject,
                "status": r.status,
                "tagged": r.tagged,
                "conversation_id": r.conversation_id,
                "summary": r.summary,
            }
            for r in records
        ],
    }

    if args.json:
        print(json.dumps(summary_out, ensure_ascii=False, indent=2))
    else:
        print(
            f"Run {run_id}: {triaged_headline} "
            f"(matched={len(matched_msg_ids)}, failed={failed}, skipped={skipped})"
        )
        if log_file:
            print(f"Log: {log_file}")
        if not records:
            print("No emails matched any enabled triage rules.")
        else:
            for r in records:
                print(f"  - [{r.rule_id}] {r.subject!r} -> {r.status} (tagged={r.tagged}): {r.summary}")
    return 0


def cmd_summary_check(args: argparse.Namespace) -> int:
    root = resolve_triage_root(args.root)
    cfg, errors = validate_config(root)
    if errors or cfg is None:
        print(json.dumps({"due": False, "errors": errors}))
        return 1
    st = load_state(root)
    result = evaluate_summary_due(
        cfg,
        st,
        force=bool(args.force),
        init_baseline_if_missing=not args.no_init_baseline,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_mark_summarized(args: argparse.Namespace) -> int:
    root = resolve_triage_root(args.root)
    cfg = load_config(root)
    tz = ZoneInfo(cfg.summary.timezone)
    now_local = datetime.datetime.now(tz)
    st = load_state(root)
    st["last_summary_slot"] = args.slot or now_local.isoformat()
    st["last_summary_at"] = now_local.isoformat()
    if args.summary_file:
        st["last_summary_file"] = str(Path(args.summary_file).expanduser().resolve())
    save_state(root, st)
    print(
        f"Marked summary complete: slot={st['last_summary_slot']}, at={st['last_summary_at']}"
    )
    return 0


def cmd_send_summary(args: argparse.Namespace) -> int:
    root = resolve_triage_root(args.root)
    cfg = load_config(root)
    body_file = Path(args.file).expanduser().resolve()
    if not body_file.is_file():
        print(f"Summary body file not found: {body_file}", file=sys.stderr)
        return 1
    gmail = GmailClient(account=cfg.account)
    target = args.to or cfg.summary.to or "self"
    tz = ZoneInfo(cfg.summary.timezone)
    default_subject = (
        f"{cfg.summary.subject_prefix} {datetime.datetime.now(tz).strftime('%Y-%m-%d %H:%M')}"
    )
    subject = args.subject or default_subject
    mode, detail = gmail.send_markdown_email(to=target, subject=subject, body_file=body_file)
    print(json.dumps({"delivery_status": mode, "to": target, "subject": subject, "detail": detail}))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="triage_engine.py",
        description="Deterministic Gmail triage matching & workspace-aware agentapi execution engine.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize EMAIL_TRIAGE_ROOT directory and triage.json")
    p_init.add_argument("--root", help="Target EMAIL_TRIAGE_ROOT path")
    p_init.add_argument("--timezone", default=DEFAULT_TIMEZONE, help="IANA timezone for summaries")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing triage.json")

    p_val = sub.add_parser("validate", help="Validate triage.json, regexes, and instruction_md paths")
    p_val.add_argument("--root", help="EMAIL_TRIAGE_ROOT path")

    p_rules = sub.add_parser("rules", help="Inspect configured rules")
    rules_sub = p_rules.add_subparsers(dest="rules_cmd", required=True)
    p_rl = rules_sub.add_parser("list", help="List rules ordered by priority")
    p_rl.add_argument("--root", help="EMAIL_TRIAGE_ROOT path")
    p_rl.add_argument("--json", action="store_true")

    p_status = sub.add_parser("status", help="Show triage root status, rule counts, and next summary slot")
    p_status.add_argument("--root", help="EMAIL_TRIAGE_ROOT path")
    p_status.add_argument("--json", action="store_true")

    p_run = sub.add_parser("run", help="Run a triage cycle (fetch, match, execute, tag, log)")
    p_run.add_argument("--root", help="EMAIL_TRIAGE_ROOT path")
    p_run.add_argument("--workspace", help="Workspace root bound to agentapi executors")
    p_run.add_argument("--lookback", help="Override lookback window (HH:MM:SS)")
    p_run.add_argument("--max", type=int, help="Override max_messages_per_run")
    p_run.add_argument("--dry-run", action="store_true", help="Match only; do not dispatch or mutate Gmail")
    p_run.add_argument("--json", action="store_true")

    p_test = sub.add_parser("test-rule", help="Dry-run a rule against recent Gmail messages")
    p_test.add_argument("--root", help="EMAIL_TRIAGE_ROOT path")
    group = p_test.add_mutually_exclusive_group(required=True)
    group.add_argument("--rule", help="Rule ID to test")
    group.add_argument("--all", action="store_true", help="Test all enabled rules")
    p_test.add_argument("--lookback", help="Lookback window in HH:MM:SS (e.g. 168:00:00)")
    p_test.add_argument("--max", type=int, help="Max Gmail messages to scan")
    p_test.add_argument("--include-triaged", action="store_true", help="Include already-triaged messages")
    p_test.add_argument("--json", action="store_true")

    p_sc = sub.add_parser("summary-check", help="Check if a scheduled summary slot is due")
    p_sc.add_argument("--root", help="EMAIL_TRIAGE_ROOT path")
    p_sc.add_argument("--force", action="store_true", help="Force due=true regardless of schedule")
    p_sc.add_argument("--no-init-baseline", action="store_true")

    p_ms = sub.add_parser("mark-summarized", help="Record a completed summary slot in state.json")
    p_ms.add_argument("--root", help="EMAIL_TRIAGE_ROOT path")
    p_ms.add_argument("--slot", help="ISO timestamp of the completed schedule slot")
    p_ms.add_argument("--summary-file", help="Path to written summary Markdown file")

    p_ss = sub.add_parser("send-summary", help="Email a Markdown summary file via Gmail CLI")
    p_ss.add_argument("--root", help="EMAIL_TRIAGE_ROOT path")
    p_ss.add_argument("--file", required=True, help="Markdown file to send as email body")
    p_ss.add_argument("--subject", help="Email subject override")
    p_ss.add_argument("--to", help="Recipient email or 'self'")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "init":
        return cmd_init(args)
    if args.command == "validate":
        return cmd_validate(args)
    if args.command == "rules" and args.rules_cmd == "list":
        return cmd_rules_list(args)
    if args.command == "status":
        return cmd_status(args)
    if args.command == "test-rule":
        return cmd_test_rule(args)
    if args.command == "run":
        return asyncio.run(_run_triage_async(args))
    if args.command == "summary-check":
        return cmd_summary_check(args)
    if args.command == "mark-summarized":
        return cmd_mark_summarized(args)
    if args.command == "send-summary":
        return cmd_send_summary(args)
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
