"""Docmost Community Edition backend over the internal HTTP API.

Every endpoint is ``POST /api/<path>`` with a JSON body. Successful answers
are wrapped as ``{"data": ..., "success": true}``. The member's session token
is sent as a bearer token.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy
from typing import Any
from urllib.parse import quote, unquote

import httpx

from docmost_mcp_remote.docmost.downloads import Download
from docmost_mcp_remote.docmost.errors import (
    DocmostAuthError,
    DocmostBadRequestError,
    DocmostError,
    DocmostForbiddenError,
    DocmostNotFoundError,
    DocmostResponseTooLargeError,
    DocmostUnavailableError,
)
from docmost_mcp_remote.docmost.links import mark_internal_links
from docmost_mcp_remote.docmost.models import (
    Attachment,
    BacklinkDirection,
    BodyOperation,
    Comment,
    CopiedPage,
    CurrentUser,
    ExportFormat,
    Group,
    HistoryEntry,
    HistoryVersion,
    Invitation,
    InviteRole,
    Label,
    LinkedPage,
    Locale,
    Page,
    PageSummary,
    Paginated,
    ProfilePage,
    SearchHit,
    Space,
    SpaceMember,
    SpaceRole,
    SpaceStatus,
    Suggestions,
    UserProfile,
    WorkspaceMember,
    WorkspaceRole,
)
from docmost_mcp_remote.docmost.prosemirror import doc_to_markdown, text_to_doc, with_mentions
from docmost_mcp_remote.docmost.version import VersionCheck, check_version

logger = logging.getLogger(__name__)

#: Docmost rejects larger page sizes.
MAX_PAGE_SIZE = 100
_DEFAULT_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
_DEFAULT_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
#: Docmost builds an export before it sends the first byte.
_DOWNLOAD_TIMEOUT = httpx.Timeout(300.0, connect=5.0)
_FILE_NAME = re.compile(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', re.IGNORECASE)


def _file_name(disposition: str | None) -> str | None:
    match = _FILE_NAME.search(disposition or "")
    return unquote(match.group(1)) if match else None


class _RejectAllCookies(DefaultCookiePolicy):
    """Cookie policy that never stores a cookie and never sends one."""

    def set_ok(self, cookie: Cookie, request: Any) -> bool:
        return False

    def return_ok(self, cookie: Cookie, request: Any) -> bool:
        return False


async def _drop_cookie_header(request: httpx.Request) -> None:
    """Make sure no request to Docmost carries a Cookie header.

    Docmost reads the ``authToken`` cookie before the bearer token, so a
    cookie on the shared client would make every member act as whoever
    signed in last.
    """
    request.headers.pop("cookie", None)


def _limit(value: int) -> int:
    return max(1, min(value, MAX_PAGE_SIZE))


def _error_message(payload: Any) -> str:
    """Pick Docmost's own short message out of an error body."""
    if isinstance(payload, dict):
        message = payload.get("message")
        if isinstance(message, list):
            return "; ".join(str(part) for part in message)
        if isinstance(message, str):
            return message
    return "no details"


