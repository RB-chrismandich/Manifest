#!/usr/bin/env python3
"""Pre-commit / CI gate: audit staged compose files against DC-001..DC-010.

The manifest-ops save hook runs the same checker after an agent edit, but only
in harnesses that have a file-save hook (Claude Code, Cursor). Antigravity,
Codex, Devin and OMP offer it as an on-demand skill only, and no editor hook
sees a manual save. Running the checker at commit time and in CI catches the
change whichever editor made it.

Unlike the advisory save hook this gate blocks: it runs compose_check.py in
--strict mode, once per file (the checker takes one target), and exits with the
worst result: 0 clean, 1 violations, 2 a file could not be audited.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Importing the checker must not litter __pycache__/ inside the plugin bundle.
sys.dont_write_bytecode = True

CHECKER_DIR = (
    Path(__file__).resolve().parents[2] / "plugins" / "manifest-ops" / "runtime" / "bin"
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        usage="compose_commandments.py [-h] FILE [FILE ...]",
        description="Run compose_check.py --strict on each compose file given.",
    )
    parser.add_argument("files", nargs="*", help="compose files to audit")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    sys.path.insert(0, str(CHECKER_DIR))
    from compose_check import is_compose_file, load_config
    from compose_check import main as compose_check

    config = load_config()
    worst = 0
    for name in args.files:
        # Same filename registry the save hook uses, so both audit the same files.
        if is_compose_file(Path(name), config):
            worst = max(worst, compose_check([name, "--strict"]))
    return worst


if __name__ == "__main__":
    sys.exit(main())
