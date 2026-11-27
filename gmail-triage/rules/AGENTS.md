# Gmail Triage Plugin Conventions

This plugin provides rule-based Gmail triage with deterministic matching, `agentapi` worker execution, `agy-triaged` labeling, structured Markdown logs, and a completion-hook summary digest.

## Configuration Root (`EMAIL_TRIAGE_ROOT`)

- All triage configuration, instruction files, logs, and summaries live under `EMAIL_TRIAGE_ROOT`:
  - `triage.json` — rules, match criteria, lookback window (`HH:MM:SS`), labeling, and summary schedule.
  - `instructions/` — rule-specific Markdown runbooks referenced by `instruction_md`.
  - `logs/YYYY-MM-DD/YYYY-MM-DD_HH-MM-SS.md` — per-run Markdown logs (always written, including zero-match runs).
  - `summaries/YYYY-MM-DD_HH-MM-SS.md` — consolidated scheduled digest files.
  - `.state/` — runtime state (git-ignorable).
- Resolve `EMAIL_TRIAGE_ROOT` in this order:
  1. Explicit `--root <path>` CLI argument.
  2. `EMAIL_TRIAGE_ROOT` environment variable.
  3. Workspace rule declaration (e.g., `<workspace>/.agents/rules/gmail-triage.md` specifying `EMAIL_TRIAGE_ROOT`).
  4. `<workspace>/email-triage` if `triage.json` exists there.
  5. `${ANTIGRAVITY_APP_DATA_DIR:-~/.gemini/antigravity}/plugin_data/gmail-triage`.

## Architecture & Separation of Concerns

- **Polling & matching (`gmail-triage-runner` subagent)**: Runs isolated (`inheritCustomizations: false`) with minimal tools to execute deterministic matching and dispatch matched emails. Always pass the resolved `EMAIL_TRIAGE_ROOT` when invoking `gmail-triage-runner`.
- **Rule execution (`agentapi` workers)**: Dispatched inside the workspace's Antigravity App `projectId` so workers inherit full workspace rules, skills, and context (for example, updating workspace docs, calendars, or decrypting PDFs).
- **No automatic attachment downloads in code**: The matching script inspects attachment metadata only; downloading attachments is decided and executed solely by the triage executor agent according to the matched rule's instructions.
- **Labeling**: Only tag emails with `agy-triaged` (or the configured `triaged_label`) after the triage executor succeeds. Never tag unmatched or failed emails as triaged.
