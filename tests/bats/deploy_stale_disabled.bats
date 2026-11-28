#!/usr/bin/env bats
# Tests for warn_stale_disabled_configs() — #549.
#
# When a service is disabled, bootstrap skips deploying its configs, but any
# previously deployed copy is left in place and silently goes stale. The deploy
# summary must print a one-line warning naming the service and the stale path.
# Detection is presence-based; the function never deletes or modifies files.

load '../test_helper/bats-support/load'
load '../test_helper/bats-assert/load'

REPO_ROOT="$BATS_TEST_DIRNAME/../.."

setup() {
    # Isolate the APM domain registry. Without this the suite reads the REPO's
    # live apm_domains.yml, so activating a domain there (SC-006) makes
    # deploy_home_skills stand down and every skill assertion below fails on a
    # developer machine while passing in CI. Ambient state must not decide a
    # test's outcome.
    export MANIFEST_APM_DOMAINS="$BATS_TEST_TMPDIR/no-apm-domains.yml"
    printf 'domains: []\n' > "$MANIFEST_APM_DOMAINS"

    SANDBOX=$(mktemp -d "${BATS_TMPDIR:-/tmp}/deploy_stale.XXXXXX")
    export HOME="$SANDBOX/home"
    export XDG_STATE_HOME="$SANDBOX/state"
    mkdir -p "$HOME"
    export TARGET_DIR="$SANDBOX/dotclaude"
    export AGY_GEMINI_HOME="$SANDBOX/dotgemini"
    export CURSOR_TARGET_DIR="$SANDBOX/dotcursor"
    export CODEX_TARGET_DIR="$SANDBOX/dotcodex"
    export ANTIGRAVITY_TARGET_DIR="$SANDBOX/dotantigravity"
    # Default everything enabled; individual tests flip what they exercise.
    export ENABLE_CLAUDE=true ENABLE_CURSOR=true \
        ENABLE_CODEX=true ENABLE_ANTIGRAVITY=true
    # shellcheck disable=SC1090
    source "$REPO_ROOT/bootstrap/lib/common.sh"
    # shellcheck disable=SC1090
    source "$REPO_ROOT/bootstrap/lib/deploy.sh"
}

teardown() {
    [[ -n "${SANDBOX:-}" && -d "$SANDBOX" ]] && rm -rf "$SANDBOX"
    return 0
}

@test "disabled service with a deployed config warns, naming service and path" {
    export ENABLE_CODEX=false
    mkdir -p "$CODEX_TARGET_DIR"
    echo "stale guide" > "$CODEX_TARGET_DIR/AGENTS.md"

    run warn_stale_disabled_configs
    assert_success
    assert_output --partial "codex"
    assert_output --partial "$CODEX_TARGET_DIR/AGENTS.md"
}

@test "disabled service with no deployed config is silent" {
    export ENABLE_CODEX=false
    # No ~/.codex/AGENTS.md written.
    run warn_stale_disabled_configs
    assert_success
    refute_output --partial "codex"
}

@test "enabled service with a deployed config is silent" {
    export ENABLE_CODEX=true
    mkdir -p "$CODEX_TARGET_DIR"
    echo "current guide" > "$CODEX_TARGET_DIR/AGENTS.md"

    run warn_stale_disabled_configs
    assert_success
    refute_output --partial "codex"
}

@test "warns once per disabled-and-present service across multiple services" {
    export ENABLE_CURSOR=false ENABLE_CODEX=false
    mkdir -p "$CURSOR_TARGET_DIR/rules" "$CODEX_TARGET_DIR"
    echo x > "$CODEX_TARGET_DIR/AGENTS.md"

    run warn_stale_disabled_configs
    assert_success
    assert_output --partial "cursor"
    assert_output --partial "codex"
    # Exactly two warning lines (one per stale service), nothing else.
    assert_equal "$(printf '%s\n' "$output" | grep -c .)" 2
}

@test "detects a deployed cursor rules directory (not just single files)" {
    export ENABLE_CURSOR=false
    mkdir -p "$CURSOR_TARGET_DIR/rules"

    run warn_stale_disabled_configs
    assert_success
    assert_output --partial "cursor"
    assert_output --partial "$CURSOR_TARGET_DIR/rules"
}

@test "detects a dangling deployed symlink left by a prior deploy" {
    export ENABLE_ANTIGRAVITY=false
    mkdir -p "$ANTIGRAVITY_TARGET_DIR"
    ln -s "$SANDBOX/nonexistent-source" "$ANTIGRAVITY_TARGET_DIR/config"

    run warn_stale_disabled_configs
    assert_success
    assert_output --partial "antigravity"
}

