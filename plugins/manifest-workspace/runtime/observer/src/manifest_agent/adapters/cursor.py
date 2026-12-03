"""Cursor native marketplace adapter."""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from manifest_agent.adapters.base import (
    CapabilityAdapterMixin,
    Detection,
    NativeMcpInventory,
    combine_results,
    native_command_result,
    normalize_native_mcp_inventory,
)
from manifest_agent.capabilities import CapabilityConflict
from manifest_agent.capability_cursor import adopt_legacy_cursor_mcp
from manifest_agent.contracts import DOMAIN_BUNDLES
from manifest_agent.models import (
    AdapterPluginState,
    CapabilityTier,
    CommandResult,
    DesiredState,
    HarnessReceipt,
    HarnessResult,
    MarketplaceSourceKind,
    OwnedEntry,
    ResultState,
)
from manifest_agent.ownership import (
    OWNED_STATUS,
    OwnershipError,
    cursor_marketplace_ownership_errors,
    owned_capability_entry,
)
from manifest_agent.process import CommandRunner, redact_text
from manifest_agent.release import REPOSITORY_URL

_ADAPTER_VERSION = "1"
_COMMIT = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")
_MARKETPLACE_CAPABILITY = "marketplace:manifest"
_MARKETPLACE_OWNERSHIP = "marketplace.ownership"
_LIST_MARKETPLACES = ("plugin", "marketplace", "list", "--format", "json")
_RECONCILE_HINT = "`manifest reconcile --harness all --apply`"


