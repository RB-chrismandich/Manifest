from __future__ import annotations

import hashlib
import io
import tarfile
import urllib.error
from pathlib import Path

import pytest

from manifest_agent.checks import (
    toolchain,
    toolchain_env,
    toolchain_env_digest,
    toolchain_materialize,
)
from manifest_agent.checks import (
    toolchain_provision as provision,
)
from manifest_agent.checks import (
    toolchain_provision_store as store_mutations,
)


def _archive(name: str, contents: bytes) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        member = tarfile.TarInfo(name)
        member.size = len(contents)
        archive.addfile(member, io.BytesIO(contents))
    return buffer.getvalue()


def _lock(data: bytes, *, version: str | None = "1.0.0") -> dict:
    executable = b"verified binary"
    return {
        "schema_version": 1,
        "tools": {
            "demo": {
                "kind": "binary",
                "version": version,
                "platforms": {
                    "linux-x64": {
                        "url": "https://example.invalid/demo.tgz",
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "exe_sha256": hashlib.sha256(executable).hexdigest(),
                        "path_in_archive": "demo",
                    }
                },
            }
        },
    }


def test_missing_tool_version_is_explicitly_unpinned(tmp_path: Path):
    archive = _archive("demo", b"verified binary")
    lock = _lock(archive, version=None)

    outcome = provision.provision(
        lock, tmp_path / "store", platform="linux-x64", fetcher=lambda _: archive
    )

    assert outcome[0].status == "blocked"
    assert "UNPINNED" in outcome[0].reason


def test_offline_rejects_unattested_locked_artifact(tmp_path: Path):
    archive = _archive("demo", b"verified binary")
    lock = _lock(archive)
    lock["tools"]["demo"]["platforms"]["linux-x64"]["exe_sha256"] = None

    complete, problems = provision.validate_offline(
        lock, tmp_path / "store", "linux-x64", repo_root=tmp_path
    )

    assert not complete
    assert any("unattested" in problem for problem in problems)


def test_lock_rejects_partial_external_python_provider_pin() -> None:
    """An external provider must have every exact identity field."""
    archive = _archive("demo", b"verified binary")
    lock = _lock(archive)
    lock["tools"]["demo"]["kind"] = "python-env"
    lock["tools"]["demo"]["platforms"]["linux-x64"]["python_provider"] = {
        "implementation": "cpython",
        "version": "3.14.0",
        "build": "main:today",
    }

    with pytest.raises(ValueError, match="invalid Python provider"):
        provision.validate_lock(lock)


def test_store_root_rejects_symlink_escape_into_checkout(tmp_path: Path, monkeypatch):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "store").symlink_to(checkout, target_is_directory=True)
    monkeypatch.chdir(checkout)

    try:
        toolchain.store_root({"MANIFEST_TOOLCHAIN_STORE": str(outside / "store")})
    except toolchain.UnsafeStoreLocationError:
        return
    raise AssertionError("symlinked store escape was accepted")


def test_resolve_rejects_manifest_symlink_escape(tmp_path: Path):
    archive = _archive("demo", b"verified binary")
    lock = _lock(archive)
    store = tmp_path / "store"
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "demo"
    target.write_bytes(b"verified binary")
    link = store / "tools" / "demo" / "1.0.0" / "bin" / "demo"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    manifest = (
        f'{{"lock_digest":"{toolchain.lock_digest(lock)}","platform":"linux-x64",'
        f'"tools":{{"demo":{{"platform":"linux-x64","version":"1.0.0",'
        f'"source":"https://example.invalid/demo.tgz","source_sha256":"'
        f'{lock["tools"]["demo"]["platforms"]["linux-x64"]["sha256"]}",'
        '"executables":{"bin/demo":{"path":"tools/demo/1.0.0/bin/demo"}}}}}'
    )
    (store / "manifest.json").write_text(manifest)

    result = toolchain.resolve(
        "store:demo/bin/demo",
        lock=lock,
        store=store,
        platform="linux-x64",
        repo_root=tmp_path,
    )

    assert result == toolchain.BlockedReason(
        "toolchain: demo not provisioned (run manifest provision)"
    )


def test_lock_parser_rejects_unsafe_archive_member(tmp_path: Path):
    archive = _archive("demo", b"verified binary")
    lock = _lock(archive)
    lock["tools"]["demo"]["platforms"]["linux-x64"]["path_in_archive"] = "../demo"

    try:
        provision.provision(
            lock, tmp_path / "store", platform="linux-x64", fetcher=lambda _: archive
        )
    except ValueError as error:
        assert "unsafe archive path" in str(error)
        return
    raise AssertionError("unsafe archive member was accepted")


