# ACCO — AI Coding Context Optimizer documentation

Use this page as the documentation map for the current ACCO release.

## Start here

- [Installation](INSTALL.md) — uv/uvx, pipx, pip, Claude marketplace, six native binaries, Homebrew, and WinGet.
- [Native release signing](RELEASE_SIGNING.md) — Authenticode, Apple notarization, provenance, and package publication.
- [Quickstart](QUICKSTART.md) — install, set up, start coding, and inspect health.
- [CLI reference](CLI_REFERENCE.md) — complete command index with per-command references.
- [Machine-readable CLI contracts](JSON_OUTPUTS.md) — stable JSON fields and exit/gating behavior.
- [Middleware SDKs](SDK.md) — embed ACCO in custom Python and TypeScript agents.
- [Everyday efficiency](EVERYDAY_EFFICIENCY.md) — compaction guardian, wrapper, Lean skill, payload compression, context audit, and live status.
- [Worked end-to-end example](WORKED_EXAMPLE.md) — one real bug from setup through measured paired runs.
- [Configuration](CONFIGURATION.md) — project TOML, environment overrides, and host-managed files.
- [Troubleshooting](TROUBLESHOOTING.md) — setup, MCP, hooks, indexing, output recovery, and benchmark failures.
- [Upgrading](UPGRADING.md) — safe upgrade, repair, migration, and rollback workflow.

## Understand the system

- [Architecture](../ARCHITECTURE.md) — boundaries, dependency direction, ranking pipeline, MCP, hooks, and invariants.
- [Integrations](../INTEGRATIONS.md) — Claude Code, Cursor, Codex, OpenCode, OpenClaw, Hermes, Copilot, Antigravity, MCP, and host lifecycle.
- [Output optimization](../OUTPUT_OPTIMIZATION.md) — failure-aware compression, diagnostic Delta, and preservation rules.
- [Benchmarking](../BENCHMARKING.md) — deterministic retrieval evaluation and paired cost-per-success experiments.
- [Cost reduction plan](COST_REDUCTION_PLAN.md) — project review, local replay results, remaining quality risks and release criteria.
- [Validation](../VALIDATION.md) — what has actually been run, frozen holdouts, and evidence limits.

## Contribute and operate

- [Contributing](../CONTRIBUTING.md) — development workflow, architecture rules, tests, and PR expectations.
- [Security & privacy](../SECURITY.md) — local data, managed files, secrets, output recovery, and disclosure guidance.
- [Changelog](../CHANGELOG.md) — release history.

## Recommended user journey

```text
uv tool install acco
        ↓
acco setup
        ↓
acco start
        ↓
acco status / demo
        ↓
acco browse / pack / MCP
        ↓
acco sessions / audit
        ↓
optional: wrap / optimize / provider-proxy / browser-context
        ↓
benchmark only when success is independently verifiable
```

The documentation deliberately separates **product usage** from **validation
claims**. A reduction in context size is not presented as an end-to-end cost
saving unless the task-success evidence supports that conclusion.
