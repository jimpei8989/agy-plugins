# Design & Architecture (`gmail-triage`)

This document records the architectural decisions, runtime contracts, and engineering trade-offs behind the **`gmail-triage`** Antigravity plugin.

---

## 1. Goals & Design Principles

1. **Deterministic Control Plane, Agentic Data Plane**: Fetching emails, skipping already-tagged messages, evaluating match rules, applying `agy-triaged`, writing run logs, and tracking scheduled summary slots must execute deterministically in pure Python 3 stdlib code — never left to LLM prompt adherence. Conversely, executing each rule's business logic (`instruction` / `instruction_md`) is delegated to full Antigravity worker conversations via `agentapi`.
2. **Two-Tier Context Boundary**:
   - **Polling & matching (`gmail-triage-runner`)** runs isolated (`inheritCustomizations: false`, `inheritMcp: false`, narrow tools) so 30-minute cron ticks stay fast, cheap, and immune to unrelated workspace instructions.
   - **Triage executors (`agentapi` workers)** run bound to the real workspace `projectId`, giving them full access to workspace rules, skills, plugins, and files (e.g., updating travel itineraries or decrypting bank statements).
3. **Zero Automatic Attachment Downloads**: `matcher.py` inspects MIME part headers/metadata (`filename`, `mimeType`, `attachmentId`, `size`) only. Attachment download decisions belong exclusively to the rule's `agentapi` executor.
4. **Pure Python 3 Stdlib & Portable by Default**: Zero `venv`/`pip` dependencies, zero hardcoded host paths or personal addresses, works as either a workspace-scoped (`.agents/plugins/gmail-triage`) or global (`~/.gemini/config/plugins/gmail-triage`) plugin.

---

## 2. System Flow

```mermaid
flowchart TD
  Cron["agy-crontabs (*/30 * * * *)\nautomations/gmail-triage.md"]
  Runner["gmail-triage-runner subagent\n(inheritCustomizations: false)"]
  Engine["triage_engine.py\n(pure Python 3 stdlib)"]
  Gmail["gmail CLI\n(readonly search/get, mutate add-label/send)"]
  Workers["agentapi Worker Conversations\n(bound to workspace projectId)"]
  Logs["EMAIL_TRIAGE_ROOT/logs/YYYY-MM-DD/\nYYYY-MM-DD_HH-MM-SS.md"]
  Hook["hooks.json -> hooks/summary_hook.py\n(PostToolUse + Stop)"]
  Digest["EMAIL_TRIAGE_ROOT/summaries/\n+ Gmail Digest"]

  Cron -- "invoke_subagent (+ EMAIL_TRIAGE_ROOT)" --> Runner
  Runner -- "run_command" --> Engine
  Engine -- "Search -label:agy-triaged after:now-lookback" --> Gmail
  Engine -- "Match rules in code (skip unmatched)" --> Engine
  Engine -- "Dispatch matched rules (bounded concurrency)" --> Workers
  Workers -- "Write .state/results/<run>/<msg>_<rule>.json" --> Engine
  Engine -- "Tag agy-triaged on success" --> Gmail
  Engine -- "Always write run log" --> Logs
  Runner -- "Brief status reply" --> Cron
  Cron -- "PostToolUse records convId" --> Hook
  Cron -- "Stop checks 09:00/21:00 slot" --> Hook
  Hook -. "decision: continue (when slot due)" .-> Cron
  Cron -. "Consolidate logs -> save & email" .-> Digest
```

---

## 3. Key Design Decisions & Trade-Offs

### 3.1 Why `agentapi` Workers Instead of Nested `invoke_subagent`?
- Antigravity's `inheritCustomizations: false` clears the subagent's available subagents list and strips workspace rules/skills.
- Launching rule executors from Python via `ConversationService/CreateConversation` (with `agentapi new-conversation` fallback) bound to the real workspace `projectId` solves both requirements simultaneously:
  1. The polling subagent (`gmail-triage-runner`) remains completely isolated and lightweight.
  2. Each matched email gets an auditable, clickable Antigravity conversation (`conversation://<id>`) with full workspace rules, skills, and plugins.
  3. Post-completion labeling (`agy-triaged`), `post_actions`, failure/retry accounting, and log generation happen deterministically in Python after polling `GetConversation` to idle.

### 3.2 Structured Worker Output Contract + Transcript Fallback
Rather than scraping raw LLM prose to determine whether a worker succeeded, `agentapi_runner.py` injects a unique per-item path `$EMAIL_TRIAGE_ROOT/.state/results/<run_id>/<msg_id>_<rule_id>.json` and asks the worker to write `{status, summary, actions, follow_up_needed}`. If a worker finishes without writing the file, `agentapi_runner.py` falls back to reading the last assistant text from the worker's `transcript.jsonl`.

### 3.3 `HH:MM:SS` Lookback Window (Default `01:00:00`)
- Using `"01:00:00"` (2× the 30-minute crontab cadence) ensures a missed or delayed tick never drops an email, while `-label:agy-triaged` guarantees zero duplicate processing.
- Unmatched emails are intentionally **not** tagged `agy-triaged` so newly added rules or manual inbox review remain unaffected.

### 3.4 Failure & Retry Isolation
- If a worker fails or times out, `agy-triaged` is **not** applied so transient errors retry on the next 30-minute tick.
- To prevent a permanently broken rule from retrying indefinitely, `.state/failures.json` tracks consecutive failures per `message_id`. Once `count >= max_retries` (default `3`), the message is skipped on future runs and optionally labeled `agy-triage-failed` so it surfaces clearly in the scheduled summary.

### 3.5 Native `hooks.json` Completion Hook (`PostToolUse` + `Stop`)
- Because Antigravity executes plugin `hooks.json` handlers synchronously on every conversation turn, `hooks/summary_hook.py` uses a two-step session filter:
  1. `PostToolUse` (`matcher: "invoke_subagent"`) records the parent `conversationId` in `$PLUGIN_DATA/hook_sessions.json` **only** when `TypeName == "gmail-triage-runner"`.
  2. `Stop` immediately exits with `{}` (~2–5 ms) for any conversation not in `hook_sessions.json` or when `continuationActive` is `true` (preventing continuation loops).
- When a triage conversation finishes and a scheduled slot (e.g., `09:00` or `21:00` in `summary.timezone`, or rolling `interval_hours`) has crossed since `state.last_summary_slot`, `Stop` returns `{"decision": "continue", "reason": "..."}`. The parent cron conversation then reads the window's logs, writes `summaries/YYYY-MM-DD_HH-MM-SS.md`, emails it via `triage_engine.py send-summary` (resolving `to: "self"` via `gmail readonly sendas --json` and falling back to `create-draft` only if `AGY_UNATTENDED` blocks direct sends), and records completion via `mark-summarized`.
- On a brand-new installation, `evaluate_summary_due` initializes `last_summary_slot` to the most recent past slot so installing mid-day cleanly waits until the next scheduled slot (e.g., `21:00`) rather than firing an unexpected digest immediately.
