"""Spaces, their members and the workspace's people.

Listing is read scope. Creating and changing spaces and giving people a role
in a space need the ``admin`` scope, which a member grants a client only on
purpose; Docmost still checks the member's own rights. Permanent deletion is not offered.
"""

from __future__ import annotations

import asyncio
import re
from typing import Annotated, Any

import mcp_types as mt
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import require_scopes
from pydantic import Field

from docmost_mcp_remote.config import Settings
from docmost_mcp_remote.docmost import DocmostBackend
from docmost_mcp_remote.docmost.models import Group, Locale, Space, SpaceRole, WorkspaceMember
from docmost_mcp_remote.docmost.version import Version
from docmost_mcp_remote.members import MemberService
from docmost_mcp_remote.tools.common import as_member, require_known_version
from docmost_mcp_remote.tools.confirm import confirm, named
from docmost_mcp_remote.tools.membership import (
    keep_space_admin,
    remove_batch,
    resolve_groups,
    space_members,
)
from docmost_mcp_remote.tools.read import Cursor, Limit, page_ref
from docmost_mcp_remote.tools.spaces import SpacePolicy

_READ_ONLY = {"readOnlyHint": True, "openWorldHint": False}
_ADMIN = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

SpaceId = Annotated[str, Field(description="Space id from list_spaces.")]
Role = Annotated[SpaceRole, Field(description="admin, writer or reader.")]
SpaceName = Annotated[str, Field(min_length=2, max_length=100, description="Space name.")]
Slug = Annotated[
    str,
    Field(
        min_length=2,
        max_length=100,
        pattern=r"^[A-Za-z0-9]+$",
        description="Short name used in URLs: letters and digits only.",
    ),
]
Description = Annotated[str | None, Field(max_length=500, description="Short description.")]
NewName = Annotated[
    str | None, Field(min_length=2, max_length=100, description="New name; left out keeps it.")
]
NewSlug = Annotated[
    str | None,
    Field(
        min_length=2,
        max_length=100,
        pattern=r"^[A-Za-z0-9]+$",
        description="New short name for URLs, letters and digits; left out keeps it.",
    ),
]


def _space(space: Space, docmost_base: str) -> dict[str, Any]:
    return {
        "id": space.id,
        "name": space.name,
        "slug": space.slug,
        "description": space.description or None,
        "member_count": space.member_count,
        "home_page_id": space.home_page_id,
        "url": f"{docmost_base}/s/{space.slug}" if space.slug else None,
    }


def _person(member: WorkspaceMember) -> dict[str, Any]:
    return {
        "id": member.id,
        "name": member.name,
        "email": member.email,
        "role": member.role,
        "deactivated": member.deactivated_at is not None,
        "last_login_at": member.last_login_at.isoformat() if member.last_login_at else None,
    }


def _group(group: Group) -> dict[str, Any]:
    return {
        "id": group.id,
        "name": group.name,
        "description": group.description or None,
        "member_count": group.member_count,
        "is_default": group.is_default,
    }


async def _user_ids(backend: DocmostBackend, refs: list[str]) -> list[str]:
    ids: list[str] = []
    for ref in refs:
        if "@" not in ref:
            ids.append(ref)
            continue
        found = await backend.workspace_members(query=ref, limit=100)
        match = next(
            (item for item in found.items if (item.email or "").lower() == ref.lower()), None
        )
        if match is None:
            raise ToolError(f"No workspace member has the email {ref!r}.")
        ids.append(match.id)
    return ids


async def _group_ids(backend: DocmostBackend, refs: list[str]) -> list[str]:
    ids: list[str] = []
    for ref in refs:
        if _UUID.match(ref):
            ids.append(ref)
            continue
        found = await backend.groups(query=ref, limit=100)
        match = next((item for item in found.items if item.name.lower() == ref.lower()), None)
        if match is None:
            raise ToolError(f"No group is named {ref!r}.")
        ids.append(match.id)
    return ids


