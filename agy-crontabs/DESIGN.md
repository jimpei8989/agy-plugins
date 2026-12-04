# Design & Architecture (`agy-crontabs`)

This document records the architectural design, runtime contracts, and engineering trade-offs behind **`agy-crontabs`**.

---

## 1. Goals & Constraints

1. **Full Replacement for Built-In Automations**: Supervise recurring tasks across many workspaces from one daemon (`restart_policy: "always"`) instead of scattering per-job `sidecar.json` directories under `~/.gemini/config/sidecars/`.
2. **Antigravity App-Only Execution**: Run exclusively on the live Antigravity App Language Server (`ConversationService` + `agentapi`) using the user's signed-in App session — no CLI (`agy -p`) subprocesses, no standalone SDK (`localharness`), and no separate API keys.
3. **Workspace-Scoped Conversations & Native `.agents/`**: Every scheduled run must start (or continue) inside the target workspace's real App `projectId` so Antigravity natively mounts `<workspace>/.agents/` (`rules`, `skills`, `plugins`, `mcp_config.json`, `hooks.json`, `AGENTS.md`, `GEMINI.md`).
4. **Git-Clean Conversation Reuse**: Support `reuse_conversation: bool = false` per job without ever writing runtime conversation UUIDs back into Git-tracked `<workspace>/crontab.json` files.
5. **Lightweight Reuse & Skip-on-Overlap**: Reused-thread jobs are designed to be fast and incremental; if a prior turn is still running when the next cron boundary arrives, the overlapping tick is cleanly skipped.
6. **Integrated Sidecar Web UI**: Provide both Sidebar and Auxiliary Side Pane views (`sidecar://agy-crontabs/scheduler/`) conforming to Antigravity's `sidecar_sdk` port, token, and `postMessage` bridge contracts.

---

## 2. Component Architecture

```mermaid
flowchart TD
  subgraph UI["UI & Chat Surfaces"]
    Sidebar["Sidebar View (SIDECAR_UI_ENTRYPOINT_SIDEBAR)"]
    AuxPane["Aux Pane (sidecar://agy-crontabs/scheduler/)"]
    Skill["Companion Skill (skills/agy-crontabs/SKILL.md)"]
  end

  subgraph Files["Declarative Files (Hot-Reloaded via mtime)"]
    GlobalCfg["Global config.json ($PLUGIN_DATA/config.json)"]
    WsCron["Workspace <workspace>/crontab.json (jobs list)"]
    MdFile["Instruction Markdown (<workspace>/<instruction_md>)"]
    DotAgents["Workspace .agents/ Customizations"]
  end

  subgraph Daemon["Python 3 Stdlib Sidecar (agy-crontabs/scheduler)"]
    Http["SidecarHttpServer (127.0.0.1:$ANTIGRAVITY_SIDECAR_WEB_PORT)"]
    Sched["Scheduler (cron.py + mtime watcher + per-job lock)"]
    Runner["AppRunner (Project Resolver + Cascade Bridge)"]
  end

  subgraph Runtime["Out-of-Tree Data ($ANTIGRAVITY_EXECUTABLE_DATA_DIR)"]
    State["state.json (0600: Active Reused Thread Map)"]
    Runs["runs.jsonl (Bounded Audit Log)"]
  end

  subgraph App["Antigravity App Language Server"]
    ProjDir["~/.gemini/config/projects/*.json + LS CreateProject"]
    ConvSvc["ConversationService (GetConversation / UpdateConversation)"]
    AgentApi["agentapi (new-conversation / send-message / get-conversation-metadata)"]
  end

  Sidebar --> Http
  AuxPane --> Http
  Skill --> GlobalCfg
  Skill --> WsCron
  Skill --> MdFile

  Http <--> Sched
  GlobalCfg --> Sched
  WsCron --> Sched
  MdFile --> Sched
  Sched <--> State
  Sched --> Runs
  Sched --> Runner
  Runner --> ProjDir
  Runner --> ConvSvc
  Runner --> AgentApi
  DotAgents -. "Auto-mounted via Workspace projectId" .-> AgentApi
```

---

## 3. Key Design Decisions

### 3.1 Why Pure Python Standard Library (Zero `venv` / `pip`)?
Because `agy-crontabs` targets the Antigravity App backend exclusively, it needs no external SDK wheels. Implementing the 5-field + `CRON_TZ` cron evaluator directly atop Python's standard `zoneinfo.ZoneInfo` (`cron.py`) and serving the UI/API via `asyncio.start_server` (`server.py`) eliminates:
- Virtualenv creation delays and network failures on first boot.
- `.venv/` or `__pycache__` pollution inside symlinked plugin directories (`-B` + `PYTHONDONTWRITEBYTECODE=1`).
- Third-party supply-chain surface area.

