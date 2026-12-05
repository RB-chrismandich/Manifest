"""Observer authority when XDG data and state roots are the same directory."""

from __future__ import annotations

import pytest

import manifest_agent.observer_runtime as runtime
from manifest_agent.observer_runtime_identity import observer_key_path, runtime_roots


def _shared_roots(tmp_path, monkeypatch):
    shared = tmp_path / "xdg"
    monkeypatch.setenv("XDG_DATA_HOME", str(shared))
    monkeypatch.setenv("XDG_STATE_HOME", str(shared))
    data, state = runtime_roots(
        {"XDG_DATA_HOME": str(shared), "XDG_STATE_HOME": str(shared)}
    )
    assert data == state
    state.mkdir(parents=True)
    (state / "observer.lock").write_text("")
    return state


def test_fresh_install_with_shared_roots_ignores_the_observer_lock(
    tmp_path, monkeypatch
):
    _shared_roots(tmp_path, monkeypatch)
    receipt = tmp_path / "install/installation.json"
    key = runtime._observer_authority(receipt)
    assert key == observer_key_path({"XDG_STATE_HOME": str(tmp_path / "xdg")})
    assert key.stat().st_mode & 0o777 == 0o600


def test_shared_roots_with_durable_data_still_require_the_authority(
    tmp_path, monkeypatch
):
    state = _shared_roots(tmp_path, monkeypatch)
    (state / "records").mkdir()
    with pytest.raises(Exception, match=r"authority|key|missing"):
        runtime._observer_authority(tmp_path / "install/installation.json")
    assert not (state / "authority.key").exists()
