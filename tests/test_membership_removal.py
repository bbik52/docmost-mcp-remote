from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.fakes import Recorder, error, ok
from tests.harness import RunningServer
from tests.test_manage_tools import GROUP_ID, _routes


@pytest.fixture
def state() -> dict[str, Any]:
    return {
        "users": ["u1", "u2", "u3"],
        "group": ["u1", "u2"],
        "space": [
            {"id": "u1", "type": "user", "role": "admin"},
            {"id": "u2", "type": "user", "role": "writer"},
            {"id": GROUP_ID, "type": "group", "role": "writer"},
        ],
        "default": False,
        "role": "owner",
    }


@pytest.fixture
def mock(state: dict[str, Any]) -> Recorder:
    routes = _routes()

    def person(uid: str) -> dict[str, Any]:
        return {"id": uid, "name": uid, "email": f"{uid}@example.com"}

    def listed(items: list[dict[str, Any]]) -> httpx.Response:
        return ok({"items": items, "meta": {"hasNextPage": False}})

    def remove(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        kind = "user" if "userId" in body else "group"
        uid = body.get("userId", body.get("groupId"))
        if uid == state.get("fail"):
            return error(503, "Unavailable")
        if not state.get("ignore_remove"):
            if request.url.path == "/api/groups/members/remove":
                state["group"] = [item for item in state["group"] if item != uid]
            else:
                state["space"] = [
                    item for item in state["space"] if (item["type"], item["id"]) != (kind, uid)
                ]
        return ok()

    routes.update(
        {
            "/api/users/me": lambda r: ok(
                {
                    "user": {
                        "id": "u1",
                        "email": "anna@example.com",
                        "workspaceId": "w1",
                        "role": state["role"],
                    }
                }
            ),
            "/api/workspace/members": lambda r: listed([person(uid) for uid in state["users"]]),
            "/api/groups": lambda r: listed(
                [{"id": GROUP_ID, "name": "Editors", "isDefault": state["default"]}]
            ),
            "/api/groups/members": lambda r: listed([person(uid) for uid in state["group"]]),
            "/api/spaces/members": lambda r: listed(state["space"]),
            "/api/spaces/info": ok({"id": "s1", "name": "General", "slug": "general"}),
            "/api/groups/members/remove": remove,
            "/api/spaces/members/remove": remove,
        }
    )
    return Recorder(routes)


@pytest.fixture
def server(engine: AsyncEngine, mock: Recorder) -> Iterator[RunningServer]:
    with RunningServer(mock.client()) as running:
        yield running


def mutations(mock: Recorder) -> list[httpx.Request]:
    return [request for request in mock.requests if request.url.path.endswith("/members/remove")]


def test_admin_scope_and_annotations(server: RunningServer) -> None:
    names = {"remove_group_members", "remove_space_members"}
    assert not names & set(server.tools(server.token(scopes=("read", "write", "delete"))))
    assert names <= set(server.tools(server.token(scopes=("admin",))))


async def test_removal_annotations(tmp_path: Path) -> None:
    transport = StdioTransport(
        command=sys.executable,
        args=["-m", "docmost_mcp_remote", "--tool-catalog"],
        cwd=str(tmp_path),
        env={"PATH": os.environ.get("PATH", "")},
    )
    async with Client(transport) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    for name in ["remove_group_members", "remove_space_members"]:
        annotation = tools[name].annotations
        assert annotation is not None
        assert annotation.destructive_hint is True
        assert annotation.read_only_hint is False


def test_group_removal_is_verified_deduplicated_and_idempotent(
    server: RunningServer, mock: Recorder
) -> None:
    token = server.token(scopes=("admin",))
    args = {"group": "Editors", "users": ["u2", "u2"]}
    result = server.call(token, "remove_group_members", args)
    assert result == {
        "group_id": GROUP_ID,
        "complete": True,
        "outcomes": [{"type": "user", "id": "u2", "status": "removed"}],
    }
    asked: list[str] = []
    again = server.call_asked(token, "remove_group_members", args, answer=False, asked=asked)
    assert again["outcomes"][0]["status"] == "already_absent"
    assert asked == []
    assert len(mutations(mock)) == 1
    assert json.loads(mutations(mock)[0].content) == {"groupId": GROUP_ID, "userId": "u2"}
    assert mutations(mock)[0].headers["authorization"] == "Bearer docmost-token"


@pytest.mark.parametrize("condition", ["default", "last", "inactive", "permission"])
def test_group_safety_precedes_mutation(
    server: RunningServer, mock: Recorder, state: dict[str, Any], condition: str
) -> None:
    token = server.token(scopes=("admin",))
    if condition == "default":
        state["default"] = True
    if condition == "last":
        state["group"] = ["u2"]
    if condition == "inactive":
        state["users"] = ["u2"]
    if condition == "permission":
        state["role"] = "member"
    with pytest.raises(ToolError):
        server.call(token, "remove_group_members", {"group": GROUP_ID, "users": ["u2"]})
    assert mutations(mock) == []


def test_space_removes_direct_memberships_only(
    server: RunningServer, mock: Recorder, state: dict[str, Any]
) -> None:
    token = server.token(scopes=("admin",))
    result = server.call(
        token, "remove_space_members", {"space_id": "s1", "users": ["u2"], "groups": [GROUP_ID]}
    )
    assert result["complete"] is True
    assert [entry["status"] for entry in result["outcomes"]] == ["removed", "removed"]
    assert state["group"] == ["u1", "u2"]
    assert state["space"] == [{"id": "u1", "type": "user", "role": "admin"}]
    assert [json.loads(r.content) for r in mutations(mock)] == [
        {"spaceId": "s1", "userId": "u2"},
        {"spaceId": "s1", "groupId": GROUP_ID},
    ]


@pytest.mark.parametrize("remaining", ["none", "empty_group", "inactive_user"])
def test_last_active_space_admin_cannot_be_removed(
    server: RunningServer, mock: Recorder, state: dict[str, Any], remaining: str
) -> None:
    token = server.token(scopes=("admin",))
    if remaining == "empty_group":
        state["space"][-1]["role"] = "admin"
        state["group"] = []
    if remaining == "inactive_user":
        state["space"][1]["role"] = "admin"
        state["users"] = ["u1"]
    with pytest.raises(ToolError, match="active administrator"):
        server.call(token, "remove_space_members", {"space_id": "s1", "users": ["u1"]})
    assert mutations(mock) == []


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("remove_group_members", {"group": GROUP_ID, "users": ["u2"]}),
        ("remove_space_members", {"space_id": "s1", "users": ["u2"]}),
    ],
)
def test_confirmation_decline_and_accept(
    server: RunningServer, mock: Recorder, tool: str, args: dict[str, Any], mode: str
) -> None:
    token = server.token(scopes=("admin",))
    asked: list[str] = []
    with pytest.raises(ToolError, match="declined"):
        server.call_asked(token, tool, args, answer=False, asked=asked, mode=mode)
    assert mutations(mock) == []
    assert server.call_asked(token, tool, args, answer=True, asked=asked, mode=mode)["complete"]
    assert len(mutations(mock)) == 1


