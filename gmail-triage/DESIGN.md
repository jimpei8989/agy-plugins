# Design & Architecture (`gmail-triage`)

This document records the architectural decisions, runtime contracts, and engineering trade-offs behind the **`gmail-triage`** Antigravity plugin.

---

## 1. Goals & Design Principles

1. **Deterministic Control Plane, Agentic Data Plane**: Fetching emails, skipping already-tagged or in-flight messages, evaluating match rules, applying `agy-triaged`, writing run logs, and tracking scheduled summary slots execute deterministically in pure Python 3 stdlib code — never left to LLM prompt adherence. Executing each rule's business logic (`instruction` / `instruction_md`) is delegated to workspace-aware Layer-3 subagents.
2. **True 3-Layer Subagent Hierarchy (Zero Sidebar Clutter)**:
   - **Layer 1 (Cron / caller conversation)** invokes **`Gmail Triage Runner (YYYY-MM-DD HH:MM)`** (`gmail-triage-runner`).
   - **Layer 2 (`gmail-triage-runner`)** has a strictly narrowed toolset (`run_command`, `read_file`, `invoke_subagent`, `send_message`), runs `triage_engine.py prepare`, dispatches Layer-3 `gmail-triage-executor` subagents **in parallel** for matched emails, and runs `triage_engine.py finalize`.
   - **Layer 3 (`gmail-triage-executor`)** runs nested directly under `Gmail Triage Runner` with full workspace context (`inheritCustomizations: true`, `inheritMcp: true`), avoiding top-level sidebar conversation spam.
3. **Zero Automatic Attachment Downloads**: `matcher.py` inspects MIME part headers/metadata (`filename`, `mimeType`, `attachmentId`, `size`) only. Attachment download decisions belong exclusively to the Layer-3 executor.
4. **Concurrency & Duplicate Protection**:
   - TTL in-flight leases (`.state/in_flight.json`) prevent overlapping manual/cron runs from concurrently executing the same `(message_id, rule_id)`.
   - In standalone CLI `run` mode (`agentapi_runner.py`), `launch_conversation()` parses nested `payload["conversation"]["id"]` and refuses to fall back to `agentapi new-conversation` after an HTTP 200 `CreateConversation` response.
5. **Pure Python 3 Stdlib & Portable by Default**: Zero `venv`/`pip` dependencies, zero hardcoded host paths or personal addresses, works as either a workspace-scoped (`.agents/plugins/gmail-triage`) or global (`~/.gemini/config/plugins/gmail-triage`) plugin.

---

## 2. System Flow

```mermaid
flowchart TD
  Cron["Layer 1: agy-crontabs (*/30 * * * *)\nautomations/gmail-triage.md"]
  Runner["Layer 2: Gmail Triage Runner (YYYY-MM-DD HH:MM)\n(narrow tools: run_command, read_file, invoke_subagent, send_message)"]
  Prepare["triage_engine.py prepare\n(fetch, match, claim in-flight leases)"]
  Exec1["Layer 3: gmail-triage-executor #1\n(parallel, full workspace context)"]
  Exec2["Layer 3: gmail-triage-executor #2\n(parallel, full workspace context)"]
  Finalize["triage_engine.py finalize\n(tag agy-triaged, release leases, write log)"]
  Logs["EMAIL_TRIAGE_ROOT/logs/YYYY-MM-DD/\nYYYY-MM-DD_HH-MM-SS.md"]
  Hook["hooks.json -> hooks/summary_hook.py\n(PostToolUse + Stop with fullyIdle guard)"]
  Digest["EMAIL_TRIAGE_ROOT/summaries/\n+ Gmail Digest"]

  Cron -- "invoke_subagent" --> Runner
  Runner -- "1. Match in code" --> Prepare
  Prepare -- "0 matches: write empty log & exit" --> Logs
  Prepare -- "≥1 matches: prompt files + manifest" --> Runner
  Runner -- "2. Parallel invoke_subagent" --> Exec1
  Runner -- "2. Parallel invoke_subagent" --> Exec2
  Exec1 -- "result JSON" --> Finalize
  Exec2 -- "result JSON" --> Finalize
  Runner -- "3. Finalize" --> Finalize
  Finalize --> Logs
  Runner -- "X / N emails triaged" --> Cron
  Cron -- "Stop (fullyIdle: true)" --> Hook
  Hook -. "decision: continue (at 09:00 / 21:00)" .-> Cron
  Cron -. "Consolidate logs -> save & email" .-> Digest
```