class CursorAdapter(CapabilityAdapterMixin):
    """Index Manifest in Cursor without inventing an activation mechanism."""

    name = "cursor"
    executable = "cursor-agent"
    adapter_version = _ADAPTER_VERSION

    def __init__(
        self,
        runner: CommandRunner | None = None,
        *,
        which: Callable[[str], str | None] = shutil.which,
        env: Mapping[str, str] | None = None,
        repository_url: str = REPOSITORY_URL,
        native_mcp_inventory: NativeMcpInventory = (),
    ) -> None:
        from manifest_agent.ownership import ownership_key_path

        self.runner = runner or CommandRunner()
        self._which = which
        self._env = env
        self._repository_url = repository_url
        self._native_mcp_inventory = normalize_native_mcp_inventory(
            native_mcp_inventory
        )
        self._ownership_key_path = ownership_key_path(env)

    def bind_ownership_authority(self, key_path) -> None:
        """Use the receipt directory's trusted capability authority."""
        self._ownership_key_path = Path(key_path)

    def detect(self) -> Detection:
        """Report Cursor Agent availability and its native version."""
        executable = self._which(self.executable)
        if executable is None:
            return Detection(False, None, None, "cursor-agent CLI not present")
        command, error = self._execute((executable, "--version"))
        if error is not None:
            return Detection(True, executable, None, error.errors[0])
        assert command is not None
        if command.returncode != 0:
            result = native_command_result(self.name, command, CapabilityTier.REQUIRED)
            return Detection(True, executable, None, result.errors[0])
        version = command.stdout.strip().splitlines()
        return Detection(
            True,
            executable,
            redact_text(version[0]) if version else None,
        )

    def inspect(self, desired: DesiredState) -> HarnessResult:
        """Verify the immutable user marketplace and documented plugin inventory."""
        invalid = _validate_desired(desired)
        if invalid is not None:
            return invalid
        command, error = self._execute((self.executable, *_LIST_MARKETPLACES))
        if error is not None:
            return error
        assert command is not None
        if command.returncode != 0:
            return native_command_result(self.name, command, CapabilityTier.REQUIRED)
        row, parse_error = _marketplace_row(command.stdout)
        if parse_error is not None:
            return _blocked(parse_error)
        identity_error = _identity_error(desired, row)
        if identity_error is not None:
            return _blocked(identity_error)
        marketplace = HarnessResult(
            self.name,
            ResultState.READY,
            (),
            {_MARKETPLACE_CAPABILITY: "verified"},
        )
        return combine_results(marketplace, self._inspect_plugin_support())

    def inspect_receipt(self, desired: DesiredState) -> HarnessResult:
        """Also surface failed ownership adoption during read-only reconcile."""
        return _with_recorded_ownership(self.inspect(desired), _prior_receipt(desired))

    def install(
        self, desired: DesiredState, *, legacy_repair: bool = False
    ) -> HarnessResult:
        """Index the exact recorded Git commit and report activation truthfully."""
        invalid = _validate_desired(desired)
        if invalid is not None:
            return invalid
        if desired.repository_url != self._repository_url:
            return _blocked("Cursor marketplace must use the canonical Manifest URL")
        prior = _prior_receipt(desired)
        try:
            entry = (
                owned_capability_entry(
                    "marketplace",
                    self._repository_url,
                    key_path=self._ownership_key_path,
                )
                if prior is None
                else None
            )
        except (OwnershipError, OSError) as error:
            return _blocked(str(error))
        command, error = self._execute(
            (
                self.executable,
                "plugin",
                "marketplace",
                "add",
                desired.repository_url,
                "--git-ref",
                desired.source_commit,
            )
        )
        if error is not None:
            return error
        assert command is not None
        if command.returncode != 0:
            return native_command_result(self.name, command, CapabilityTier.REQUIRED)
        inspected = self.inspect(desired)
        if inspected.capabilities.get(_MARKETPLACE_CAPABILITY) != "verified":
            return inspected
        result = combine_results(inspected, self.install_capabilities(desired))
        if entry is not None:
            return _with_marketplace_ownership(result, entry)
        if (
            legacy_repair
            and prior is not None
            and _legacy_receipt(prior)
            and result.state in {ResultState.READY, ResultState.DEGRADED}
        ):
            return _repair_legacy_ownership(
                result,
                self._repository_url,
                env=self._env,
                key_path=self._ownership_key_path,
            )
        # Refreshes can carry existing authority forward, but never claim a
        # legacy marketplace before its MCP ownership has been repaired.
        return _with_recorded_ownership(result, prior)

    def repair(self, desired: DesiredState) -> HarnessResult:
        """Repair an existing installation during explicit reconcile apply."""
        return self.install(desired, legacy_repair=True)

    def _native_reconcile_inventory(
        self,
        desired: DesiredState,
        *,
        capture_backups: bool,
        identifiers: set[str] | None = None,
    ) -> tuple[AdapterPluginState, ...]:
        del desired, capture_backups, identifiers
        command, error = self._execute((self.executable, *_LIST_MARKETPLACES))
        if error is not None or command is None:
            raise ValueError("Cursor marketplace inventory is unavailable")
        row, parse_error = _marketplace_row(command.stdout)
        if parse_error is not None:
            raise ValueError(parse_error)
        source = row.get("gitUrl")
        reference = row.get("gitRef")
        scope = row.get("scope")
        if (
            not isinstance(source, str)
            or not isinstance(reference, str)
            or scope != "user"
        ):
            raise ValueError("Cursor marketplace inventory lacks exact native metadata")
        return (
            AdapterPluginState(
                "manifest-marketplace",
                reference,
                True,
                source_identity=_normalized_url(source),
            ),
        )

    def _desired_reconcile_inventory(
        self, desired: DesiredState
    ) -> tuple[AdapterPluginState, ...]:
        return (
            AdapterPluginState(
                "manifest-marketplace",
                desired.source_commit,
                True,
                source_identity=_normalized_url(desired.repository_url),
            ),
        )

    def uninstall(self, receipt: HarnessReceipt) -> HarnessResult:
        """Remove an authenticated marketplace and other receipt-owned capabilities."""
        # Cursor reports a marketplace, not a plugin inventory.
        invalid = self.validate_uninstall_receipt(receipt, receipt.plugin_ids, ())
        if invalid is not None:
            return invalid
        if not _is_url(self._repository_url):
            return _blocked("configured Manifest repository URL is invalid")
        ownership_errors = cursor_marketplace_ownership_errors(
            receipt,
            self._repository_url,
            env=self._env,
            key_path=self._ownership_key_path,
        )
        if ownership_errors:
            return _blocked("; ".join(ownership_errors))
        capabilities = self.remove_capabilities(receipt)
        if capabilities.state is not ResultState.READY:
            return capabilities
        command, error = self._execute(
            (
                self.executable,
                "plugin",
                "marketplace",
                "remove",
                self._repository_url,
            )
        )
        if error is not None:
            return combine_results(capabilities, error)
        assert command is not None
        if command.returncode != 0:
            failure = native_command_result(self.name, command, CapabilityTier.REQUIRED)
            return combine_results(capabilities, failure)
        success = HarnessResult(self.name, ResultState.READY, (), {})
        return combine_results(capabilities, success)

    def _inspect_plugin_support(self) -> HarnessResult:
        command, error = self._execute((self.executable, "plugin", "--help"))
        if error is not None:
            return error
        assert command is not None
        if command.returncode != 0:
            return native_command_result(self.name, command, CapabilityTier.REQUIRED)
        return _plugin_support(command.stdout)

    def _execute(
        self, argv: Sequence[str]
    ) -> tuple[CommandResult | None, HarnessResult | None]:
        try:
            return self.runner.run(argv, env=self._env), None
        # constitution: exempt C-ERR -- adapter boundary returns redacted errors.
        except Exception as error:
            diagnostic = redact_text(
                f"native command execution failed ({type(error).__name__}): {error}"
            )
            return None, _blocked(diagnostic)


