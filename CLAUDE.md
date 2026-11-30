@AGENTS.md

# Claude Code notes
- Task playbooks live in `.claude/skills/` (add-data-provider, debug-workflow-run, tune-alerts, add-indicator). Use them for those tasks.
- Do not run `python -m providers.check` or the workflows unless the user has set the API keys in the environment; use the offline tests otherwise.
- Never paste API keys into files, commits or chat.
