# Gmail Triage Plugin Conventions

This plugin provides rule-based Gmail triage with deterministic Python matching, parallel Layer-3 subagent execution, `agy-triaged` labeling, structured Markdown logs, and a completion-hook summary digest.

## Configuration Root (`EMAIL_TRIAGE_ROOT`)

- All triage configuration, instruction files, logs, and summaries live under `EMAIL_TRIAGE_ROOT`:
  - `triage.json` — rules, match criteria, lookback window (`HH:MM:SS`), labeling, and summary schedule.
  - `instructions/` — rule-specific Markdown runbooks referenced by `instruction_md`.
  - `logs/YYYY-MM-DD/YYYY-MM-DD_HH-MM-SS.md` — per-run Markdown logs (always written, including zero-match runs).
  - `summaries/YYYY-MM-DD_HH-MM-SS.md` — consolidated scheduled digest files.
  - `.state/` — runtime state including in-flight concurrency leases (`in_flight.json`), run manifests, and worker results (git-ignorable).
- Resolve `EMAIL_TRIAGE_ROOT` in this order:
  1. Explicit `--root <path>` CLI argument.
  2. `EMAIL_TRIAGE_ROOT` environment variable.
  3. Workspace rule declaration (e.g., `<workspace>/.agents/rules/gmail-triage.md` specifying `EMAIL_TRIAGE_ROOT`).
  4. `<workspace>/email-triage` if `triage.json` exists there.
  5. `${ANTIGRAVITY_APP_DATA_DIR:-~/.gemini/antigravity}/plugin_data/gmail-triage`.

## 3-Layer Architecture & Separation of Concerns

- **Layer 1 (Caller / Cron conversation)**: Invokes `gmail-triage-runner` with role `"Gmail Triage Runner (YYYY-MM-DD HH:MM)"` and passes the resolved `EMAIL_TRIAGE_ROOT`.
- **Layer 2 (`gmail-triage-runner` — Gmail Triage Runner)**: Orchestrator with minimal tools (`run_command`, `read_file`, `invoke_subagent`, `send_message`). Runs `triage_engine.py prepare` (deterministic matching + in-flight lease claiming), dispatches Layer-3 `gmail-triage-executor` subagents **in parallel** for matched emails, and runs `triage_engine.py finalize` (deterministic `agy-triaged` tagging + log writing). Zero-match ticks finish immediately after `prepare`.
- **Layer 3 (`gmail-triage-executor` — Gmail Triage Executor)**: Runs nested under `Gmail Triage Runner` with full workspace customizations (`inheritCustomizations: true`, `inheritMcp: true`) so each rule's instructions can use workspace rules, skills, plugins, and files without creating extra top-level conversations.
- **No automatic attachment downloads in code**: The matching script inspects attachment metadata only; downloading attachments is decided and executed solely by the Layer-3 triage executor according to the matched rule's instructions.
- **Labeling**: Only tag emails with `agy-triaged` (or the configured `triaged_label`) via `finalize` after the triage executor reports `status: "success"`. Never tag unmatched or failed emails as triaged.
