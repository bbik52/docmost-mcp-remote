"""Bounded membership reads and explicit outcomes for non-atomic removals."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastmcp.exceptions import ToolError

from docmost_mcp_remote.docmost import DocmostBackend, DocmostError
from docmost_mcp_remote.docmost.models import Group, Paginated, SpaceMember, WorkspaceMember


async def all_items[T](fetch: Callable[[str | None], Awaitable[Paginated[T]]]) -> list[T]:
    items: list[T] = []
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(100):
        page = await fetch(cursor)
        items.extend(page.items)
        if not page.has_next_page:
            return items
        if not page.next_cursor or page.next_cursor in seen:
            break
        cursor = page.next_cursor
        seen.add(cursor)
    raise ToolError("Membership could not be checked completely. Recheck before retrying.")


async def group_info(backend: DocmostBackend, group_id: str) -> Group:
    groups = await all_items(lambda cursor: backend.groups(cursor=cursor, limit=100))
    found = next((group for group in groups if group.id == group_id), None)
    if found is None:
        raise ToolError("Docmost: Group not found")
    return found


async def resolve_groups(backend: DocmostBackend, refs: list[str]) -> list[str]:
    groups = await all_items(lambda cursor: backend.groups(cursor=cursor, limit=100))
    identifiers: list[str] = []
    for ref in refs:
        exact = [group for group in groups if group.id == ref]
        matches = exact or [group for group in groups if group.name.lower() == ref.lower()]
        if len(matches) != 1:
            raise ToolError("Group is missing or ambiguous; use an exact id from list_groups.")
        identifiers.append(matches[0].id)
    return list(dict.fromkeys(identifiers))


async def group_users(backend: DocmostBackend, group_id: str) -> list[WorkspaceMember]:
    return await all_items(lambda cursor: backend.group_members(group_id, cursor=cursor, limit=100))


async def space_members(backend: DocmostBackend, space_id: str) -> list[SpaceMember]:
    return await all_items(lambda cursor: backend.space_members(space_id, cursor=cursor, limit=100))


async def active_users(backend: DocmostBackend) -> set[str]:
    people = await all_items(lambda cursor: backend.workspace_members(cursor=cursor, limit=100))
    return {p.id for p in people if p.deactivated_at is None and p.deleted_at is None}


async def keep_space_admin(
    backend: DocmostBackend, members: list[SpaceMember], removing: set[tuple[str, str]]
) -> None:
    active = await active_users(backend)
    for member in members:
        if member.role != "admin" or (member.type, member.id) in removing:
            continue
        if member.type == "user" and member.id in active:
            return
        if member.type == "group" and any(
            user.id in active for user in await group_users(backend, member.id)
        ):
            return
    raise ToolError("Keep at least one active administrator in the space. Nothing was changed.")


async def remove_batch(
    targets: list[tuple[str, str]],
    existing: set[tuple[str, str]],
    remove: Callable[[str, str], Awaitable[None]],
    absent: Callable[[str, str], Awaitable[bool]],
) -> dict[str, Any]:
    """Stop at the first uncertain result; never imply that a batch rolled back."""
    outcomes: list[dict[str, str]] = []
    stopped = False
    for kind, identifier in targets:
        outcome = {"type": kind, "id": identifier}
        if stopped:
            outcome["status"] = "not_attempted"
        elif (kind, identifier) not in existing:
            outcome["status"] = "already_absent"
        else:
            try:
                await remove(kind, identifier)
                if not await absent(kind, identifier):
                    raise ToolError("Docmost did not confirm removal. Recheck membership.")
                outcome["status"] = "removed"
            except (DocmostError, ToolError) as exc:
                outcome.update(status="unconfirmed", error=str(exc))
                stopped = True
        outcomes.append(outcome)
    return {"complete": not stopped, "outcomes": outcomes}
