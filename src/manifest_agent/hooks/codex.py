"""Codex CLI adapter: `manifest hook codex <event>`.

The workflow reminders in `configs/codex/AGENTS.md` are standing guidance.
This shared-check adapter supports no Codex events by construction; native
plugin hooks are separate. Bounded, structural stdin handling still applies.
Well-formed events report `{"coverage": "unsupported"}` without running any
checks or writing receipts. See docs/SHARED_CHECKS_HOOKS.md.
"""

from __future__ import annotations

import json
import sys

from . import core

CLIENT = "codex"

# Intentionally empty: no documented event maps to a profile.
EVENT_PROFILE: dict[str, str | None] = {}

_STRING_FIELDS = ("session_id", "cwd", "event")


def _validate(payload: dict) -> None:
    core.require_string_fields(payload, _STRING_FIELDS)
    cwd = payload.get("cwd")
    if isinstance(cwd, str):
        core.reject_traversal(cwd, "cwd")


def main(argv: list[str]) -> int:
    deadline = core.adapter_deadline()
    try:
        payload = core.parse_event_object(
            core.read_bounded_stdin(sys.stdin.buffer, deadline)
        )
        _validate(payload)
    except (core.ProtocolError, OSError, RuntimeError, ValueError) as error:
        print(
            json.dumps({"coverage": "unsupported", "reason": core.safe_reason(error)})
        )
        return 0
    print(json.dumps({"coverage": "unsupported"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
