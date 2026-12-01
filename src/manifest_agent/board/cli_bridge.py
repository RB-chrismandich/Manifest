"""``manifest board bridge``: run and manage the MCP bridge for chat clients."""

from __future__ import annotations

import ipaddress
from typing import Any

import click

from manifest_agent.board import bridge_auth as auth
from manifest_agent.board.bridge_http import (
    Bridge,
    BridgeSettings,
    ContextCache,
    make_server,
)
from manifest_agent.board.config import load_config


@click.group("bridge")
def bridge() -> None:
    """The authenticated MCP service for ChatGPT, Claude.ai, and CLI clients."""


@bridge.command("token")
@click.option("--read-only", is_flag=True, help="Only the read tools.")
def token(read_only: bool) -> None:
    """Make a static bearer token for a CLI client; printed once, stored hashed."""
    value = auth.new_static_token(auth.BridgeStore(), read_only)
    click.echo(value)
    click.echo(
        "Keep this in your client's secret store or an environment variable; "
        "it is not shown again.",
        err=True,
    )


@bridge.command("passphrase")
def passphrase() -> None:
    """Set the owner passphrase the OAuth sign-in page asks for."""
    value = click.prompt("New passphrase", hide_input=True, confirmation_prompt=True)
    try:
        auth.set_passphrase(auth.BridgeStore(), value)
    except ValueError as error:
        raise click.ClickException(str(error)) from error
    click.echo("passphrase set")


@bridge.command("revoke")
@click.option("--all", "everything", is_flag=True, required=True)
def revoke(everything: bool) -> None:
    """Revoke every static token, OAuth client, and grant (keeps the passphrase)."""
    auth.revoke_all(auth.BridgeStore())
    click.echo("revoked all bridge tokens and clients")


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check(settings: BridgeSettings, store: auth.BridgeStore) -> None:
    public = settings.public_url
    if public and not public.startswith("https://"):
        raise click.ClickException("--public-url must be https:// (put TLS in front)")
    if not _is_loopback(settings.host) and not public:
        raise click.ClickException(
            "binding beyond this machine needs --public-url behind TLS"
        )
    if not auth.has_auth(store, oauth=bool(public)):
        hint = "manifest board bridge token"
        if public:
            hint += " (CLI clients) or manifest board bridge passphrase (OAuth)"
        raise click.ClickException(f"no way to sign in yet; run: {hint}")


@bridge.command("serve")
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8765, show_default=True, type=int)
@click.option(
    "--public-url", default="", help="https URL clients reach; enables OAuth."
)
@click.option("--allow-origin", multiple=True, help="Extra browser origin to accept.")
@click.option("--allow-redirect", multiple=True, help="Extra OAuth redirect URI.")
@click.option("--read-only", is_flag=True, help="Offer only the read tools.")
def serve(**options: Any) -> None:
    """Serve the board over MCP (Streamable HTTP) at /mcp until stopped."""
    from manifest_agent.board import cli

    settings = BridgeSettings(
        host=str(options["host"]),
        port=int(options["port"]),
        public_url=str(options["public_url"]).rstrip("/"),
        allowed_origins=tuple(options["allow_origin"]),
        redirects=auth.DEFAULT_REDIRECTS + tuple(options["allow_redirect"]),
        read_only=bool(options["read_only"]),
    )
    store = auth.BridgeStore()
    _check(settings, store)
    config = load_config()
    app = Bridge(settings, store, ContextCache(cli.client_factory, config), config)
    server = make_server(app)
    click.echo(f"manifest board bridge on {app.resource} (Ctrl-C to stop)", err=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        click.echo("bridge stopped", err=True)
    finally:
        server.server_close()


def register(group: click.Group) -> None:
    group.add_command(bridge)