---

## 3. Key Design Decisions & Trade-Offs

### 3.1 Why Layer-3 `invoke_subagent` (`prepare` → parallel `gmail-triage-executor` → `finalize`) Over `agentapi`?
- `agentapi new-conversation` and `ConversationService/CreateConversation` always create **top-level conversations** (`parentConversationId: ""`), cluttering the left sidebar.
- Antigravity's `invoke_subagent` creates true nested child subagents (`parentConversationId: <runner_id>`) grouped cleanly beneath `Gmail Triage Runner (YYYY-MM-DD HH:MM)`.
- Because Antigravity hides `Available subagents` when `inheritCustomizations: false`, `gmail-triage-runner` enables `inheritCustomizations: true` strictly so it can invoke `gmail-triage-executor`, while restricting its `tools` to `[run_command, read_file, invoke_subagent, send_message]` and keeping all matching/labeling/logging in Python.
- Standalone `triage_engine.py run` (`agentapi_runner.py`) remains available for headless CLI invocations outside an agent session.

### 3.2 Prompt Files & Structured Worker Output Contract
- `prepare` writes each matched task's full rendered prompt (email metadata, body, attachment metadata, rule instructions, and `result_file` path) to `.state/runs/<run_id>/<msg_id>_<rule_id>.prompt.md`.
- `Gmail Triage Runner` passes only the `prompt_file` and `result_file` paths to each Layer-3 `gmail-triage-executor` in parallel, keeping Layer-2 context minimal even when many large emails match in one tick.
- `finalize` reads each structured `result_file` JSON (with `transcript.jsonl` fallback via `--worker-map`) before deterministically applying `agy-triaged`.

### 3.3 Concurrency Protection (`.state/in_flight.json` + Safe RPC Fallback)
- `prepare` and `run` claim per-`(message_id, rule_id)` leases in `.state/in_flight.json` (TTL = `worker_timeout_seconds + 60`). Overlapping manual or scheduled runs skip any message currently leased in-flight; `finalize` (and `run`'s `finally` block) releases leases immediately upon completion.
- `agentapi_runner.py` parses `payload["conversation"]["id"]` (in addition to top-level `id`/`conversationId`) and never falls through to `agentapi new-conversation` after an HTTP 200 `CreateConversation` response.

### 3.4 Native `hooks.json` Completion Hook (`PostToolUse` + `Stop` with `fullyIdle`)
- `PostToolUse` (`matcher: "invoke_subagent"`) records the parent `conversationId` in `$PLUGIN_DATA/hook_sessions.json` only when `TypeName == "gmail-triage-runner"`.
- `Stop` immediately exits with `{}` (~2–5 ms) when `continuationActive` is `true`, when `fullyIdle` is `false` (ensuring the parent waits for `Gmail Triage Runner` to finish before evaluating the summary window!), or when `conversationId` is not a triage session.
- Once `fullyIdle` is `true` and a scheduled slot (`09:00` / `21:00` or `interval_hours`) has crossed `state.last_summary_slot`, `Stop` returns `{"decision": "continue", "reason": "..."}` so the cron conversation consolidates the window's logs, saves `summaries/YYYY-MM-DD_HH-MM-SS.md`, emails it via `triage_engine.py send-summary`, and runs `mark-summarized`.
