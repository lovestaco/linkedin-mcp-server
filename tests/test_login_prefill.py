"""msgkit: the login window gets the expected account's email, never more."""

from unittest.mock import AsyncMock, MagicMock

from patchright.async_api import Error as PlaywrightError

from linkedin_mcp_server.setup import LOGIN_EMAIL_ENV, prefill_login_email


def _page(fill: AsyncMock) -> MagicMock:
    page = MagicMock()
    page.locator.return_value.first.fill = fill
    return page


async def test_fills_the_given_address(monkeypatch):
    monkeypatch.setenv(LOGIN_EMAIL_ENV, " someone@example.com ")
    fill = AsyncMock()

    assert await prefill_login_email(_page(fill)) is True
    assert fill.await_args.args == ("someone@example.com",)


async def test_leaves_the_page_alone_without_an_address(monkeypatch):
    monkeypatch.setenv(LOGIN_EMAIL_ENV, "")
    page = _page(AsyncMock())

    assert await prefill_login_email(page) is False
    page.locator.assert_not_called()


async def test_a_missing_box_does_not_fail_the_login(monkeypatch):
    monkeypatch.setenv(LOGIN_EMAIL_ENV, "someone@example.com")

    assert (
        await prefill_login_email(_page(AsyncMock(side_effect=PlaywrightError("none"))))
        is False
    )
