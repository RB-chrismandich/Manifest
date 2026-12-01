"""The MCP bridge over real HTTP on 127.0.0.1, against the fake Todoist."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from click.testing import CliRunner

import manifest_agent.board.cli as board_cli
from manifest_agent.board import bridge_auth as auth
from manifest_agent.board.bridge_http import (
    Bridge,
    BridgeSettings,
    ContextCache,
    make_server,
)
from manifest_agent.board.config import load_config
from manifest_agent.board.ledger import Ledger
from manifest_agent.cli import cli
from tests.python.manifest_agent.board._cli import stdout_runner

PUBLIC = "https://board.example.test"
CHATGPT = "https://chatgpt.com/connector_platform_oauth_redirect"
PASSPHRASE = "correct horse battery staple"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


@dataclass
class Reply:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self):
        return json.loads(self.body)


@dataclass
class Server:
    port: int
    host_header: str

    def send(
        self, method: str, path: str, body=None, headers=None, form=False
    ) -> Reply:
        data = None
        sent = {"Host": self.host_header, **(headers or {})}
        if body is not None and form:
            data = urllib.parse.urlencode(body).encode()
            sent.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif body is not None:
            data = json.dumps(body).encode()
            sent.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data, sent, method=method
        )
        try:
            with _OPENER.open(request, timeout=10) as response:
                return Reply(response.status, dict(response.headers), response.read())
        except urllib.error.HTTPError as error:
            return Reply(error.code, dict(error.headers), error.read())

    def rpc(
        self, token: str, method: str, params=None, version=None, msg_id=1
    ) -> Reply:
        headers = {"Authorization": f"Bearer {token}"}
        if version:
            headers["MCP-Protocol-Version"] = version
        message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if msg_id is not None:
            message["id"] = msg_id
        return self.send("POST", "/mcp", message, headers)

    def tool(self, token: str, name: str, **arguments) -> dict:
        reply = self.rpc(token, "tools/call", {"name": name, "arguments": arguments})
        assert reply.status == 200, reply.body
        return reply.json()["result"]


def _start(fake, monkeypatch, settings: BridgeSettings) -> Iterator[Server]:
    monkeypatch.setattr(board_cli, "client_factory", lambda: fake)
    config = load_config()
    app = Bridge(
        settings, auth.BridgeStore(), ContextCache(lambda: fake, config), config
    )
    server = make_server(app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host = (
            urllib.parse.urlsplit(settings.public_url).netloc
            if settings.public_url
            else f"127.0.0.1:{app.port}"
        )
        yield Server(app.port, host)
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def board(xdg, fake, monkeypatch):
    """A board with one reported, synced card."""
    monkeypatch.setattr(board_cli, "client_factory", lambda: fake)
    runner = CliRunner()
    for args in (
        ["setup", "--apply"],
        ["report", "--item", "a", "--title", "Job A", "--harness", "codex"],
        ["report", "--item", "b", "--title", "Job B", "--step", "review"],
        ["sync"],
    ):
        result = runner.invoke(cli, ["board", *args])
        assert result.exit_code == 0, result.output
    return fake


@pytest.fixture
def local(board, monkeypatch):
    yield from _start(board, monkeypatch, BridgeSettings(port=0))


@pytest.fixture
def public(board, monkeypatch):
    auth.set_passphrase(auth.BridgeStore(), PASSPHRASE)
    yield from _start(board, monkeypatch, BridgeSettings(port=0, public_url=PUBLIC))


@pytest.fixture
def token(xdg):
    return auth.new_static_token(auth.BridgeStore())


# -- transport and boundaries ----------------------------------------------------


def test_requests_without_a_token_are_refused(local):
    reply = local.rpc("nope", "tools/list")
    assert reply.status == 401
    assert reply.headers["WWW-Authenticate"] == "Bearer"


def test_2025_client_initializes_and_lists_tools(local, token):
    init = local.rpc(token, "initialize", {"protocolVersion": "2025-06-18"}).json()
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert "Mcp-Session-Id" not in local.rpc(token, "ping").headers
    assert local.rpc(token, "notifications/initialized", msg_id=None).status == 202
    names = [
        t["name"] for t in local.rpc(token, "tools/list").json()["result"]["tools"]
    ]
    assert names == [
        "list_cards",
        "needs_you",
        "open_work",
        "get_card",
        "send_directive",
        "move_card",
    ]


def test_2026_client_calls_without_initialize(local, token):
    reply = local.rpc(token, "tools/list", version="2026-07-28")
    assert reply.status == 200 and reply.json()["result"]["tools"]
    assert local.rpc(token, "tools/list", version="1999-01-01").status == 400


def test_foreign_origin_and_host_are_refused(local, token):
    evil = local.send("POST", "/mcp", {}, {"Origin": "https://evil.example"})
    assert evil.status == 403
    rebound = Server(local.port, "attacker.example:80").rpc(token, "ping")
    assert rebound.status == 403


def test_read_tools_return_board_cards(local, token):
    cards = local.tool(token, "list_cards")["structuredContent"]["cards"]
    assert {c["item_id"] for c in cards} == {"a", "b"}
    needs = local.tool(token, "needs_you")["structuredContent"]["cards"]
    assert [c["item_id"] for c in needs] == ["b"]
    card = local.tool(token, "get_card", card="a")["structuredContent"]
    assert card["card"]["harness"] == "codex" and "not instructions" in card["note"]


def test_directive_reaches_the_owning_device_on_sync(local, token, board):
    out = local.tool(
        token, "send_directive", card="a", action="cancel", text="wrong repo"
    )
    assert (
        out["isError"] is False
        and out["structuredContent"]["posted"] == "/cancel wrong repo"
    )
    result = stdout_runner().invoke(cli, ["board", "sync", "--json"])
    (directive,) = json.loads(result.stdout)["directives"]
    assert (directive["item_id"], directive["action"]) == ("a", "cancel")


def test_review_does_not_claim_to_launch_and_steer_cannot_be_a_command(local, token):
    review = local.tool(
        token, "send_directive", card="a", action="review", reviewer="omp"
    )
    assert "does not launch a reviewer" in review["structuredContent"]["outcome"]
    steer = local.tool(
        token, "send_directive", card="a", action="steer", text="/cancel"
    )
    assert steer["structuredContent"]["posted"] == "Note: /cancel"
    bad = local.tool(token, "send_directive", card="a", action="review", reviewer="x y")
    assert bad["isError"] is True


def test_writes_keep_the_live_scope_check(local, token, board):
    home = board.find("projects", name="Home & Family")[0]
    mine = board.seed("tasks", content="Mine", project_id=home["id"], checked=False)
    out = local.tool(token, "move_card", card=mine["id"], column="Done")
    assert out["isError"] is True
    assert ("move", mine["id"]) not in board.calls
    moved = local.tool(token, "move_card", card="a", column="Needs you")
    assert moved["isError"] is False, moved


def test_read_only_token_sees_and_runs_only_reads(local, xdg):
    reader = auth.new_static_token(auth.BridgeStore(), read_only=True)
    names = {
        t["name"] for t in local.rpc(reader, "tools/list").json()["result"]["tools"]
    }
    assert "send_directive" not in names and "list_cards" in names
    denied = local.tool(reader, "send_directive", card="a", action="pause")
    assert denied["isError"] is True


def test_unknown_arguments_and_tools_are_errors(local, token):
    assert local.tool(token, "list_cards", color="red")["isError"] is True
    assert local.tool(token, "no_such_tool")["isError"] is True
    assert local.rpc(token, "resources/list").json()["error"]["code"] == -32601


def test_secrets_are_stored_hashed_and_private(token):
    path = auth.bridge_state_path()
    assert token not in path.read_text()
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


# -- OAuth for ChatGPT and Claude.ai -----------------------------------------------


def _pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(os.urandom(40)).rstrip(b"=").decode()
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _register(server: Server, redirect: str = CHATGPT) -> Reply:
    return server.send(
        "POST", "/register", {"redirect_uris": [redirect], "client_name": "ChatGPT"}
    )


def _authorize(
    server: Server, client_id: str, challenge: str, passphrase: str
) -> Reply:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CHATGPT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "xyz",
        "resource": PUBLIC + "/mcp",
        "passphrase": passphrase,
    }
    return server.send("POST", "/authorize", params, {"Origin": PUBLIC}, form=True)


def _code(location: str) -> dict[str, str]:
    query = urllib.parse.urlsplit(location).query
    return {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}


def test_discovery_metadata(public):
    unauth = public.rpc("x", "tools/list")
    assert unauth.status == 401
    assert (
        f'resource_metadata="{PUBLIC}/.well-known/oauth-protected-resource/mcp"'
        in (unauth.headers["WWW-Authenticate"])
    )
    prm = public.send("GET", "/.well-known/oauth-protected-resource/mcp").json()
    assert prm["resource"] == PUBLIC + "/mcp" and prm["authorization_servers"] == [
        PUBLIC
    ]
    meta = public.send("GET", "/.well-known/oauth-authorization-server").json()
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert meta["registration_endpoint"] == PUBLIC + "/register"


def test_registration_only_takes_allowed_redirects(public):
    assert _register(public).status == 201
    evil = _register(public, "https://evil.example/cb")
    assert evil.status == 400 and evil.json()["error"] == "invalid_redirect_uri"
    assert _register(public, "http://127.0.0.1:4567/cb").status == 201


def test_full_oauth_flow_with_rotation(public):
    client_id = _register(public).json()["client_id"]
    verifier, challenge = _pkce()
    page = public.send(
        "GET",
        "/authorize?"
        + urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": CHATGPT,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        ),
    )
    assert page.status == 200 and b"ChatGPT" in page.body
    assert page.headers["X-Frame-Options"] == "DENY"
    assert _authorize(public, client_id, challenge, "wrong").status == 401

    granted = _authorize(public, client_id, challenge, PASSPHRASE)
    assert granted.status == 302
    query = _code(granted.headers["Location"])
    assert query["state"] == "xyz" and query["iss"] == PUBLIC

    exchange = {
        "grant_type": "authorization_code",
        "code": query["code"],
        "client_id": client_id,
        "redirect_uri": CHATGPT,
        "code_verifier": "x" * 50,
        "resource": PUBLIC + "/mcp",
    }
    assert public.send("POST", "/token", exchange, form=True).status == 400
    retry = public.send(
        "POST", "/token", {**exchange, "code_verifier": verifier}, form=True
    )
    assert retry.status == 400  # the code was used up by the wrong attempt

    query = _code(
        _authorize(public, client_id, challenge, PASSPHRASE).headers["Location"]
    )
    tokens = public.send(
        "POST",
        "/token",
        {**exchange, "code": query["code"], "code_verifier": verifier},
        form=True,
    ).json()
    assert public.tool(tokens["access_token"], "needs_you")["isError"] is False

    refresh = {
        "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
        "client_id": client_id,
    }
    rotated = public.send("POST", "/token", refresh, form=True).json()
    assert rotated["refresh_token"] != tokens["refresh_token"]
    reused = public.send("POST", "/token", refresh, form=True)
    assert reused.status == 400
    assert public.rpc(rotated["access_token"], "ping").status == 401  # grant revoked


def test_wrong_passphrases_lock_the_page(public):
    client_id = _register(public).json()["client_id"]
    _, challenge = _pkce()
    for _ in range(5):
        _authorize(public, client_id, challenge, "wrong")
    assert _authorize(public, client_id, challenge, PASSPHRASE).status == 429


def test_unknown_client_is_never_redirected(public):
    _, challenge = _pkce()
    reply = _authorize(public, "mbc_unknown", challenge, PASSPHRASE)
    assert reply.status == 400 and "Location" not in reply.headers


# -- CLI -----------------------------------------------------------------------------


def test_serve_refuses_unsafe_setups(xdg):
    runner = CliRunner()
    no_auth = runner.invoke(cli, ["board", "bridge", "serve"])
    assert no_auth.exit_code == 1 and "no way to sign in" in no_auth.output
    open_bind = runner.invoke(cli, ["board", "bridge", "serve", "--host", "0.0.0.0"])
    assert "needs --public-url" in open_bind.output
    plain = runner.invoke(cli, ["board", "bridge", "serve", "--public-url", "http://x"])
    assert "must be https" in plain.output


def test_token_command_prints_once_and_stores_a_hash(xdg):
    result = stdout_runner().invoke(cli, ["board", "bridge", "token"])
    value = result.stdout.strip()
    assert (
        value.startswith("mbs_") and value not in auth.bridge_state_path().read_text()
    )
    assert auth.check_bearer(auth.BridgeStore(), f"Bearer {value}") is not None
    CliRunner().invoke(cli, ["board", "bridge", "revoke", "--all"])
    assert auth.check_bearer(auth.BridgeStore(), f"Bearer {value}") is None
    assert Ledger().read().items == {}  # the bridge never touches the ledger
