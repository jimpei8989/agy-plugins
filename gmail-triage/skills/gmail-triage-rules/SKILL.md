---
name: gmail-triage-rules
description: >-
  Create, edit, list, enable/disable, delete, validate, and dry-run test Gmail
  triage rules stored in EMAIL_TRIAGE_ROOT/triage.json and instruction_md files.
  Use whenever the user asks to add, modify, test, or organize Gmail triage rules
  or summary schedules.
---

# Gmail Triage Rules Authoring (`gmail-triage-rules`)

Use this skill to author and maintain rules under `EMAIL_TRIAGE_ROOT` (`triage.json` + `instructions/*.md`).

> **Engine path**: Locate `triage_engine.py` relative to this plugin at `<SKILL_DIR>/../gmail-triage/scripts/triage_engine.py`.

## Workflow

### 1. Resolve `EMAIL_TRIAGE_ROOT` and Inspect Existing Rules

```bash
python3 -B <SKILL_DIR>/../gmail-triage/scripts/triage_engine.py status
python3 -B <SKILL_DIR>/../gmail-triage/scripts/triage_engine.py rules list
```

If `initialized: false`, run `triage_engine.py init` first.

### 2. Author or Edit a Rule in `triage.json`

Each rule inside `"rules": [...]` supports:

| Field | Required | Description |
| :--- | :---: | :--- |
| `id` | Yes | Unique kebab-case identifier (e.g. `"flight-itineraries"`, `"bank-pdf-statements"`). |
| `name` | No | Human-readable display title (defaults to `id`). |
| `enabled` | No | Boolean (default `true`). |
| `priority` | No | Integer sort order; lower runs first (default `100`). |
| `match` | Yes | Deterministic match criteria object (all keys ANDed; arrays ORed). |
| `instruction` | One of | Concise inline instruction string (1–3 sentences). |
| `instruction_md` | One of | Path relative to `EMAIL_TRIAGE_ROOT` (e.g. `"instructions/flight-itineraries.md"`). |
| `model` | No | Optional worker model override (e.g. `"flash"`, `"pro"`). |
| `continue` | No | If `true`, allow lower-priority rules to also match under `match_policy: "first"`. |
| `post_actions` | No | Optional deterministic actions after worker success: `add_labels`, `remove_labels`, `mark_read`, `archive`. |

#### `match` Criteria Fields

- `from`, `to`, `cc`: string or list of strings.
- `subject` (alias `title`): string or list of strings.
- `has_attachment` (alias `has:attachment`): boolean (`true` / `false`).
- `attachment_filename`: string or list of strings (matched against attachment filenames).
- `has_label` / `exclude_label`: Gmail label name(s).
- `body_regex`: regex string or list of regex strings matched against plain-text body/snippet.
- `gmail_query`: optional extra raw Gmail query clause used during `test-rule`.

#### Pattern Syntax (`from`, `to`, `cc`, `subject`, `attachment_filename`)

| Syntax | Matching Behavior | Example |
| :--- | :--- | :--- |
| `/expr/flags` | Regex (`i` ignore-case, `m` multiline, `s` dotall) | `"/(電子帳單\|Statement)/i"` |
| `regex:expr` | Case-insensitive Unicode regex | `"regex:Flight\\s+#?\\d+"` |
| `*` / `?` or `glob:...` | Case-insensitive glob | `"*@cathaybk.com.tw"`, `"*.pdf"` |
| Plain string | Case-insensitive substring | `"confirmation"` |

#### Authoring `instruction_md` Files

Store longer multi-step runbooks under `$EMAIL_TRIAGE_ROOT/instructions/<rule-id>.md`:

- **Write for unattended execution**: Never instruct the worker to ask clarifying questions.
- **Workspace-aware**: Workers run inside the workspace's Antigravity project and can use workspace rules/skills (`bank-pdf-decrypt`, `gcalendar`, `gdrive`, editing `travel/`, etc.).
- **Attachment handling**: Explicitly state if and where attachments should be downloaded (the matching script never auto-downloads attachments).
- **No secrets**: Never store passwords, API keys, or credentials inside `triage.json` or `instructions/*.md`. Reference external secret stores (e.g. `~/.config/bank-pdf-decrypt/config.json`) instead.

### 3. Validate & Dry-Run Against Live Gmail (Mandatory After Every Edit)

Always validate the config and dry-run the rule against recent emails before considering an edit complete:

```bash
# 1. Validate schema, lookback HH:MM:SS, regexes, and instruction_md paths
python3 -B <SKILL_DIR>/../gmail-triage/scripts/triage_engine.py validate

# 2. Dry-run the rule against the last 14 days (336:00:00), including already-triaged emails
python3 -B <SKILL_DIR>/../gmail-triage/scripts/triage_engine.py test-rule \
  --rule "<rule-id>" \
  --lookback "336:00:00" \
  --max 50 \
  --include-triaged
```

Report the matched sample emails to the user so they can confirm precision and recall.
