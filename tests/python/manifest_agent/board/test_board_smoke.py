"""The live smoke run, driven against the fake Todoist to prove its own logic
and its cleanup; the real run needs the owner's token and is not run in CI."""

from __future__ import annotations

import manifest_agent.board.cli as board_cli
from manifest_agent.board import smoke


def _fake_delete(fake):
    def delete(_token: str, kind: str, object_id: str) -> None:
        fake.calls.append(("delete", object_id))
        if kind == "labels":
            del fake.objects["labels"][object_id]
            return
        doomed = {object_id}
        while True:
            more = {
                pid
                for pid, project in fake.objects["projects"].items()
                if str(project.get("parent_id")) in doomed and pid not in doomed
            }
            if not more:
                break
            doomed |= more
        for kind_ in ("projects", "sections", "tasks"):
            for key in list(fake.objects[kind_]):
                row = fake.objects[kind_][key]
                if key in doomed or str(row.get("project_id")) in doomed:
                    del fake.objects[kind_][key]

    return delete


def test_smoke_run_passes_and_leaves_nothing_behind(xdg, fake, monkeypatch):
    monkeypatch.setattr(board_cli, "client_factory", lambda: fake)
    monkeypatch.setattr(smoke, "HttpTodoistClient", lambda _token: fake)
    monkeypatch.setattr(smoke, "_delete", _fake_delete(fake))
    projects_before = {p["name"] for p in fake.objects["projects"].values()}
    labels_before = {label["name"] for label in fake.objects["labels"].values()}

    result = smoke.run_smoke(token="test-token")

    assert result["passed"], result["checks"]
    assert len(result["checks"]) == 10
    assert {p["name"] for p in fake.objects["projects"].values()} == projects_before
    assert {label["name"] for label in fake.objects["labels"].values()} == labels_before
    home = fake.find("projects", name="Home & Family")[0]
    assert fake.find("tasks", project_id=home["id"]) == []


def test_smoke_config_keeps_away_from_real_labels_and_handoff():
    text = smoke.smoke_config("Manifest smoke x")
    assert "enabled: false" in text and 'needs_you_filter: ""' in text
    for line in text.splitlines():
        if line.strip().startswith(
            ("agent:", "blocked:", "device_prefix:", "suggest_label:")
        ):
            assert smoke.PREFIX in line