@test "warning-only: does not delete or modify the deployed config" {
    export ENABLE_CODEX=false
    mkdir -p "$CODEX_TARGET_DIR"
    echo "keep me" > "$CODEX_TARGET_DIR/AGENTS.md"

    run warn_stale_disabled_configs
    assert_success
    [ -f "$CODEX_TARGET_DIR/AGENTS.md" ]
    assert_equal "$(cat "$CODEX_TARGET_DIR/AGENTS.md")" "keep me"
}

@test "all services enabled and present produces no output" {
    mkdir -p "$TARGET_DIR" "$CODEX_TARGET_DIR"
    echo x > "$TARGET_DIR/CLAUDE.md"
    echo x > "$CODEX_TARGET_DIR/AGENTS.md"

    run warn_stale_disabled_configs
    assert_success
    assert_output ""
}

@test "repoint_sibling_skill_links does not create a disabled Cursor skills link" {
    export ENABLE_CURSOR=false ENABLE_DEVIN=false
    export MANIFEST_SKILLS_DIR="$HOME/.manifest/skills"
    mkdir -p "$MANIFEST_SKILLS_DIR"

    run repoint_sibling_skill_links

    assert_success
    [ ! -e "$CURSOR_TARGET_DIR" ]
    assert_equal "$(readlink "$ANTIGRAVITY_TARGET_DIR/skills")" "$MANIFEST_SKILLS_DIR"
}

@test "repoint_sibling_skill_links prunes disabled owned links even when the root is missing" {
    export ENABLE_CURSOR=false ENABLE_ANTIGRAVITY=false
    export MANIFEST_SKILLS_DIR="$HOME/.manifest/skills"
    mkdir -p "$CURSOR_TARGET_DIR" "$ANTIGRAVITY_TARGET_DIR"
    ln -s "$MANIFEST_SKILLS_DIR" "$CURSOR_TARGET_DIR/skills"
    ln -s "$MANIFEST_SKILLS_DIR" "$ANTIGRAVITY_TARGET_DIR/skills"

    run repoint_sibling_skill_links

    assert_success
    [ ! -L "$CURSOR_TARGET_DIR/skills" ]
    [ ! -L "$ANTIGRAVITY_TARGET_DIR/skills" ]
}

@test "repoint_sibling_skill_links leaves a disabled user's foreign link and real directory in place" {
    export ENABLE_CURSOR=false ENABLE_ANTIGRAVITY=false
    export MANIFEST_SKILLS_DIR="$HOME/.manifest/skills"
    mkdir -p "$MANIFEST_SKILLS_DIR" "$CURSOR_TARGET_DIR" "$ANTIGRAVITY_TARGET_DIR/skills"
    ln -s "$HOME/own-skills" "$CURSOR_TARGET_DIR/skills"
    printf 'preserve\n' > "$ANTIGRAVITY_TARGET_DIR/skills/own"

    run repoint_sibling_skill_links

    assert_success
    assert_equal "$(readlink "$CURSOR_TARGET_DIR/skills")" "$HOME/own-skills"
    [ ! -L "$ANTIGRAVITY_TARGET_DIR/skills" ]
    assert_equal "$(cat "$ANTIGRAVITY_TARGET_DIR/skills/own")" "preserve"
}

# ---- end-to-end: deploy_configs() honoring ENABLE_CLAUDE for the "claude"
# entry (#549 follow-up). The unit tests above hand-place files and never
# exercise the real deploy path, so they could not catch that deploy_configs()
# used to redeploy $TARGET_DIR/CLAUDE.md unconditionally — making the "claude"
# entry in warn_stale_disabled_configs' entries array a guaranteed false
# positive on every `--disable-claude` run (a documented workflow, README:284).
# These drive the REAL deploy_configs() against the real repo source.

setup_e2e_deploy() {
    export SCRIPT_DIR="$REPO_ROOT"
    export HOME="$SANDBOX/home"
    export TARGET_DIR="$HOME/.claude"
    export MANIFEST_OUTPUT_DIR="$HOME/.manifest/outputs"
    export FORCE=false

    # Isolate heavy/secondary routines unrelated to this behavior (network,
    # other assistants) — mirrors deploy_runtime_state_e2e.bats.
    write_services_config()      { :; }
    deploy_cursor_configs()      { :; }
    deploy_codex_configs()       { :; }
    deploy_antigravity_configs() { :; }
    register_manifest_marketplace() { :; }
    sync_all_native_harnesses()   { :; }
    deploy_sync_skills()         { :; }
}

