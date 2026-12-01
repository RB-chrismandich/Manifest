"""Todoist kanban board for agent work.

Agents (and adapters over existing ledgers such as the delegate job store)
report work items to a local ledger. ``manifest board sync`` mirrors those items
onto Todoist board projects, one per workstream, with sections as kanban columns
and labels for device and harness. The same sync reads the human's moves,
completions, and comments back and turns them into directives that agents pick
up from ``manifest board inbox``.

Nothing here touches Todoist projects outside the configured board root.
"""
