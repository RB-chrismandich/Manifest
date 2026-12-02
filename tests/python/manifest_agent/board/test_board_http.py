"""HttpTodoistClient request shapes, with urlopen stubbed (no network)."""

from __future__ import annotations

import io
import json
import urllib.parse

import pytest

import manifest_agent.board.todoist as todoist


class _Reply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def sent(monkeypatch):
    requests = []
    replies = []

    def fake_urlopen(request, timeout):
        requests.append(request)
        return _Reply(json.dumps(replies.pop(0)).encode())

    monkeypatch.setattr(todoist.urllib.request, "urlopen", fake_urlopen)
    return requests, replies


def test_filters_are_read_and_added_through_sync(sent):
    requests, replies = sent
    client = todoist.HttpTodoistClient("tok")
    replies.append(
        {"filters": [{"id": "1", "name": "a"}, {"id": "2", "is_deleted": True}]}
    )

    assert client.list_objects("filters") == [{"id": "1", "name": "a"}]
    form = urllib.parse.parse_qs(requests[0].data.decode())
    assert requests[0].full_url.endswith("/sync")
    assert json.loads(form["resource_types"][0]) == ["filters"]

    replies.append({})  # no sync_status for the command: treated as a failure
    with pytest.raises(todoist.TodoistError, match="filter_add"):
        client.create_object("filters", {"name": "N", "query": "q"})
    form = urllib.parse.parse_qs(requests[1].data.decode())
    command = json.loads(form["commands"][0])[0]
    assert command["type"] == "filter_add"
    assert command["args"] == {"name": "N", "query": "q"}
    assert requests[1].get_header("Authorization") == "Bearer tok"


def test_filter_add_returns_the_real_id(monkeypatch):
    def fake_urlopen(request, timeout):
        command = json.loads(
            urllib.parse.parse_qs(request.data.decode())["commands"][0]
        )[0]
        body = {
            "sync_status": {command["uuid"]: "ok"},
            "temp_id_mapping": {command["temp_id"]: "987"},
        }
        return _Reply(json.dumps(body).encode())

    monkeypatch.setattr(todoist.urllib.request, "urlopen", fake_urlopen)
    created = todoist.HttpTodoistClient("tok").create_object(
        "filters", {"name": "N", "query": "q"}
    )

    assert created == {"id": "987", "name": "N", "query": "q"}