def test_env_source_cannot_escape_checkout(tmp_path: Path):
    archive = _archive("demo", b"verified binary")
    lock = _lock(archive)
    lock["tools"]["demo"]["kind"] = "python-env"
    lock["tools"]["demo"]["platforms"]["linux-x64"]["url"] = "file://../outside"
    outside = tmp_path / "outside"
    outside.write_bytes(archive)

    outcome = provision.provision(
        lock,
        tmp_path / "store",
        platform="linux-x64",
        repo_root=tmp_path / "checkout",
    )

    assert outcome[0].status == "blocked"
    assert "unsafe path" in outcome[0].reason


def test_attestation_binds_lock_platform_tool_version_and_source(tmp_path: Path):
    archive = _archive("demo", b"verified binary")
    lock = _lock(archive)
    store = tmp_path / "store"

    provision.provision(lock, store, platform="linux-x64", fetcher=lambda _: archive)

    manifest = __import__("json").loads((store / "manifest.json").read_text())
    attestation = manifest["tools"]["demo"]
    assert manifest["lock_digest"] == toolchain.lock_digest(lock)
    assert manifest["platform"] == "linux-x64"
    assert attestation["platform"] == "linux-x64"
    assert attestation["version"] == "1.0.0"
    assert attestation["source"] == "https://example.invalid/demo.tgz"
    assert (
        attestation["executables"]["bin/demo"]["sha256"]
        == lock["tools"]["demo"]["platforms"]["linux-x64"]["exe_sha256"]
    )


def test_lock_validation_rejects_path_components_and_untrusted_urls():
    archive = _archive("demo", b"verified binary")
    lock = _lock(archive)
    lock["tools"]["demo"]["version"] = "../outside"

    try:
        provision.validate_lock(lock)
    except ValueError as error:
        assert "version" in str(error)
    else:
        raise AssertionError("unsafe version was accepted")

    lock = _lock(archive)
    lock["tools"]["demo"]["platforms"]["linux-x64"]["url"] = "http://127.0.0.1/"
    try:
        provision.validate_lock(lock)
    except ValueError as error:
        assert "URL" in str(error)
    else:
        raise AssertionError("loopback URL was accepted")


def test_provision_rejects_primary_payload_mismatch_before_recording(tmp_path: Path):
    archive = _archive("demo", b"verified binary")
    lock = _lock(archive)
    lock["tools"]["demo"]["platforms"]["linux-x64"]["exe_sha256"] = "0" * 64

    outcome = provision.provision(
        lock, tmp_path / "store", platform="linux-x64", fetcher=lambda _: archive
    )

    assert outcome[0].status == "blocked"
    assert "digest mismatch" in outcome[0].reason
    assert not (tmp_path / "store" / "manifest.json").exists()


def test_provision_refuses_a_store_destination_symlink(tmp_path: Path):
    archive = _archive("demo", b"verified binary")
    lock = _lock(archive)
    store = tmp_path / "store"
    target = store / "tools" / "demo" / "1.0.0" / "bin" / "demo"
    target.parent.mkdir(parents=True)
    target.symlink_to(tmp_path / "outside")

    outcome = provision.provision(
        lock, store, platform="linux-x64", fetcher=lambda _: archive
    )

    assert outcome[0].status == "blocked"
    assert not (tmp_path / "outside").exists()


def test_environment_attestation_detects_payload_mutation(tmp_path: Path):
    """The lock metadata cannot authenticate a mutable installed payload."""
    env_root = tmp_path / "node-env"
    package_lock = env_root / "node_modules" / ".package-lock.json"
    package_lock.parent.mkdir(parents=True)
    package_lock.write_text('{"packages":{"node_modules/demo":{"version":"1"}}}')
    payload = env_root / "node_modules" / "demo" / "index.js"
    payload.parent.mkdir()
    payload.write_text("module.exports = 'trusted';")

    before = toolchain_env.distribution_set_digest(env_root, "node-env")
    payload.write_text("module.exports = 'poisoned';")

    assert toolchain_env.distribution_set_digest(env_root, "node-env") != before


