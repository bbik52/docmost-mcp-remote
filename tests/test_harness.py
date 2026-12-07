from __future__ import annotations

import httpx
import pytest

from tests import harness
from tests.harness import sign_in_with_retry, token_from_page


def test_token_like_csrf_does_not_shadow_the_displayed_bearer() -> None:
    html = (
        '<form><input name="csrf" value="random_dmr_not_the_bearer"></form>'
        '<code class="token">dmr_displayed_bearer</code>'
        "<code>dmr_another_example</code>"
    )
    assert token_from_page(html) == "dmr_displayed_bearer"


def test_missing_new_token_is_not_replaced_by_a_csrf_fragment() -> None:
    with pytest.raises(AssertionError, match="new-token field is missing"):
        token_from_page('<input name="csrf" value="random_dmr_not_the_bearer">')


@pytest.mark.parametrize("transient", [True, False])
def test_sign_in_retries_only_upstream_unavailability(
    monkeypatch: pytest.MonkeyPatch, transient: bool
) -> None:
    monkeypatch.setattr(harness, "SIGN_IN_BACKOFF", 0)
    posts: list[bytes] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text=f'<input name="csrf" value="csrf-{len(posts)}">')
        posts.append(request.content)
        if len(posts) == 1:
            return httpx.Response(
                401,
                text="Docmost is not available right now."
                if transient
                else "Email or password does not match",
            )
        return httpx.Response(303)

    with httpx.Client(
        base_url="https://mcp.example.com", transport=httpx.MockTransport(handle)
    ) as web:
        result = sign_in_with_retry(web, "person@example.com", "test-password")
    assert result.status_code == (303 if transient else 401)
    assert len(posts) == (2 if transient else 1)
    assert b"csrf=csrf-0" in posts[0]
    if transient:
        assert b"csrf=csrf-1" in posts[1]


def test_sign_in_retry_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "SIGN_IN_BACKOFF", 0)
    monkeypatch.setattr(harness, "SIGN_IN_ATTEMPTS", 3)
    posts = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text='<input name="csrf" value="fresh">')
        posts.append(request.method)
        return httpx.Response(401, text="Docmost is not available right now.")

    with httpx.Client(
        base_url="https://mcp.example.com", transport=httpx.MockTransport(handle)
    ) as web:
        assert sign_in_with_retry(web, "person@example.com", "test-password").status_code == 401
    assert len(posts) == 3
