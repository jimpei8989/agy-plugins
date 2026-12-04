---
name: agy-crontabs
description: Configure, schedule, and manage multi-workspace cron jobs in the Antigravity App using agy-crontabs. Use when the user asks to create or update recurring scheduled tasks via crontab.json, register workspaces in global crontabs config, author unattended Markdown prompts (instruction_md), configure reuse_conversation jobs, or open the Crontabs sidecar UI.
---

# Crontabs Automation (`agy-crontabs`)

`agy-crontabs` replaces Antigravity's single-project built-in `/automation` with a multi-workspace daemon sidecar (`agy-crontabs/scheduler`) and Web UI running natively on the **Antigravity App backend**.

Both the global workspace registry and each workspace's `crontab.json` hot-reload automatically via file modification times (`mtime`), so edits take effect within seconds without restarting the sidecar.

---

## Step 1: Locate & Update the Global Plugin `config.json`

The global configuration registers workspaces by `name`, `uri`, and relative/explicit `crontab` path. Resolve it in this order:

1. `$AGY_CRONTABS_CONFIG` (if set in the environment)
2. `${ANTIGRAVITY_APP_DATA_DIR:-~/.gemini/antigravity}/plugin_data/agy-crontabs/config.json` (canonical shared path used by the sidecar's `$PLUGIN_DATA/config.json`)

If the file does not exist yet, create it at `~/.gemini/antigravity/plugin_data/agy-crontabs/config.json`.

### Global `config.json` Schema

```json
{
  "defaults": {
    "timezone": "Asia/Taipei",
    "model": null
  },
  "workspaces": [
    {
      "name": "knowledge-base",
      "uri": "file:///path/to/workspace",
      "crontab": "crontab.json",
      "enabled": true
    }
  ]
}
```

- **`defaults.timezone`**: Optional default IANA timezone (e.g., `"Asia/Taipei"`, `"UTC"`, `"America/Los_Angeles"`) used when neither `CRON_TZ=` nor workspace `"timezone"` is set.
- **`defaults.model`**: Optional model override (`"flash_lite"`, `"flash"`, `"pro"`, or model slug), or `null` to use the App default.
- **`workspaces[].name`**: Unique identifier (`[A-Za-z0-9._-]+`).
- **`workspaces[].uri`**: Workspace folder URI (`file:///abs/path` or `~/...`).
- **`workspaces[].crontab`**: Path to the workspace crontab JSON, resolved relative to `uri` (defaults to `"crontab.json"`).
- **`workspaces[].enabled`**: Boolean (`true` by default).

---

## Step 2: Author `<workspace>/crontab.json`

Each workspace's `crontab.json` defines a `jobs` list:

```json
{
  "timezone": "Asia/Taipei",
  "jobs": [
    {
      "name": "morning-digest",
      "cron": "0 9 * * 1-5",
      "reuse_conversation": false,
      "instruction_md": "automations/morning-digest.md",
      "enabled": true
    },
    {
      "name": "hourly-pr-pulse",
      "cron": "CRON_TZ=UTC 0 * * * *",
      "reuse_conversation": true,
      "instruction_md": "automations/hourly-pr-pulse.md",
      "enabled": true
    }
  ]
}
```

### Cronjob Fields

| Field | Type | Default | Notes |
| :--- | :--- | :--- | :--- |
| `name` | `string` | *(required)* | Unique job name within the workspace (`[A-Za-z0-9._-]+`). |
| `cron` | `string` | *(required)* | 5-field cron (`min hour dom month dow`) or `@hourly`/`@daily`/`@weekly`, optionally prefixed with `CRON_TZ=<IANA> `. |
| `reuse_conversation` | `boolean` | `false` | `false`: starts a fresh conversation each run. `true`: sends follow-up turns into the same conversation. |
| `instruction_md` | `string` | *(required)* | Path to the Markdown prompt file relative to the workspace root. Re-read fresh before each trigger. |
| `enabled` | `boolean` | `true` | Optional per-job toggle. |
| `model` | `string \| null` | `null` | Optional per-job model override. |
| `conversation_id` | `string \| null` | `null` | Optional explicit conversation UUID pin when resuming an existing thread. |

### Conversation Reuse, Sidecar Ownership & Git Hygiene Rules

1. **Sidecar-owned conversations**: Scheduled conversations are created via `agentapi new-conversation` inside the target workspace's `projectId`, so they are owned by the `agy-crontabs/scheduler` sidecar (filterable from the Antigravity sidebar) while inheriting `<workspace>/.agents/`. Any stored reused conversation not owned by the sidecar is automatically detected and reset.
2. **Out-of-tree state**: Auto-created conversation IDs for `reuse_conversation: true` jobs are persisted in `$ANTIGRAVITY_EXECUTABLE_DATA_DIR/state.json` — **never** written into `<workspace>/crontab.json` — so Git repositories remain clean.
3. **Keep `reuse_conversation: true` jobs lightweight**: Because reused threads accumulate history across ticks and **skip** any overlapping cron tick while a previous turn is still `RUN_STATE_RUNNING`, design `reuse_conversation: true` jobs for fast, incremental checks or brief status deltas. Use `reuse_conversation: false` for heavy or long-running tasks.

---

## Step 3: Author Unattended `instruction_md` Prompts

Scheduled runs execute inside the workspace's Antigravity App `projectId` (automatically loading `<workspace>/.agents/` rules, skills, plugins, MCP servers, and hooks) with no user at the keyboard:

- **Never ask clarifying questions**: Do not call `ask_question` or wait for interactive confirmation. State explicit fallback rules (e.g., *"If nothing changed since the previous check, reply with a one-line status note and stop."*).
- **Specify concrete workspace-relative paths**: Name exact files, skills, or outputs to read/update.
- **Respect workspace permissions**: Remind the user if a scheduled task relies on shell commands or external tools not yet granted in the workspace project's App permissions.

---

## Step 4: Surface the Crontabs UI Pill

When `agy-crontabs` is installed and enabled, include the Aux Pane pill once in your reply so the user can inspect jobs, click **Run Now**, open scheduled threads, or reset reused conversations:

```markdown
[Crontabs](sidecar://agy-crontabs/scheduler/)
```

If the plugin is not yet enabled, link the user to `[agy-crontabs](customization://agy-crontabs)` so they can toggle it on in Customizations.
