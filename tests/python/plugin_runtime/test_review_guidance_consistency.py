"""Consistency checks for risk-based review guidance and activation policy."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml


@pytest.fixture
def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


ACTIVE_INDEPENDENT_REVIEW_GUIDES = (
    "configs/antigravity/GEMINI.md",
    "configs/claude/prompts/preflight_analysis.md",
    "docs/commands/state-machines.md",
    "docs/templates/README.md",
    "docs/templates/orchestration_prompt.md",
    "docs/templates/commands/issue-process.md",
    "docs/templates/patterns/command-state-machine.md",
)


@pytest.mark.parametrize("relative_path", ACTIVE_INDEPENDENT_REVIEW_GUIDES)
def test_active_independent_review_guides_use_only_the_five_condition_gate(
    repo_root: Path, relative_path: str
) -> None:
    source = " ".join(
        (repo_root / relative_path).read_text(encoding="utf-8").lower().split()
    )

    for condition in (
        "trust-boundary change",
        "destructive behavior",
        "broad compatibility or deployment change",
        "conflicting evidence or unresolved uncertainty",
        "a codebase-wide investigation with genuinely independent tracks",
    ):
        assert condition in source
    assert "independent-unit counts never trigger independent review" in source
    assert ">100 lines changed" not in source
    assert ">200 lines modified" not in source
    assert "each modified file" not in source


def test_issue_process_template_requires_attributed_evidence(
    repo_root: Path,
) -> None:
    source = (repo_root / "docs/templates/commands/issue-process.md").read_text(
        encoding="utf-8"
    )

    assert "`single-agent`, all applicable checks pass" in source
    assert "attributed review evidence resolves every load-bearing concern" in source
    assert "consensus >= 80%" not in source
    assert "**Independent-review consensus**" not in source


def test_validation_configs_do_not_duplicate_code_audit_activation(
    repo_root: Path,
) -> None:
    yaml_config = yaml.safe_load(
        (repo_root / "configs/claude/config/validation_criteria.yml").read_text(
            encoding="utf-8"
        )
    )

    policy = yaml_config["command_overrides"]["code-audit"]
    assert "auto_trigger" not in policy
    assert "trigger_patterns" not in policy


@pytest.mark.parametrize(
    "relative_path",
    (
        "AGENTS.md",
        "configs/claude/CLAUDE.md",
        "configs/antigravity/GEMINI.md",
        "configs/codex/AGENTS.md",
        "configs/cursor/rules/orchestration.mdc",
        "docs/commands/builtin.md",
        "docs/configuration/commands.md",
        "docs/getting-started/using-commands.md",
        "docs/commands/state-machines.md",
        "docs/diagrams/validation.md",
    ),
)
def test_active_guides_use_semantic_risk_routing(
    repo_root: Path, relative_path: str
) -> None:
    source = (repo_root / relative_path).read_text(encoding="utf-8")

    assert "confirmed" in source or "risk-based" in source
    assert "ALWAYS Use Parallel Agents For" not in source
    assert "code-audit` auto-triggers on security-sensitive patterns" not in source
    assert "auto-triggers on security-sensitive code" not in source
    assert "Code quality skill auto-triggers" not in source
    assert "The `code-audit` skill auto-triggers" not in source
    assert "skill_file_lines" not in source or "advisory" in source
    assert ">200 lines modified" not in source


def test_shared_dispatch_guidance_has_only_the_risk_gate(repo_root: Path) -> None:
    source = (repo_root / "configs/claude/references/sub-agent-dispatch.md").read_text(
        encoding="utf-8"
    )

    assert "independent_units >= 3" not in source
    assert "≥3 independent units" not in source
    assert "trust-boundary change" in source
    assert "Counts of files" in source


def test_shared_dispatch_scopes_risk_gate_to_review(
    repo_root: Path,
) -> None:
    source = (repo_root / "configs/claude/references/sub-agent-dispatch.md").read_text(
        encoding="utf-8"
    )

    assert "review and cross-verification" in source
    assert "workload decomposition" in source
    for skill_name in ("docs-all", "docs-improve", "issue-prioritize"):
        assert skill_name in source


@pytest.mark.parametrize(
    "bundle",
    ("manifest-workspace", "manifest-forge", "manifest-code-quality"),
)
def test_shipped_dispatch_references_use_supported_native_boundaries(
    repo_root: Path, bundle: str
) -> None:
    source = " ".join(
        (repo_root / "plugins" / bundle / "runtime/references/sub-agent-dispatch.md")
        .read_text(encoding="utf-8")
        .split()
    )

    assert "OMP parents submit all ready independent units in one `task` call" in source
    assert "supervise results, validate evidence, and aggregate findings" in source
    assert "bounded unit, acceptance criteria, and read/write scope" in source
    assert (
        "Claude Code parents use only native Agent types actually discovered" in source
    )
    assert "do not infer aliases, model overrides, or OMP role mappings" in source
    assert "hub" not in source.lower()


def test_refactor_dispatches_every_detected_ecosystem_sequentially(
    repo_root: Path,
) -> None:
    source = (
        repo_root / "plugins/manifest-code-quality/skills/refactor/SKILL.md"
    ).read_text(encoding="utf-8")

    assert "every matching engine sequentially" in source
    assert "aggregate" in source


@pytest.mark.parametrize(
    "command",
    (
        "python-refactor",
        "node-refactor",
        "go-refactor",
        "shell-refactor",
        "terraform-refactor",
    ),
)
def test_refactor_cross_verification_is_conditional_on_escalation(
    repo_root: Path, command: str
) -> None:
    config = yaml.safe_load(
        (repo_root / "configs/claude/config/validation_criteria.yml").read_text(
            encoding="utf-8"
        )
    )
    policy = config["command_overrides"][command]
    assert "cross_verification" not in policy["tier1_checks"]
    assert policy["conditional_tier1_checks"]["review_mode"]["escalated"] == [
        "cross_verification"
    ]
    assert "consensus_threshold" not in policy
    assert "conditional_consensus" not in policy


def test_shell_refactor_review_never_installs_or_executes_checkout_code(
    repo_root: Path,
) -> None:
    source = (
        repo_root / "plugins/manifest-code-quality/skills/shell-refactor/SKILL.md"
    ).read_text(encoding="utf-8")

    assert "npm install -g bats" not in source
    assert 'docker run --rm -v "$PWD:/work"' not in source
    assert "unavailable" in source