class CeDocmostClient:
    """Server-wide client: owns the connection pool and creates member sessions."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: httpx.Timeout = _DEFAULT_TIMEOUT,
        max_response_bytes: int = _DEFAULT_MAX_RESPONSE_BYTES,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._max_response_bytes = max_response_bytes
        self.web_url = base_url.rstrip("/")
        # The client is shared by all members. It must never keep cookies:
        # Docmost's sign-in sets an ``authToken`` cookie and Docmost prefers
        # that cookie over the bearer token, so a stored cookie would run
        # every later request as the member who signed in. The sign-in reads
        # the token from its own response's Set-Cookie instead.
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/api",
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
            cookies=CookieJar(policy=_RejectAllCookies()),
            event_hooks={"request": [_drop_cookie_header]},
            headers={"accept": "application/json", "user-agent": "docmost-mcp-remote"},
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def check_reachable(self) -> None:
        """Check that Docmost answers its public health endpoint."""
        try:
            response = await self._http.get("/health")
        except httpx.HTTPError as exc:
            raise DocmostUnavailableError(
                f"Docmost is not reachable: {type(exc).__name__}"
            ) from None
        if response.status_code != 200:
            raise DocmostUnavailableError(
                f"Docmost health check answered HTTP {response.status_code}"
            )

    async def login(self, email: str, password: str) -> str:
        reply = await self._send("auth/login", {"email": email, "password": password}, None)
        token = reply.cookies.get("authToken")
        if not token:
            raise DocmostError("Docmost accepted the sign-in but returned no session token")
        return token

    def session(self, token: str) -> CeDocmostSession:
        return CeDocmostSession(self, token)

    async def call(
        self,
        path: str,
        body: dict[str, Any],
        token: str,
        *,
        files: dict[str, tuple[str, bytes, str]] | None = None,
    ) -> Any:
        """POST to ``/api/<path>`` and return the ``data`` member of the answer.

        With ``files`` the body is sent as a multipart form instead of JSON.
        """
        payload = (await self._send(path, body, token, files=files)).json()
        if isinstance(payload, dict) and "data" in payload:
            return payload["data"]
        return payload

    async def open(
        self, method: str, path: str, token: str, body: dict[str, Any] | None = None
    ) -> Download:
        """Start reading a file from Docmost without holding it in memory."""
        headers = {"authorization": f"Bearer {token}", "accept": "*/*"}
        request = self._http.build_request(
            method, path, json=body, headers=headers, timeout=_DOWNLOAD_TIMEOUT
        )
        try:
            response = await self._http.send(request, stream=True)
        except httpx.TimeoutException:
            raise DocmostUnavailableError(f"Docmost timed out on {path}") from None
        except httpx.HTTPError as exc:
            raise DocmostUnavailableError(
                f"Docmost is not reachable: {type(exc).__name__}"
            ) from None
        if response.status_code >= 400:
            try:
                content = await self._read_limited(response, path)
            finally:
                await response.aclose()
            _Reply(response.status_code, "", {}, content).raise_for_status(path)
        declared = response.headers.get("content-length")
        return Download(
            content_type=response.headers.get("content-type", "application/octet-stream"),
            file_name=_file_name(response.headers.get("content-disposition")),
            size=int(declared) if declared and declared.isdigit() else None,
            chunks=response.aiter_bytes(),
            close=response.aclose,
        )

    async def _send(
        self,
        path: str,
        body: dict[str, Any],
        token: str | None,
        *,
        files: dict[str, tuple[str, bytes, str]] | None = None,
    ) -> _Reply:
        headers = {"authorization": f"Bearer {token}"} if token else {}
        if files is None:
            request = self._http.build_request("POST", path, json=body, headers=headers)
        else:
            request = self._http.build_request(
                "POST", path, data=body, files=files, headers=headers
            )
        try:
            response = await self._http.send(request, stream=True)
        except httpx.TimeoutException:
            raise DocmostUnavailableError(f"Docmost timed out on {path}") from None
        except httpx.HTTPError as exc:
            raise DocmostUnavailableError(
                f"Docmost is not reachable: {type(exc).__name__}"
            ) from None
        try:
            content = await self._read_limited(response, path)
        finally:
            await response.aclose()
        reply = _Reply(
            status=response.status_code,
            content_type=response.headers.get("content-type", ""),
            cookies=dict(response.cookies),
            content=content,
        )
        reply.raise_for_status(path)
        return reply

    async def _read_limited(self, response: httpx.Response, path: str) -> bytes:
        declared = response.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > self._max_response_bytes:
            raise DocmostResponseTooLargeError(f"Docmost response to {path} is too large")
        chunks: list[bytes] = []
        size = 0
        try:
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > self._max_response_bytes:
                    raise DocmostResponseTooLargeError(f"Docmost response to {path} is too large")
                chunks.append(chunk)
        except httpx.HTTPError as exc:
            raise DocmostUnavailableError(
                f"Docmost connection failed while reading {path}: {type(exc).__name__}"
            ) from None
        return b"".join(chunks)


@dataclass(frozen=True, slots=True)
class _Reply:
    status: int
    content_type: str
    cookies: dict[str, str]
    content: bytes

    def json(self) -> Any:
        if "application/json" not in self.content_type:
            raise DocmostUnavailableError("Docmost answered with a non-JSON response")
        try:
            return json.loads(self.content)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise DocmostUnavailableError("Docmost answered with invalid JSON") from None

    def raise_for_status(self, path: str) -> None:
        if self.status < 400:
            return
        try:
            message = _error_message(json.loads(self.content))
        except (json.JSONDecodeError, UnicodeDecodeError):
            message = "no details"
        if self.status == 401:
            raise DocmostAuthError(message)
        if self.status == 403:
            raise DocmostForbiddenError(message)
        if self.status == 404:
            raise DocmostNotFoundError(message)
        if self.status in (400, 422):
            raise DocmostBadRequestError(message)
        if self.status == 429:
            raise DocmostUnavailableError("Docmost is rate limiting requests, try again later")
        raise DocmostUnavailableError(f"Docmost answered HTTP {self.status} on {path}")


def _paginated[T](data: Any, items: list[T]) -> Paginated[T]:
    meta = data.get("meta") or {} if isinstance(data, dict) else {}
    return Paginated[T](
        items=items,
        next_cursor=meta.get("nextCursor"),
        has_next_page=bool(meta.get("hasNextPage")),
    )


def _items(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, dict):
        data = data.get("items", [])
    return [item for item in data or [] if isinstance(item, dict)]


class CeDocmostSession:
    """One member's session; implements ``DocmostBackend``."""

    def __init__(self, client: CeDocmostClient, token: str) -> None:
        self._client = client
        self._token = token

    def __repr__(self) -> str:
        return "CeDocmostSession(<token hidden>)"

    async def _call(self, path: str, body: dict[str, Any]) -> Any:
        return await self._client.call(path, body, self._token)

    async def current_user(self) -> CurrentUser:
        data = await self._call("users/me", {})
        return CurrentUser.model_validate(data["user"])

    async def version(self) -> VersionCheck:
        data = await self._call("version", {})
        reported = data.get("currentVersion") if isinstance(data, dict) else None
        return check_version(str(reported or ""))

    async def user_profile(self, user_id: str) -> UserProfile:
        return UserProfile.model_validate(await self._call("users/info", {"userId": user_id}))

    async def user_recent_pages(
        self,
        user_id: str,
        *,
        cursor: str | None = None,
        limit: int = 10,
    ) -> Paginated[ProfilePage]:
        data = await self._call(
            "users/recent-pages", {"userId": user_id, "cursor": cursor, "limit": _limit(limit)}
        )
        return _paginated(data, [ProfilePage.model_validate(item) for item in _items(data)])

    async def user_spaces(
        self,
        user_id: str,
        *,
        cursor: str | None = None,
        limit: int = 10,
    ) -> Paginated[Space]:
        data = await self._call(
            "users/spaces", {"userId": user_id, "cursor": cursor, "limit": _limit(limit)}
        )
        return _paginated(data, [Space.from_api(item) for item in _items(data)])

    async def update_own_profile(
        self,
        *,
        name: str | None = None,
        locale: Locale | None = None,
        timezone: str | None = None,
    ) -> None:
        body = {
            key: value
            for key, value in (("name", name), ("locale", locale), ("timezone", timezone))
            if value is not None
        }
        await self._call("users/update", body)

    async def workspace_default_locale(self) -> str:
        data = await self._call("users/me", {})
        workspace = data.get("workspace")
        if not isinstance(workspace, dict):
            raise DocmostError("Docmost did not return workspace settings")
        settings = workspace.get("settings") or {}
        return str(settings.get("defaultLocale") or "en-US")

    async def set_workspace_default_locale(self, locale: Locale) -> None:
        await self._call("workspace/update", {"defaultLocale": locale})

    async def list_spaces(
        self, *, cursor: str | None = None, limit: int = 50, status: SpaceStatus | None = None
    ) -> Paginated[Space]:
        body: dict[str, Any] = {"limit": _limit(limit), "cursor": cursor}
        if status is not None:
            body["status"] = status
        data = await self._call("spaces", body)
        return _paginated(data, [Space.from_api(item) for item in _items(data)])

    async def get_space(self, space_id: str) -> Space:
        data = await self._call("spaces/info", {"spaceId": space_id})
        return Space.from_api(data)

    async def list_trashed_spaces(
        self, *, cursor: str | None = None, limit: int = 50
    ) -> Paginated[Space]:
        data = await self._call("spaces/trash", {"cursor": cursor, "limit": _limit(limit)})
        return _paginated(data, [Space.from_api(item) for item in _items(data)])

    async def restore_space(self, space_id: str) -> None:
        await self._call("spaces/restore", {"spaceId": space_id})

    async def set_space_archived(self, space_id: str, archived: bool) -> None:
        path = "spaces/archive" if archived else "spaces/unarchive"
        await self._call(path, {"spaceId": space_id})

    async def set_space_homepage(self, space_id: str, page_id: str | None) -> None:
        await self._call("spaces/update", {"spaceId": space_id, "homePageId": page_id})

    async def create_space(self, name: str, slug: str, *, description: str | None = None) -> Space:
        body: dict[str, Any] = {"name": name, "slug": slug}
        if description is not None:
            body["description"] = description
        data = await self._call("spaces/create", body)
        return Space.from_api(data)

    async def update_space(
        self,
        space_id: str,
        *,
        name: str | None = None,
        slug: str | None = None,
        description: str | None = None,
    ) -> Space:
        body: dict[str, Any] = {"spaceId": space_id}
        for key, value in (("name", name), ("slug", slug), ("description", description)):
            if value is not None:
                body[key] = value
        data = await self._call("spaces/update", body)
        return Space.from_api(data)

    async def space_members(
        self, space_id: str, *, cursor: str | None = None, limit: int = 50
    ) -> Paginated[SpaceMember]:
        data = await self._call(
            "spaces/members", {"spaceId": space_id, "limit": _limit(limit), "cursor": cursor}
        )
        return _paginated(data, [SpaceMember.model_validate(item) for item in _items(data)])

    async def add_space_members(
        self, space_id: str, role: SpaceRole, *, user_ids: list[str], group_ids: list[str]
    ) -> None:
        await self._call(
            "spaces/members/add",
            {"spaceId": space_id, "role": role, "userIds": user_ids, "groupIds": group_ids},
        )

    async def change_space_member_role(
        self,
        space_id: str,
        role: SpaceRole,
        *,
        user_id: str | None = None,
        group_id: str | None = None,
    ) -> None:
        body: dict[str, Any] = {"spaceId": space_id, "role": role}
        if user_id:
            body["userId"] = user_id
        if group_id:
            body["groupId"] = group_id
        await self._call("spaces/members/change-role", body)

    async def remove_space_member(
        self, space_id: str, *, user_id: str | None = None, group_id: str | None = None
    ) -> None:
        if (user_id is None) == (group_id is None):
            raise ValueError("Give exactly one user or group.")
        body = {"spaceId": space_id}
        if user_id is not None:
            body["userId"] = user_id
        if group_id is not None:
            body["groupId"] = group_id
        await self._call("spaces/members/remove", body)

    async def workspace_members(
        self, *, query: str | None = None, cursor: str | None = None, limit: int = 50
    ) -> Paginated[WorkspaceMember]:
        # Docmost 0.98 lists active members only unless asked for "all"; older releases
        # list active and deactivated members and ignore the unknown field. Either way the
        # caller gets both, so deactivated people can be found and activated again.
        body: dict[str, Any] = {"limit": _limit(limit), "cursor": cursor, "status": "all"}
        if query:
            body["query"] = query
        data = await self._call("workspace/members", body)
        members = [WorkspaceMember.model_validate(item) for item in _items(data)]
        # "all" in 0.98 also returns removed people; no release listed them before.
        return _paginated(data, [member for member in members if member.deleted_at is None])

    async def suggest(
        self,
        query: str,
        *,
        pages: bool = True,
        users: bool = False,
        groups: bool = False,
        space_id: str | None = None,
        limit: int = 10,
    ) -> Suggestions:
        body: dict[str, Any] = {
            "query": query,
            "includePages": pages,
            "includeUsers": users,
            "includeGroups": groups,
            "limit": _limit(limit),
        }
        if space_id:
            body["spaceId"] = space_id
        data = await self._call("search/suggest", body)
        return Suggestions.model_validate(data or {})

    async def groups(
        self, *, query: str | None = None, cursor: str | None = None, limit: int = 50
    ) -> Paginated[Group]:
        body: dict[str, Any] = {"limit": _limit(limit), "cursor": cursor}
        if query:
            body["query"] = query
        data = await self._call("groups", body)
        return _paginated(data, [Group.model_validate(item) for item in _items(data)])

    async def group_members(
        self, group_id: str, *, cursor: str | None = None, limit: int = 50
    ) -> Paginated[WorkspaceMember]:
        data = await self._call(
            "groups/members", {"groupId": group_id, "limit": _limit(limit), "cursor": cursor}
        )
        return _paginated(data, [WorkspaceMember.model_validate(item) for item in _items(data)])

    async def create_group(
        self, name: str, *, description: str | None = None, user_ids: list[str] | None = None
    ) -> Group:
        body: dict[str, Any] = {"name": name}
        if description is not None:
            body["description"] = description
        if user_ids:
            body["userIds"] = user_ids
        return Group.model_validate(await self._call("groups/create", body))

    async def update_group(
        self, group_id: str, *, name: str | None = None, description: str | None = None
    ) -> Group:
        body: dict[str, Any] = {"groupId": group_id}
        if name is not None:
            body["name"] = name
        if description is not None:
            body["description"] = description
        return Group.model_validate(await self._call("groups/update", body))

    async def add_group_members(self, group_id: str, user_ids: list[str]) -> None:
        await self._call("groups/members/add", {"groupId": group_id, "userIds": user_ids})

    async def remove_group_member(self, group_id: str, user_id: str) -> None:
        await self._call("groups/members/remove", {"groupId": group_id, "userId": user_id})

    async def invitations(
        self, *, query: str | None = None, cursor: str | None = None, limit: int = 50
    ) -> Paginated[Invitation]:
        body: dict[str, Any] = {"limit": _limit(limit), "cursor": cursor}
        if query:
            body["query"] = query
        data = await self._call("workspace/invites", body)
        return _paginated(data, [Invitation.model_validate(item) for item in _items(data)])

    async def invite(
        self,
        emails: list[str],
        role: InviteRole,
        group_ids: list[str],
        *,
        message: str | None = None,
    ) -> None:
        body: dict[str, Any] = {"emails": emails, "role": role, "groupIds": group_ids}
        if message is not None:
            body["message"] = message
        await self._call("workspace/invites/create", body)

    async def resend_invitation(self, invitation_id: str) -> None:
        await self._call("workspace/invites/resend", {"invitationId": invitation_id})

    async def revoke_invitation(self, invitation_id: str) -> None:
        await self._call("workspace/invites/revoke", {"invitationId": invitation_id})

    async def change_workspace_role(self, user_id: str, role: WorkspaceRole) -> None:
        await self._call("workspace/members/change-role", {"userId": user_id, "role": role})

    async def set_member_active(self, user_id: str, active: bool) -> None:
        path = "workspace/members/activate" if active else "workspace/members/deactivate"
        await self._call(path, {"userId": user_id})

    async def list_pages(
        self,
        space_id: str,
        *,
        parent_page_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Paginated[PageSummary]:
        body: dict[str, Any] = {"spaceId": space_id, "limit": _limit(limit), "cursor": cursor}
        if parent_page_id:
            body["pageId"] = parent_page_id
        data = await self._call("pages/sidebar-pages", body)
        return _paginated(data, [PageSummary.model_validate(item) for item in _items(data)])

    async def recent_pages(
        self, *, space_id: str | None = None, cursor: str | None = None, limit: int = 20
    ) -> Paginated[PageSummary]:
        body: dict[str, Any] = {"limit": _limit(limit), "cursor": cursor}
        if space_id:
            body["spaceId"] = space_id
        data = await self._call("pages/recent", body)
        return _paginated(data, [PageSummary.model_validate(item) for item in _items(data)])

    async def get_page(self, page_id: str) -> Page:
        data = await self._call("pages/info", {"pageId": page_id, "format": "markdown"})
        return Page.from_api(data)

    async def breadcrumbs(self, page_id: str) -> list[PageSummary]:
        data = await self._call("pages/breadcrumbs", {"pageId": page_id})
        return [PageSummary.model_validate(item) for item in _items(data)]

    async def get_page_json(self, page_id: str) -> dict[str, Any]:
        data = await self._call("pages/info", {"pageId": page_id, "format": "json"})
        content = data.get("content") if isinstance(data, dict) else None
        return content if isinstance(content, dict) else {"type": "doc", "content": []}

    async def replace_page_json(self, page_id: str, document: dict[str, Any]) -> None:
        await self._call(
            "pages/update",
            {"pageId": page_id, "content": document, "operation": "replace", "format": "json"},
        )

    async def get_page_document(self, page_id: str) -> str:
        data = await self._call("pages/info", {"pageId": page_id, "format": "json"})
        content = data.get("content") if isinstance(data, dict) else None
        return doc_to_markdown(content) if isinstance(content, dict) else ""

    async def page_history(
        self, page_id: str, *, cursor: str | None = None, limit: int = 20
    ) -> Paginated[HistoryEntry]:
        data = await self._call(
            "pages/history", {"pageId": page_id, "limit": _limit(limit), "cursor": cursor}
        )
        return _paginated(data, [HistoryEntry.model_validate(item) for item in _items(data)])

    async def history_version(self, history_id: str) -> HistoryVersion:
        data = await self._call("pages/history/info", {"historyId": history_id})
        return HistoryVersion.from_api(data)

    async def search(
        self,
        query: str,
        *,
        space_id: str | None = None,
        limit: int = 20,
        title_only: bool = False,
        label_ids: list[str] | None = None,
        creator_id: str | None = None,
        include_archived: bool = False,
    ) -> list[SearchHit]:
        body: dict[str, Any] = {"query": query, "limit": _limit(limit)}
        if space_id:
            body["spaceId"] = space_id
        if title_only:
            body["titleOnly"] = True
        if label_ids:
            body["labelIds"] = label_ids
        if creator_id:
            body["creatorId"] = creator_id
        if include_archived:
            body["includeArchived"] = True
        data = await self._call("search", body)
        return [SearchHit.from_api(item) for item in _items(data)][: _limit(limit)]

    async def backlinks(
        self,
        page_id: str,
        direction: BacklinkDirection,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Paginated[LinkedPage]:
        data = await self._call(
            "pages/backlinks",
            {"pageId": page_id, "direction": direction, "limit": _limit(limit), "cursor": cursor},
        )
        return _paginated(data, [LinkedPage.model_validate(item) for item in _items(data)])

    async def labels(self, *, cursor: str | None = None, limit: int = 100) -> Paginated[Label]:
        data = await self._call(
            "labels", {"type": "page", "limit": _limit(limit), "cursor": cursor}
        )
        return _paginated(data, [Label.model_validate(item) for item in _items(data)])

    async def page_labels(
        self, page_id: str, *, cursor: str | None = None, limit: int = 100
    ) -> Paginated[Label]:
        data = await self._call(
            "pages/labels", {"pageId": page_id, "limit": _limit(limit), "cursor": cursor}
        )
        return _paginated(data, [Label.model_validate(item) for item in _items(data)])

    async def pages_by_label(
        self, name: str, *, space_id: str | None = None, cursor: str | None = None, limit: int = 50
    ) -> Paginated[LinkedPage]:
        body: dict[str, Any] = {"name": name, "limit": _limit(limit), "cursor": cursor}
        if space_id:
            body["spaceId"] = space_id
        data = await self._call("labels/pages", body)
        return _paginated(data, [LinkedPage.model_validate(item) for item in _items(data)])

    async def add_labels(self, page_id: str, names: list[str]) -> list[Label]:
        data = await self._call("pages/labels/add", {"pageId": page_id, "names": names})
        return [Label.model_validate(item) for item in _items(data)]

    async def remove_label(self, page_id: str, label_id: str) -> None:
        await self._call("pages/labels/remove", {"pageId": page_id, "labelId": label_id})

    async def list_comments(
        self, page_id: str, *, cursor: str | None = None, limit: int = 50
    ) -> Paginated[Comment]:
        data = await self._call(
            "comments", {"pageId": page_id, "limit": _limit(limit), "cursor": cursor}
        )
        return _paginated(data, [Comment.from_api(item) for item in _items(data)])

    async def create_page(
        self,
        space_id: str,
        title: str,
        *,
        markdown: str = "",
        parent_page_id: str | None = None,
    ) -> Page:
        body: dict[str, Any] = {"spaceId": space_id, "title": title}
        if markdown:
            body["content"] = mark_internal_links(markdown, self._client.web_url)
            body["format"] = "markdown"
        if parent_page_id:
            body["parentPageId"] = parent_page_id
        data = await self._call("pages/create", body)
        return Page.from_api(data)

    async def update_page_body(self, page_id: str, markdown: str, operation: BodyOperation) -> None:
        await self._call(
            "pages/update",
            {
                "pageId": page_id,
                "content": mark_internal_links(markdown, self._client.web_url),
                "operation": operation,
                "format": "markdown",
            },
        )

    async def rename_page(self, page_id: str, title: str) -> None:
        await self._call("pages/update", {"pageId": page_id, "title": title})

    async def move_page(self, page_id: str, *, parent_page_id: str | None, position: str) -> None:
        await self._call(
            "pages/move",
            {"pageId": page_id, "parentPageId": parent_page_id, "position": position},
        )

    async def move_page_to_space(self, page_id: str, space_id: str) -> None:
        await self._call("pages/move-to-space", {"pageId": page_id, "spaceId": space_id})

    async def duplicate_page(self, page_id: str, *, space_id: str | None = None) -> CopiedPage:
        body: dict[str, Any] = {"pageId": page_id}
        if space_id:
            body["spaceId"] = space_id
        data = await self._call("pages/duplicate", body)
        return CopiedPage.model_validate(data)

    async def set_page_cover(
        self,
        page_id: str,
        photo: str | None,
        position: float | None,
    ) -> None:
        await self._call(
            "pages/update",
            {
                "pageId": page_id,
                "coverPhoto": photo,
                "coverPosition": position,
                "coverAttribution": None,
            },
        )

    async def get_comment(self, comment_id: str) -> Comment:
        data = await self._call("comments/info", {"commentId": comment_id})
        return Comment.from_api(data)

    async def create_comment(
        self,
        page_id: str,
        text: str,
        *,
        parent_comment_id: str | None = None,
        mentions: list[dict[str, Any]] | None = None,
    ) -> Comment:
        document = with_mentions(text_to_doc(text), mentions or [])
        body: dict[str, Any] = {"pageId": page_id, "content": json.dumps(document)}
        if parent_comment_id:
            body["parentCommentId"] = parent_comment_id
        data = await self._call("comments/create", body)
        return Comment.from_api(data)

    async def set_comment_resolved(self, comment_id: str, resolved: bool) -> Comment:
        data = await self._call("comments/resolve", {"commentId": comment_id, "resolved": resolved})
        return Comment.from_api(data)

    async def update_comment(self, comment_id: str, text: str) -> Comment:
        data = await self._call(
            "comments/update",
            {"commentId": comment_id, "content": json.dumps(text_to_doc(text))},
        )
        return Comment.from_api(data)

    async def list_trash(
        self, space_id: str, *, cursor: str | None = None, limit: int = 50
    ) -> Paginated[PageSummary]:
        data = await self._call(
            "pages/trash", {"spaceId": space_id, "limit": _limit(limit), "cursor": cursor}
        )
        return _paginated(data, [PageSummary.model_validate(item) for item in _items(data)])

    async def move_to_trash(self, page_id: str) -> None:
        # Only ``pageId`` is sent: the server never asks Docmost for a permanent delete.
        await self._call("pages/delete", {"pageId": page_id})

    async def restore_from_trash(self, page_id: str) -> None:
        await self._call("pages/restore", {"pageId": page_id})

    async def export_page(
        self,
        page_id: str,
        format: ExportFormat,
        *,
        include_children: bool = False,
        include_attachments: bool = False,
    ) -> Download:
        body: dict[str, Any] = {"pageId": page_id, "format": format}
        if include_children:
            body["includeChildren"] = True
        if include_attachments:
            body["includeAttachments"] = True
        return await self._client.open("POST", "pages/export", self._token, body)

    async def export_space(
        self, space_id: str, format: ExportFormat, *, include_attachments: bool = False
    ) -> Download:
        body: dict[str, Any] = {"spaceId": space_id, "format": format}
        if include_attachments:
            body["includeAttachments"] = True
        return await self._client.open("POST", "spaces/export", self._token, body)

    async def attachment_info(self, attachment_id: str) -> Attachment:
        data = await self._call("files/info", {"attachmentId": attachment_id})
        return Attachment.model_validate(data)

    async def page_attachments(
        self, page_id: str, *, cursor: str | None = None, limit: int = 50
    ) -> Paginated[Attachment]:
        data = await self._call(
            "pages/attachments", {"pageId": page_id, "limit": _limit(limit), "cursor": cursor}
        )
        return _paginated(data, [Attachment.model_validate(item) for item in _items(data)])

    async def download_attachment(self, attachment_id: str, file_name: str) -> Download:
        path = f"files/{quote(attachment_id, safe='')}/{quote(file_name, safe='')}"
        return await self._client.open("GET", path, self._token)

    async def upload_page_cover(
        self,
        page_id: str,
        file_name: str,
        content: bytes,
        mime_type: str,
    ) -> Attachment:
        data = await self._client.call(
            "files/upload",
            {"pageId": page_id, "type": "page-cover"},
            self._token,
            files={"file": (file_name, content, mime_type)},
        )
        return Attachment.model_validate(data)

    async def upload_attachment(
        self, page_id: str, file_name: str, content: bytes, mime_type: str
    ) -> Attachment:
        data = await self._client.call(
            "files/upload",
            {"pageId": page_id},
            self._token,
            files={"file": (file_name, content, mime_type)},
        )
        return Attachment.model_validate(data)
