# Agent board: connecting agents and chat clients

This is the integration half of [the agent board](BOARD.md): how each agent
harness reports to the board and receives your directives, how sync runs on a
schedule, how handed-off work is claimed, and how chat clients such as ChatGPT
steer the board through Todoist's own connector.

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

Gemini CLI note: Google moved consumer Gemini CLI users to the Antigravity CLI
on 2026-06-18. Gemini CLI still runs with paid API keys and Code Assist
Standard or Enterprise.

### Chat clients, through Todoist's connector

Manifest hosts nothing for chat clients. ChatGPT, Claude.ai and other clients
that can use Todoist's own connector or MCP server read and steer the board in
Todoist itself, and the device that owns a card picks up what they write on
its next sync.

| Client | How it connects | Reads the board | Steers agents | Live-verified |
|---|---|---|---|---|
| ChatGPT, Claude.ai, other MCP clients | Todoist's own connector, signed in to the account that owns the board | The "Agents: Needs you" filter and the board projects | Comments on cards, and moving cards between columns | Unverified |
| Any client without Todoist access | none | Unsupported | Unsupported | n/a |

See [Steering from a chat client](#steering-from-a-chat-client).

### Todoist as the record

Cards, their footers and comments hold the board's state (see
[Where the record lives](BOARD.md#where-the-record-lives)). Every part below is
covered by tests against a fake Todoist client only; none has run against the
live API yet. The live smoke test exercises several of them.

| What Manifest relies on | Tested against | Live-verified |
|---|---|---|
| A card's description comes back as written, so its footer parses | Fake client | Unverified |
| Labels compared as a set, whatever order Todoist returns them in | Fake client | Unverified |
| Comments sorted by `posted_at` to find the earliest claim and the latest handoff note | Fake client | Unverified |
| Claims settled across two devices by those comments | Fake client; the smoke test's claim race | Unverified |
| `[manifest] handoff` comments on your task record a handoff | Fake client | Unverified |
| The "Manifest scan log" task and its comments | Fake client | Unverified |
| Reading comments for every live card on each sync stays within Todoist's rate limits | Not measured | Unverified |

### Operating systems

| Feature | Linux | macOS | Windows |
|---|---|---|---|
| CLI, report, sync, inbox | Yes | Yes | Unverified (no Windows CI) |
| Ledger lock | `fcntl` | `fcntl` | `msvcrt` fallback, unverified |
| Token file `~/.config/manifest/todoist.token` | Yes (mode 600 enforced) | Yes (mode 600 enforced) | Refused: Windows reports group and other bits, so set `TODOIST_API_TOKEN` instead |
| Periodic sync installer | systemd user timer | launchd agent | None: `schedule show` prints a `schtasks` command to run yourself |
| Hooks | Yes | Yes | Unverified |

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
- queues a report for the session in the local ledger, as card `session-<harness>-<hash>`
  derived from the harness, this device and the client's session id, titled
  after the working directory;
- injects directives addressed to this session, framed as board data rather
  than instructions, ending with the `manifest board ack` command to run;
- never fails its harness: errors go to stderr and the client's neutral reply
  is printed. The exception is a Claude Code tool call the hook could not
  check (for example a payload over 256 KiB): it is refused while any cancel or
  pause for Claude Code is pending, or when the board state can't be read.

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
- **Delivery**: a directive goes to the session named on the card's footer,
  in the harness named there; two harnesses that happen to share a session id
  never get each other's directives. A
  `/review <harness>` goes to the first session of that harness to reserve it:
  choosing and reserving happen in one ledger transaction, so two sessions
  never both get it. While the ledger is busy, a hook still shows the
  session its own directives but holds back `/review` and other
  harness-wide requests until the lock is free. A hook shows only as many
  directives as fit in about 9,000 characters and marks only those delivered;
  the rest come with the next prompt. One comment too long on its own is cut,
  keeps its `ack` line, and says to read the full comment on the card.
- **Redelivery**: an unacknowledged directive is shown again when its session
  starts again, and again after 30 minutes. An unclaimed `/review` goes to
  another session of that harness after 30 minutes.
- **Ack**: `ack` is idempotent and logged with who acknowledged it. It prints
  how many pending directives it actually removed (`acknowledged 1 of 2`);
  unknown, already handled and repeated ids count for nothing. When the ledger
  is busy it prints `queued ... for acknowledgement` instead, and nothing is
  confirmed until the next board command applies it. Acks are
  kept while the card is on the board, even while another device holds it, so
  a card released and claimed back does not bring old commands again; once the
  card leaves, its comments can no longer come back, so the acks are dropped.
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
card saying so. The same accounts are the only ones whose `[manifest] claim`,
`release` and `handoff` notes count: the prefix is public, so a note from any
other account is ignored. Todoist records no author for card drags, so keep the
board projects unshared.

When a command is received, Manifest posts one receipt comment saying what will
actually happen (`control.receipts: false` turns these off). A `/review` receipt
never says a reviewer started, because Manifest never starts one. The command is
saved for the agent before the receipt is posted, and each receipt ends with
`(re <directive id>)`, so a sync that fails partway neither repeats a receipt
nor loses one: the next sync checks the card for that tag.

## Reviews

`/review <harness>` only queues a request on the card's device. Manifest
launches no reviewer. The next session of that harness with the board hooks
sees it at a hook event, or an agent there picks it up with
`manifest board inbox --harness <harness>` and acknowledges it when done. The
receipt on the card says exactly this. A request nobody picks up stays pending.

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
only one claimant wins; the loser gets a non-zero exit naming the holder. Only
open work can be claimed: a card that is already assigned or past Up next is
refused before any comment is posted. Claim fields are percent-encoded, so a
device name with spaces, such as `Mac Studio`, keeps its own claim. The
winner's next sync moves the card to its device and harness, the device that
took the handoff stops writing to it, and that device still checks off your
original task when the card reaches Done, even if the card was checked off
there before it synced. Feedback pulled from the card before the claim goes to
the claimant; feedback from an earlier card for the same task stays with that
earlier attempt. `release` puts the card back in Up
next as an unassigned card of the intake device, which still closes your task if
the card is checked off in Done before its next sync. Only the device that holds
the claim can release it; another device's `release` is refused and changes nothing.

## Steering from a chat client

A chat client signed in to Todoist through Todoist's connector works on the
same cards you see, so nothing extra runs:

- **To see what needs you**, ask it to read the "Agents: Needs you" filter, or
  the tasks in the Needs you section of a board project.
- **To steer**, have it add a comment to the card. Plain text is steering; a
  comment that starts with a command (`/cancel`, `/pause`, `/archive`,
  `/move-on`, `/retry`, `/review <harness>`) is that command. The tables in
  [BOARD.md](BOARD.md) list them.
- **To move work**, have it move the card to another section of the same
  project.

The device that owns the card delivers the comment on its next sync, through
the session's hooks or its inbox, and posts its usual receipt. Comments count
as commands only from the account that owns the Manifest token or from
`control.authorized_users`, so the connector must be signed in to that
account. Comments Manifest posts start with `[manifest]`; a chat client should
not imitate them.

This path has not been tried in a live chat client yet.

## Live smoke test

```bash
manifest board smoke            # describe the run
manifest board smoke --apply    # run it with your own token
```

It builds a throwaway top-level project `Manifest smoke <run id>` with its own
labels (all starting `manifest-smoke-<run id>`), a temporary local state and the
handoff off. It checks report, sync, comment commands, the queue to inbox to
acknowledgement round trip (a comment on a card, `inbox`, `ack`, `inbox` again),
hook routing, a card move and a claim race between two devices, then deletes the
project and the labels it made. Your real board, projects and ledger are not
read or written, so there is no separate round trip to run against the live board.

Todoist labels belong to the account, not to a project, so the run's labels are
the one thing it makes outside its project. They carry the run id, cleanup
deletes only labels with that id that did not exist before the run, and
anything it could not delete is listed under `left_behind`. The command prints
each check and exits non-zero if any failed or anything was left behind.

## Known limits

- Hooks are built from current documentation and tested against documented
  payloads; none has been run in a live client yet. Steering through a chat
  client's Todoist connector has not been tried live either.
- Keeping the record on Todoist has run only against a fake client; see
  [Todoist as the record](#todoist-as-the-record).
- Each sync reads the comments of every card this device owns, so a board with
  many live cards makes many API calls per sync. This has not been measured
  against Todoist's limits.
- A ledger rebuilt from Todoist treats comments already on a card as handled,
  so a comment that arrived while the ledger was missing is not delivered.
- If you edit a card's footer by hand, sync reads your edit as the item's
  state.
- Codex, Gemini CLI and Antigravity receive a cancel as context; only Claude
  Code also blocks tool calls.
- Antigravity has no session-end hook, so its cards stop at Needs you until you
  move them or a report says done.
- Directives reach a device on its next sync, so delivery lags by up to the sync
  interval.
- Windows support is unverified; see the operating system table.
