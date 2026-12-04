# Crontabs (`agy-crontabs`)

Multi-workspace crontab automation daemon and Web UI for the **Google Antigravity App**.

`agy-crontabs` replaces single-project built-in `/automation` sidecars with a single lightweight daemon (`agy-crontabs/scheduler`) that watches a global workspace registry and per-workspace `crontab.json` files, executing Markdown instructions (`instruction_md`) inside each target workspace's real App project with full `<workspace>/.agents/` customization support.

---

## Key Features

- **Two-Tier Declarative Configuration**:
  - **Global `config.json`** (`~/.gemini/antigravity/plugin_data/agy-crontabs/config.json`) registers workspaces by `name`, `uri`, and `crontab` path.
  - **Workspace `crontab.json`** (`<workspace>/crontab.json`) stores a Git-friendly `jobs` list (`name`, `cron`, `reuse_conversation`, `instruction_md`).
- **Native Workspace & `.agents/` Inheritance**: Resolves each workspace `uri` to its Antigravity App `projectId` and creates threads via `agentapi new-conversation`, so scheduled conversations are **owned by the `agy-crontabs/scheduler` sidecar plugin** (filterable in the Antigravity sidebar) while inheriting `<workspace>/.agents/` (`rules`, `skills`, `plugins`, `mcp_config.json`, `hooks.json`, `AGENTS.md`, `GEMINI.md`).
- **Lightweight Conversation Reuse (`reuse_conversation: true`)**: Starts a sidecar-owned conversation on the first run, stores its UUID out-of-tree in `state.json` (never dirtying `<workspace>/crontab.json` in Git), verifies conversation ownership (`sourceMetadata.sidecar.sidecarId`) at startup and before each reused tick (automatically resetting any unowned or foreign-owned thread), sends subsequent ticks via `agentapi send-message`, self-heals if the thread is deleted, and **skips** overlapping ticks if a prior turn is still running.
- **Built-In Web UI (Sidebar + Aux Side Pane)**: Inspect workspaces and `.agents/` counts, add/edit jobs and Markdown instructions inline, trigger **Run Now**, **Reset Thread**, and click any conversation badge to jump straight to that thread in Antigravity.
- **Zero External Dependencies**: Runs on pure Python 3.10+ standard library (`asyncio`, `zoneinfo`, `urllib.request`) — no virtualenv bootstrapping, `pip install`, or separate API keys required.

---

## Installation

Symlink the plugin directory into `~/.gemini/config/plugins/`:

```bash
ln -s /path/to/agy-plugins/agy-crontabs ~/.gemini/config/plugins/agy-crontabs
```

Then enable **`agy-crontabs`** in Antigravity's **Customizations → Plugins** page (and enable the **`Crontabs`** sidecar in **Automations** if prompted on first launch).

---

## Configuration Reference

### 1. Global Plugin Configuration

Resolved in order:
1. `$AGY_CRONTABS_CONFIG`
2. `$PLUGIN_DATA/config.json` (`~/.gemini/antigravity/plugin_data/agy-crontabs/config.json`)

```json
{
  "defaults": {
    "timezone": "Asia/Taipei",
    "model": null
  },
  "workspaces": [
    {
      "name": "docs-kb",
      "uri": "file:///Users/alice/docs-kb",
      "crontab": "crontab.json",
      "enabled": true
    },
    {
      "name": "backend-api",
      "uri": "file:///Users/alice/src/backend-api",
      "crontab": ".agents/crontab.json",
      "enabled": true
    }
  ]
}
```

### 2. Workspace Crontab (`<workspace>/crontab.json`)

```json
{
  "timezone": "Asia/Taipei",
  "jobs": [
    {
      "name": "daily-triage",
      "cron": "0 9 * * 1-5",
      "reuse_conversation": false,
      "instruction_md": "automations/daily-triage.md",
      "enabled": true
    },
    {
      "name": "hourly-health-note",
      "cron": "CRON_TZ=UTC 0 * * * *",
      "reuse_conversation": true,
      "instruction_md": "automations/hourly-health-note.md",
      "enabled": true
    }
  ]
}
```

#### Job Fields

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `name` | `string` | *(required)* | Unique job name within the workspace. |
| `cron` | `string` | *(required)* | 5-field cron (`min hour dom month dow`) or `@hourly`/`@daily`/`@weekly`/`@monthly`, with optional `CRON_TZ=<IANA>` prefix. |
| `reuse_conversation` | `boolean` | `false` | When `true`, appends scheduled runs to the same conversation thread and skips overlapping ticks. Keep reused jobs lightweight. |
| `instruction_md` | `string` | *(required)* | Path to Markdown prompt file (relative to workspace root). Read fresh on each trigger. |
| `enabled` | `boolean` | `true` | Enables or pauses the job. |
| `model` | `string \| null` | `null` | Optional model tier/ID (`flash_lite`, `flash`, `pro`, or model ID). |
| `conversation_id` | `string \| null` | `null` | Optional explicit conversation UUID pin when `reuse_conversation` is `true`. |

---

## Running Tests

```bash
python3 -m unittest discover -s sidecars/scheduler/tests -v
```
