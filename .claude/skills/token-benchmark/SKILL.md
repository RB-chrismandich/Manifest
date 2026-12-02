---
name: token-benchmark
description: "Measure token overhead and quality delta from Manifest config across Claude and Antigravity CLI, from a Manifest checkout only (MONOREPO-ONLY: the installed bundle does not ship the runtime). Default --suite workflow scores code-review/security-triage/implementation/documentation fixtures across none/slim/full context with bounded repair; --suite academic keeps the legacy MMLU/HumanEval/HellaSwag/TruthfulQA regression prompts. Regenerates docs/TOKEN_BENCHMARK.md."
---

# Token Benchmark Skill

Measure how the Manifest configs affect token costs and response quality per CLI provider.

## Monorepo-only

This skill runs **against a Manifest checkout**, not from an installed bundle. Its
runtime lives under the repository's benchmark test tree and is deliberately not
vendored: it measures how *this repository's* config injection changes token
cost, so there is nothing for it to measure on a machine that only has the
installed plugin. It also regenerates the repository's token-benchmark document.

The preflight below fails fast and explains why, rather than surfacing a
`No such file or directory` traceback from a path the bundle never shipped.

## Prerequisites

Check that the following are available before running. Report any missing items and stop.

```bash
# Monorepo guard -- run this FIRST. The runtime below is a repo path, absent
# from the installed bundle by design (see "Monorepo-only" above).
if [ ! -d tests/token_benchmark ]; then
  echo "token-benchmark: this skill is monorepo-only." >&2
  echo "  The benchmark runtime package is not present under \$PWD." >&2
  echo "  Run it from a Manifest checkout; the installed bundle does not ship" >&2
  echo "  the benchmark runtime, and there is no Manifest config tree here to" >&2
  echo "  measure." >&2
  exit 2
fi

# The API path runs unless $ARGUMENTS has --cli-only or --report-only. This
# is the Execution block's own test (grep anywhere in $ARGUMENTS), so newline-
# or tab-separated flags pick the same path here as there. Only the API path
# needs the API key, uv or the SDKs, so neither mode below touches them.
if printf '%s\n' "${ARGUMENTS:-}" | grep -qE -- '--cli-only|--report-only'; then
  API_PATH=0
else
  API_PATH=1
fi

# API key -- test for a non-empty value and never print it.
if [ "$API_PATH" = 0 ]; then
  echo "ANTHROPIC_API_KEY: not needed (no API path)"
elif [ -n "${ANTHROPIC_API_KEY:-}" ]; then
  echo "ANTHROPIC_API_KEY: set"
else
  echo "ANTHROPIC_API_KEY: missing (required for the API path; --cli-only skips it)"
fi

# CLI binaries
command -v claude    && echo "claude binary: ok"    || echo "claude binary: missing"
command -v agy       && echo "agy binary: ok"       || echo "agy binary: missing (antigravity)"

# Python packages (uv-managed via the `benchmark` dependency group — #547).
# Probed only on the API path: `uv run --group benchmark` can resolve and
# install dependencies, which --cli-only and --report-only must never trigger.
if [ "$API_PATH" = 0 ]; then
  echo "SDK check: skipped (no API path; uv not needed)"
elif command -v uv >/dev/null 2>&1; then
  uv run --group benchmark python -c "import anthropic; print(f'anthropic {anthropic.__version__}: ok')" 2>/dev/null || echo "anthropic: missing — check [dependency-groups].benchmark in pyproject.toml"
else
  echo "uv: missing — required only for the API path (claude); not needed for --cli-only"
fi
```

If any API key or binary is missing, inform the user and offer to run with `--api-only` (skips CLI path) or
`--providers claude` (single provider). The harness itself hard-fails (exit 2, no rows
written) if the API path is requested without its SDK importable; `--cli-only` and `--report-only`
need no SDK and no `uv` — the execution step below only invokes `uv run` when the API path is
actually in play.