def test_provision_never_follows_a_preseeded_manifest_symlink(tmp_path: Path):
    archive = _archive("demo", b"verified binary")
    store = tmp_path / "store"
    store.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("keep")
    (store / "manifest.json").symlink_to(outside)

    outcome = provision.provision(
        _lock(archive), store, platform="linux-x64", fetcher=lambda _: archive
    )

    assert outcome[0].status == "blocked"
    assert outside.read_text() == "keep"


def test_archive_write_rejects_a_preseeded_symlink_ancestor(tmp_path: Path):
    """An archive/import sink cannot traverse a store-owned link."""
    store = tmp_path / "store"
    outside = tmp_path / "outside"
    outside.mkdir()
    store.mkdir()
    (store / "tools").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError):
        store_mutations.write_file(store, "tools/demo/bin/demo", b"verified", 0o755)
    assert not (outside / "demo").exists()


def test_environment_stage_rejects_a_swapped_destination(tmp_path: Path):
    """A replacement never deletes a destination reached through a link."""
    store = tmp_path / "store"
    destination = store / "tools" / "project-env" / "digest"
    destination.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    destination.rmdir()
    destination.symlink_to(outside, target_is_directory=True)

    with (
        pytest.raises(ValueError),
        store_mutations.staged_directory(store, "tools/project-env/digest") as stage,
    ):
        (stage / "payload").write_text("verified")
    assert not (outside / "payload").exists()


def test_cache_stage_rejects_a_preseeded_symlink_ancestor(tmp_path: Path):
    """The npm-cache replacement boundary has the same no-follow contract."""
    store = tmp_path / "store"
    outside = tmp_path / "outside"
    outside.mkdir()
    (store / "caches").parent.mkdir(parents=True)
    (store / "caches").symlink_to(outside, target_is_directory=True)

    with (
        pytest.raises(ValueError),
        store_mutations.staged_directory(store, "caches/node-cache/linux-x64"),
    ):
        pass

    assert not (outside / "node-cache").exists()


def _node_materialization_fixture(tmp_path: Path):
    node = b"verified node"
    archive_buffer = io.BytesIO()
    with tarfile.open(fileobj=archive_buffer, mode="w:gz") as archive_file:
        for name, contents in {
            "node-v1/bin/node": node,
            "node-v1/lib/node_modules/npm/bin/npm-cli.js": b"verified npm",
        }.items():
            member = tarfile.TarInfo(name)
            member.size = len(contents)
            archive_file.addfile(member, io.BytesIO(contents))
    archive = archive_buffer.getvalue()
    store = tmp_path / "store"
    repo_root = tmp_path / "repo"
    project = repo_root / "config/toolchain"
    project.mkdir(parents=True)
    (project / "package.json").write_text("{}")
    (project / "package-lock.json").write_text("{}")
    lock = {
        "tools": {
            "node": {
                "version": "1",
                "platforms": {
                    "linux-x64": {
                        "url": "https://example.invalid/node.tgz",
                        "sha256": hashlib.sha256(archive).hexdigest(),
                        "path_in_archive": "node-v1/bin/node",
                    }
                },
            },
            "node-env": {
                "platforms": {
                    "linux-x64": {
                        "sha256": hashlib.sha256(b"{}").hexdigest(),
                        "package_json_sha256": hashlib.sha256(b"{}").hexdigest(),
                    }
                }
            },
        }
    }
    resolved = toolchain.ResolvedTool(
        "node",
        store / "tools/node/1/bin/node",
        None,
        (),
        hashlib.sha256(node).hexdigest(),
    )
    return archive, lock, repo_root, resolved, store


def test_node_materialization_never_executes_a_preseeded_store_npm_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    archive, lock, repo_root, resolved, store = _node_materialization_fixture(tmp_path)
    preseeded = store / "tools/node-env/_npm-cli/1/bin/npm-cli.js"
    preseeded.parent.mkdir(parents=True)
    preseeded.write_bytes(b"poisoned")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        toolchain_materialize.toolchain, "resolve", lambda *_args, **_kwargs: resolved
    )
    monkeypatch.setattr(
        toolchain_materialize, "_run", lambda argv, **_kwargs: calls.append(argv)
    )
    env_root = tmp_path / "node-env"
    toolchain_materialize.materialize_node_env(
        toolchain_materialize.MaterializeContext(
            lock, store, "linux-x64", repo_root, {}
        ),
        env_root,
        lambda _url: archive,
    )
    assert calls[0][1] != str(preseeded)
    assert Path(calls[0][1]).parent.parent.parent == env_root
    assert not Path(calls[0][1]).exists()