def test_space_restriction_and_global_group_change(engine: AsyncEngine, mock: Recorder) -> None:
    with RunningServer(mock.client(), allowed_spaces="general") as server:
        token = server.token(scopes=("admin",))
        with pytest.raises(ToolError, match="Space not found"):
            server.call(token, "remove_space_members", {"space_id": "s2", "users": ["u2"]})
        with pytest.raises(ToolError, match="ALLOWED_SPACES"):
            server.call(token, "remove_group_members", {"group": GROUP_ID, "users": ["u2"]})
        assert mutations(mock) == []
        assert server.call(token, "remove_space_members", {"space_id": "s1", "users": ["u2"]})[
            "complete"
        ]


async def test_partial_failure_is_not_reported_as_rollback(
    server: RunningServer, mock: Recorder, state: dict[str, Any], engine: AsyncEngine
) -> None:
    state.update(group=["u1", "u2", "u3"], fail="u3")
    token = server.token(scopes=("admin",))
    result = await asyncio.to_thread(
        server.call,
        token,
        "remove_group_members",
        {"group": GROUP_ID, "users": ["u2", "u3", "u4"]},
    )
    assert result["complete"] is False
    assert [entry["status"] for entry in result["outcomes"]] == [
        "removed",
        "unconfirmed",
        "not_attempted",
    ]
    assert state["group"] == ["u1", "u3"]
    assert len(mutations(mock)) == 2
    async with engine.connect() as connection:
        assert (
            await connection.scalar(
                text(
                    "SELECT outcome FROM audit_log WHERE tool = 'remove_group_members' "
                    "ORDER BY id DESC LIMIT 1"
                )
            )
            == "error"
        )


