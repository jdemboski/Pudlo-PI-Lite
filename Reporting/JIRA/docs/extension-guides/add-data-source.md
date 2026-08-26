# Add a New Data Source

## Goal

Introduce a source other than the current JIRA API/manual CSV path without breaking downstream canonical processing.

## Recommended pattern

1. keep the downstream canonical contract stable
2. add a source-specific extractor that produces equivalent raw columns or equivalent canonical fields
3. reuse `jira_shared.py` validation and manifest helpers where possible
4. keep engagement-specific behavior in config, not in the extractor

## Practical steps

1. Add a new extractor script under `scripts\`
2. Mirror the current extractor responsibilities:
   - auth
   - pagination/retry
   - source manifest details
   - raw export writing
3. Ensure the extractor produces headers that can be matched by `canonical_fields`
4. Add source-specific config under a new top-level section or nested under a generalized source block
5. Extend `jira_harness.py run` only after the extractor contract is stable
6. Add a characterization check for the new path

## Keep stable

- `canonical_fields`
- route inference
- required field validation
- downstream SQLite/output contracts
