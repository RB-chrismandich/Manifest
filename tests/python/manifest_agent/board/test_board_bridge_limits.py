"""Bridge sign-in under load: registration floods and concurrent logins.

From the review of 4e63373: anonymous registrations evicted an established
OAuth client, and concurrent sign-ins all got past the five-attempt limit.
"""

from __future__ import annotations

import threading
import time

import pytest

from manifest_agent.board import bridge_auth as auth
from manifest_agent.board import bridge_http
from tests.python.manifest_agent.board import test_board_bridge as bridge_tests
from tests.python.manifest_agent.board.test_board_bridge import (
    CHATGPT,
    PASSPHRASE,
    _authorize,
    _code,
    _pkce,
    _register,
)

board = bridge_tests.board  # the same served board and OAuth setup
public = bridge_tests.public

META = {"redirect_uris": [CHATGPT], "client_name": "x"}


def _register_direct(store):
    return auth.register_client(store, META, auth.DEFAULT_REDIRECTS, False)


def _age_registrations(store, seconds):
    def change(data):
        data["registrations"] = [at - seconds for at in data["registrations"]]

    store.update(change)


def test_a_registration_flood_never_evicts_a_client_in_use(public):
    owner = _register(public).json()["client_id"]
    _, challenge = _pkce()
    signed_in = _authorize(public, owner, challenge, PASSPHRASE)
    assert signed_in.status == 302  # the owner signed in through it

    statuses = [_register(public).status for _ in range(60)]
    store = auth.BridgeStore()

    assert statuses[:9] == [201] * 9  # ten registrations per ten minutes
    assert set(statuses[9:]) == {429}
    assert auth.find_client(store, owner) is not None
    again = _authorize(public, owner, _pkce()[1], PASSPHRASE)
    assert again.status == 302 and "code" in _code(again.headers["Location"])

    _age_registrations(store, auth.REGISTRATION_WINDOW)  # a new window
    flood = [_register(public).status for _ in range(20)]
    assert flood.count(201) == 1  # ten never-signed-in clients at most
    assert set(flood[1:]) == {429}
    assert auth.find_client(store, owner) is not None


def test_refused_registrations_say_when_to_retry(public):
    replies = [_register(public) for _ in range(auth.REGISTRATIONS_PER_WINDOW + 1)]
    refused = replies[-1]
    assert refused.status == 429 and refused.headers["Retry-After"] == "600"
    assert refused.json()["error"] == auth.BUSY


def test_never_signed_in_clients_expire_and_free_their_slots(xdg):
    store = auth.BridgeStore()
    stale = _register_direct(store)["client_id"]

    def backdate(data):
        data["clients"][stale]["created"] -= auth.PENDING_SECONDS + 1
        data["registrations"] = []

    store.update(backdate)

    assert auth.find_client(store, stale) is None


def test_established_clients_are_kept_however_old(xdg):
    store = auth.BridgeStore()
    client = _register_direct(store)["client_id"]
    request = auth.CodeRequest(client, CHATGPT, "c", "board:read", "r")
    auth.issue_code(store, request)

    def backdate(data):
        data["clients"][client]["created"] -= 10 * auth.PENDING_SECONDS

    store.update(backdate)

    assert auth.find_client(store, client) is not None


def test_concurrent_wrong_passphrases_cannot_pass_the_limit(public, monkeypatch):
    client_id = _register(public).json()["client_id"]
    _, challenge = _pkce()
    lock, seen = threading.Lock(), {"entered": 0, "now": 0, "most": 0}

    def slow_wrong(store, value):
        with lock:
            seen["entered"] += 1
            seen["now"] += 1
            seen["most"] = max(seen["most"], seen["now"])
        time.sleep(0.2)  # scrypt stand-in, long enough for every request to arrive
        with lock:
            seen["now"] -= 1
        return False

    monkeypatch.setattr(auth, "passphrase_ok", slow_wrong)
    start = threading.Barrier(8)
    statuses = []

    def attempt():
        start.wait()
        statuses.append(_authorize(public, client_id, challenge, "wrong").status)

    threads = [threading.Thread(target=attempt) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert seen["entered"] == bridge_http.FAILED_LOGINS
    assert seen["most"] <= bridge_http.HASHING_AT_ONCE
    assert statuses.count(429) == 8 - bridge_http.FAILED_LOGINS


def test_a_right_passphrase_gives_its_attempt_back(xdg):
    gate = bridge_http.LoginGate()
    for _ in range(10):
        assert gate.check(lambda: True) is True
    for _ in range(bridge_http.FAILED_LOGINS):
        assert gate.check(lambda: False) is False
    assert gate.check(lambda: True) is None  # locked, without hashing


def test_a_verifier_that_raises_still_counts_as_a_failure(xdg):
    gate = bridge_http.LoginGate()

    def broken():
        raise OSError("disk")

    for _ in range(bridge_http.FAILED_LOGINS):
        with pytest.raises(OSError):
            gate.check(broken)
    assert gate.check(lambda: True) is None
