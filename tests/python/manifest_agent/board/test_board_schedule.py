"""The sync schedule: systemd and launchd plans, install and remove."""

from __future__ import annotations

from manifest_agent.board import schedule


def test_schedule_plans_systemd_and_launchd(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    target = schedule.plan("/usr/bin/manifest", 7, "systemd", tmp_path)
    service, timer = target.files.values()
    assert "ExecStart=/usr/bin/manifest board sync --if-idle --quiet" in service
    assert "OnUnitActiveSec=7min" in timer
    plist = schedule.plan("/m", 5, "launchd", tmp_path)
    assert "<integer>300</integer>" in next(iter(plist.files.values()))
    assert schedule.plan("m", 5, "windows").files == {}


def test_schedule_install_and_remove_are_symmetric(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    target = schedule.plan("/m", 10, "systemd", tmp_path)
    ran = []
    assert schedule.install(target, lambda c: ran.append(list(c)) or 0) == []
    assert all(path.is_file() for path in target.files)
    assert ran[-1][-2:] == ["--now", "manifest-board-sync.timer"]
    assert schedule.remove(target, lambda c: ran.append(list(c)) or 0) == []
    assert not any(path.exists() for path in target.files)
    assert ran[2][:3] == ["systemctl", "--user", "disable"]


def test_failed_load_stops_and_is_reported(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    target = schedule.plan("/m", 10, "systemd", tmp_path)
    failed = schedule.install(target, lambda c: 1)
    assert failed == ["systemctl --user daemon-reload"]
