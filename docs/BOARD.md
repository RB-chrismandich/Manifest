# Agent board (Todoist)

`manifest board` mirrors what your agents are doing onto Todoist kanban boards,
and reads your feedback back from Todoist so you can steer, approve, cancel, or
ask for a peer review without opening a terminal.

## What it is, and what it is not

`manifest board` is a local CLI that keeps a Todoist board in step with your agents:

- **Who can take part**: any local agent or harness that can run the installed
  `manifest` CLI on a machine with the Todoist token. Claude Code, Codex, Gemini CLI
  and Antigravity can report automatically through their own hooks; others call
  `report`, `inbox` and `ack`.
- **Directives are delivered, not executed**: `/cancel`, `/review codex` and the
  rest reach the owning session, through its hooks or its inbox. Manifest never
  launches a reviewer; `/review codex` waits for a Codex session to pick it up.
- **Handoffs wait to be claimed**: a task handed off with the `agent` label
  becomes an `unassigned` card in Up next until an agent claims it with
  `manifest board claim`.
- **Chat clients** (ChatGPT, Claude.ai) cannot run the CLI; they read and
  comment on cards through Todoist's own connector, and Manifest hosts nothing
  for them.

Hooks, the periodic sync, claims, reviews, chat clients, the live smoke test and
a compatibility matrix per client and operating system are in
[BOARD_AGENTS.md](BOARD_AGENTS.md).

## Layout in Todoist

