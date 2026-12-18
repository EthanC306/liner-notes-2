# Claude Code notes

The rules for every agent are in AGENTS.md, imported here so Claude Code loads them:

@AGENTS.md

## Claude Code specifics

- Specialist subagents for each area of the app are in `.claude/agents/`. Pick one with
  `docs/agents/README.md`; for a task that spans areas, use the specialist for the area that holds most of the change.
- Before opening or updating a PR, run `make ready`, then use the `pr-gatekeeper` subagent to review your diff
  against the rules above.
- Don't spawn more subagents than the task needs: each one starts cold and re-reads the code.