def _prior_receipt(desired: DesiredState) -> HarnessReceipt | None:
    return next(
        (
            receipt
            for receipt in desired.prior_harness_receipts
            if receipt.harness == "cursor"
        ),
        None,
    )


def _legacy_receipt(receipt: HarnessReceipt) -> bool:
    return (
        receipt.harness == "cursor"
        and receipt.adapter_version == _ADAPTER_VERSION
        and receipt.verified
        and not (receipt.errors or receipt.plugin_ids)
        and all(entry.kind != "marketplace" for entry in receipt.owned_entries)
    )


def _repair_legacy_ownership(
    result: HarnessResult,
    repository_url: str,
    *,
    env: Mapping[str, str] | None,
    key_path: Path,
) -> HarnessResult:
    try:
        adopted = adopt_legacy_cursor_mcp(result, env=env, key_path=key_path)
        entry = owned_capability_entry("marketplace", repository_url, key_path=key_path)
    except (CapabilityConflict, OwnershipError, OSError, ValueError) as error:
        # Native state is verified, but failed adoption grants no authority.
        # Persist the failed capability so explicit reconcile can retry.
        return _adoption_failed(result, str(error))
    return _with_marketplace_ownership(adopted, entry)


def _with_marketplace_ownership(
    result: HarnessResult, entry: OwnedEntry
) -> HarnessResult:
    return replace(
        result,
        capabilities={**result.capabilities, _MARKETPLACE_OWNERSHIP: OWNED_STATUS},
        owned_entries=(entry, *result.owned_entries),
    )


def _with_recorded_ownership(
    result: HarnessResult, receipt: HarnessReceipt | None
) -> HarnessResult:
    status = receipt.capabilities.get(_MARKETPLACE_OWNERSHIP) if receipt else None
    if status == "failed":
        return _adoption_failed(result)
    if status == OWNED_STATUS:
        return replace(
            result, capabilities={**result.capabilities, _MARKETPLACE_OWNERSHIP: status}
        )
    return result


def _adoption_failed(result: HarnessResult, detail: str | None = None) -> HarnessResult:
    message = f"Cursor legacy ownership adoption failed; rerun {_RECONCILE_HINT}"
    if detail is not None:
        message = f"{message}: {detail}"
    return combine_results(
        result,
        HarnessResult(
            "cursor",
            ResultState.DEGRADED,
            (),
            {_MARKETPLACE_OWNERSHIP: "failed"},
            errors=(redact_text(message),),
        ),
    )


