#!/usr/bin/env bats

REPO_ROOT="$BATS_TEST_DIRNAME/../.."

setup() {
    export HOME="$BATS_TEST_TMPDIR/home"
    TARGET_DIR="$HOME/.claude"
    CODEX_TARGET_DIR="$HOME/.codex"
    MANIFEST_SKILLS_DIR="$HOME/.manifest/skills"
    ENABLE_CODEX=true
    SCRIPT_DIR="$REPO_ROOT"

    source "$REPO_ROOT/bootstrap/lib/common.sh"
    source "$REPO_ROOT/bootstrap/lib/deploy.sh"

    # Keep native plugin reconciliation offline and independent of the host.
    command_exists() {
        [[ "$1" != codex ]] && command -v "$1" > /dev/null
    }
}

@test "Codex deploy copies the global guide, not the repository guide" {
    deploy_codex_configs

    [ ! -L "$CODEX_TARGET_DIR/AGENTS.md" ] || return 1
    cmp "$SCRIPT_DIR/configs/codex/AGENTS.md" "$CODEX_TARGET_DIR/AGENTS.md" || return 1
    ! cmp -s "$SCRIPT_DIR/AGENTS.md" "$CODEX_TARGET_DIR/AGENTS.md"
}

@test "Codex deploy preserves prior guidance when the global source is missing" {
    SCRIPT_DIR="$BATS_TEST_TMPDIR/repo"
    mkdir -p "$SCRIPT_DIR" "$CODEX_TARGET_DIR"
    printf 'Repository guidance\n' > "$SCRIPT_DIR/AGENTS.md"
    printf 'Previous Codex guidance\n' > "$CODEX_TARGET_DIR/AGENTS.md"

    deploy_codex_configs

    [ "$(cat "$CODEX_TARGET_DIR/AGENTS.md")" = 'Previous Codex guidance' ]
}

@test "Codex deploy does not follow a global source symlink to the repository guide" {
    SCRIPT_DIR="$BATS_TEST_TMPDIR/repo"
    mkdir -p "$SCRIPT_DIR/configs/codex"
    printf 'Repository guidance\n' > "$SCRIPT_DIR/AGENTS.md"
    ln -s ../../AGENTS.md "$SCRIPT_DIR/configs/codex/AGENTS.md"

    deploy_codex_configs

    [ ! -e "$CODEX_TARGET_DIR/AGENTS.md" ]
}
