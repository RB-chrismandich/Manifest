# Service Configuration

> Enable coding harnesses and optional integrations.

**Last Updated**: 2026-09-12

`~/.claude/config/services.yml` records enabled harnesses and opt-in components.
Bootstrap writes the file during setup; use `./bootstrap.sh --reconfigure` to
change the selection.

Bootstrap skips native plugin installation and state directory creation for disabled
harnesses. For disabled Cursor and Antigravity services, a full deployment removes
only `skills` symlinks that point directly at Manifest's shared skills catalog.
Other links, real directories, and existing state are left in place.

Disabling a harness does not uninstall it. If a disabled harness is still in the
installation receipt, bootstrap defers receipt-wide native updates and reports
how to uninstall or re-enable that harness.

Service state does not control OMP worker selection. Interactive work uses the
harness-native `task` and `hub` contract. Retained noninteractive integrations
resolve a single available provider through `model_policy.yml` and report a
clear route or failure.

---

[← Configuration](README.md)
