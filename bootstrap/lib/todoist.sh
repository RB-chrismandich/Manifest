#!/usr/bin/env bash
# todoist.sh - Opt-in Todoist board onboarding: ./bootstrap.sh --setup-todoist
#
# Runs only when --setup-todoist is given. main() dispatches here before any
# install, deploy, or auth step and exits, so a normal bootstrap,
# --update-config, or --reconfigure never calls 1Password or Todoist and never
# installs a sync schedule.
#
# This is a thin wrapper around `manifest board onboard`, which owns the
# reference check, the `op run` child, the read-only access check, preview and
# apply. Existing installs can run that command directly instead.
#
# Sourced by bootstrap.sh. bash 3.2-compatible.

# Print the manifest CLI to use: $MANIFEST_CLI (tests), the wrapper bootstrap
# installs, then PATH. Returns 1 when there is none.
todoist_manifest_cli() {
    if [[ -n "${MANIFEST_CLI:-}" ]]; then
        echo "$MANIFEST_CLI"
        return 0
    fi
    if [[ -x "$HOME/.local/bin/manifest" ]]; then
        echo "$HOME/.local/bin/manifest"
        return 0
    fi
    command -v manifest 2> /dev/null
}

todoist_credential_file() {
    echo "${XDG_CONFIG_HOME:-$HOME/.config}/manifest/todoist-credential.yml"
}

run_setup_todoist() {
    print_header "Todoist Board Onboarding"

    local cli
    if ! cli="$(todoist_manifest_cli)" || [[ -z "$cli" ]]; then
        print_error "manifest CLI not found. Run ./bootstrap.sh once to install it, then re-run with --setup-todoist."
        return 1
    fi

    # Ask for a reference only at a terminal, and only when none is saved.
    # A reference (op://vault/item/field) is not a secret; the token is.
    local ref="${TODOIST_OP_REF:-}"
    if [[ -z "$ref" && -t 0 && ! -f "$(todoist_credential_file)" ]]; then
        echo "1Password secret reference for the Todoist token (op://vault/item/field)."
        echo "Leave blank to use \$TODOIST_API_TOKEN or ~/.config/manifest/todoist.token."
        # Hidden, so a token pasted by mistake never shows on screen.
        read -r -s -p "Reference (input hidden): " ref || ref=""
        echo
    fi
    # Only a reference goes on the command line: anything else (most likely a
    # pasted token) is refused here, unprinted, before it reaches argv.
    if [[ -n "$ref" && "$ref" != op://* ]]; then
        print_error "That is not a 1Password secret reference (expected op://vault/item/field; in 1Password use Copy Secret Reference). The value was not printed or passed on."
        return 1
    fi

    local -a args=(board onboard)
    if [[ -n "$ref" ]]; then
        args+=(--op-ref "$ref")
    fi
    if [[ "${TODOIST_APPLY:-false}" == true ]]; then
        args+=(--apply)
    else
        print_info "Preview only: nothing in Todoist is created. Add --todoist-apply to apply."
    fi

    "$cli" "${args[@]}"
}