### 3.2 Workspace `uri` → App `projectId` Resolution & Sidecar Ownership (`app_runner.py`)
Calling `agentapi new-conversation` without setting `ANTIGRAVITY_PROJECT_ID` binds the conversation to the sidecar's internal synthetic project rather than the user's workspace, whereas calling `ConversationService/CreateConversation` directly strips sidecar `sourceMetadata` so the sidebar cannot filter cron runs as sidecar/automation threads. `AppRunner` combines both requirements:
1. Scans `~/.gemini/config/projects/*.json` (`projectResources.resources[].folderUri`), explicitly skipping manifests containing `"sidecar"`, preferring exact `realpath` matches and falling back to longest ancestor directory matches.
2. If the workspace has never been opened in Antigravity before, calls `LanguageServerService/CreateProject` with `folderUri` so the Language Server registers a real workspace project and mounts its `.agents/` customizations.
3. Launches new conversations via `agentapi new-conversation --title=... [--model=...] -- <prompt>` with `ANTIGRAVITY_PROJECT_ID=<workspace_project_id>` (mirroring `sidecar_sdk`), preserving the sidecar supervisor's identity metadata so Antigravity records `sourceMetadata.sidecar.sidecarId = "agy-crontabs/scheduler"` (allowing sidebar filtering) while running inside the target workspace project. Best-effort `ConversationService/UpdateConversation` then adds `annotations.tags` (`["agy-crontabs", <workspace>, <job_name>]`).

### 3.3 Conversation Reuse, Owner Reconciliation, Self-Healing & Skip-on-Overlap
- **Out-of-Tree State (`state.json`)**: Keyed by `<workspace_name>::<job_name>` alongside `workspace_uri`. If a workspace's `uri` changes or `reuse_conversation` is flipped to `false`, the cached thread is invalidated automatically while `<workspace>/crontab.json` stays untouched on disk.
- **Sidecar Ownership Detection & Reset**:
  - **Startup Reconciliation (`Scheduler.reconcile_conversation_owners`)**: On daemon startup, inspects every stored conversation in `state.json` via `agentapi get-conversation-metadata` (`metadata.sourceMetadata.sidecar.sidecarId`). Any conversation missing or not owned by this sidecar (`agy-crontabs/scheduler`, resolved from `ANTIGRAVITY_SIDECAR_ID` / `ANTIGRAVITY_SOURCE_METADATA` / `ANTIGRAVITY_EXECUTABLE_DATA_DIR`) is immediately cleared from `state.json`.
  - **Pre-Reuse Check (`AppRunner.run`)**: Before calling `agentapi send-message` on any reused conversation, verifies live ownership again. Unowned or foreign-owned `state.json` threads are cleared and replaced with a fresh sidecar-owned conversation via `agentapi new-conversation` (explicitly pinned `crontab.json` `conversation_id` entries fail with a clear error rather than mutating `<workspace>/crontab.json`).
- **Two-Layer Overlap Protection**:
  1. **Local Per-Job Set (`Scheduler._running`)**: While `AppRunner` dispatches a turn and polls `GetConversation` until `runState` leaves `RUN_STATE_RUNNING`, `_running` holds `<workspace>::<job_name>`. Any overlapping tick immediately logs `status="skipped"`.
  2. **Remote Run-State Check (`ConversationService/GetConversation`)**: Before calling `agentapi send-message`, `AppRunner` checks the live conversation state. If the user is actively chatting in that thread (`RUN_STATE_RUNNING`), the cron tick skips cleanly instead of colliding mid-turn. If the user deleted the thread (`404` / `NotFound`), `AppRunner` self-heals by creating a new sidecar-owned conversation via `agentapi new-conversation` and updating `state.json`.

### 3.4 Official `sidecar_sdk` Web UI Compatibility & Security
- **Loopback + Token Auth**: `SidecarHttpServer` binds strictly to `127.0.0.1:$ANTIGRAVITY_SIDECAR_WEB_PORT` and validates `ANTIGRAVITY_SIDECAR_UI_TOKEN` (`X-Sidecar-Token` header or `?token=` query param) on every `/api/*` and `/_sidecar/*` request.
- **`/preload.js` Host Integration**: Serves Antigravity's `lib/node_modules/sidecar_sdk/preload.js` (with an inline fallback for standalone testing) so the UI inherits live host theme tokens (`--background`, `--foreground`, `--card`, `--primary`, etc.), detects currently open workspaces (`workspace-change`), forwards global keyboard shortcuts, and opens scheduled conversations directly in the App via `window.sidecar.ui.toggleConversation(conversationId)`.
- **Supervisor Sandbox Bypass (`disable_sandbox: true`)**: Non-builtin sidecars default to a static filesystem sandbox. Disabling the static supervisor sandbox allows the scheduler to read `crontab.json` and `instruction_md` across dynamically registered workspaces anywhere on disk, while the actual agent turns execute inside the Language Server under normal workspace project permission controls.
