"""Membership removal and inherited access on every supported Docmost image."""

from __future__ import annotations

import uuid

import pytest
from fastmcp.exceptions import ToolError

from tests.harness import RunningServer
from tests.integration.conftest import DOCMOST_URL, MEMBER, OWNER

pytestmark = pytest.mark.integration


@pytest.mark.usefixtures("tokens")
def test_membership_removal_lifecycle(migrated_database: str) -> None:
    with RunningServer(docmost_url=DOCMOST_URL, docmost_allow_insecure_http=True) as server:
        owner = server.token(scopes=("admin",), email=OWNER[0], password=OWNER[1])
        member = server.token(scopes=("admin",), email=MEMBER[0], password=MEMBER[1])
        group = server.call(
            owner,
            "create_group",
            {"name": f"Members{uuid.uuid4().hex[:8]}", "users": [OWNER[0], MEMBER[0]]},
        )
        space = server.call(
            owner,
            "create_space",
            {"name": "Membership removal", "slug": f"members{uuid.uuid4().hex[:8]}"},
        )
        server.call(
            owner,
            "add_space_members",
            {
                "space_id": space["id"],
                "role": "writer",
                "users": [MEMBER[0]],
                "groups": [group["id"]],
            },
        )
        group_args = {"group": group["id"], "users": [MEMBER[0]]}
        space_args = {"space_id": space["id"], "users": [MEMBER[0]]}

        with pytest.raises(ToolError, match="workspace admin or owner"):
            server.call(member, "remove_group_members", group_args)
        denied = server.call(member, "remove_space_members", space_args)
        assert denied["complete"] is False
        assert denied["outcomes"][0]["status"] == "unconfirmed"

        result = server.call(owner, "remove_space_members", space_args)
        assert result["complete"] is True
        assert result["outcomes"][0]["status"] == "removed"
        # A group still grants access: removing direct membership is not a full revocation.
        assert server.call(member, "get_space", {"space_id": space["id"]})["id"] == space["id"]
        assert (
            server.call(owner, "remove_space_members", space_args)["outcomes"][0]["status"]
            == "already_absent"
        )

        assert server.call(owner, "remove_group_members", group_args)["complete"] is True
        # Verify membership, not metadata visibility: spaces/info can remain readable.
        remaining = server.call(owner, "list_group_members", {"group": group["id"]})["members"]
        assert all(person["email"] != MEMBER[0] for person in remaining)
        assert server.call(member, "whoami")["email"] == MEMBER[0]
        assert (
            server.call(owner, "remove_group_members", group_args)["outcomes"][0]["status"]
            == "already_absent"
        )

        with pytest.raises(ToolError, match="active member"):
            server.call(owner, "remove_group_members", {"group": group["id"], "users": [OWNER[0]]})
        with pytest.raises(ToolError, match="active administrator"):
            server.call(
                owner, "remove_space_members", {"space_id": space["id"], "users": [OWNER[0]]}
            )
        assert (
            server.call(
                owner, "remove_space_members", {"space_id": space["id"], "groups": [group["id"]]}
            )["complete"]
            is True
        )
        assert len(server.call(owner, "list_group_members", {"group": group["id"]})["members"]) == 1
        assert server.call(owner, "get_space", {"space_id": space["id"]})["id"] == space["id"]

        default = next(g for g in server.call(owner, "list_groups")["groups"] if g["is_default"])
        with pytest.raises(ToolError, match="default group"):
            server.call(
                owner, "remove_group_members", {"group": default["id"], "users": [MEMBER[0]]}
            )
