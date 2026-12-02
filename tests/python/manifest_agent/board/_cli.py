"""A CliRunner whose ``result.stdout`` holds only stdout on every Click 8.x.

Click 8.1's runner mixes stderr into stdout unless ``mix_stderr=False``;
Click 8.2 removed that argument and keeps the streams apart. Tests that
check exactly what a command prints on stdout (a hook's reply to its
harness, a token) need the separation on both.
"""

from __future__ import annotations

import inspect

from click.testing import CliRunner


def stdout_runner() -> CliRunner:
    if "mix_stderr" in inspect.signature(CliRunner.__init__).parameters:
        return CliRunner(mix_stderr=False)  # Click 8.1
    return CliRunner()