> **Antigravity caveat**: `agy` has no SDK and no verified `--system-prompt` mechanism (see
> `PROVIDER_CLI_CONFIG` in `tests/token_benchmark/benchmarks.py`), so it is **unsupported/quality-only**
> in this benchmark — it never produces Token-Overhead or Cost numbers, only (currently
> `unsupported`) CLI rows, rendered as such in `docs/TOKEN_BENCHMARK.md` rather than silently
> dropped. Do not build a tokenizer or a PRICING entry for it; that is out of scope by design.

## Suites

`--suite workflow` (the default) runs the controlled, four-fixture workflow
suite (code review, security triage, implementation, documentation) across
`none`/`slim`/`full` context conditions, with bounded per-trial repair on a
deterministic miss. `--suite academic` runs the legacy MMLU/HumanEval/
HellaSwag/TruthfulQA regression suite (the "Arguments"/"Execution" flags
below predate the workflow suite and remain academic-suite-only). `--suite
all` runs both, using each suite's own default conditions — pass
`--conditions` only with a single explicit `--suite`; it is rejected as
ambiguous with `--suite all`. The workflow suite only ever calls the
isolated, no-tool Claude API adapter (`tests/token_benchmark/
workflows/transport.py`); a requested provider/model tier that Manifest's
central model policy does not resolve is recorded `unsupported`, never
called.

## Arguments