@test "e2e fresh install with ENABLE_CLAUDE=false deploys shared infra but not CLAUDE.md" {
    setup_e2e_deploy
    export ENABLE_CLAUDE=false

    deploy_configs

    [ ! -e "$TARGET_DIR/CLAUDE.md" ]
    # Shared infra other assistants symlink into must still be deployed —
    # disabling Claude must not starve an enabled Cursor/Codex/Antigravity.
    [ -d "$TARGET_DIR/config" ]
    [ -d "$TARGET_DIR/scripts" ]
    [ -d "$TARGET_DIR/skills/code-audit" ]

    # And the warning function's premise now holds: nothing was ever deployed,
    # so there is nothing stale to warn about.
    export CURSOR_TARGET_DIR="$HOME/.cursor" \
        CODEX_TARGET_DIR="$HOME/.codex" ANTIGRAVITY_TARGET_DIR="$HOME/.antigravity"
    export ENABLE_CURSOR=true ENABLE_CODEX=true ENABLE_ANTIGRAVITY=true
    run warn_stale_disabled_configs
    assert_success
    refute_output --partial "claude"
}

@test "e2e re-deploy with ENABLE_CLAUDE=false leaves a prior CLAUDE.md stale, and the warning fires" {
    setup_e2e_deploy
    export ENABLE_CLAUDE=true
    deploy_configs
    [ -f "$TARGET_DIR/CLAUDE.md" ]
    grep -q "Claude Orchestration Guide" "$TARGET_DIR/CLAUDE.md"

    # Simulate the user now running --reconfigure --disable-claude: the repo's
    # CLAUDE.md must NOT be refreshed, and the pre-existing copy must be left
    # exactly as-is (stale), not deleted.
    echo "STALE PRIOR CONTENT" > "$TARGET_DIR/CLAUDE.md"
    export ENABLE_CLAUDE=false FORCE=true
    deploy_configs

    [ -f "$TARGET_DIR/CLAUDE.md" ]
    assert_equal "$(cat "$TARGET_DIR/CLAUDE.md")" "STALE PRIOR CONTENT"
    # Shared infra was still refreshed regardless of the Claude toggle.
    [ -d "$TARGET_DIR/config" ]

    export CURSOR_TARGET_DIR="$HOME/.cursor" \
        CODEX_TARGET_DIR="$HOME/.codex" ANTIGRAVITY_TARGET_DIR="$HOME/.antigravity"
    export ENABLE_CURSOR=true ENABLE_CODEX=true ENABLE_ANTIGRAVITY=true
    run warn_stale_disabled_configs
    assert_success
    assert_output --partial "claude"
    assert_output --partial "$TARGET_DIR/CLAUDE.md"
}

@test "e2e ENABLE_CLAUDE=true (default) still (re)deploys CLAUDE.md fresh from source" {
    setup_e2e_deploy
    export ENABLE_CLAUDE=true
    mkdir -p "$TARGET_DIR"
    echo "old content" > "$TARGET_DIR/CLAUDE.md"

    export FORCE=true
    deploy_configs

    [ -f "$TARGET_DIR/CLAUDE.md" ]
    grep -q "Claude Orchestration Guide" "$TARGET_DIR/CLAUDE.md"
    [ "$(cat "$TARGET_DIR/CLAUDE.md")" != "old content" ]
}

# ---- verify_installation: CLAUDE.md required_files guard (#549 follow-up) ----
#
# deploy_configs() skips copying CLAUDE.md when ENABLE_CLAUDE is false (see the
# e2e tests above), but verify_installation()'s required_files array used to
# require "$TARGET_DIR/CLAUDE.md" unconditionally — so a `--disable-claude`
# bootstrap followed by `verify` falsely reported "Missing: CLAUDE.md". Fixed
# the same way the pre-existing Antigravity entry in the same array is
# guarded: only require CLAUDE.md when ENABLE_CLAUDE is (default-)true.

setup_verify_installation() {
    export HOME="$SANDBOX/home"
    mkdir -p "$HOME"
    export MANIFEST_STATE_DIR="$HOME/.manifest"
    export MANIFEST_OUTPUT_DIR="$MANIFEST_STATE_DIR/orchestration/outputs"
    export MANIFEST_TMP_DIR="$MANIFEST_STATE_DIR/tmp"
    export ENABLE_GH=false ENABLE_GLAB=false
}

