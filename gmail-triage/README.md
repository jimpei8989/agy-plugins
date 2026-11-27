# `gmail-triage` — Antigravity Gmail Triage Plugin

Rule-based Gmail triage automation for Google Antigravity (`agy`). Designed to run every 30 minutes via `agy-crontabs`, match untriaged emails deterministically in pure Python 3 stdlib, execute rule instructions via workspace-aware `agentapi` worker conversations, tag completed emails with `agy-triaged`, write per-run Markdown logs, and deliver scheduled digest summaries to Gmail via a native completion hook.

## Features

- **3-layer subagent hierarchy (zero sidebar clutter)**:
  - **Layer 1 (Cron / caller)**: Invokes `gmail-triage-runner` with a timestamped role (`Gmail Triage Runner (YYYY-MM-DD HH:MM)`).
  - **Layer 2 (`gmail-triage-runner`)**: Runs deterministic Python matching (`prepare`), dispatches Layer-3 executors **in parallel** for matched emails, and runs deterministic tagging/logging (`finalize`). Zero-match ticks finish in one step.
  - **Layer 3 (`gmail-triage-executor`)**: Nested directly under `Gmail Triage Runner` with full workspace context (`inheritCustomizations: true`, `inheritMcp: true`), executing each rule's `instruction` / `instruction_md` (updating workspace docs, decrypting PDFs, replying via Gmail, etc.).
- **Deterministic code matching & concurrency safety**: Supports `from`, `to`, `cc`, `subject` (`title`), `has_attachment`, `attachment_filename`, `has_label`, `exclude_label`, and `body_regex` using regex (`/expr/i`, `regex:...`), glob (`*`, `?`, `glob:...`), or substring matching, protected by TTL in-flight leases (`.state/in_flight.json`) so overlapping runs never double-process the same email.
- **No automatic attachment downloads**: The matching script inspects attachment metadata only; each rule's Layer-3 executor decides whether and how to download attachments.
- **Idempotent labeling & retry protection**: Automatically creates and applies `agy-triaged` only after worker success; skips already-tagged emails; tracks failures up to `max_retries` before tagging `agy-triage-failed`.
- **Always-on structured logging**: Writes `$EMAIL_TRIAGE_ROOT/logs/YYYY-MM-DD/YYYY-MM-DD_HH-MM-SS.md` on every run with `X / N emails triaged` (including zero-match runs).
- **Rule authoring skill (`gmail-triage-rules`)**: Create, edit, validate, and dry-run test rules against recent Gmail messages.
- **Native completion hook (`hooks.json`)**: Waits until `fullyIdle` is true, then summarizes triage logs on scheduled clock times (default `09:00` and `21:00`, or configurable `interval_hours`), saves a Markdown copy to `summaries/`, and emails the digest via Gmail.

## Prerequisites

- Google Antigravity App (`agentapi` + Language Server).
- Installed and signed-in `gmail` plugin CLI.
- Python 3.9+ (standard library only — no `pip` or `venv` required).
- Optional: `agy-crontabs` for recurring 30-minute scheduling.

## Installation

### Workspace-Scoped Install (Recommended for workspace-bound workflows)

```bash
ln -s /path/to/agy-plugins/gmail-triage /path/to/workspace/.agents/plugins/gmail-triage
```

### Global Install (Available in all workspaces)

```bash
ln -s /path/to/agy-plugins/gmail-triage ~/.gemini/config/plugins/gmail-triage
```

## Quick Setup

1. **Declare `EMAIL_TRIAGE_ROOT`** (optional — add `.agents/rules/gmail-triage.md` in your workspace):
   ```markdown
   # Gmail Triage Workspace Configuration

   - `EMAIL_TRIAGE_ROOT`: `email-triage`
   ```
   Resolution order: `--root` → `$EMAIL_TRIAGE_ROOT` → `.agents/rules/gmail-triage.md` → `<workspace>/email-triage` (if `triage.json` exists) → `$PLUGIN_DATA`.

2. **Initialize `EMAIL_TRIAGE_ROOT`**:
   ```bash
   python3 -B <plugin>/skills/gmail-triage/scripts/triage_engine.py init --root "$EMAIL_TRIAGE_ROOT" --timezone "Asia/Taipei"
   ```

3. **Add a 30-minute cron job** in `<workspace>/crontab.json`:
   ```json
   {
     "name": "gmail-triage",
     "cron": "*/30 * * * *",
     "reuse_conversation": true,
     "instruction_md": "automations/gmail-triage.md",
     "enabled": true
   }
   ```

4. **Create rules** by asking your agent (using the `gmail-triage-rules` skill) to add and dry-run test rules in `$EMAIL_TRIAGE_ROOT/triage.json`.

## `EMAIL_TRIAGE_ROOT` Layout

```text
$EMAIL_TRIAGE_ROOT/
├── triage.json                              # Rules, lookback (HH:MM:SS), label & summary settings
├── instructions/                            # Referenced instruction_md Markdown runbooks
│   └── <rule-id>.md
├── logs/
│   └── YYYY-MM-DD/
│       └── YYYY-MM-DD_HH-MM-SS.md           # Per-run Markdown log (always written)
├── summaries/
│   └── YYYY-MM-DD_HH-MM-SS.md               # Consolidated scheduled summary digests
└── .state/                                  # Runtime state (git-ignorable)
    ├── state.json
    ├── failures.json
    └── results/<run_id>/<msg_id>_<rule_id>.json
```

## `triage.json` Reference

```json
{
  "version": 1,
  "triaged_label": "agy-triaged",
  "failed_label": "agy-triage-failed",
  "account": null,
  "lookback": "01:00:00",
  "max_messages_per_run": 30,
  "base_query": "-in:trash -in:spam",
  "default_model": "flash",
  "max_concurrency": 3,
  "worker_timeout_seconds": 300,
  "max_retries": 3,
  "match_policy": "first",
  "log_empty_runs": true,
  "summary": {
    "enabled": true,
    "schedule_times": ["09:00", "21:00"],
    "timezone": "Asia/Taipei",
    "delivery": "gmail",
    "to": "self",
    "subject_prefix": "[Gmail Triage Summary]",
    "notify_empty": true,
    "include_unmatched_overview": false,
    "instruction_md": null
  },
  "rules": [
    {
      "id": "flight-updates",
      "name": "Flight Confirmations & Updates",
      "enabled": true,
      "priority": 10,
      "match": {
        "subject": "/(flight|itinerary|boarding pass|電子機票)/i"
      },
      "instruction_md": "instructions/flight-updates.md",
      "model": "flash",
      "post_actions": {
        "add_labels": [],
        "mark_read": false,
        "archive": false
      }
    }
  ]
}
```

### Summary Scheduling Modes

- **Clock-based (`schedule_times`)**: e.g. `["09:00", "21:00"]` in `summary.timezone`. Fires on the first triage run at or after each scheduled slot.
- **Rolling interval (`interval_hours`)**: Set `"schedule_times": []` and `"interval_hours": 6` to summarize every `N` hours instead.
- **Delivery (`delivery`)**: `"gmail"` emails the Markdown digest to `summary.to` (`"self"` auto-resolves via `gmail readonly sendas --json`; gracefully falls back to a Gmail draft if `AGY_UNATTENDED` blocks direct sends). Set `"conversation_only"` to keep digests inside the cron thread only.
