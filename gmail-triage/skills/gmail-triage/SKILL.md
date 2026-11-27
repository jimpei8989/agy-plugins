---
name: gmail-triage
description: >-
  Run rule-based Gmail triage cycles, dry-run checks, inspect triage logs and
  status, and manage scheduled Gmail digest summaries under EMAIL_TRIAGE_ROOT.
  Use when asked to triage Gmail, run or dry-run email triage, initialize
  EMAIL_TRIAGE_ROOT, check triage status/logs, or send a triage summary.
---

# Gmail Triage (`gmail-triage`)

Deterministic rule matching in pure Python 3 stdlib combined with workspace-aware `agentapi` workers that execute rule instructions with full workspace context.

> **Important**: Replace `<SKILL_DIR>` below with the absolute path to the folder containing this `SKILL.md` file.

## Prerequisites

1. The `gmail` plugin CLI must be available on `PATH` (if `command -v gmail` fails, run the `gmail` skill setup script once).
2. `EMAIL_TRIAGE_ROOT` should point to your triage directory (resolved automatically from `--root`, `$EMAIL_TRIAGE_ROOT`, `<workspace>/.agents/rules/gmail-triage.md`, `<workspace>/email-triage`, or `$PLUGIN_DATA`).

## Core Commands

### 1. Initialize `EMAIL_TRIAGE_ROOT`

Creates `triage.json`, `instructions/`, `logs/`, `summaries/`, and `.state/`:

```bash
python3 -B <SKILL_DIR>/scripts/triage_engine.py init --root "$EMAIL_TRIAGE_ROOT" --timezone "Asia/Taipei"
```

### 2. Validate Configuration

Checks `triage.json` schema, `lookback` (`HH:MM:SS`), regex syntax, `instruction_md` files, and summary schedule:

```bash
python3 -B <SKILL_DIR>/scripts/triage_engine.py validate --root "$EMAIL_TRIAGE_ROOT"
```

### 3. Run a Triage Cycle (Layer-3 Subagent Flow vs Standalone CLI)

For scheduled or interactive runs inside Antigravity, delegate to Layer-2 **`gmail-triage-runner`** via `invoke_subagent` with timestamped `Role: "Gmail Triage Runner (YYYY-MM-DD HH:MM)"` and `EMAIL_TRIAGE_ROOT` in its prompt. It runs:

1. `prepare` — deterministic matching & in-flight lease claiming (writes the empty log immediately and exits when 0 emails match):
   ```bash
   python3 -B <SKILL_DIR>/scripts/triage_engine.py prepare --root "$EMAIL_TRIAGE_ROOT" --workspace "$PWD" --json
   ```
2. Parallel Layer-3 `gmail-triage-executor` subagents via `invoke_subagent` (nested under `Gmail Triage Runner` with full workspace context).
3. `finalize` — reads worker result JSONs, tags `agy-triaged` + `post_actions` on success, releases in-flight leases, and writes the per-run Markdown log:
   ```bash
   python3 -B <SKILL_DIR>/scripts/triage_engine.py finalize --root "$EMAIL_TRIAGE_ROOT" --run-id "<RUN_ID>" --json
   ```

For headless / standalone CLI execution (using workspace-bound `agentapi` conversations instead of nested Layer-3 subagents):

```bash
# Dry-run (matches rules, writes dry-run log, never launches workers or modifies Gmail)
python3 -B <SKILL_DIR>/scripts/triage_engine.py prepare --root "$EMAIL_TRIAGE_ROOT" --workspace "$PWD" --dry-run

# Standalone agentapi run
python3 -B <SKILL_DIR>/scripts/triage_engine.py run --root "$EMAIL_TRIAGE_ROOT" --workspace "$PWD"
```

Optional overrides:
- `--lookback HH:MM:SS` — Override the default `01:00:00` lookback window (e.g., `--lookback 24:00:00`).
- `--max N` — Override `max_messages_per_run`.
- `--json` — Emit machine-readable JSON output.

### 4. Inspect Status & Summary Schedule

```bash
python3 -B <SKILL_DIR>/scripts/triage_engine.py status --root "$EMAIL_TRIAGE_ROOT"
python3 -B <SKILL_DIR>/scripts/triage_engine.py summary-check --root "$EMAIL_TRIAGE_ROOT"
```

### 5. Send & Mark a Manual Summary

```bash
python3 -B <SKILL_DIR>/scripts/triage_engine.py send-summary \
  --root "$EMAIL_TRIAGE_ROOT" \
  --file "$EMAIL_TRIAGE_ROOT/summaries/YYYY-MM-DD_HH-MM-SS.md"

python3 -B <SKILL_DIR>/scripts/triage_engine.py mark-summarized \
  --root "$EMAIL_TRIAGE_ROOT" \
  --slot "<ISO_SLOT>" \
  --summary-file "$EMAIL_TRIAGE_ROOT/summaries/YYYY-MM-DD_HH-MM-SS.md"
```

## Notes

- **No auto-downloads**: The engine only inspects attachment metadata (`filename`, `mimeType`, `attachmentId`, `size`) for matching. Downloading attachments is decided and executed solely by the rule's `agentapi` worker.
- **Always logs**: Every run writes `$EMAIL_TRIAGE_ROOT/logs/YYYY-MM-DD/YYYY-MM-DD_HH-MM-SS.md`, recording `"No emails matched any enabled triage rules."` when zero messages match.
- **To create or edit rules**, activate the `gmail-triage-rules` skill.
