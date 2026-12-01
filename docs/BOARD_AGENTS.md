# Agent board: connecting agents and chat clients

This is the integration half of [the agent board](BOARD.md): how each agent
harness reports to the board and receives your directives, how sync runs on a
schedule, how handed-off work is claimed, and how chat clients such as ChatGPT
reach the board through the MCP bridge.

Nothing here installs itself. Every command that would change your machine
prints what it would do first and needs `--apply`, or prints a snippet for you
to paste.

## Compatibility matrix

Status words:

- **Automatic**: once you paste the hook config, the harness reports its
  sessions and receives directives with no agent cooperation.
- **Manual**: works when the agent (or you) runs `manifest board report`,
  `inbox` and `ack`.
- **Unsupported**: not possible with what the client documents today.
- **Unverified**: built from the client's current documentation and covered by
  tests against the documented payloads, but not yet run in a live client.

### Local agent harnesses

| Client | Status | Reports | Directives reach the session | Cancel or pause | Live-verified |
|---|---|---|---|---|---|
| Claude Code | Automatic (hooks) | SessionStart, UserPromptSubmit, Stop, SessionEnd | Injected as context at SessionStart and UserPromptSubmit | PreToolUse refuses tool calls while a cancel or pause is pending | Unverified |
| Codex CLI | Automatic (hooks, after you trust them with `/hooks`) | SessionStart, UserPromptSubmit, Stop, SessionEnd | Injected as context at SessionStart and UserPromptSubmit | Delivered as context only; no tool block | Unverified |
| Gemini CLI | Automatic (hooks) | SessionStart, BeforeAgent, AfterAgent, SessionEnd | Injected as context at SessionStart and BeforeAgent | Delivered as context only | Unverified |
| Antigravity (`agy`, app, IDE) | Automatic (hooks) | SessionStart, PreInvocation, Stop; it has no session-end event | Injected as a system step at SessionStart and PreInvocation, only when something is new | Delivered as a system step only | Unverified |
| OMP (oh-my-pi) | Manual; extension template offered | Template calls `report` on session_start, agent_end, session_shutdown | Through `inbox` | Through `inbox` | Unverified: the template's `pi.exec` and session id calls are documented only upstream in pi |
| Cursor, other harnesses | Manual | `manifest board report` | `manifest board inbox`, `ack` | Agent must read its inbox | n/a |
| Delegate jobs (`manifest-delegate`) | Automatic (imported on sync) | Job state maps to columns | n/a | n/a | Covered by tests |

Gemini CLI note: Google moved consumer Gemini CLI users to the Antigravity CLI
on 2026-06-18. Gemini CLI still runs with paid API keys and Code Assist
Standard or Enterprise.

### Chat clients, through the MCP bridge

| Client | How it connects | Read tools | Write tools | Live-verified |
|---|---|---|---|---|
| ChatGPT | Public HTTPS URL, OAuth 2.1 with dynamic registration | Yes | Business, Enterprise or Edu workspaces only; Pro gets read and fetch only | Unverified (not deployed) |
| Claude.ai custom connector | Public HTTPS URL on port 443, OAuth with dynamic registration | Yes | Yes | Unverified (not deployed) |
| Codex as an MCP client | `url` plus `bearer_token_env_var`, local or public | Yes | Yes | Unverified |
| Gemini CLI as an MCP client | `httpUrl` plus an `Authorization` header | Yes | Yes | Unverified |
| Antigravity as an MCP client | `serverUrl` plus headers, or OAuth | Yes | Yes | Unverified |
| Any browser-only client without MCP | none | Unsupported | Unsupported | n/a |

Chat clients never run the CLI and never see a device ledger. The bridge works
on Todoist alone: a directive it posts is a card comment, and the device that
owns the card delivers it on its next sync.

### Operating systems

| Feature | Linux | macOS | Windows |
|---|---|---|---|
| CLI, report, sync, inbox | Yes | Yes | Unverified (no Windows CI) |
| Ledger lock | `fcntl` | `fcntl` | `msvcrt` fallback, unverified |
| Token file `~/.config/manifest/todoist.token` | Yes (mode 600 enforced) | Yes (mode 600 enforced) | Refused: Windows reports group and other bits, so set `TODOIST_API_TOKEN` instead |
| Periodic sync installer | systemd user timer | launchd agent | None: `schedule show` prints a `schtasks` command to run yourself |
| Hooks | Yes | Yes | Unverified |
| MCP bridge | Yes | Yes | Unverified; its state file permission check is skipped on Windows |

## Hooking up a harness

Print the snippet for your client, then merge it where the first line says:

