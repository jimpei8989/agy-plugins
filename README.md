# Antigravity Plugins (`agy-plugins`)

A collection of custom Google Antigravity (`agy`) plugins, installed locally by symlinking into `~/.gemini/config/`.

## Plugins

| Plugin | Description |
| :--- | :--- |
| [`agy-crontabs`](./agy-crontabs/) | Multi-workspace crontab automation daemon sidecar and Web UI for the Antigravity App, supporting Markdown prompts (`instruction_md`), lightweight conversation reuse, and native workspace `.agents/` inheritance. |
| [`gmail-triage`](./gmail-triage/) | Rule-based Gmail triage automation with deterministic Python matching, workspace-aware `agentapi` rule executors, `agy-triaged` labeling, per-run Markdown logs, and scheduled Gmail digest completion hooks. |

## Layout

Each plugin lives in its own top-level directory containing a `plugin.json` manifest along with user and design documentation:

```text
agy-plugins/
└── <plugin-name>/
    ├── plugin.json
    ├── README.md
    ├── DESIGN.md
    ├── skills/
    ├── agents/
    ├── rules/
    ├── hooks.json
    ├── mcp_config.json
    └── sidecars/
```

## Installing via Symlink

From the repository root, symlink a plugin into `~/.gemini/config/plugins/`:

```bash
ln -s "$(pwd)/<plugin-name>" ~/.gemini/config/plugins/<plugin-name>
```

> **Sidecar note**: Because Antigravity skips directory symlinks when scanning `~/.gemini/config/sidecars/`, register sidecars by creating a real directory `~/.gemini/config/sidecars/<sidecar-id>/` and symlinking `sidecar.json` inside it.
