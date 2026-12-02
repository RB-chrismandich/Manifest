"""Periodic ``manifest board sync`` as a per-user systemd timer or LaunchAgent.

``manifest board schedule show`` prints the unit files and the commands that
would load them; ``install --apply`` writes them and runs those commands,
``remove --apply`` undoes exactly that. Nothing is installed without
``--apply``. Each run is ``board sync --if-idle``: a run that finds another
sync still going exits at once instead of queueing behind it.

Windows has no installer here; ``show`` prints a Task Scheduler command to
run by hand (not verified on Windows).
"""

from __future__ import annotations

import os
import platform
import shlex
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from manifest_agent.paths import xdg_paths

UNIT = "manifest-board-sync"
LAUNCH_LABEL = "com.manifest.board-sync"
Runner = Callable[[Sequence[str]], int]


@dataclass(frozen=True)
class Plan:
    system: str  # systemd | launchd | windows
    files: dict[Path, str]  # path -> content
    load: list[list[str]]  # commands that enable it
    unload: list[list[str]]  # commands that disable it


def _sync_argv(manifest: str) -> list[str]:
    return [manifest, "board", "sync", "--if-idle", "--quiet"]


def _systemd(manifest: str, minutes: int, home: Path) -> Plan:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    root = base / "systemd" / "user"
    service = (
        "[Unit]\nDescription=Manifest agent board sync (Todoist)\n\n"
        "[Service]\nType=oneshot\n"
        f"ExecStart={shlex.join(_sync_argv(manifest))}\n"
    )
    timer = (
        "[Unit]\nDescription=Run Manifest agent board sync periodically\n\n"
        f"[Timer]\nOnBootSec=2min\nOnUnitActiveSec={minutes}min\n"
        "Persistent=true\n\n[Install]\nWantedBy=timers.target\n"
    )
    ctl = ["systemctl", "--user"]
    return Plan(
        "systemd",
        {root / f"{UNIT}.service": service, root / f"{UNIT}.timer": timer},
        [[*ctl, "daemon-reload"], [*ctl, "enable", "--now", f"{UNIT}.timer"]],
        [[*ctl, "disable", "--now", f"{UNIT}.timer"], [*ctl, "daemon-reload"]],
    )


def _launchd(manifest: str, minutes: int, home: Path) -> Plan:
    plist = home / "Library" / "LaunchAgents" / f"{LAUNCH_LABEL}.plist"
    log = xdg_paths().state / "board" / "sync.log"
    args = "".join(f"    <string>{_xml(a)}</string>\n" for a in _sync_argv(manifest))
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n<dict>\n'
        f"  <key>Label</key><string>{LAUNCH_LABEL}</string>\n"
        f"  <key>ProgramArguments</key>\n  <array>\n{args}  </array>\n"
        f"  <key>StartInterval</key><integer>{minutes * 60}</integer>\n"
        "  <key>RunAtLoad</key><true/>\n"
        f"  <key>StandardErrorPath</key><string>{_xml(str(log))}</string>\n"
        "</dict>\n</plist>\n"
    )
    domain = f"gui/{os.getuid()}"
    return Plan(
        "launchd",
        {plist: body},
        [["launchctl", "bootstrap", domain, str(plist)]],
        [["launchctl", "bootout", f"{domain}/{LAUNCH_LABEL}"]],
    )


def _windows(manifest: str, minutes: int) -> Plan:
    command = " ".join(_sync_argv(manifest))
    create = [
        "schtasks",
        "/Create",
        "/SC",
        "MINUTE",
        "/MO",
        str(minutes),
        "/TN",
        "ManifestBoardSync",
        "/TR",
        command,
        "/F",
    ]
    delete = ["schtasks", "/Delete", "/TN", "ManifestBoardSync", "/F"]
    return Plan("windows", {}, [create], [delete])


def _xml(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def plan(
    manifest: str, minutes: int, system: str | None = None, home: Path | None = None
) -> Plan:
    home = home or Path.home()
    system = system or {"Darwin": "launchd", "Windows": "windows"}.get(
        platform.system(), "systemd"
    )
    if system == "launchd":
        return _launchd(manifest, minutes, home)
    if system == "windows":
        return _windows(manifest, minutes)
    return _systemd(manifest, minutes, home)


def _run(runner: Runner, commands: list[list[str]], strict: bool) -> list[str]:
    failed = []
    for command in commands:
        if runner(command) != 0:
            failed.append(shlex.join(command))
            if strict:
                break
    return failed


def default_runner(command: Sequence[str]) -> int:
    return subprocess.run(list(command), check=False).returncode


def install(target: Plan, runner: Runner = default_runner) -> list[str]:
    """Write the unit files, then load them; returns commands that failed."""
    if target.system == "windows":
        raise ValueError("no Windows installer; run the printed schtasks command")
    for path, content in target.files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, "utf-8")
    return _run(runner, target.load, strict=True)


def remove(target: Plan, runner: Runner = default_runner) -> list[str]:
    """Unload, then delete the unit files; returns commands that failed."""
    if target.system == "windows":
        raise ValueError("no Windows installer; run the printed schtasks command")
    failed = _run(runner, target.unload[:1], strict=False)
    for path in target.files:
        path.unlink(missing_ok=True)
    return failed + _run(runner, target.unload[1:], strict=False)
