"""Retry policy of the toolchain downloader (`toolchain_download`)."""

from __future__ import annotations

import urllib.error

import pytest

from manifest_agent.checks import toolchain_download as download
from manifest_agent.checks import toolchain_provision as provision


def test_provision_reexports_the_downloader() -> None:
    """Existing callers keep importing `default_fetcher` from provision."""
    assert provision.default_fetcher is download.default_fetcher


def test_default_fetcher_retries_expired_github_release_jwt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An expired release-asset JWT (HTTP 618) is retried, then succeeds."""
    calls = {"count": 0}

    def flaky_open(url: str) -> bytes:
        calls["count"] += 1
        if calls["count"] == 1:
            raise urllib.error.HTTPError(
                url,
                618,
                "jwt:expired",
                hdrs=None,  # type: ignore[arg-type]
                fp=None,
            )
        return b"artifact"

    monkeypatch.setattr(download, "_open_https", flaky_open)
    monkeypatch.setattr(download.time, "sleep", lambda _seconds: None)

    assert (
        download.default_fetcher(
            "https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/demo.tgz"
        )
        == b"artifact"
    )
    assert calls["count"] == 2


def test_default_fetcher_does_not_retry_digest_mismatch_class_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A permanent error such as 404 is raised on the first attempt."""
    calls = {"count": 0}

    def always_missing(url: str) -> bytes:
        calls["count"] += 1
        raise urllib.error.HTTPError(
            url,
            404,
            "Not Found",
            hdrs=None,  # type: ignore[arg-type]
            fp=None,
        )

    monkeypatch.setattr(download, "_open_https", always_missing)
    with pytest.raises(urllib.error.HTTPError) as error:
        download.default_fetcher(
            "https://github.com/example/project/releases/download/v1/asset.tgz"
        )
    assert error.value.code == 404
    assert calls["count"] == 1
