"""Config snippets that wire ``manifest board hook`` into each client.

Nothing here writes to a client's settings: ``manifest board hooks show``
prints the snippet and where it goes, and the user merges it. Shapes follow
each vendor's hooks documentation as read on 2026-12-01 (links below); none
has been exercised against a live client from this repo yet, so every
snippet is marked unverified until someone runs it.
"""

from __future__ import annotations

import json
import shlex

from manifest_agent.board.hookio import CLIENTS

DOCS = {
    "claude-code": "https://code.claude.com/docs/en/hooks",
    "codex": "https://learn.chatgpt.com/docs/hooks.md",
    "gemini": "https://geminicli.com/docs/hooks/reference.md",
    "antigravity": "https://antigravity.google/docs/hooks.md",
    "omp": "https://gitcode.com/tonyliux/oh-my-pi/blob/main/docs/extensions.md",
}
WHERE = {
    "claude-code": '~/.claude/settings.json (merge into "hooks")',
    "codex": "~/.codex/hooks.json, then approve it with /hooks in Codex",
    "gemini": '~/.gemini/settings.json (merge into "hooks")',
    "antigravity": "~/.gemini/config/hooks.json (agy, app and IDE)",
    "omp": "~/.omp/agent/extensions/manifest-board.ts",
}
# Per-event timeouts. Session-end hooks get short budgets from their clients.
_SECONDS = {"start": 10, "prompt": 10, "turn_end": 10, "end": 3, "tool": 5}


def _command(manifest: str, client: str, event: str) -> str:
    return f"{shlex.quote(manifest)} board hook {client} {event}"


def snippet(client: str, manifest: str = "manifest") -> str:
    """The text to merge into ``client``'s hook config."""
    if client == "omp":
        return omp_extension(manifest)
    spec = CLIENTS[client]
    events: dict[str, list] = {}
    for native, event in spec.events.items():
        seconds = _SECONDS[event]
        handler: dict = {
            "type": "command",
            "command": _command(manifest, client, native),
        }
        if client == "gemini":
            handler["timeout"] = seconds * 1000  # Gemini CLI uses milliseconds
        else:
            handler["timeout"] = seconds
        group: dict = {"hooks": [handler]}
        if client == "claude-code" and event == "tool":
            group["matcher"] = "*"
        events[native] = [group]
    return json.dumps({"hooks": events}, indent=2)


def omp_extension(manifest: str = "manifest") -> str:
    """An oh-my-pi extension that reports through the manual CLI.

    Unverified: omp documents ``pi.on`` events and ``before_agent_start``
    messages, but not ``pi.exec``'s signature or a session-id getter; both
    are taken from upstream pi's extension docs.
    """
    bin_ = json.dumps(manifest)
    return f"""// Manifest board reporter for oh-my-pi. UNVERIFIED against omp: pi.exec
// and ctx.sessionManager.getSessionId come from upstream pi's docs.
import type {{ ExtensionAPI }} from "@oh-my-pi/pi-coding-agent";

export default function (pi: ExtensionAPI) {{
  const report = async (ctx: any, step: string, summary: string) => {{
    const session = ctx.sessionManager?.getSessionId?.() ?? "";
    if (!session) return;
    const place = String(ctx.cwd ?? "").split(/[\\\\/]/).pop() || "omp";
    await pi.exec({bin_}, [
      "board", "report",
      "--title", `oh-my-pi session in ${{place}}`, "--harness", "omp",
      "--session", session, "--step", step, "--summary", summary,
    ], {{ timeout: 5000 }}).catch(() => undefined);
  }};
  pi.on("session_start", (_e: any, ctx: any) => report(ctx, "working", "Session running."));
  pi.on("agent_end", (_e: any, ctx: any) =>
    report(ctx, "review", "Turn finished; waiting for your next prompt."));
  pi.on("session_shutdown", (_e: any, ctx: any) => report(ctx, "done", "Session ended."));
}}
"""
