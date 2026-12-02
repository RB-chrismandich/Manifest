"""Minimal Todoist API v1 client (stdlib only) and token resolution.

Only the calls the board needs are wrapped. The :class:`TodoistClient`
protocol is what the sync engine depends on, so tests drive it with an
in-memory fake and never reach the network.

Token lookup order: ``$TODOIST_API_TOKEN``, then
``$XDG_CONFIG_HOME/manifest/todoist.token``. The file must not be readable by
group or others; the token is never logged, echoed, or written anywhere.
A host onboarded with 1Password (see ``onboard.py``) keeps only a reference on
disk; ``manifest board op-run`` supplies ``$TODOIST_API_TOKEN`` per process.
"""

from __future__ import annotations

import json
import os
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from manifest_agent.paths import xdg_paths

API_BASE = "https://api.todoist.com/api/v1"
TOKEN_ENV = "TODOIST_API_TOKEN"
_KINDS = {"projects", "sections", "labels", "tasks", "comments", "filters"}
_SYNC_KINDS = {"filters"}  # only reachable through the /sync endpoint
_MAX_RETRIES = 3


class TodoistError(RuntimeError):
    """A Todoist call failed; the message never contains the token."""


class TodoistClient(Protocol):
    def list_objects(
        self, kind: str, params: Mapping[str, str] | None = None
    ) -> list[dict[str, Any]]: ...

    def create_object(
        self, kind: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]: ...

    def get_task(self, task_id: str) -> dict[str, Any] | None: ...

    def update_task(self, task_id: str, payload: Mapping[str, Any]) -> None: ...

    def move_task(self, task_id: str, section_id: str) -> None: ...

    def set_task_completed(self, task_id: str, completed: bool) -> None: ...

    def current_user(self) -> dict[str, Any]: ...


def token_path(env: Mapping[str, str] | None = None) -> Path:
    return xdg_paths(env).config / "todoist.token"


def credential_path(env: Mapping[str, str] | None = None) -> Path:
    """Where ``manifest board onboard`` keeps a 1Password reference."""
    return xdg_paths(env).config / "todoist-credential.yml"


def resolve_token(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    value = source.get(TOKEN_ENV, "").strip()
    if value.startswith("op://"):
        raise TodoistError(
            f"${TOKEN_ENV} holds a 1Password reference, not a token; run the "
            "command through: manifest board op-run -- <command>"
        )
    if value:
        return value
    path = token_path(env)
    if not path.is_file():
        if credential_path(env).is_file():
            raise TodoistError(
                "this host keeps its Todoist token in 1Password; run: "
                "manifest board op-run -- <command> (e.g. sync)"
            )
        raise TodoistError(
            f"no Todoist token: set ${TOKEN_ENV} or create {path} (mode 600)"
        )
    if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise TodoistError(f"{path} is readable by others; run: chmod 600 {path}")
    value = path.read_text("utf-8").strip()
    if not value:
        raise TodoistError(f"{path} is empty")
    return value


class HttpTodoistClient:
    """Todoist API v1 over HTTPS with bearer auth and cursor pagination."""

    def __init__(self, token: str, base_url: str = API_BASE, timeout: float = 20.0):
        self._token = token
        self._base = base_url.rstrip("/")
        self._timeout = timeout

    def list_objects(
        self, kind: str, params: Mapping[str, str] | None = None
    ) -> list[dict[str, Any]]:
        _check_kind(kind)
        if kind in _SYNC_KINDS:
            reply = self._sync({"sync_token": "*", "resource_types": [kind]})
            return [row for row in reply.get(kind, []) if not row.get("is_deleted")]
        query = dict(params or {})
        results: list[dict[str, Any]] = []
        while True:
            page = self._request("GET", f"/{kind}", query=query)
            results.extend(page.get("results", []))
            cursor = page.get("next_cursor")
            if not cursor:
                return results
            query["cursor"] = cursor

    def create_object(self, kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        _check_kind(kind)
        if kind in _SYNC_KINDS:
            return self._sync_add(kind, payload)
        return self._request("POST", f"/{kind}", body=payload)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        try:
            return self._request("GET", f"/tasks/{_quote(task_id)}")
        except _NotFound:
            return None

    def update_task(self, task_id: str, payload: Mapping[str, Any]) -> None:
        self._request("POST", f"/tasks/{_quote(task_id)}", body=payload)

    def move_task(self, task_id: str, section_id: str) -> None:
        self._request(
            "POST", f"/tasks/{_quote(task_id)}/move", body={"section_id": section_id}
        )

    def set_task_completed(self, task_id: str, completed: bool) -> None:
        verb = "close" if completed else "reopen"
        self._request("POST", f"/tasks/{_quote(task_id)}/{verb}")

    def current_user(self) -> dict[str, Any]:
        """The account that owns the token (id, name); never the token."""
        user = self._sync({"sync_token": "*", "resource_types": ["user"]}).get("user")
        if not isinstance(user, dict) or "id" not in user:
            raise TodoistError("POST /sync: no user in reply")
        return {"id": str(user["id"]), "full_name": user.get("full_name", "")}

    def _sync_add(self, kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        command_id, temp_id = str(uuid.uuid4()), str(uuid.uuid4())
        command = {
            "type": f"{kind[:-1]}_add",
            "uuid": command_id,
            "temp_id": temp_id,
            "args": dict(payload),
        }
        reply = self._sync({"commands": [command]})
        status = reply.get("sync_status", {}).get(command_id)
        if status != "ok":
            detail = status.get("error", status) if isinstance(status, dict) else status
            raise TodoistError(f"sync {command['type']}: {detail}")
        new_id = reply.get("temp_id_mapping", {}).get(temp_id, temp_id)
        return {"id": str(new_id), **payload}

    def _sync(self, fields: Mapping[str, Any]) -> dict[str, Any]:
        form = {
            key: value if isinstance(value, str) else json.dumps(value)
            for key, value in fields.items()
        }
        data = urllib.parse.urlencode(form).encode("utf-8")
        request = urllib.request.Request(self._base + "/sync", data=data, method="POST")
        request.add_header("Authorization", f"Bearer {self._token}")
        request.add_header("Content-Type", "application/x-www-form-urlencoded")
        return self._send(request, "POST /sync")

    def _request(
        self,
        method: str,
        path: str,
        query: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = self._base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self._token}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        return self._send(request, f"{method} {path}")

    def _send(self, request: urllib.request.Request, label: str) -> dict[str, Any]:
        for attempt in range(_MAX_RETRIES + 1):
            try:
                with urllib.request.urlopen(request, timeout=self._timeout) as reply:
                    raw = reply.read()
                return json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    raise _NotFound(label) from None
                if error.code == 429 and attempt < _MAX_RETRIES:
                    time.sleep(_retry_after(error))
                    continue
                raise TodoistError(f"{label}: HTTP {error.code}") from None
            except (urllib.error.URLError, TimeoutError) as error:
                raise TodoistError(f"{label}: {type(error).__name__}") from None
        raise TodoistError(f"{label}: rate limited")


class _NotFound(TodoistError):
    pass


def _retry_after(error: urllib.error.HTTPError) -> float:
    try:
        return min(float(error.headers.get("Retry-After", "2")), 30.0)
    except ValueError:
        return 2.0


def _check_kind(kind: str) -> None:
    if kind not in _KINDS:
        raise ValueError(f"unsupported Todoist object kind {kind!r}")


def _quote(value: str) -> str:
    return urllib.parse.quote(str(value), safe="")
