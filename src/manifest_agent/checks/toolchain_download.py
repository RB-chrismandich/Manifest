"""HTTPS and local-file downloads for `manifest provision`.

Split out of `toolchain_provision` so the download policy (trusted hosts,
redirect allow-list, bounded retry on transient GitHub release errors) lives
in one small module. `toolchain_provision` re-exports `default_fetcher` and
`_safe_artifact_url` for existing callers.
"""

from __future__ import annotations

import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_TRUSTED_DOWNLOAD_HOSTS = frozenset({"example.invalid", "github.com", "nodejs.org"})
_TRUSTED_REDIRECT_HOSTS = frozenset(
    {
        "github-releases.githubusercontent.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)


def _safe_artifact_url(url: object) -> bool:
    if not isinstance(url, str):
        return False
    if url.startswith("file://"):
        return True
    parsed = urllib.parse.urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname in _TRUSTED_DOWNLOAD_HOSTS
        and parsed.port is None
        and not parsed.username
        and not parsed.password
        and not parsed.fragment
    )


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        if (
            target.scheme != "https"
            or target.hostname not in _TRUSTED_REDIRECT_HOSTS
            or target.port is not None
            or target.username
            or target.password
        ):
            raise ValueError(f"toolchain download redirect rejected: {newurl}")
        return super().redirect_request(request, fp, code, msg, headers, newurl)


_TRANSIENT_DOWNLOAD_CODES = frozenset({502, 503, 504, 618})
_DOWNLOAD_RETRY_ATTEMPTS = 3


def _transient_download_error(error: urllib.error.HTTPError) -> bool:
    if error.code in _TRANSIENT_DOWNLOAD_CODES:
        return True
    reason = str(error.reason).lower()
    return error.code in {401, 403} and "jwt" in reason


def _open_https(url: str) -> bytes:
    opener = urllib.request.build_opener(_RejectRedirects)
    with opener.open(url, timeout=60) as response:
        return response.read()


def default_fetcher(url: str) -> bytes:  # pragma: no cover - exercised only live
    """Fetch a direct reviewed HTTPS artifact or a regular local test file."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme == "file":
        path = Path(urllib.request.url2pathname(parsed.path))
        if parsed.netloc or path.is_symlink() or not path.is_file():
            raise ValueError(f"unsafe toolchain download URL: {url}")
        return path.read_bytes()
    if not _safe_artifact_url(url) or parsed.scheme != "https":
        raise ValueError(f"unsafe toolchain download URL: {url}")
    delay = 0.5
    last_error: BaseException | None = None
    for attempt in range(_DOWNLOAD_RETRY_ATTEMPTS):
        try:
            return _open_https(url)
        except urllib.error.HTTPError as error:
            last_error = error
            if attempt + 1 < _DOWNLOAD_RETRY_ATTEMPTS and _transient_download_error(
                error
            ):
                time.sleep(delay)
                delay = min(delay * 2, 4.0)
                continue
            raise
    assert last_error is not None
    raise last_error
