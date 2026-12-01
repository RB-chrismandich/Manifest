# Agent board (Todoist)

`manifest board` mirrors what your agents are doing onto Todoist kanban boards,
and reads your feedback back from Todoist so you can steer, approve, cancel, or
ask for a peer review without opening a terminal.

## Layout in Todoist

Everything lives under one top-level project, so the rest of your account (your
own projects, labels, filters) is never read for steering and never changed.

```text
Agents/                     (root project)
├── Dev fleet               Board view, one per workstream
├── Admin assistant
├── Projects
├── Wishlist
├── Research desk           market and investing research, trade ideas
├── Family and home         gifts, school notes, house follow-ups
├── Maker builds            hardware projects: parts, configs, bench tests
└── ReefBytes ops           partner updates, filings, finance admin
    columns: Queued | Planning | Working | Needs review | Blocked | Done
    labels:  agent, device-<machine>, harness-<tool>
```

Filter across workstreams with ordinary Todoist filters, for example
`##Agents & @harness-codex` or `##Agents & @device-mac-studio & /Needs review`.

Workstream keys for `--workstream`: `dev`, `admin`, `projects`, `wishlist`,
`research`, `family`, `maker`, `reefbytes`.

Names, workstreams, and columns come from `src/manifest_agent/data/board.yml`;
override any key in `~/.config/manifest/board.yml`.

## Reporting state (agents)

```bash
manifest board report --item fix-login --title "Fix login redirect" \
  --workstream dev --harness claude-code --step working \
  --summary "Reproduced; writing the test" --url https://github.com/...
```

`report` only writes the local ledger (`~/.local/state/manifest/board/`), so it
is safe to call from hooks and never blocks on the network. `--item` is any
stable id for the piece of work; later reports update the same card.

Delegate jobs (`manifest-delegate`) are imported automatically on every sync:
queued -> Queued, running -> Working, completed task -> Needs review,
failed/timeout -> Blocked, cancelled or completed review -> Done.

## Syncing

```bash
manifest board setup            # show what would be created
manifest board setup --apply    # create the projects, columns, and agent label
manifest board sync --dry-run   # read Todoist, list every write, change nothing
manifest board sync             # push items, pull feedback
```

Each machine runs its own `sync` (for example every two minutes from a
launchd/systemd timer). Todoist is the shared view across machines; each device
only pushes and pulls the cards it created, so feedback reaches the machine
whose agent owns the card.

Polling is used rather than webhooks: Todoist webhooks need a registered app
and a public HTTPS endpoint, which a laptop does not have.

## Feedback from Todoist

| You do in Todoist | Directive agents receive |
|---|---|
| Comment `/cancel` (or `stop`) | `cancel` |
| Comment `/archive` | `archive` |
| Comment `/move-on` (`/approve`, `lgtm`) | `move_on` |
| Comment `/review codex [note]` | `peer_review` aimed at the codex harness |
| Comment `/retry [note]` | `retry` |
| Comment `/pause` | `pause` |
| Any other comment | `steer`, with your text |
| Drag card to Done | `move_on` |
| Drag card to Blocked | `pause` |
| Drag card from Needs review back to Working | `retry` |
| Check the card off, or delete it | `archive` |

A drag is never undone by sync: the card stays where you put it until the agent
reports a new step. Comments Manifest posts start with `[manifest]` and are
ignored on pull, so agents never steer themselves.

Agents read and clear their feedback with:

```bash
manifest board inbox --item fix-login --json
manifest board inbox --harness codex      # includes peer reviews asked of codex
manifest board ack comment:1234
manifest board comment --item fix-login --author codex-review --text "Looks good"
```

Comment text is delivered as data. Nothing in a comment is executed; the agent
decides what to do with it.

## Credentials

The token comes from `$TODOIST_API_TOKEN` or `~/.config/manifest/todoist.token`.
The file must be mode 600; sync refuses a file others can read. The token is
never logged or written anywhere by Manifest, and must never be committed.