```bash
manifest board hooks show claude-code    # ~/.claude/settings.json
manifest board hooks show codex          # ~/.codex/hooks.json, then /hooks to trust it
manifest board hooks show gemini         # ~/.gemini/settings.json
manifest board hooks show antigravity    # ~/.gemini/config/hooks.json
manifest board hooks show omp            # ~/.omp/agent/extensions/manifest-board.ts
```

Pass `--manifest /full/path/to/manifest` if the client's hooks run without your
shell `PATH`. Each hook runs `manifest board hook <client> <event>`, which:

- reads the event JSON on stdin (bounded size and time);
- reports the session to the local ledger, as card `session-<harness>-<hash>`
  derived from the harness, this device and the client's session id, titled
  after the working directory;
- injects directives addressed to this session, framed as board data rather
  than instructions, ending with the `manifest board ack` command to run;
- never fails its harness: errors go to stderr and the client's neutral reply
  is printed.

Steps follow the session: start and prompt are Working, the end of a turn is
Needs you, and session end is Done.

### The report, inbox and ack contract

Any agent, hooked or not, can use the same three commands:

```bash
manifest board report --session "$SESSION" --harness codex --title "Fix login" --step working
manifest board inbox --harness codex --session "$SESSION" --json
manifest board ack comment:1234 --by "$SESSION"
```

- **Identity**: an item is either `--item <stable id>` or derived from
  `--session` and `--harness` with this device. Device and harness are on the
  card's footer and labels.
- **Delivery**: a directive goes to the session that owns the card. A
  `/review <harness>` goes to the first session of that harness to reserve it:
  choosing and reserving happen in one ledger transaction, so two sessions
  never both get it. While the ledger is busy, a hook still shows the
  session its own directives but holds back `/review` and other
  harness-wide requests until the lock is free.
- **Redelivery**: an unacknowledged directive is shown again when its session
  starts again, and again after 30 minutes. An unclaimed `/review` goes to
  another session of that harness after 30 minutes.
- **Ack**: `ack` is idempotent and logged with who acknowledged it.
- **Offline**: `report` and `ack` never touch the network. If the ledger is
  busy they go to a spool (`~/.local/state/manifest/board/spool/`), and the next
  writer applies the spool in order. Each applied entry is recorded in the
  ledger in the same write as its change, so an entry is never applied twice,
  even when a writer stops before deleting the file. Sync pushes when the
  network is back.
- **Stopped sessions**: while a `/cancel` or `/pause` is pending, Claude Code's
  PreToolUse hook refuses every tool call except one Bash call that is exactly
  `manifest board ack <id>...` (optionally `--by <name>`) for directives
  pending for that session, so the session can acknowledge and resume.

## Periodic sync

```bash
manifest board schedule show                  # print the unit files and commands
manifest board schedule install               # same, then says to add --apply
manifest board schedule install --apply       # write and load them
manifest board schedule remove --apply        # unload and delete them
```

The interval is `dispatch.sync_interval_minutes` in `board.yml` (default 10),
or `--minutes`. The job runs `manifest board sync --if-idle --quiet`: a sync
lock means two runs never overlap, and a run that finds another in progress
exits at once.

## Who may control agents

Commands in comments (`/cancel`, `/pause`, `/archive`, `/move-on`, `/retry`,
`/review`) count only from the account that owns the Todoist token, or from the
user ids listed in `control.authorized_users`. From anyone else the comment
arrives as plain steering text marked unauthorized, and Manifest replies on the
card saying so. Todoist records no author for card drags, so keep the board
projects unshared.

When a command is received, Manifest posts one receipt comment saying what will
actually happen (`control.receipts: false` turns these off). A `/review` receipt
never says a reviewer started, because nothing starts one by itself.

## Launching reviews

`/review <harness>` records a request. To have it run, point
`dispatch.delegate` at your `delegate.py` and run:

```bash
manifest board dispatch          # show what would launch, and why anything cannot
manifest board dispatch --run    # launch read-only delegate reviews
```

Each launch runs `delegate.py review --backend <harness> --background` in the
card's working directory and acknowledges the request. Requests that cannot
launch stay pending with a reason.

## Claiming handed-off work

GTD handoffs become `unassigned` cards in Up next. To take one without two
devices or sessions starting it:

```bash
manifest board queue                                   # unclaimed work
manifest board claim <item or task id> --harness codex --session "$SESSION"
manifest board release <item id>                       # give it back
```

A claim is a marked comment on the card. Every device reads the same comments
and agrees that the earliest claim since the last release holds the card, so
only one claimant wins; the loser gets a non-zero exit naming the holder. The
winner's next sync moves the card to its device and harness, the device that
took the handoff stops writing to it, and that device still checks off your
original task when the card reaches Done.

