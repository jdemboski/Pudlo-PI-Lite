# Reporting/shared/ — Platform Infrastructure

This directory contains shared infrastructure used by all source modules
(JIRA, Smartsheet, and future sources).

```
shared/
├── db/
│   └── reporting.db          Single SQLite database — all sources write here
├── scripts/
│   └── shared_lib.py         Platform utilities: DB path, connection, source registry
└── config/
    └── (release_mapping.json and other cross-source config — coming in Step 5)
```

## Key concepts

### Database (`db/reporting.db`)

All source modules use `shared_lib.get_db_path(module_root)` to locate the DB.
No script hardcodes the path.  JIRA tables, IPP tables, and cross-source tables
all live here so cross-source SQL joins are native.

### Source registry (`data_source` table)

One row per registered source.  Seeded automatically when a source module first
runs.  Current sources:

| source_id    | label                                  |
|---|---|
| `jira`       | Jira Cloud (shw-agile.atlassian.net)   |
| `smartsheet` | Smartsheet IPP (registered at first pull) |

### shared_lib.py

Import pattern for JIRA scripts (all of which import `jira_shared`):

```python
# jira_shared.py injects Reporting/shared/scripts/ onto sys.path,
# so any JIRA script can do:
from shared_lib import get_db_path, open_db
```

Future source modules should do the same in their own `*_shared.py`.

## AI chat configuration

Platform chat uses the shared AI client and two config files:

- `shared/config/ai_models.json`  
  Add/update task settings under `tasks.platform_chat` (model, `max_tokens`, description).
- `platform_server/config/chat_config.json`  
  Runtime governance for UI chat (`enabled`, `allowed_data_domains`, `response_style`,
  `max_context_rows`, `max_turns`, optional `system_prompt_template`).
  Freshness policy lives under `freshness`:
  - `enforce` (bool): block answers when consulted sources are stale
  - `max_age_hours` (number): age threshold for source timestamps
  - `block_on_parse_failure` (bool): treat unparseable timestamps as stale

Set `enabled` to `true` in `platform_server/config/chat_config.json` to allow
`/api/chat/query` requests from the platform UI.
Chat now supports multi-turn sessions via `session_id` on `/api/chat/query`.
