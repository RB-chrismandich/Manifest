#!/usr/bin/env bats

# Native install must respect saved toggles and keep absent CLIs informational.

load '../test_helper/bats-support/load'
load '../test_helper/bats-assert/load'

REPO_ROOT="$BATS_TEST_DIRNAME/../.."

setup() {
    export BATS_TMPDIR="${BATS_TMPDIR:-/tmp}"
    SANDBOX=$(mktemp -d "$BATS_TMPDIR/deploy_all_harness.XXXXXX")
    export HOME="$SANDBOX/home"
    export XDG_STATE_HOME="$SANDBOX/state"
    export ENABLE_CLAUDE=true ENABLE_CODEX=true ENABLE_CURSOR=true ENABLE_ANTIGRAVITY=true ENABLE_DEVIN=true
    export SCRIPT_DIR="$REPO_ROOT"
    export UV_LOG="$SANDBOX/uv.log"
    export UV_STATE=READY
    export UV_RC=0
    mkdir -p "$HOME/.local/bin" "$SANDBOX/bin"

    cat > "$HOME/.local/bin/uv" <<'STUB'
#!/bin/sh
printf '%s\n' "$*" > "$UV_LOG"
[ "$UV_RC" -ne 0 ] && { printf 'native refusal\n'; exit "$UV_RC"; }
printf '{"state":"%s"}\n' "$UV_STATE"
STUB
    chmod +x "$HOME/.local/bin/uv"
    # Direct consumer tests establish the same invocation-scoped capability
    # that check_uv provides to production bootstrap.
    export MANIFEST_VERIFIED_UV_BIN="$HOME/.local/bin/uv"

    export PATH="$SANDBOX/bin:/usr/bin:/bin"
    export RED='' GREEN='' BLUE='' YELLOW='' CYAN='' BOLD='' NC=''
    # shellcheck disable=SC1091
    source "$REPO_ROOT/bootstrap/lib/common.sh"
    # shellcheck disable=SC1091
    source "$REPO_ROOT/bootstrap/lib/deploy.sh"
}

teardown() {
    [[ -n "${SANDBOX:-}" && -d "$SANDBOX" ]] && rm -rf "$SANDBOX"
}

make_harness_cli() {
    printf '#!/bin/sh\nexit 0\n' > "$SANDBOX/bin/$1"
    chmod +x "$SANDBOX/bin/$1"
}

@test "all-harness install omits --harness so absent CLIs stay notes" {
    run sync_all_native_harnesses

    assert_success
    assert_equal "$(cat "$UV_LOG")" \
        "run --project $REPO_ROOT manifest install --source $REPO_ROOT --non-interactive --json"
    refute_output --partial "--harness"
}

@test "native install excludes disabled Cursor and Devin despite their CLIs being present" {
    export SERVICES_CONFIG="$HOME/services.yml"
    cat > "$SERVICES_CONFIG" <<'YAML'
services:
  cursor:
    enabled: false
  devin:
    enabled: false
YAML
    source "$REPO_ROOT/bootstrap/lib/config.sh"
    set_bootstrap_defaults
    load_existing_config
    local executable
    for executable in claude cursor-agent agy devin omp; do
        make_harness_cli "$executable"
    done

    run sync_all_native_harnesses

    assert_success
    assert_output --partial "codex: codex CLI not present"
    assert_equal "$(cat "$UV_LOG")" \
        "run --project $REPO_ROOT manifest install --source $REPO_ROOT --harness claude --harness antigravity --harness omp --non-interactive --json"
}

@test "native install does not fall back to flagless when no enabled CLI is present" {
    export ENABLE_CURSOR=false ENABLE_DEVIN=false
    make_harness_cli cursor-agent
    make_harness_cli devin

    run sync_all_native_harnesses

    assert_success
    assert_output --partial "No enabled harness CLI detected"
    [ ! -e "$UV_LOG" ]
}

@test "a refusing harness never fails the deploy" {
    export UV_RC=1

    run sync_all_native_harnesses

    assert_success
    assert_output --partial "native refusal"
}

@test "a non-READY state is reported, not swallowed" {
    export UV_STATE=DEGRADED

    run sync_all_native_harnesses

    assert_success
    assert_output --partial "DEGRADED"
}

@test "missing uv skips without failing the deploy" {
    rm -f "$HOME/.local/bin/uv"

    run sync_all_native_harnesses

    assert_success
    assert_output --partial "uv not available"
    [[ ! -f "$UV_LOG" ]]
}
