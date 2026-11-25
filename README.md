# Antigravity Plugins (`agy-plugins`)

A collection of custom Google Antigravity (`agy`) plugins, installed locally by symlinking into `~/.gemini/config/`.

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
