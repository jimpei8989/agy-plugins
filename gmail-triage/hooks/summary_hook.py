#!/usr/bin/env python3
"""Antigravity lifecycle hook for scheduled gmail-triage summaries.

Handles:
  - PostToolUse (matcher: invoke_subagent): records parent conversationId when
    `gmail-triage-runner` is invoked.
  - Stop: fast-exits ({}) for all non-triage conversations and continuation turns;
    when a triage session completes and a scheduled summary slot (e.g. 09:00 or
    21:00) is due, returns `{"decision": "continue", "reason": ...}` so the parent
    conversation consolidates the logs, emails the digest via Gmail, and marks
    the slot summarized.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "skills" / "gmail-triage" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from config import default_plugin_data_dir, resolve_triage_root, validate_config
from logger import evaluate_summary_due, load_state

_PROMPT_ROOT_RE = re.compile(
    r"EMAIL_TRIAGE_ROOT\s*[:=]\s*[`'\"]?([^\s`'\",;]+)[`'\"]?"
)
_SESSION_TTL_SECONDS = 86400


def _sessions_file() -> Path:
    return default_plugin_data_dir() / "hook_sessions.json"


def _load_sessions() -> dict[str, dict[str, Any]]:
    path = _sessions_file()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_sessions(sessions: dict[str, dict[str, Any]]) -> None:
    path = _sessions_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    pruned = {
        k: v
        for k, v in sessions.items()
        if isinstance(v, dict) and now - float(v.get("recorded_at", 0)) < _SESSION_TTL_SECONDS
    }
    tmp = path.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(pruned, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _handle_post_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    tool_call = payload.get("toolCall") or {}
    if tool_call.get("name") != "invoke_subagent":
        return {}
    args = tool_call.get("args") or {}
    type_name = str(args.get("TypeName") or args.get("typeName") or "").strip()
    if type_name != "gmail-triage-runner":
        return {}

    conv_id = str(payload.get("conversationId") or "").strip()
    if not conv_id:
        return {}

    cwd = str(payload.get("cwd") or "").strip() or None
    prompt = str(args.get("Prompt") or args.get("prompt") or "")
    m = _PROMPT_ROOT_RE.search(prompt)
    explicit_root = m.group(1) if m else None
    resolved_root = resolve_triage_root(cli_root=explicit_root, cwd=cwd)

    sessions = _load_sessions()
    sessions[conv_id] = {
        "root": str(resolved_root),
        "cwd": cwd,
        "recorded_at": time.time(),
    }
    _save_sessions(sessions)
    return {}


def _build_continuation_prompt(
    *,
    root: Path,
    engine_path: Path,
    due_info: dict[str, Any],
    summary_instruction: str | None,
) -> str:
    log_files = due_info.get("log_files") or []
    log_block = (
        "\n".join(f"- `{p}`" for p in log_files)
        if log_files
        else "- (No run log files found in this window.)"
    )
    slot = due_info.get("slot") or ""
    window_start = due_info.get("window_start") or "(beginning)"
    window_end = due_info.get("window_end") or ""
    out_file = due_info.get("summary_output_path") or ""
    delivery = due_info.get("delivery") or "gmail"
    subject_prefix = due_info.get("subject_prefix") or "[Gmail Triage Summary]"
    to_addr = due_info.get("to") or "self"

    custom_section = (
        f"\nAdditional summary instructions:\n{summary_instruction}\n"
        if summary_instruction
        else ""
    )

    delivery_step = (
        f"4. Send the summary to Gmail (`to: {to_addr}`) by running:\n"
        f"   ```bash\n"
        f'   python3 -B "{engine_path}" send-summary --root "{root}" '
        f'--file "{out_file}" --subject "{subject_prefix} {slot[:16].replace("T", " ")}"\n'
        f"   ```\n"
        if delivery == "gmail"
        else "4. Delivery is set to `conversation_only` (do not send an email).\n"
    )

    return (
        f"Scheduled Gmail Triage Summary is due (slot `{slot}`, window `{window_start}` -> `{window_end}`).\n\n"
        f"Complete the following steps unattended (do not ask clarifying questions):\n"
        f"1. Read all triage run logs from this window:\n{log_block}\n"
        f"2. Compose a clean, concise Markdown digest grouped by: **Action Needed / Follow-ups**, "
        f"**Triaged Summary** (grouped by rule with counts and highlights), **Failures / Retries** (if any), "
        f"and overall run statistics including **`X / N emails triaged`** (total triaged out of scanned across all runs). "
        f"If zero emails matched across the window, write a brief status summary stating `0 / N emails triaged` and that no emails matched.{custom_section}\n"
        f"3. Save the Markdown digest to `{out_file}`.\n"
        f"{delivery_step}"
        f"5. Record completion of this summary slot by running:\n"
        f"   ```bash\n"
        f'   python3 -B "{engine_path}" mark-summarized --root "{root}" '
        f'--slot "{slot}" --summary-file "{out_file}"\n'
        f"   ```\n"
        f"6. Reply concisely with the digest highlights and delivery status."
    )


def _handle_stop(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("continuationActive"):
        return {}
    # Wait until background subagents (e.g., Gmail Triage Runner) have finished
    # before consuming the session and evaluating the summary window.
    if payload.get("fullyIdle") is False:
        return {}
    term_reason = str(payload.get("terminationReason") or "")
    if term_reason and term_reason != "NO_TOOL_CALL":
        return {}

    conv_id = str(payload.get("conversationId") or "").strip()
    if not conv_id:
        return {}

    sessions = _load_sessions()
    entry = sessions.pop(conv_id, None)
    if entry is None:
        return {}
    _save_sessions(sessions)

    root = Path(entry["root"])
    cfg, errors = validate_config(root)
    if errors or cfg is None:
        return {}

    st = load_state(root)
    due_info = evaluate_summary_due(cfg, st, init_baseline_if_missing=True)
    if not due_info.get("due"):
        return {}

    summary_instruction: str | None = None
    if cfg.summary.instruction_md:
        sp = Path(cfg.summary.instruction_md)
        if not sp.is_absolute():
            sp = (root / sp).resolve()
        if sp.is_file():
            summary_instruction = sp.read_text(encoding="utf-8").strip()

    reason = _build_continuation_prompt(
        root=root,
        engine_path=SCRIPTS_DIR / "triage_engine.py",
        due_info=due_info,
        summary_instruction=summary_instruction,
    )
    return {"decision": "continue", "reason": reason}


def handle_payload(payload: dict[str, Any]) -> dict[str, Any]:
    event = str(payload.get("hookEventName") or "")
    if event == "PostToolUse":
        return _handle_post_tool_use(payload)
    if event == "Stop":
        return _handle_stop(payload)
    return {}


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        print("{}")
        return 0

    try:
        out = handle_payload(payload if isinstance(payload, dict) else {})
    except Exception:
        out = {}

    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
