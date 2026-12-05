#!/usr/bin/env bats
# Opt-in Todoist onboarding (bootstrap/lib/todoist.sh): --setup-todoist only
# wraps `manifest board onboard`, and nothing else in bootstrap reaches 1Password
# or Todoist. Fake op and manifest CLIs log every call; no network is used.

load '../test_helper/bats-support/load'
load '../test_helper/bats-assert/load'

REPO_ROOT="$BATS_TEST_DIRNAME/../.."

setup() {
    export BATS_TMPDIR="${BATS_TMPDIR:-/tmp}"
    SANDBOX=$(mktemp -d "$BATS_TMPDIR/bootstrap_todoist.XXXXXX")
    export HOME="$SANDBOX/home"
    export XDG_CONFIG_HOME="$SANDBOX/xdg/config"
    export XDG_DATA_HOME="$SANDBOX/xdg/data"
    export XDG_STATE_HOME="$SANDBOX/xdg/state"
    export MANIFEST_STATE_ROOT="$HOME/.manifest"
    FAKE_BIN="$SANDBOX/bin"
    CALLS="$SANDBOX/calls.log"
    mkdir -p "$HOME" "$XDG_CONFIG_HOME" "$FAKE_BIN"
    : > "$CALLS"
    # Every tool that could reach 1Password or Todoist logs and refuses.
    for tool in op manifest curl; do
        cat > "$FAKE_BIN/$tool" << EOF
#!/bin/bash
echo "$tool \$*" >> "$CALLS"
exit 0
EOF
        chmod +x "$FAKE_BIN/$tool"
    done
}

teardown() {
    [[ -n "$SANDBOX" && -d "$SANDBOX" ]] && rm -rf "$SANDBOX"
}

bootstrap() {
    run env PATH="$FAKE_BIN:/usr/bin:/bin" HOME="$HOME" \
        XDG_CONFIG_HOME="$XDG_CONFIG_HOME" XDG_DATA_HOME="$XDG_DATA_HOME" \
        XDG_STATE_HOME="$XDG_STATE_HOME" MANIFEST_STATE_ROOT="$MANIFEST_STATE_ROOT" \
        MANIFEST_CLI="${MANIFEST_CLI:-}" \
        bash "$REPO_ROOT/bootstrap.sh" "$@" < /dev/null
}

parse() {
    run bash -c "
        RED='' GREEN='' BLUE='' YELLOW='' CYAN='' BOLD='' NC=''
        source '$REPO_ROOT/bootstrap/lib/common.sh'
        source '$REPO_ROOT/bootstrap/lib/config.sh'
        set_bootstrap_defaults
        parse_bootstrap_args $*
        echo \"setup=\$SETUP_TODOIST ref=\$TODOIST_OP_REF apply=\$TODOIST_APPLY\"
    "
}

@test "Todoist onboarding is off by default" {
    parse --disable-cursor
    assert_success
    assert_output "setup=false ref= apply=false"
}

@test "--setup-todoist parses its reference and apply flags" {
    parse --setup-todoist --todoist-op-ref op://Vault/Item/credential --todoist-apply
    assert_success
    assert_output "setup=true ref=op://Vault/Item/credential apply=true"

    parse --setup-todoist --todoist-op-ref=op://Vault/Item/credential
    assert_success
    assert_output "setup=true ref=op://Vault/Item/credential apply=false"
}

@test "Todoist flags need --setup-todoist and run on their own" {
    parse --todoist-apply
    assert_failure
    assert_output --partial "need --setup-todoist"

    parse --setup-todoist --reconfigure
    assert_failure
    assert_output --partial "--setup-todoist runs on its own"

    parse --setup-todoist --todoist-op-ref
    assert_failure
    assert_output --partial "--todoist-op-ref needs a value"
}

@test "--help documents the Todoist onboarding flags" {
    bootstrap --help
    assert_success
    assert_output --partial "--setup-todoist"
    assert_output --partial "--todoist-op-ref"
    assert_output --partial "--todoist-apply"
    assert_output --partial "Never installs a sync schedule"
}

