#!/usr/bin/env bats

# Jules support was retired with manifest-delegate, its only consumer. The
# flags stay as notice-only no-ops and an existing services.yml jules: section
# is ignored rather than leaking into another section.

load '../test_helper/bats-support/load'
load '../test_helper/bats-assert/load'

setup() {
    export SCRIPT_DIR="$BATS_TEST_DIRNAME/../.."
    source "$SCRIPT_DIR/bootstrap/lib/common.sh"
    source "$SCRIPT_DIR/bootstrap/lib/config.sh"
    set_bootstrap_defaults
}

@test "--enable-jules/--disable-jules parse as notice-only no-ops" {
    run bash -c "
        RED='' GREEN='' BLUE='' YELLOW='' CYAN='' BOLD='' NC=''
        source '$SCRIPT_DIR/bootstrap/lib/common.sh'
        source '$SCRIPT_DIR/bootstrap/lib/config.sh'
        set_bootstrap_defaults
        parse_bootstrap_args --enable-jules --disable-cursor --disable-jules
        echo \"cursor=\$ENABLE_CURSOR jules=\${ENABLE_JULES-unset}\"
    "
    assert_success
    assert_output --partial "--enable-jules ignored: Jules support was retired with manifest-delegate"
    assert_output --partial "--disable-jules ignored: Jules support was retired with manifest-delegate"
    assert_output --partial "cursor=false jules=unset"
}

@test "bootstrap no longer ships the Jules installer library" {
    [[ ! -e "$SCRIPT_DIR/bootstrap/lib/jules.sh" ]] || return 1
    run grep -n "check_jules" "$SCRIPT_DIR/bootstrap.sh"
    assert_failure
}

@test "an existing jules: section does not leak into the preceding service" {
    SERVICES_CONFIG="$BATS_TEST_TMPDIR/services.yml"
    printf 'services:\n  devin:\n    enabled: false\n  jules:\n    enabled: true\n' > "$SERVICES_CONFIG"
    load_existing_config
    assert_equal "$ENABLE_DEVIN" false
    assert_equal "${ENABLE_JULES-unset}" unset
}