Parse `$ARGUMENTS` for flags. The table mirrors the harness argparse
(`tests/token_benchmark/harness.py`) — keep them in sync (#548):

| Flag | Effect | Default |
|------|--------|---------|
| (none) | Workflow suite: all four fixtures, `none/slim/full`, 3 trials | — |
| `--suite <academic\|workflow\|all>` | Which suite(s) to run | `workflow` |
| `--providers <list>` | Comma-separated providers to run (e.g. `claude` alone is ~3 min) | `claude,antigravity` |
| `--api-only` | Academic suite only: skip the CLI path; API token/cost counts only (claude) | off |
| `--cli-only` | Academic suite only: skip the API path; run only the CLI behavioral/quality path — the only viable path for CLI-only providers with no SDK (e.g. `antigravity`) | off |
| `--sync-fixtures` | Sync `fixtures/manifest/` (and `fixtures-compressed/` if `--compression` given) from the live home before running | off |
| `--compression <N>` | With `--sync-fixtures`: also write `fixtures-compressed/` keeping the first N% of `CLAUDE.md` lines | unset |
| `--report-only` | Regenerate `docs/TOKEN_BENCHMARK.md` from existing `results/*.jsonl`; no new model calls at all | off |
| `--claude-model <id>` | Academic suite only: Claude model id used for the API path | `claude-sonnet-5` |
| `--conditions <list>` | Comma-separated conditions for the single selected `--suite`: `before,after,cached,tiered,compressed` (academic) or `none,slim,full` (workflow). Rejected with `--suite all`. | suite's own default |
| `--trials <N>` | Workflow suite: repeated trials per fixture/condition, balanced rotation across reps (must be positive) | `3` |
| `--timeout-seconds <N>` | Workflow suite: per-call timeout, including each repair attempt (must be positive) | `120` |
| `--fixture-image <ref>` | Workflow suite: locally available, immutable container image for grading `implementation` fixture responses. Omitted → implementation fixtures grade `unavailable`, never `passed`/`failed`. | unset |

## Execution

Run the harness from the repo root:

```bash
# Parse flags from $ARGUMENTS; default to the workflow suite, all providers
PROVIDERS="${PROVIDERS:-claude,antigravity}"
API_ONLY_FLAG="${API_ONLY_FLAG:-}"
CLI_ONLY_FLAG="${CLI_ONLY_FLAG:-}"
SYNC_FLAG="${SYNC_FLAG:-}"
SUITE_FLAG="${SUITE_FLAG:-}"
CONDITIONS_FLAG="${CONDITIONS_FLAG:-}"
TRIALS_FLAG="${TRIALS_FLAG:-}"
TIMEOUT_FLAG="${TIMEOUT_FLAG:-}"
FIXTURE_IMAGE_FLAG="${FIXTURE_IMAGE_FLAG:-}"

# Set vars from $ARGUMENTS
echo "$ARGUMENTS" | grep -q -- "--sync-fixtures" && SYNC_FLAG="--sync-fixtures"
echo "$ARGUMENTS" | grep -q -- "--api-only"       && API_ONLY_FLAG="--api-only"
echo "$ARGUMENTS" | grep -q -- "--cli-only"       && CLI_ONLY_FLAG="--cli-only"
echo "$ARGUMENTS" | grep -qP -- "--providers\s+(\S+)" && \
  PROVIDERS=$(echo "$ARGUMENTS" | grep -oP '(?<=--providers\s)\S+')
echo "$ARGUMENTS" | grep -qP -- "--suite\s+(\S+)" && \
  SUITE_FLAG="--suite $(echo "$ARGUMENTS" | grep -oP '(?<=--suite\s)\S+')"
echo "$ARGUMENTS" | grep -qP -- "--conditions\s+(\S+)" && \
  CONDITIONS_FLAG="--conditions $(echo "$ARGUMENTS" | grep -oP '(?<=--conditions\s)\S+')"
echo "$ARGUMENTS" | grep -qP -- "--trials\s+(\S+)" && \
  TRIALS_FLAG="--trials $(echo "$ARGUMENTS" | grep -oP '(?<=--trials\s)\S+')"
echo "$ARGUMENTS" | grep -qP -- "--timeout-seconds\s+(\S+)" && \
  TIMEOUT_FLAG="--timeout-seconds $(echo "$ARGUMENTS" | grep -oP '(?<=--timeout-seconds\s)\S+')"
echo "$ARGUMENTS" | grep -qP -- "--fixture-image\s+(\S+)" && \
  FIXTURE_IMAGE_FLAG="--fixture-image $(echo "$ARGUMENTS" | grep -oP '(?<=--fixture-image\s)\S+')"
echo "$ARGUMENTS" | grep -q -- "--report-only" && exec python3 tests/token_benchmark/harness.py --report-only

# Only invoke `uv run --group benchmark` for runs that actually touch a
# model call. --cli-only is academic-suite-only and SDK-free by design
# (#547); --report-only never reaches this far (handled above). Both must
# stay runnable with a plain `python3` — no uv resolution/installation.
if [ -n "$CLI_ONLY_FLAG" ]; then
  PYRUN="python3"
else
  PYRUN="uv run --group benchmark python"
fi

$PYRUN tests/token_benchmark/harness.py \
  --providers "$PROVIDERS" \
  $SYNC_FLAG \
  $API_ONLY_FLAG \
  $CLI_ONLY_FLAG \
  $SUITE_FLAG \
  $CONDITIONS_FLAG \
  $TRIALS_FLAG \
  $TIMEOUT_FLAG \
  $FIXTURE_IMAGE_FLAG
```

`--cli-only` (academic suite only) is the only viable path for a CLI-only provider with no API
SDK: pass `--suite academic --providers antigravity --cli-only` to run just its (currently
`unsupported`) quality path without touching claude's API path — and without requiring
`uv` to be installed.

## After the run

1. Print the summary table from `docs/TOKEN_BENCHMARK.md` (the `## Token Overhead` section).
2. Ask: "Commit the updated TOKEN_BENCHMARK.md? (y/n)"
3. If yes:

```bash
git add docs/TOKEN_BENCHMARK.md tests/token_benchmark/results/
git commit -m "chore: update token benchmark results $(date +%Y-%m-%d)"
```

`tests/token_benchmark/fixtures/` is a **committed, publicly-readable** tree.
Do not stage or commit `--sync-fixtures` output as part of this routine step.
`sync_fixtures()` only ever writes the one file the benchmark actually reads
(`.claude/CLAUDE.md`) — it never copies
`~/.claude/settings.json`, which can carry API keys under its `env` mapping.
If a fixture refresh is genuinely needed, review the diff and commit it as
its own deliberate change, separately from routine result updates.

## Expected runtime

- Workflow suite (default, 4 fixtures × 3 conditions × 3 trials, 1–2 providers): ~2–6 minutes,
  plus up to 2 bounded repair calls per deterministic miss.
- Academic suite, full run (all providers, API + CLI): ~8–15 minutes (20 prompts × 2 conditions
  × 3 providers)
- Academic suite, API-only (2 providers): ~4–6 minutes
- Academic suite, single provider: ~2–3 minutes