@test "--setup-todoist previews through manifest board onboard and nothing else" {
    MANIFEST_CLI="$FAKE_BIN/manifest" bootstrap --setup-todoist --todoist-op-ref "op://Private/Todoist API/credential"
    assert_success
    assert_output --partial "Preview only"
    run cat "$CALLS"
    assert_output "manifest board onboard --op-ref op://Private/Todoist API/credential"
    # No install, deploy or state setup ran.
    [[ ! -e "$HOME/.claude" && ! -e "$HOME/.manifest" ]]
}

@test "--setup-todoist --todoist-apply passes --apply" {
    MANIFEST_CLI="$FAKE_BIN/manifest" bootstrap --setup-todoist --todoist-apply
    assert_success
    run cat "$CALLS"
    assert_output "manifest board onboard --apply"
}

@test "--setup-todoist passes the onboarding command's failure through" {
    printf '#!/bin/bash\necho "Error: 1Password is locked" >&2\nexit 1\n' > "$FAKE_BIN/manifest"
    MANIFEST_CLI="$FAKE_BIN/manifest" bootstrap --setup-todoist
    assert_failure
    assert_output --partial "1Password is locked"
}

@test "--setup-todoist refuses a value that is not an op:// reference, unprinted" {
    # 40 hex characters, shaped like a token (built so scanners skip it).
    local token
    token="$(printf '0123456789abcdef%.0s' 1 2)01234567"
    MANIFEST_CLI="$FAKE_BIN/manifest" bootstrap --setup-todoist --todoist-op-ref "$token"
    assert_failure
    assert_output --partial "not a 1Password secret reference"
    refute_output --partial "$token"
    # Nothing ran, so the value never reached a command line.
    run cat "$CALLS"
    assert_output ""
}

@test "the interactive reference prompt hides what is typed" {
    run grep -n 'read -r -s -p "Reference' "$REPO_ROOT/bootstrap/lib/todoist.sh"
    assert_success
}

@test "--setup-todoist without a manifest CLI explains what to run first" {
    rm "$FAKE_BIN/manifest"
    bootstrap --setup-todoist
    assert_failure
    assert_output --partial "manifest CLI not found"
}

@test "--reconfigure never calls op, manifest board, or Todoist" {
    # Runs as far as the sandbox allows (it stops at the verified uv install,
    # which the curl stub refuses); onboarding must not run on the way.
    bootstrap --reconfigure --disable-cursor
    assert_output --partial "Reconfiguring Services"
    run cat "$CALLS"
    refute_output --partial "op "
    refute_output --partial "board"
    refute_output --partial "todoist"
}

@test "a normal bootstrap never calls op, manifest board, or Todoist" {
    # Same sandbox limit as above: it stops at the verified uv install.
    bootstrap --skip-install --skip-auth --disable-cursor
    assert_output --partial "AI Agent Support Framework Bootstrap"
    refute_output --partial "Todoist Board Onboarding"
    run cat "$CALLS"
    refute_output --partial "op "
    refute_output --partial "board"
    refute_output --partial "todoist"
}

@test "only main's --setup-todoist branch calls run_setup_todoist" {
    run grep -rn "run_setup_todoist" "$REPO_ROOT/bootstrap.sh" "$REPO_ROOT/bootstrap/lib"
    assert_success
    # The definition in todoist.sh, and the single gated call in main().
    assert_equal "$(printf '%s\n' "$output" | wc -l | tr -d ' ')" "2"
    run grep -B3 "run_setup_todoist || todoist_rc" "$REPO_ROOT/bootstrap.sh"
    assert_output --partial 'if [[ "$SETUP_TODOIST" == true ]]; then'
    # No other bootstrap library runs op or the onboarding command (help text
    # in config.sh only names it).
    run bash -c "grep -rnE 'op run|board onboard |op-run' '$REPO_ROOT/bootstrap/lib' | grep -v '/todoist.sh:' | grep -v 'echo ' | grep -vE ':[0-9]+:[[:space:]]*#'"
    assert_output ""
}
