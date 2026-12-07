"""Member sign-in against a real Docmost and Postgres."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from docmost_mcp_remote.crypto import Cipher
from docmost_mcp_remote.db.store import Member, Store
from docmost_mcp_remote.docmost import CeDocmostClient, DocmostBackend
from docmost_mcp_remote.members import GENERIC_SIGN_IN_ERROR, MemberService, SignInError
from tests.conftest import SECRET, make_settings
from tests.harness import SIGN_IN_ATTEMPTS, SIGN_IN_BACKOFF
from tests.integration.conftest import DOCMOST_URL, MEMBER

pytestmark = pytest.mark.integration


async def _sign_in(members: MemberService, email: str, password: str) -> Member:
    # Match the web harness's bounded retry for shared Docmost sign-in limits.
    # A rejected password must still fail immediately; unavailable is not auth failure.
    for attempt in range(SIGN_IN_ATTEMPTS):
        try:
            return await members.sign_in(email, password)
        except SignInError as exc:
            if (
                str(exc) != "Docmost is not available right now. Try again later."
                or attempt == SIGN_IN_ATTEMPTS - 1
            ):
                raise
            await asyncio.sleep(SIGN_IN_BACKOFF)
    raise AssertionError("Sign-in attempts exhausted")


async def test_sign_in_and_run(
    engine: AsyncEngine, client: CeDocmostClient, tokens: dict[str, str]
) -> None:
    settings = make_settings(docmost_url=DOCMOST_URL, docmost_allow_insecure_http=True)
    members = MemberService(settings, Store(engine), client, Cipher(SECRET))

    member = await _sign_in(members, *MEMBER)

    async def email(backend: DocmostBackend) -> str:
        return (await backend.current_user()).email

    assert await members.run(member.id, email) == MEMBER[0]

    with pytest.raises(SignInError) as rejected:
        await _sign_in(members, MEMBER[0], "wrong-password")
    assert str(rejected.value) == GENERIC_SIGN_IN_ERROR