def _validate_desired(desired: DesiredState) -> HarnessResult | None:
    if tuple(contract.name for contract in desired.contracts) != DOMAIN_BUNDLES:
        return _blocked("desired state must contain the exact canonical domains")
    if any(not contract.version for contract in desired.all_contracts):
        return _blocked("desired plugin versions must be non-empty")
    if not _COMMIT.fullmatch(desired.source_commit):
        return _blocked("Cursor marketplace commit must be immutable")
    if not _is_url(desired.repository_url):
        return _blocked("Cursor marketplace repository URL is invalid")
    if desired.source_dirty:
        return _blocked("Cursor cannot index a dirty local source checkout")
    if (
        desired.marketplace_source.kind is MarketplaceSourceKind.GIT
        and desired.marketplace_source.ref != desired.source_commit
    ):
        return _blocked("desired marketplace ref must match the release commit")
    return None


def _marketplace_row(
    stdout: str,
) -> tuple[Mapping[str, Any], str | None]:
    try:
        document = json.loads(stdout)
    except json.JSONDecodeError:
        return {}, "Cursor marketplace list did not return valid JSON"
    if not isinstance(document, list) or any(
        not isinstance(row, dict) for row in document
    ):
        return {}, "Cursor marketplace list JSON has an invalid schema"
    matches = [row for row in document if row.get("name") == "manifest"]
    if len(matches) != 1:
        return {}, "Cursor marketplace list must contain exactly one manifest source"
    return matches[0], None


def _identity_error(desired: DesiredState, row: Mapping[str, Any]) -> str | None:
    observed_url = row.get("gitUrl")
    if (
        not isinstance(observed_url, str)
        or not _is_url(observed_url)
        or _normalized_url(observed_url) != _normalized_url(desired.repository_url)
    ):
        return (
            "Cursor marketplace source mismatch: expected "
            f"{desired.repository_url}, found {observed_url}"
        )
    observed_ref = row.get("gitRef")
    if observed_ref != desired.source_commit:
        return (
            "Cursor marketplace ref mismatch: expected "
            f"{desired.source_commit}, found {observed_ref}"
        )
    if row.get("scope") != "user":
        return "Cursor Manifest marketplace is not indexed at user scope"
    return None


def _documented_plugin_commands(stdout: str) -> set[str]:
    commands: set[str] = set()
    in_commands = False
    for line in stdout.splitlines():
        if line.strip() == "Commands:":
            in_commands = True
            continue
        if not in_commands or not line.startswith("  "):
            continue
        command = line.strip().split(maxsplit=1)[0]
        if command:
            commands.add(command)
    return commands


def _plugin_support(stdout: str) -> HarnessResult:
    commands = _documented_plugin_commands(stdout)
    if not commands:
        return _blocked("Cursor plugin help did not expose a valid command inventory")
    if commands != {"marketplace"}:
        return _blocked(
            "Cursor exposes new native plugin commands that require adapter support "
            "before inventory can be verified"
        )
    return HarnessResult(
        "cursor",
        ResultState.DEGRADED,
        (),
        {
            "plugins.inventory": "unsupported",
            "plugins.activation": "unsupported",
        },
        errors=(
            "Cursor plugin help exposes marketplace management only; "
            "no documented user-scope plugin inventory or activation API",
        ),
    )


def _normalized_url(value: str) -> str:
    parsed = urlsplit(value)
    path = parsed.path.removesuffix("/").removesuffix(".git")
    return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), path, "", ""))


def _is_url(value: str) -> bool:
    parsed = urlsplit(value)
    return (
        parsed.scheme in {"https", "ssh"}
        and bool(parsed.netloc)
        and not parsed.query
        and not parsed.fragment
    )


def _blocked(error: str) -> HarnessResult:
    return HarnessResult(
        "cursor", ResultState.BLOCKED, (), {}, errors=(redact_text(error),)
    )