Everything lives under one top-level project. The rest of your account is
never read for steering and never changed, with two opt-in exceptions: tasks you
hand to an agent with the `agent` label (see [GTD handoff](#gtd-handoff)), and
the daily scan's suggestions (see [Daily scan](#daily-scan)).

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
    columns: Up next | Working | Needs you | Done
    labels:  agent, device-<machine>, harness-<tool>, blocked (while blocked)

Filter "Agents: Needs you" = (##Agents & /Needs you) | @could-agent
```

**Needs you** is the one place to look: `setup --apply` saves a filter that
shows only cards waiting on you across all boards, plus the daily scan's
suggestions. Blocked work also lands in
Needs you, with the `blocked` label so you can tell it from finished work
waiting for review. If your plan has no room for another filter (Todoist's free
plan allows 3), setup says so and the board still works; set
`needs_you_filter: ""` to skip it.

Agents can still report six steps (`queued`, `planning`, `working`, `review`,
`blocked`, `done`); steps that share a column share a section, so a step change
inside a column never moves the card.

**Done cards hide themselves**: a card that has sat in Done for 24 hours is
checked off on the next sync, so boards stay short. Change it with
`done_archive_hours` (0 keeps them). Manifest's own check-off never reaches the
agent as an archive request. A session that resumes after its Done card was
checked off (by Manifest or by you) gets a new card.

Other views are ordinary Todoist filters, for example
`##Agents & @harness-codex` or `##Agents & @device-mac-studio & @blocked`.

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

`report` only queues the change in the local ledger
(`~/.local/state/manifest/board/`), so it is safe to call from hooks and never
blocks on the network; the next `sync` writes it to the card. `--item` is any
stable id for the piece of work; later reports update the same card, and a
report that gives only some fields keeps the rest from the card.

## Where the record lives

Todoist is the record. A card's column, labels, title and description hold the
whole item: the summary, then a footer after a `---` line with the device,
harness, step, session, source, link, the column sync last saw, and the
`manifest-item` id. Comments on the card are the log of what you and agents
said. Handoff state is in `[manifest] handoff` comments on your own task, and
the daily scan's history is in the comments of one "Manifest scan log" task in
the Agents project. Any device can rebuild what it needs from these.

Each device keeps four things locally, because Todoist cannot hold them
safely:

- **the hook queue**: reports and session starts not yet written to a card, so
  a hook answers at once and works offline;
- **the inbox and acks**: comments and moves pulled for this device's
  sessions, who was shown each one, and who acknowledged it, so one session
  takes each and nothing is shown again after an ack;
- **the last-write checkpoint**: which card each item was last written to, so
  a sync that stopped halfway finishes without duplicating cards, and a card
  you checked off is never brought back (a resumed session whose card was
  checked off from Done gets a new one instead);
- **the token**, in its own file (see [Credentials](#credentials)).

If you delete the ledger, the next sync finds this device's cards by their
footers and carries on. Comments already on those cards are treated as handled
rather than delivered again.

## Syncing

```bash
manifest board setup            # show what would be created
manifest board setup --apply    # create the projects, columns, label, filter
manifest board onboard          # first time on a host: check access, then preview
                                # (see Credentials for the 1Password option)
manifest board sync --dry-run   # read Todoist, list every write, change nothing
manifest board sync             # push items, pull feedback
```

Each machine runs its own `sync`; `manifest board schedule install --apply`
sets up a systemd user timer or launchd agent for it. Todoist is the shared view across machines; each device
only pushes and pulls the cards it created, so feedback reaches the machine
whose agent owns the card.

Polling is used rather than webhooks: Todoist webhooks need a registered app
and a public HTTPS endpoint, which a laptop does not have.

Each sync reads Todoist before it writes: cards you deleted, checked off, or
moved out of the Agents project are retired first, and a card is only written
to while its live task is active on a board. Each write rereads its card first,
so a card you check off, move out, or drag to another column while a sync runs
is left alone and the next sync reads what you did. The last-write checkpoint is saved
after every write to Todoist, so a sync that fails halfway (a network error, a rate limit)
keeps what it already did; the next run picks up from there without
duplicating cards, and a card whose create went through but was never recorded
is found again by its `manifest-item` line.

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
| Drag card from Needs you back to Working | `retry` |
| Check the card off, or delete it | `archive` |
| Move the card out of the Agents project | `archive`; Manifest stops touching it |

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

## GTD handoff

Put the `agent` label on a task in any of your own projects to hand it to an
agent. On the next sync Manifest:

1. adds a `[manifest] handoff` comment to your task naming the labels it adds
   (for a recurring task, also the occurrence's due date);
2. queues a card for it in **Up next** on the matching board, with the task's
   description as the card summary;
3. adds your `waiting` label to the task, so it shows in your Waiting for list.

When the card reaches **Done** (the agent reports done, or you drag it there),
your task is checked off. For a recurring task that is one occurrence:
Manifest adds a `[manifest] handoff done` comment naming its due date, checks
it off once, and removes the labels it added and the `agent` label, so the next
occurrence stays yours until you hand it over again. The Done card is not
tidied away until that occurrence has moved on, so a sync that fails partway is
finished by the next one; the local ledger also notes each close it starts, so
one that fails after the labels came off is still retried. Putting the `agent` label back hands the next
occurrence over on a new card, even while the old Done card is still there. A card you check off
while it sits in Done counts as Done too, even if no sync saw it there. If the
card is checked off or deleted before Done, the task comes back to you: Manifest adds a `[manifest] handoff returned`
comment and removes the labels it added and the `agent` label. If you check off
or delete your task first, Manifest checks off the card with a note, and the
agent gets an `archive` directive at its next sync. A recurring task's handoff
is for the occurrence that was due when it was handed over, and its handoff
note names that date. If you check that occurrence off yourself, the card is
checked off too, the task comes back to you with a `[manifest] handoff returned`
comment, and the next occurrence is never closed for it. To hand a returned task
over again, put the `agent` label back.

Manifest only writes to a task of yours while it is handed over now: outside
the board, with Manifest's latest handoff note still open (or a recurring
occurrence still being closed). The note is written before the card exists,
so a card that names a task with no such note, such as one planted on the
board before any handoff, is ignored and the sync reports it. A task that was
handed back, or whose occurrence was settled, is never a
target, whatever older notes it carries. A card's footer can be edited by
anyone on the board, so Manifest also acts only on the one card for each task:
the card its ledger links, or the only card naming that task. A copied footer
on a second card is ignored. Before checking your task off, Manifest rereads the
card, so a card dragged out of Done during a sync leaves your task open.

The same `agent` label marks board cards and handoffs; a task counts as a
handoff only when it is outside the Agents project, so the two never mix.
Tasks already labelled `waiting` are skipped, since someone already holds them.
These are the only tasks outside the board that Manifest reads, and it only
changes their labels, adds its comments, or checks them off.

Map your projects to boards in `~/.config/manifest/board.yml`; sub-projects
follow their parent, and an unmapped project uses a board with the same name,
else `default_workstream`:

```yaml
handoff:
  projects:
    Errands: admin
    Side projects: maker
  device: mac-studio   # required: the one machine that takes new handoffs
```

`device` is required. Until it names a device, no device takes new handoffs
and `sync` says so. One intake device means one card per task: if two machines
both read a newly labelled task before either marked it waiting, each would
queue a card, and two agents could then claim and do the same task. The intake
device also checks off or hands back every handoff, since each one's state is
on Todoist.

Turn it off with `handoff: {enabled: false}`.

## Daily scan

Once a day an agent can look through your own tasks and point out the ones it
could finish for you. It only suggests: it adds the `could-agent` label and one
`[manifest]` comment saying how it would do the task. Suggestions show in the
**Agents: Needs you** filter. Nothing is handed off until you swap
`could-agent` for `agent` on a task; the [GTD handoff](#gtd-handoff) then takes
it, and the `could-agent` label comes off.

```bash
manifest board scan              # tasks worth a look (outside Agents, not held)
manifest board scan --suggest TASK_ID --how "Draft the reply for your review"
manifest board scan --done TASK_ID ...   # reviewed; skip for rescan_days
manifest board scan --prompt     # the instructions an agent follows
```

Tasks already labelled `agent`, `could-agent` or `waiting`, sub-tasks, and
tasks inside Agents are never listed. A reviewed task is not listed again for
`rescan_days` (30), and one scan lists at most `max_tasks` (40). Which tasks
were reviewed, and when, is kept as comments on a "Manifest scan log" task that
the first `--done` or `--suggest` makes in the Agents project; leave it open.
Deleting it only means tasks get looked at again.

The scan does not run until you schedule it. To turn it on, run the prompt
through an agent once a day from a timer on one machine, for example:

```bash
claude -p "$(manifest board scan --prompt)"
```

as a daily launchd job or systemd timer, alongside `manifest board sync`. Set
`scan: {suggest_label: ""}` to switch suggestions off.

## Credentials

Without 1Password the token comes from `$TODOIST_API_TOKEN` or
`~/.config/manifest/todoist.token`. The file must be mode 600; sync refuses a
file others can read. The token is never logged or written anywhere by
Manifest, and must never be committed.

### Onboarding a host with 1Password (opt-in)

A host can keep the token in 1Password instead, so it is never on disk. Only
a [secret reference](https://developer.1password.com/docs/cli/secret-references/)
(`op://vault/item/field`; in the 1Password app, open the field's menu and
choose Copy Secret Reference) is saved, in
`~/.config/manifest/todoist-credential.yml` (mode 600). `op run` resolves it
into `$TODOIST_API_TOKEN` for one child process at a time.

Needs the 1Password CLI (`op`) with the desktop app integration turned on
(Settings > Developer > Integrate with 1Password CLI) and the token stored in
a field of an item you can read.

```bash
# Check access and preview. Writes nothing, locally or in Todoist.
manifest board onboard --op-ref "op://Private/Todoist API/credential"

# Save the reference and create the board (the same plan as `board setup`).
manifest board onboard --op-ref "op://Private/Todoist API/credential" --apply

# Later runs reuse the saved reference.
manifest board onboard               # re-check and preview
manifest board op-run -- sync        # any board command, token via op run
manifest board op-run -- status

# The same from a checkout, without rerunning bootstrap's install steps:
./bootstrap.sh --setup-todoist --todoist-op-ref "op://Private/Todoist API/credential"
./bootstrap.sh --setup-todoist --todoist-apply
```

What each step does:

- **Preview** (`onboard` without `--apply`) runs `op run -- manifest board
  setup --check-access --json`. The child confirms the token with a read-only
  Todoist call, then lists what setup would create. Nothing is saved.
- **Apply** (`--apply`) does the same check first; only if it passes does the
  child create what is missing, and only then is the reference saved.
- **Re-running** keeps your `board.yml` and any other keys in the credential
  file, and creates nothing that already exists.
- **Without a reference**, `onboard` checks and previews with
  `$TODOIST_API_TOKEN` or the token file exactly as before, and never calls
  `op`.

A normal `./bootstrap.sh`, `--update-config`, `--reconfigure`, `manifest
install` or `manifest update` never calls 1Password or Todoist and never
installs a sync schedule.

#### When it stops

Every stop below except a timeout during `--apply` happens before any
Todoist write, and the reference is not saved. The token is never printed; a
value passed to `--op-ref` (or typed at the bootstrap prompt, which hides
input) that is not a reference, such as a pasted token, is refused without
being echoed and never reaches a command line.

| Message | Cause | Recovery |
|---|---|---|
| `1Password CLI (op) was not found` | `op` not on `PATH` | Install the 1Password CLI, turn on the app integration, re-run |
| `1Password is locked, op is not signed in, or its approval prompt timed out` | App locked, no session, or op's `authorization timeout` | Unlock the app (or `op signin`), approve the prompt, re-run |
| `1Password denied access to the reference` | Prompt dismissed, or no access to the vault | Approve the prompt, or use an account that can read the vault |
| `1Password could not resolve the reference` | Wrong vault, item or field | Copy the reference again with Copy Secret Reference |
| `not a 1Password secret reference` | The value is not `op://vault/item/field` | Pass the reference, not the token |
| `op run did not finish within 5 minutes` | No unlock or approval in time; with `--apply`, the board may be partly created | Re-run without `--apply` to see what is left (setup never duplicates), then apply again |
| `the saved 1Password reference ... is damaged` | The saved file was edited or corrupted | Pass a new `--op-ref ... --apply` to replace it, or `--forget` |
| `Todoist rejected the token from 1Password` | The field holds an old or wrong token | Put a current token (Todoist Settings > Integrations > Developer) in the field |

To go back to the environment variable or token file, run `manifest board
onboard --forget`. Board commands run without `op-run` on a 1Password host
stop with a message pointing to `op-run`, and a reference is never sent to
Todoist as if it were a token.

#### Unattended sync is a separate opt-in

Onboarding never installs or enables `manifest board schedule`. A scheduled
sync runs with nobody at the keyboard, so `op run` cannot wait for a biometric
or password unlock. Turn it on only after choosing a credential that works
unattended, for example a 1Password service account limited to one vault
(`OP_SERVICE_ACCOUNT_TOKEN` in the job's environment) or the mode 600 token
file, and then run `manifest board schedule install --apply` yourself. The
installed job runs `manifest board sync`; on a 1Password host, change it to
`manifest board op-run -- sync --if-idle --quiet` with that credential.