## The MCP bridge

`manifest board bridge serve` exposes six tools over MCP Streamable HTTP at
`/mcp`:

| Tool | Scope | What it does |
|---|---|---|
| `list_cards` | read | Cards, optionally by workstream or column |
| `needs_you` | read | Cards in Needs you, or blocked |
| `open_work` | read | Unclaimed handoffs |
| `get_card` | read | One card with recent comments, as data |
| `send_directive` | write | steer, cancel, pause, archive, move_on, retry, or review |
| `move_card` | write | Move a card within its workstream |

Writes refuse any task that is not an active card on the board. Steering text
that starts like a command is prefixed so it stays steering. The Todoist token
stays in the bridge process.

### Local use with a static token (Codex, Gemini CLI, Antigravity)

```bash
manifest board bridge token          # printed once; store it as MANIFEST_BRIDGE_TOKEN
manifest board bridge serve          # http://127.0.0.1:8765/mcp
```

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.manifest-board]
url = "http://127.0.0.1:8765/mcp"
bearer_token_env_var = "MANIFEST_BRIDGE_TOKEN"
```

Gemini CLI (`~/.gemini/settings.json`), Antigravity uses `serverUrl` instead of
`httpUrl`:

```json
{
  "mcpServers": {
    "manifest-board": {
      "httpUrl": "http://127.0.0.1:8765/mcp",
      "headers": { "Authorization": "Bearer ${MANIFEST_BRIDGE_TOKEN}" }
    }
  }
}
```

Both rely on the client expanding the environment variable; check your
client's docs. `--read-only` on `token` or `serve` limits callers to the read
tools.

### Public use with OAuth (ChatGPT, Claude.ai)

ChatGPT and Claude.ai reach a server over the internet and require OAuth. The
bridge includes a single-owner OAuth 2.1 server: clients register themselves,
and the sign-in page asks for your passphrase.

```bash
manifest board bridge passphrase
manifest board bridge serve --public-url https://board.example.com
```

The bridge itself speaks plain HTTP on 127.0.0.1. Put something in front of it
that terminates TLS for `--public-url`, such as a reverse proxy or tunnel you
already run. Then add the connector in ChatGPT (Settings, Apps, developer mode)
or Claude.ai (Settings, Connectors) with the URL `https://board.example.com/mcp`.

Built-in safeguards:

- Requests must name this server in `Host`, and any `Origin` must be this
  server's own (add others with `--allow-origin`).
- Redirect URIs must be ChatGPT's or Claude.ai's callback, a loopback address,
  or one you add with `--allow-redirect`.
- PKCE S256 is required; codes last five minutes and are used up by the first
  attempt; access tokens last an hour; refresh tokens rotate, and reuse of an
  old one revokes the grant.
- Five wrong passphrases lock sign-in for ten minutes. Each sign-in reserves
  one of the five attempts before its passphrase is checked, so concurrent
  requests cannot get past the limit, and at most two passphrase checks run
  at once.
- Registration is open, as dynamic registration requires, but limited: ten
  registrations per ten minutes, ten clients never signed in to, fifty
  clients in all. Further registrations get 429. A client you have signed in
  through is never removed to make room; one never signed in to is dropped
  after an hour. A registration flood can delay connecting a new client by
  up to an hour, but it cannot disconnect one you already use.
- Tokens, codes and the passphrase are stored only as hashes, in
  `~/.local/state/manifest/bridge.json` (mode 600).
- `manifest board bridge revoke --all` drops every token and client.

Client ID metadata documents (CIMD) are not supported; clients must use dynamic
registration. Hosting the bridge, and whether a workspace plan allows write
tools, are outside Manifest.

## Live smoke test

```bash
manifest board smoke            # describe the run
manifest board smoke --apply    # run it with your own token
```

It builds a throwaway top-level project `Manifest smoke <random>` with its own
labels (all starting `manifest-smoke`), a temporary ledger and the handoff off,
checks report, sync, comment commands, hook routing, a card move, a claim race
between two devices, and the bridge tools, then deletes the project and the
labels it made. It prints each check and exits non-zero if any failed.

## Known limits

- Hooks and bridge clients are built from current documentation and tested
  against documented payloads; none has been run in a live client yet.
- Codex, Gemini CLI and Antigravity receive a cancel as context; only Claude
  Code also blocks tool calls.
- Antigravity has no session-end hook, so its cards stop at Needs you until you
  move them or a report says done.
- Directives reach a device on its next sync, so delivery lags by up to the sync
  interval.
- Windows support is unverified; see the operating system table.
