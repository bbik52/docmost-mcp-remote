from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastmcp.exceptions import ToolError

from docmost_mcp_remote.tools import manage
from tests.fakes import Recorder, docmost_routes, error, ok
from tests.harness import RunningServer

pytestmark = pytest.mark.usefixtures("migrated_database")


def mock_trash(*, version: str = "0.98.1", forbidden: bool = False) -> Recorder:
    space: dict[str, Any] = {
        "id": "s1",
        "name": "Team",
        "slug": "team",
        "deletedAt": "2026-12-01T00:00:00Z",
    }
    routes = docmost_routes(version=version)

    def restore(_: httpx.Request) -> httpx.Response:
        space["deletedAt"] = None
        return ok(space)

    routes.update(
        {
            "/api/spaces/trash": error(403, "Forbidden")
            if forbidden
            else lambda _: ok({"items": [space]}),
            "/api/spaces/restore": restore,
            "/api/spaces/info": lambda _: ok(space),
        }
    )
    return Recorder(routes)


def test_restore_and_scope() -> None:
    mock = mock_trash()
    with RunningServer(mock.client(), allowed_spaces="team") as server:
        admin = server.token(scopes=("admin",))
        assert server.call(admin, "list_trashed_spaces")["spaces"][0]["deleted_at"]
        assert server.call(admin, "restore_space", {"space_id": "s1"})["restored"]
        assert "list_trashed_spaces" not in server.tools(server.token())
        with pytest.raises(ToolError):
            server.call(server.token(), "restore_space", {"space_id": "s1"})


@pytest.mark.parametrize("mode", ["excluded", "forbidden", "declined", "old", "unknown"])
def test_trash_rejects_without_restoring(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    mock = mock_trash(
        version="0.98.0" if mode == "old" else "" if mode == "unknown" else "0.98.1",
        forbidden=mode == "forbidden",
    )
    if mode == "declined":

        async def decline(_: object) -> str:
            raise ToolError("The person declined")

        monkeypatch.setattr(manage, "confirm", decline)
    with RunningServer(
        mock.client(), allowed_spaces="other" if mode == "excluded" else ""
    ) as server:
        admin = server.token(scopes=("admin",))
        if mode == "excluded":
            assert server.call(admin, "list_trashed_spaces")["spaces"] == []
        with pytest.raises(ToolError):
            server.call(admin, "restore_space", {"space_id": "s1"})
    assert not any(r.url.path == "/api/spaces/restore" for r in mock.requests)