def register(
    mcp: FastMCP, settings: Settings, members: MemberService, *, membership_lock: asyncio.Lock
) -> None:
    policy = SpacePolicy(settings.allowed_spaces)
    docmost_base = str(settings.docmost_url).rstrip("/")

    def ensure_slug_allowed(slug: str) -> None:
        # A space this server could not use afterwards is refused up front.
        if policy.restricted and slug not in settings.allowed_spaces:
            raise ToolError(
                f"This server only works with the spaces in ALLOWED_SPACES, and {slug!r} is not "
                "one of them; ask the server admin to add it first."
            )

    @mcp.tool(
        name="list_space_members",
        description="List the users and groups that have a role in a space.",
        annotations=_READ_ONLY,
        auth=require_scopes("read"),
    )
    async def list_space_members(
        space_id: SpaceId, cursor: Cursor = None, limit: Limit = 50
    ) -> dict[str, Any]:
        async def action(backend: DocmostBackend) -> dict[str, Any]:
            await policy.check(backend, space_id)
            result = await backend.space_members(space_id, cursor=cursor, limit=limit)
            return {
                "space_id": space_id,
                "members": [
                    {
                        "id": item.id,
                        "type": item.type,
                        "name": item.name,
                        "email": item.email,
                        "role": item.role,
                        "member_count": item.member_count,
                    }
                    for item in result.items
                ],
                "next_cursor": result.next_cursor if result.has_next_page else None,
            }

        return await as_member(members, action)

    @mcp.tool(
        name="list_workspace_members",
        description=(
            "List the people in the Docmost workspace with their workspace role, optionally "
            "filtered by a part of their name or email."
        ),
        annotations=_READ_ONLY,
        auth=require_scopes("read"),
    )
    async def list_workspace_members(
        query: Annotated[
            str | None, Field(max_length=100, description="Part of a name or email to filter by.")
        ] = None,
        cursor: Cursor = None,
        limit: Limit = 50,
    ) -> dict[str, Any]:
        async def action(backend: DocmostBackend) -> dict[str, Any]:
            result = await backend.workspace_members(query=query, cursor=cursor, limit=limit)
            return {
                "members": [_person(item) for item in result.items],
                "next_cursor": result.next_cursor if result.has_next_page else None,
            }

        return await as_member(members, action)

    @mcp.tool(
        name="list_groups",
        description="List the workspace's groups, optionally filtered by a part of their name.",
        annotations=_READ_ONLY,
        auth=require_scopes("read"),
    )
    async def list_groups(
        query: Annotated[
            str | None, Field(max_length=100, description="Part of a name or email to filter by.")
        ] = None,
        cursor: Cursor = None,
        limit: Limit = 50,
    ) -> dict[str, Any]:
        async def action(backend: DocmostBackend) -> dict[str, Any]:
            result = await backend.groups(query=query, cursor=cursor, limit=limit)
            return {
                "groups": [_group(item) for item in result.items],
                "next_cursor": result.next_cursor if result.has_next_page else None,
            }

        return await as_member(members, action)

    @mcp.tool(
        name="create_space",
        description=(
            "Create a space; you become its admin. Needs a Docmost workspace admin or owner."
        ),
        annotations=_ADMIN,
        auth=require_scopes("admin"),
    )
    async def create_space(
        name: SpaceName, slug: Slug, description: Description = None
    ) -> dict[str, Any]:
        ensure_slug_allowed(slug)

        async def action(backend: DocmostBackend) -> dict[str, Any]:
            space = await backend.create_space(name, slug, description=description)
            return _space(space, docmost_base)

        return await as_member(members, action)

    @mcp.tool(
        name="update_space",
        description=(
            "Change a space's name, slug or description. Changing the slug changes the "
            "space's URLs. Needs admin rights in the space."
        ),
        annotations=_ADMIN,
        auth=require_scopes("admin"),
    )
    async def update_space(
        space_id: SpaceId,
        name: NewName = None,
        slug: NewSlug = None,
        description: Description = None,
    ) -> dict[str, Any]:
        if name is None and slug is None and description is None:
            raise ToolError("Give at least one of name, slug and description.")

        async def action(backend: DocmostBackend) -> dict[str, Any]:
            await policy.check(backend, space_id)
            if slug is not None and space_id not in settings.allowed_spaces:
                ensure_slug_allowed(slug)
            space = await backend.update_space(
                space_id, name=name, slug=slug, description=description
            )
            return _space(space, docmost_base)

        return await as_member(members, action)

    async def change_archive(
        space_id: str, archived: bool
    ) -> dict[str, Any] | mt.InputRequiredResult:
        async def action(backend: DocmostBackend) -> dict[str, Any] | mt.InputRequiredResult:
            await require_known_version(backend, Version(0, 98, 0))
            await policy.check(backend, space_id)
            space = await backend.get_space(space_id)
            if (space.archived_at is not None) == archived:
                return {"id": space.id, "archived": archived, "changed": False}
            verb = "Archive" if archived else "Unarchive"
            asked = await confirm(f"{verb} the Docmost space {named(space.name)}?")
            if isinstance(asked, mt.InputRequiredResult):
                return asked
            await backend.set_space_archived(space.id, archived)
            updated = await backend.get_space(space.id)
            if (updated.archived_at is not None) != archived:
                raise ToolError("Docmost did not confirm the requested archive status.")
            return {"id": space.id, "archived": archived, "changed": True}

        return await as_member(members, action)

    @mcp.tool(
        name="archive_space",
        description=(
            "Archive a space to hide it from active lists and global search. Reversible; "
            "needs Docmost 0.98+ and space admin rights."
        ),
        annotations={**_ADMIN, "destructiveHint": True},
        auth=require_scopes("admin"),
    )
    async def archive_space(space_id: SpaceId) -> dict[str, Any] | mt.InputRequiredResult:
        return await change_archive(space_id, True)

    @mcp.tool(
        name="unarchive_space",
        description=(
            "Restore an archived space to active lists and search. "
            "Needs Docmost 0.98+ and space admin rights."
        ),
        annotations=_ADMIN,
        auth=require_scopes("admin"),
    )
    async def unarchive_space(space_id: SpaceId) -> dict[str, Any] | mt.InputRequiredResult:
        return await change_archive(space_id, False)

    @mcp.tool(
        name="set_space_homepage",
        description=(
            "Choose the page shown when opening a space, or pass page=null for the "
            "space overview. The page must be in that space. "
            "Needs Docmost 0.98+ and space admin rights."
        ),
        annotations=_ADMIN,
        auth=require_scopes("admin"),
    )
    async def set_space_homepage(
        space_id: SpaceId,
        page: Annotated[
            str | None, Field(description="Page id, slug id or URL; null resets to the overview.")
        ],
    ) -> dict[str, Any]:
        async def action(backend: DocmostBackend) -> dict[str, Any]:
            await require_known_version(backend, Version(0, 98, 0))
            await policy.check(backend, space_id)
            space = await backend.get_space(space_id)
            page_id = None
            if page is not None:
                target = await backend.get_page(page_ref(page))
                if target.space_id != space.id or target.deleted_at is not None:
                    raise ToolError("The home page must be a non-trashed page of this space.")
                page_id = target.id
            changed = space.home_page_id != page_id
            if changed:
                await backend.set_space_homepage(space.id, page_id)
                space = await backend.get_space(space.id)
                if space.home_page_id != page_id:
                    raise ToolError("Docmost did not confirm the requested home page.")
            return {**_space(space, docmost_base), "changed": changed}

        return await as_member(members, action)

    @mcp.tool(
        name="get_workspace_language",
        description=("Read the default workspace language only. Needs Docmost 0.98+."),
        annotations=_READ_ONLY,
        auth=require_scopes("admin"),
    )
    async def get_workspace_language() -> dict[str, Any]:
        async def action(backend: DocmostBackend) -> dict[str, Any]:
            await require_known_version(backend, Version(0, 98, 0))
            return {"default_locale": await backend.workspace_default_locale()}

        return await as_member(members, action)

    @mcp.tool(
        name="set_workspace_language",
        description=(
            "Change the default workspace language for new members; existing members "
            "keep their language. Needs Docmost 0.98+ and workspace admin or owner rights."
        ),
        annotations=_ADMIN,
        auth=require_scopes("admin"),
    )
    async def set_workspace_language(
        locale: Annotated[Locale, Field(description="The default language for new members.")],
    ) -> dict[str, Any] | mt.InputRequiredResult:
        async def action(backend: DocmostBackend) -> dict[str, Any] | mt.InputRequiredResult:
            await require_known_version(backend, Version(0, 98, 0))
            previous = await backend.workspace_default_locale()
            if previous == locale:
                return {"default_locale": previous, "changed": False}
            asked = await confirm(f"Set the Docmost workspace default language to {locale}?")
            if isinstance(asked, mt.InputRequiredResult):
                return asked
            await backend.set_workspace_default_locale(locale)
            saved = await backend.workspace_default_locale()
            if saved != locale:
                raise ToolError("Docmost did not confirm the requested workspace language.")
            return {"default_locale": saved, "previous_locale": previous, "changed": True}

        return await as_member(members, action)

    @mcp.tool(
        name="add_space_members",
        description=(
            "Give users and groups a role in a space. Users are given by email or id, groups "
            "by name or id. People who already have a role keep it; use "
            "change_space_member_role for them. Needs admin rights in the space."
        ),
        annotations=_ADMIN,
        auth=require_scopes("admin"),
    )
    async def add_space_members(
        space_id: SpaceId,
        role: Role,
        users: Annotated[
            list[str] | None, Field(max_length=25, description="Users: emails or user ids.")
        ] = None,
        groups: Annotated[
            list[str] | None, Field(max_length=25, description="Groups: names or group ids.")
        ] = None,
    ) -> dict[str, Any] | mt.InputRequiredResult:
        users = users or []
        groups = groups or []
        if not users and not groups:
            raise ToolError("Give at least one user or group.")

        async def action(backend: DocmostBackend) -> dict[str, Any] | mt.InputRequiredResult:
            await policy.check(backend, space_id)
            user_ids = await _user_ids(backend, users)
            group_ids = await _group_ids(backend, groups)

            async def question() -> str:
                space = await backend.get_space(space_id)
                return (
                    f"Give {', '.join([*users, *groups])} the role {role} in the space "
                    f"{named(space.name)}?"
                )

            asked = await confirm(question)
            if isinstance(asked, mt.InputRequiredResult):
                return asked
            await backend.add_space_members(space_id, role, user_ids=user_ids, group_ids=group_ids)
            return {
                "space_id": space_id,
                "role": role,
                "user_ids": user_ids,
                "group_ids": group_ids,
            }

        return await as_member(members, action)

    @mcp.tool(
        name="remove_space_members",
        description=(
            "Remove direct user or group memberships from one space, keeping accounts, groups "
            "and page content. This does not revoke access inherited through other groups. "
            "To remove a user from a group everywhere, use remove_group_members. "
            "Needs admin scope and Docmost admin rights in the space; honors ALLOWED_SPACES. "
            "Checks for a remaining active space administrator. "
            "Asks for confirmation when supported. "
            "Removals are sequential, not atomic: check complete and each outcome; "
            "reread list_space_members after an unconfirmed result."
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
        auth=require_scopes("admin"),
    )
    async def remove_space_members(
        space_id: SpaceId,
        users: Annotated[
            list[str] | None,
            Field(max_length=25, description="User emails or ids; direct memberships only."),
        ] = None,
        groups: Annotated[
            list[str] | None,
            Field(
                max_length=25,
                description="Group names or ids; removes the group's role in this space.",
            ),
        ] = None,
    ) -> dict[str, Any] | mt.InputRequiredResult:
        if not users and not groups:
            raise ToolError("Give at least one user or group.")

        async def action(backend: DocmostBackend) -> dict[str, Any] | mt.InputRequiredResult:
            await policy.check(backend, space_id)
            user_ids = list(dict.fromkeys(await _user_ids(backend, users or [])))
            group_ids = await resolve_groups(backend, groups) if groups else []
            targets = [("user", uid) for uid in user_ids] + [("group", gid) for gid in group_ids]

            async def check() -> set[tuple[str, str]]:
                listed = await space_members(backend, space_id)
                existing: set[tuple[str, str]] = {(member.type, member.id) for member in listed}
                if any(target in existing for target in targets):
                    await keep_space_admin(backend, listed, set(targets))
                return existing

            async def remove(kind: str, identifier: str) -> None:
                await backend.remove_space_member(
                    space_id,
                    user_id=identifier if kind == "user" else None,
                    group_id=identifier if kind == "group" else None,
                )

            async def absent(kind: str, identifier: str) -> bool:
                return all(
                    (member.type, member.id) != (kind, identifier)
                    for member in await space_members(backend, space_id)
                )

            existing = await check()
            if not any(target in existing for target in targets):
                return {
                    "space_id": space_id,
                    **await remove_batch(targets, existing, remove, absent),
                }
            space = await backend.get_space(space_id)
            who = ", ".join([*(users or []), *(groups or [])])
            asked = await confirm(
                f"Remove {who} from the space {named(space.name)}? "
                "Only direct memberships are removed; access through other groups may remain."
            )
            if isinstance(asked, mt.InputRequiredResult):
                return asked
            async with membership_lock:
                existing = await check()
                return {
                    "space_id": space_id,
                    **await remove_batch(targets, existing, remove, absent),
                }

        return await as_member(members, action)

    @mcp.tool(
        name="change_space_member_role",
        description=(
            "Change the role of one user (email or id) or one group (name or id) in a space. "
            "Docmost keeps at least one admin per space. Needs admin rights in the space."
        ),
        annotations=_ADMIN,
        auth=require_scopes("admin"),
    )
    async def change_space_member_role(
        space_id: SpaceId,
        role: Role,
        user: Annotated[
            str | None, Field(description="The user's email or id; give user or group.")
        ] = None,
        group: Annotated[
            str | None, Field(description="The group's name or id; give user or group.")
        ] = None,
    ) -> dict[str, Any] | mt.InputRequiredResult:
        if (user is None) == (group is None):
            raise ToolError("Give either user or group.")

        async def action(backend: DocmostBackend) -> dict[str, Any] | mt.InputRequiredResult:
            await policy.check(backend, space_id)
            user_id = (await _user_ids(backend, [user]))[0] if user else None
            group_id = (await _group_ids(backend, [group]))[0] if group else None

            async def question() -> str:
                space = await backend.get_space(space_id)
                where = named(space.name)
                return f"Change the role of {user or group} in the space {where} to {role}?"

            asked = await confirm(question)
            if isinstance(asked, mt.InputRequiredResult):
                return asked
            await backend.change_space_member_role(
                space_id, role, user_id=user_id, group_id=group_id
            )
            return {"space_id": space_id, "role": role, "user_id": user_id, "group_id": group_id}

        return await as_member(members, action)

    @mcp.tool(
        name="list_trashed_spaces",
        description=(
            "List deleted spaces still recoverable from the workspace trash. "
            "Needs Docmost 0.98.1+ and workspace admin or owner rights."
        ),
        annotations=_READ_ONLY,
        auth=require_scopes("admin"),
    )
    async def list_trashed_spaces(cursor: Cursor = None, limit: Limit = 50) -> dict[str, Any]:
        async def action(backend: DocmostBackend) -> dict[str, Any]:
            await require_known_version(backend, Version(0, 98, 1))
            found = await backend.list_trashed_spaces(cursor=cursor, limit=limit)
            return {
                "spaces": [
                    {
                        **_space(s, docmost_base),
                        "deleted_at": s.deleted_at.isoformat() if s.deleted_at else None,
                    }
                    for s in found.items
                    if policy.allows_space(s)
                ],
                "next_cursor": found.next_cursor if found.has_next_page else None,
            }

        return await as_member(members, action)

    @mcp.tool(
        name="restore_space",
        description=(
            "Restore a deleted space from the workspace trash. Needs Docmost 0.98.1+ "
            "and workspace admin or owner rights. Ask the person before restoring access."
        ),
        annotations=_ADMIN,
        auth=require_scopes("admin"),
    )
    async def restore_space(space_id: SpaceId) -> dict[str, Any] | mt.InputRequiredResult:
        async def action(backend: DocmostBackend) -> dict[str, Any] | mt.InputRequiredResult:
            await require_known_version(backend, Version(0, 98, 1))
            cursor = None
            target = None
            for _ in range(20):
                batch = await backend.list_trashed_spaces(cursor=cursor, limit=100)
                target = next(
                    (s for s in batch.items if s.id == space_id and policy.allows_space(s)), None
                )
                if target or not batch.has_next_page or not batch.next_cursor:
                    break
                cursor = batch.next_cursor
            if target is None:
                raise ToolError("Docmost: Deleted space not found in the accessible trash.")
            asked = await confirm(f"Restore the deleted space {named(target.name)} and its access?")
            if isinstance(asked, mt.InputRequiredResult):
                return asked
            await backend.restore_space(target.id)
            restored = await backend.get_space(target.id)
            if restored.deleted_at is not None:
                raise ToolError("Docmost did not confirm the space was restored.")
            return {**_space(restored, docmost_base), "restored": True}

        return await as_member(members, action)
