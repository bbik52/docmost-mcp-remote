"""Write tools end to end against real Docmost, as a regular member."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import pytest
from fastmcp.exceptions import ToolError

from docmost_mcp_remote.docmost.version import Version
from tests.harness import RunningServer
from tests.integration.conftest import DOCMOST_URL, MEMBER, OWNER, reported_version

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def server(migrated_database: str, tokens: dict[str, str]) -> Iterator[RunningServer]:
    # One server and one sign-in for the whole module: Docmost allows about ten
    # sign-ins per minute.
    # This module exercises many writes; rate-limit behavior has its own tests.
    with RunningServer(
        docmost_url=DOCMOST_URL, docmost_allow_insecure_http=True, tool_calls_per_minute=1000
    ) as running:
        yield running


@pytest.fixture(scope="module")
def token(server: RunningServer) -> str:
    return server.token(scopes=("write", "delete"), email=MEMBER[0], password=MEMBER[1])


def test_write_tools(server: RunningServer, token: str) -> None:
    unique = uuid.uuid4().hex[:10]
    spaces = server.call(token, "list_spaces")["spaces"]
    general = next(space["id"] for space in spaces if space["slug"] == "general")

    parent = server.call(
        token, "create_page", {"space_id": general, "title": f"Parent {unique}", "content": "One"}
    )
    page = server.call(
        token,
        "create_page",
        {
            "space_id": general,
            "title": f"Notes {unique}",
            "content": f"First line {unique}",
            "parent_page_id": parent["id"],
        },
    )

    appended = server.call(token, "update_page", {"page": page["id"], "content": "Second line"})
    assert appended["changed"] is True
    body = server.call(token, "get_page", {"page": page["id"]})["content"]
    assert body.index(f"First line {unique}") < body.index("Second line")

    replaced = server.call(
        token, "update_page", {"page": page["id"], "content": "Only", "operation": "replace"}
    )
    assert "First line" not in server.call(token, "get_page", {"page": page["id"]})["content"]
    server.call(token, "restore_snapshot", {"snapshot_id": replaced["snapshot_id"]})
    restored = server.call(token, "get_page", {"page": page["id"]})["content"]
    assert "Second line" in restored
    snapshots = server.call(token, "list_snapshots", {"page": page["id"]})["snapshots"]
    assert [item["reason"] for item in snapshots] == [
        "restore_snapshot",
        "update_page:replace",
        "update_page:append",
    ]

    renamed = server.call(token, "rename_page", {"page": page["id"], "title": f"Renamed {unique}"})
    assert renamed["title"] == f"Renamed {unique}"

    # Positions are computed by this server and validated by Docmost.
    sibling = server.call(
        token,
        "create_page",
        {"space_id": general, "title": f"Sibling {unique}", "parent_page_id": parent["id"]},
    )
    server.call(
        token, "move_page", {"page": sibling["id"], "parent_page_id": parent["id"], "first": True}
    )
    children = server.call(
        token, "list_pages", {"space_id": general, "parent_page_id": parent["id"]}
    )
    assert children["pages"][0]["id"] == sibling["id"]
    server.call(
        token,
        "move_page",
        {"page": sibling["id"], "parent_page_id": parent["id"], "after_page_id": page["id"]},
    )
    children = server.call(
        token, "list_pages", {"space_id": general, "parent_page_id": parent["id"]}
    )
    assert [item["id"] for item in children["pages"]] == [page["id"], sibling["id"]]
    moved = server.call(token, "move_page", {"page": sibling["id"]})
    assert moved["parent_page_id"] is None

    comment = server.call(token, "add_comment", {"page": page["id"], "text": f"Hi {unique}"})
    reply = server.call(
        token,
        "add_comment",
        {"page": page["id"], "text": "Reply", "reply_to_comment_id": comment["id"]},
    )
    assert reply["parent_comment_id"] == comment["id"]
    mentioned = server.call(
        token, "add_comment", {"page": page["id"], "text": "Have a look", "mention": ["Owner"]}
    )
    assert [person["name"] for person in mentioned["mentioned"]] == ["Owner"]
    comments = server.call(token, "list_comments", {"page_id": page["id"]})["comments"]
    assert f"Hi {unique}" in comments[0]["text"]
    texts = [item["text"] for item in comments]
    assert any("@Owner Have a look" in text for text in texts)

    server.call(token, "trash_page", {"page": sibling["id"]})
    # Docmost still serves a trashed page by id; get_page says so.
    assert server.call(token, "get_page", {"page": sibling["id"]})["in_trash"] is True
    trash = server.call(token, "list_trash", {"space_id": general})["pages"]
    assert sibling["id"] in {item["id"] for item in trash}
    server.call(token, "restore_page", {"page": sibling["id"]})
    assert server.call(token, "get_page", {"page": sibling["id"]})["in_trash"] is False


def test_copy_and_move_between_spaces(server: RunningServer, token: str) -> None:
    unique = uuid.uuid4().hex[:10]
    spaces = {space["slug"]: space["id"] for space in server.call(token, "list_spaces")["spaces"]}
    general, other = spaces["general"], spaces["other"]
    assert server.call(token, "get_space", {"space_id": other})["your_role"] == "writer"

    page = server.call(
        token,
        "create_page",
        {"space_id": general, "title": f"Copy me {unique}", "content": f"Body {unique}"},
    )
    server.call(
        token,
        "create_page",
        {"space_id": general, "title": f"Child {unique}", "parent_page_id": page["id"]},
    )
    copy = server.call(token, "duplicate_page", {"page": page["id"]})
    assert copy["title"] == f"Copy of Copy me {unique}"
    assert copy["copied_child_pages"] == 1
    assert f"Body {unique}" in server.call(token, "get_page", {"page": copy["id"]})["content"]

    elsewhere = server.call(token, "duplicate_page", {"page": page["id"], "target_space_id": other})
    assert elsewhere["space_id"] == other
    assert elsewhere["title"] == f"Copy me {unique}"

    moved = server.call(token, "move_page_to_space", {"page": copy["id"], "space_id": other})
    assert moved["space_id"] == other
    assert server.call(token, "get_page", {"page": copy["id"]})["space"]["id"] == other

    comment = server.call(token, "add_comment", {"page": page["id"], "text": "Draft"})
    edited = server.call(
        token, "update_comment", {"comment_id": comment["id"], "text": f"Final {unique}"}
    )
    assert "Draft" in edited["previous_text"]
    comments = server.call(token, "list_comments", {"page_id": page["id"]})["comments"]
    assert f"Final {unique}" in comments[0]["text"]


def test_section_edit(server: RunningServer, token: str) -> None:
    unique = uuid.uuid4().hex[:10]
    general = next(
        space["id"]
        for space in server.call(token, "list_spaces")["spaces"]
        if space["slug"] == "general"
    )
    body = (
        f"Intro {unique} with **bold** and [a link](https://example.com).\n\n"
        "## Table\n\n| Name | Value |\n| --- | --- |\n| a | 1 |\n\n"
        "## Steps\n\n- [ ] first\n- [x] second\n\n```python\nprint('# not a heading')\n```\n\n"
        "## End\n\nBye."
    )
    page = server.call(
        token, "create_page", {"space_id": general, "title": f"Sections {unique}", "content": body}
    )
    outline = server.call(token, "get_page_outline", {"page": page["id"]})["sections"]
    assert [item["level"] for item in outline] == [0, 2, 2, 2]
    steps = server.call(token, "get_section", {"page": page["id"], "index": 2})
    preview = server.call(
        token,
        "replace_section",
        {
            "page": page["id"],
            "index": 2,
            "section_hash": steps["section_hash"],
            "content": f"Done {unique}.",
            "dry_run": True,
        },
    )
    assert f"+Done {unique}." in preview["diff"]
    written = server.call(
        token,
        "replace_section",
        {
            "page": page["id"],
            "index": 2,
            "section_hash": steps["section_hash"],
            "content": f"Done {unique}.",
        },
    )
    assert written["changed"] is True
    # Since Docmost 0.97 its Markdown round trip keeps the rest of this page as
    # it was; older versions export the table header as an empty row, which
    # the server reports.
    version = reported_version(server, token)
    if version is not None:
        assert ("warning" in written) is (version < Version(0, 97, 0))
    content = server.call(token, "get_page", {"page": page["id"]})["content"]
    assert f"Done {unique}." in content
    assert "second" not in content
    assert "| Name" in content
    assert "Bye." in content


def test_cross_space_permissions_and_trashed_children(server: RunningServer, token: str) -> None:
    if os.environ.get("DOCMOST_VERSION") not in {"0.98.0", "0.98.1", "latest"}:
        pytest.skip("Regression coverage for Docmost 0.98 move/copy changes")
    owner = server.token(scopes=("admin", "write", "delete"), email=OWNER[0], password=OWNER[1])
    unique = uuid.uuid4().hex[:8]
    general = next(
        s["id"] for s in server.call(token, "list_spaces")["spaces"] if s["slug"] == "general"
    )
    targets = {}
    for role in ("private", "reader", "writer"):
        space = server.call(
            owner, "create_space", {"name": f"Move {role}", "slug": f"m{role}{unique}"}
        )
        targets[role] = space["id"]
        if role != "private":
            server.call(
                owner,
                "add_space_members",
                {"space_id": space["id"], "role": role, "users": [MEMBER[0]]},
            )
    parent = server.call(token, "create_page", {"space_id": general, "title": f"Tree {unique}"})[
        "id"
    ]
    children = {}
    for state in ("active", "trashed"):
        children[state] = server.call(
            token,
            "create_page",
            {"space_id": general, "title": f"{state} {unique}", "parent_page_id": parent},
        )["id"]
    server.call(token, "trash_page", {"page": children["trashed"]})
    private_page = server.call(
        owner, "create_page", {"space_id": targets["private"], "title": "Private source"}
    )["id"]
    for tool, target_arg in (
        ("duplicate_page", "target_space_id"),
        ("move_page_to_space", "space_id"),
    ):
        for role in ("private", "reader"):
            with pytest.raises(ToolError, match=r"(?i)(forbidden|not found|permission|access)"):
                server.call(token, tool, {"page": parent, target_arg: targets[role]})
            assert server.call(token, "get_page", {"page": parent})["space"]["id"] == general
        with pytest.raises(ToolError, match=r"(?i)(forbidden|not found|permission|access)"):
            server.call(token, tool, {"page": private_page, target_arg: general})
    copied = server.call(
        token, "duplicate_page", {"page": parent, "target_space_id": targets["writer"]}
    )
    assert copied["space_id"] == targets["writer"]
    assert copied["copied_child_pages"] == 1
    copied_children = server.call(
        token, "list_pages", {"space_id": targets["writer"], "parent_page_id": copied["id"]}
    )["pages"]
    assert [c["title"] for c in copied_children] == [f"active {unique}"]
    server.call(token, "move_page_to_space", {"page": parent, "space_id": targets["writer"]})
    for child in children.values():
        found = server.call(token, "get_page", {"page": child})
        assert found["space"]["id"] == targets["writer"]
        assert found["parent_page_id"] == parent
    assert server.call(token, "get_page", {"page": children["trashed"]})["in_trash"] is True
