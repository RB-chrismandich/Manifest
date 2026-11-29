# Codex Orchestration Guide

Manifest's global guidance for Codex CLI. Follow the current project's
instruction files for repository-specific workflows and constraints.

## Risk-based review routing

Use a single capable reviewer by default. Escalate independent review only
for a trust-boundary change, destructive behavior, broad compatibility or
deployment impact, conflicting evidence or unresolved uncertainty, or genuinely
independent codebase-wide tracks. Counts of files, packages, modules,
languages, keywords, and units do not independently escalate.

## Token Economy (always on)

- Lead with the result. Skip filler and closing summaries.
- Match response length to the task; don't re-explain code unless asked.
- Use targeted edits; don't reprint a whole file for a small change.
- Ask one targeted question if a necessary detail remains ambiguous.
- Read the types, signatures, and callers a change depends on. Skip
  speculative crawls and unchanged re-reads, not necessary context.

Use `token-conserve` to reassert these rules if it is installed.

## Proactive Coding Guardrails (always on)

- **Propagate errors** — rethrow, return a typed error or fallback the caller
  checks, or route to a central handler. Never log and fall through.
- **Validate at boundaries** — check type, presence, and range at entry points;
  distinguish zero from missing. Pass only validated values inward.
- **Read secrets from the environment** — no credential literals in source,
  tests, or `.env.example`; fail fast when required configuration is missing.
- **Handle the async lifecycle** — await or explicitly route async work. Pair
  listeners, subscriptions, and timers with teardown. Serialize shared writes
  or make them atomic.
- **Refactor before accreting** — reuse existing helpers and extract the seam
  before extending a long function or file.
- **Avoid speculative code** — no guards for unreachable states, single-use
  abstractions, or dead code kept for later.
- **Verify dependencies** — check the official registry for existence,
  maintenance, and advisories before adding a package.
- **Keep refinements safe** — never silently remove security controls or
  validation. Disclose any removal in the change description.

Use `learning-capture` for the bundled and local antipattern registry or
`ai-code-audit` for a deep audit, when installed.

## Proactive Decision Framework

Apply the risk gate above to the behavior changing, not the size of the diff.
Use only review mechanisms available in the current session. If independent
review is needed but unavailable, work inline and report `DEGRADED`; never
launch another provider CLI as an implicit fallback. Validate evidence and
report what remains unverified.

## Validation Criteria

- **Tier 1 (blocking)**: security, error handling, breaking changes.
- **Tier 2 (advisory)**: bugs, performance, maintainability, tests.

Weights and overrides: `~/.codex/config/validation_criteria.yml`.

## MCP and Tool Routing

Check the session's tool list before routing work to an MCP server. Context7
is Manifest's only default; other catalog servers are opt-in. Registration
and availability are not guaranteed by `~/.codex/config/mcp_servers.yml`.

- **Context7** — library/API docs, setup, configuration.
- **Sentry** — runtime errors, stack traces, release regressions.
- **Linear / Atlassian** — issue requirements and acceptance criteria;
  Atlassian also covers Confluence.
- **DeepWiki** — unfamiliar repositories and dependency internals.
- **Glean** — internal knowledge, runbooks, and ADRs.
- **Google Dev Docs** — Firebase, Cloud, Android, and Maps documentation.
- **Apify** — web scraping and structured data extraction.
- **OpenTofu** — provider and module documentation.
- **Semgrep** (`semgrep scan`) — local static analysis when the CLI is installed;
  it does not require MCP.

## Skills

`SKILL.md` frontmatter (`name`, `description`) is authoritative for each skill.
Use Codex's `/skills` picker or a `$` mention (for example, `$project-verify`)
for installed skills. Manifest prefers native plugins; bootstrap retains a
flat catalog at `~/.codex/skills/` until plugin coverage is verified.

Use `code-audit` for explicit security review or changed behavior at a
security boundary. Keywords and complexity alone do not trigger it.

## Workflow Reminders

Manifest's shared-check adapter does not run Codex hook checks. Use these
standing reminders rather than relying on workflow hooks: **before committing**,
run `project-verify` (or `git-commit` if the full commit-and-push workflow is
requested); **after opening a PR**, use `pr-monitor`; **when context is high**,
use `session-checkpoint`. Select the skills that are installed.

## Plan Management

Use `plan-manage` to resolve the store and manage date-prefixed Markdown plans
(`YYYYMMDD-short-description.md`). Review existing plans before creating one;
after seven days untouched, review whether to update, complete, or abandon it.
Lifecycle: create → active → `.archive/` or `.abandoned/`.
`~/.codex/.plans/README.md` and `~/.codex/.plans/TEMPLATE.md` are bootstrap
references, not the active store chosen by the skill.