@test "verify_installation does not report CLAUDE.md as missing when ENABLE_CLAUDE is false" {
    export ENABLE_CLAUDE=false
    setup_verify_installation
    # No $TARGET_DIR/CLAUDE.md written — mirrors a real --disable-claude deploy.
    run verify_installation
    refute_output --partial "Missing: ${TARGET_DIR#"$HOME"/}/CLAUDE.md"
    refute_output --partial "$TARGET_DIR/CLAUDE.md"
}

@test "verify_installation still reports CLAUDE.md as Found when ENABLE_CLAUDE is true and file present" {
    export ENABLE_CLAUDE=true
    setup_verify_installation
    mkdir -p "$TARGET_DIR"
    echo "guide" > "$TARGET_DIR/CLAUDE.md"
    run verify_installation
    assert_output --partial "Found:"
    assert_output --partial "$TARGET_DIR/CLAUDE.md"
}

@test "verify_installation still reports CLAUDE.md as Missing when ENABLE_CLAUDE is true and file absent" {
    export ENABLE_CLAUDE=true
    setup_verify_installation
    # No $TARGET_DIR/CLAUDE.md written — a genuinely broken enabled install.
    run verify_installation
    assert_output --partial "Missing:"
    assert_output --partial "$TARGET_DIR/CLAUDE.md"
}

@test "verify_installation does not report cursor files as missing when ENABLE_CURSOR is false" {
    export ENABLE_CURSOR=false
    setup_verify_installation
    run verify_installation
    refute_output --partial "$CURSOR_TARGET_DIR"

    export ENABLE_CURSOR=true
    setup_verify_installation
    run verify_installation
    assert_output --partial "Missing:"
    assert_output --partial "$CURSOR_TARGET_DIR"
}

@test "verify_installation checks agy's GEMINI.md guide only when ENABLE_ANTIGRAVITY is true" {
    export ENABLE_ANTIGRAVITY=false
    setup_verify_installation
    run verify_installation
    refute_output --partial "$AGY_GEMINI_HOME/GEMINI.md"

    export ENABLE_ANTIGRAVITY=true
    setup_verify_installation
    run verify_installation
    assert_output --partial "Missing:"
    assert_output --partial "$AGY_GEMINI_HOME/GEMINI.md"
}

@test "verify_installation does not report codex files as missing when ENABLE_CODEX is false" {
    export ENABLE_CODEX=false
    setup_verify_installation
    run verify_installation
    refute_output --partial "$CODEX_TARGET_DIR"

    export ENABLE_CODEX=true
    setup_verify_installation
    run verify_installation
    assert_output --partial "Missing:"
    assert_output --partial "$CODEX_TARGET_DIR"
}

# ---- warn_retired_issue_hooks(): retired ~/.claude hook registration ----
#
# Users who enabled issue hooks from the retired configs installer keep a
# PostToolUse entry in ~/.claude/settings.json that points at the now-deleted
# ~/.claude/scripts/issue_support_hook.sh. The function is detect-and-warn
# only; it must never edit settings.json.

@test "warn_retired_issue_hooks warns when settings.json registers the retired hook" {
    export HOME="$SANDBOX/home"
    mkdir -p "$HOME/.claude"
    cat > "$HOME/.claude/settings.json" <<'JSON'
{"hooks":{"PostToolUse":[{"hooks":[{"type":"command","command":"~/.claude/scripts/issue_support_hook.sh"}]}]}}
JSON

    run warn_retired_issue_hooks
    assert_success
    assert_output --partial "Retired issue hook still registered"
    assert_output --partial "install_issue_hooks.sh --remove --settings ~/.claude/settings.json"
    # Warning-only: the settings file is left byte-for-byte untouched.
    grep -q 'issue_support_hook.sh' "$HOME/.claude/settings.json"
}

@test "warn_retired_issue_hooks is silent when no retired hook is registered" {
    export HOME="$SANDBOX/home"
    mkdir -p "$HOME/.claude"
    cat > "$HOME/.claude/settings.json" <<'JSON'
{"hooks":{"PostToolUse":[{"hooks":[{"type":"command","command":"manifest-forge/runtime/bin/issue_support_hook.sh"}]}]}}
JSON

    run warn_retired_issue_hooks
    assert_success
    assert_output ""

    # No settings.json at all must also stay silent (fresh machine).
    rm "$HOME/.claude/settings.json"
    run warn_retired_issue_hooks
    assert_success
    assert_output ""
}