def test_success_without_readback_is_not_confirmed(
    server: RunningServer, state: dict[str, Any]
) -> None:
    state["ignore_remove"] = True
    result = server.call(
        server.token(scopes=("admin",)), "remove_space_members", {"space_id": "s1", "users": ["u2"]}
    )
    assert result["complete"] is False
    assert result["outcomes"][0]["status"] == "unconfirmed"


def test_unknown_or_ambiguous_group_is_rejected(server: RunningServer, mock: Recorder) -> None:
    token = server.token(scopes=("admin",))
    mock.routes["/api/groups"] = ok(
        {
            "items": [
                {"id": GROUP_ID, "name": "Editors", "isDefault": False},
                {"id": "other", "name": "Editors", "isDefault": False},
            ],
            "meta": {"hasNextPage": False},
        }
    )
    with pytest.raises(ToolError, match="ambiguous"):
        server.call(token, "remove_group_members", {"group": "Editors", "users": ["u2"]})
    assert mutations(mock) == []


async def test_paginated_membership_and_broken_cursor() -> None:
    from docmost_mcp_remote.docmost.models import Paginated
    from docmost_mcp_remote.tools.membership import all_items

    cursors: list[str | None] = []

    async def fetch(cursor: str | None) -> Paginated[str]:
        cursors.append(cursor)
        if cursor is None:
            return Paginated(items=["first"], has_next_page=True, next_cursor="next")
        return Paginated(items=["second"])

    assert await all_items(fetch) == ["first", "second"]
    assert cursors == [None, "next"]

    async def broken(cursor: str | None) -> Paginated[str]:
        return Paginated(items=["first"], has_next_page=True, next_cursor="repeat")

    with pytest.raises(ToolError, match="checked completely"):
        await all_items(broken)


@pytest.mark.parametrize("kind", ["user", "group"])
async def test_ce_removal_payloads(kind: str) -> None:
    mock = Recorder({"/api/spaces/members/remove": ok(), "/api/groups/members/remove": ok()})
    session = mock.client().session("member-token")
    await session.remove_space_member("s1", **{f"{kind}_id": "target"})
    assert mock.body() == {"spaceId": "s1", f"{kind}Id": "target"}
    await session.remove_group_member("g1", "u1")
    assert mock.body() == {"groupId": "g1", "userId": "u1"}
    with pytest.raises(ValueError, match="exactly one"):
        await session.remove_space_member("s1", user_id="u1", group_id="g1")


def test_remaining_group_can_keep_space_admin(server: RunningServer, state: dict[str, Any]) -> None:
    state["space"][-1]["role"] = "admin"
    token = server.token(scopes=("admin",))
    assert server.call(token, "remove_space_members", {"space_id": "s1", "users": ["u1"]})[
        "complete"
    ]
    with pytest.raises(ToolError, match="active administrator"):
        server.call(token, "remove_space_members", {"space_id": "s1", "groups": [GROUP_ID]})


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_membership_is_rechecked_after_confirmation(
    server: RunningServer, mock: Recorder, state: dict[str, Any], mode: str
) -> None:
    from fastmcp.client.auth import BearerAuth

    token = server.token(scopes=("admin",))

    async def accept_after_change(message: str, *args: Any) -> dict[str, bool]:
        state["group"] = ["u2"]
        return {"confirm": True}

    async with Client(
        f"{server.url}/mcp",
        auth=BearerAuth(token),
        elicitation_handler=accept_after_change,
        mode=mode,
    ) as client:
        with pytest.raises(ToolError, match="active member"):
            await client.call_tool("remove_group_members", {"group": GROUP_ID, "users": ["u2"]})
    assert mutations(mock) == []