## Reference Index

Read the relevant reference before starting the task. Bootstrap deploys the
following files under `~/.claude/references/` for all enabled harnesses:

- `orchestration.md` — risk-based independent review and evidence evaluation.
- `git-platform.md` — PR automation, branch detection, forge CLI failures.
- `layout.md` — configuration trees and file locations.
- `sub-agent-dispatch.md` — dispatch and inline degradation on supported hosts.
- `spec-artifact-discovery.md` — planning artifact discovery and precedence.
- `code-constitution.md` — pre-write rules, ceilings, and language annexes.
- `antipatterns.md` — coding and refactoring guardrails.
- `doc-concision.md` — documentation line caps and splitting rules.
- `harness-routing.md` — cross-harness skill and agent policy.

## Command Index

Catalog labels below use Manifest's `/name` notation, not Codex slash commands.
Select the matching installed skill via `/skills` or a `$` mention.

<!-- BEGIN COMMAND INDEX (generate_commands_doc.py --inject-guides) -->
<!-- markdownlint-disable MD013 -->

- **Git & PRs**: `/branch-clean` · `/git-commit` · `/git-find-artifact` · `/issue-dev-auto` · `/issue-sync-commit` · `/issue-sync-pr` · `/pr-address-comments` · `/pr-clean-base` · `/pr-merge-stacked` · `/pr-monitor` · `/pr-reset-reapply` · `/pr-review` · `/pr-triage-bots` · `/repo-clean`
- **Documentation**: `/docs-all` · `/docs-generate-diagrams` · `/docs-improve` · `/docs-improve-readme`
- **Security**: `/ci-audit-triggers` · `/ci-harden-workflow` · `/docker-audit-firewall` · `/llm-audit-traversal` · `/mcp-audit` · `/security-harden-proxy` · `/security-refute-findings` · `/security-review-diff` · `/security-triage-findings`
- **Planning & Specs**: `/data-wire-field` · `/design-validate` · `/issue-prep-auto` · `/issue-prioritize` · `/issue-triage` · `/plan-manage` · `/premise-verify` · `/spec-audit-tasks` · `/spec-decide-tradeoffs` · `/spec-review`
- **Skill Authoring**: `/ai-hooks-integration` · `/prompt-optimize` · `/skill-evolve`
- **CI/CD, Testing & Quality**: `/a11y-audit` · `/ai-code-audit` · `/ci-diagnose-drift` · `/ci-reproduce-failure` · `/ci-setup` · `/data-validate-live` · `/go-refactor` · `/node-refactor` · `/performance-check` · `/project-verify` · `/python-refactor` · `/shell-refactor` · `/smoke-manage` · `/terraform-refactor` · `/test-pin-bug` · `/test-vary-fixtures` · `/ux-review`
- **Infrastructure & Config**: `/api-optimize-bulk` · `/cache-warm-oob` · `/cli-audit-help` · `/config-audit` · `/config-debug-substitution` · `/config-validate-native` · `/data-design-ingestion` · `/deploy-diagnose-drift` · `/deploy-retire-component` · `/docker-compose-commandments` · `/docker-probe-internal` · `/llm-invoke-stdin` · `/pass-cli` · `/process-diagnose-stall` · `/project-scaffold` · `/renovate-config` · `/shell-audit-errexit` · `/shell-audit-pipefail` · `/version-pin`
- **Meta & Orchestration**: `/antipattern-detect` · `/code-audit` · `/env-check` · `/help` · `/learning-capture` · `/memory-compress` · `/session-checkpoint` · `/token-benchmark` · `/token-conserve`
- **Uncategorized**: `/automation-rework-breakeven` · `/code-audit-constitution` · `/code-to-design` · `/delegate` · `/delegate-setup` · `/deploy-reconcile` · `/design-loop` · `/design-md` · `/enhance-prompt` · `/extract-design-md` · `/extract-static-html` · `/false-green-check-audit` · `/generate-design` · `/i-have-adhd` · `/issue-manage` · `/lifecycle-run` · `/loop-scaffold` · `/manage-design-system` · `/pr-manage` · `/pr-smoke` · `/react-components` · `/react-native` · `/react-vite-dashboard` · `/refactor` · `/remotion` · `/render-verify` · `/review-round` · `/screen-prompts` · `/shadcn-ui` · `/shell-audit` · `/spec-amend` · `/spec-implement-loop` · `/stitch-loop` · `/taste-design` · `/test-isolate-ambient` · `/ui-delivery` · `/ui-verification` · `/upload-to-stitch`

Run `/help <query>` for descriptions and when-to-use.

<!-- markdownlint-enable MD013 -->
<!-- END COMMAND INDEX -->
