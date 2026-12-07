from __future__ import annotations

import uuid

import pytest
from fastmcp.exceptions import ToolError

from docmost_mcp_remote.docmost import CeDocmostClient
from docmost_mcp_remote.docmost.version import Version
from tests.harness import RunningServer
from tests.integration.conftest import DOCMOST_URL, MEMBER, OWNER

pytestmark = pytest.mark.integration


async def test_space_trash_permissions_and_restore(
    migrated_database: str, tokens: dict[str, str], client: CeDocmostClient
) -> None:
    import asyncio

    # Keep a synchronous MCP test in a worker; use the async CE client for fixture setup.
    space = await client.session(tokens[OWNER[0]]).create_space(
        "Recoverable", f"recover{uuid.uuid4().hex[:8]}"
    )
    version = (await client.session(tokens[OWNER[0]]).version()).version
    if version is None or version < Version(0, 98, 1):
        pytest.skip("Space trash needs Docmost 0.98.1+")
    await client.call("spaces/delete", {"spaceId": space.id}, tokens[OWNER[0]])

    def verify() -> None:
        with RunningServer(
            docmost_url=DOCMOST_URL, docmost_allow_insecure_http=True, allowed_spaces=space.slug
        ) as server:
            admin = server.token(scopes=("admin",), email=OWNER[0], password=OWNER[1])
            trashed = server.call(admin, "list_trashed_spaces")["spaces"]
            assert [s["id"] for s in trashed] == [space.id]
            member = server.token(scopes=("admin",), email=MEMBER[0], password=MEMBER[1])
            with pytest.raises(ToolError):
                server.call(member, "restore_space", {"space_id": space.id})
            assert server.call(admin, "restore_space", {"space_id": space.id})["restored"]
            assert server.call(admin, "get_space", {"space_id": space.id})["id"] == space.id

    await asyncio.to_thread(verify)