def test_uncommitted_stage_is_discarded_instead_of_published(tmp_path: Path):
    store = tmp_path / "store"
    relative = "tools/demo/digest"

    with store_mutations.staged_directory(store, relative) as transaction:
        (transaction.path / "payload").write_text("unverified")

    assert not (store / relative).exists()


@pytest.mark.parametrize(
    ("materialize", "expected_flag"),
    [
        (toolchain_materialize.materialize_python_env, "--locked"),
        (toolchain_materialize.materialize_project_env, "--frozen"),
    ],
)
def test_python_materializers_install_local_dependencies_non_editably(
    tmp_path: Path, monkeypatch, materialize, expected_flag: str
):
    """Both uv sync paths must materialize path dependencies, never link them."""
    repo_root = tmp_path / "repo"
    (repo_root / "config/toolchain").mkdir(parents=True)
    calls: list[list[str]] = []
    environments: list[dict[str, str]] = []
    virtualenv_pth = tmp_path / "env/lib/python3/site-packages/_virtualenv.pth"

    def record_sync(argv, **kwargs):
        calls.append(argv)
        environments.append(kwargs["env"])
        virtualenv_pth.parent.mkdir(parents=True)
        virtualenv_pth.write_text("import _virtualenv\n")

    monkeypatch.setattr(
        toolchain_materialize, "_resolved_uv", lambda _ctx: tmp_path / "uv"
    )
    monkeypatch.setattr(toolchain_materialize, "_run", record_sync)

    materialize(
        toolchain_materialize.MaterializeContext(
            {},
            tmp_path / "store",
            "linux-x64",
            repo_root,
            {},
            toolchain_env_digest.trusted_python_provider().lock_record(),
        ),
        tmp_path / "env",
    )

    assert expected_flag in calls[0]
    assert "--no-config" in calls[0]
    assert "--no-editable" in calls[0]
    assert environments[0]["UV_LINK_MODE"] == "copy"
    assert not virtualenv_pth.exists()


def test_python_materializer_rejects_modified_virtualenv_bootstrap(
    tmp_path: Path, monkeypatch
) -> None:
    repo_root = tmp_path / "repo"
    (repo_root / "config/toolchain").mkdir(parents=True)
    virtualenv_pth = tmp_path / "env/lib/python3/site-packages/_virtualenv.pth"

    def write_modified_bootstrap(_argv, **_kwargs):
        virtualenv_pth.parent.mkdir(parents=True)
        virtualenv_pth.write_text("import attacker_controlled\n")

    monkeypatch.setattr(
        toolchain_materialize, "_resolved_uv", lambda _ctx: tmp_path / "uv"
    )
    monkeypatch.setattr(toolchain_materialize, "_run", write_modified_bootstrap)

    with pytest.raises(
        toolchain_materialize.MaterializationError,
        match="unexpected virtualenv bootstrap",
    ):
        toolchain_materialize.materialize_python_env(
            toolchain_materialize.MaterializeContext(
                {},
                tmp_path / "store",
                "linux-x64",
                repo_root,
                {},
                toolchain_env_digest.trusted_python_provider().lock_record(),
            ),
            tmp_path / "env",
        )


def test_default_fetcher_retries_expired_github_release_jwt(monkeypatch) -> None:
    calls = {"count": 0}

    def flaky_open(url: str) -> bytes:
        calls["count"] += 1
        if calls["count"] == 1:
            raise urllib.error.HTTPError(
                url, 618, "jwt:expired", hdrs=None, fp=None  # type: ignore[arg-type]
            )
        return b"artifact"

    monkeypatch.setattr(provision, "_open_https", flaky_open)
    monkeypatch.setattr(provision.time, "sleep", lambda _seconds: None)

    assert (
        provision.default_fetcher(
            "https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/demo.tgz"
        )
        == b"artifact"
    )
    assert calls["count"] == 2


def test_default_fetcher_does_not_retry_digest_mismatch_class_errors(monkeypatch) -> None:
    def always_forbidden(url: str) -> bytes:
        raise urllib.error.HTTPError(
            url, 404, "Not Found", hdrs=None, fp=None  # type: ignore[arg-type]
        )

    monkeypatch.setattr(provision, "_open_https", always_forbidden)
    with pytest.raises(urllib.error.HTTPError) as error:
        provision.default_fetcher(
            "https://github.com/example/project/releases/download/v1/asset.tgz"
        )
    assert error.value.code == 404
