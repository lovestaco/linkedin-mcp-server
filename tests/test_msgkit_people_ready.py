"""msgkit: when a company People page counts as loaded, on both card layouts."""

import asyncio

from patchright.async_api import Error as PlaywrightError
from patchright.async_api import async_playwright
import pytest

from linkedin_mcp_server.tools.msgkit import _PEOPLE_JS

_URL = "https://www.linkedin.com/company/acme/people/"
_FILTERED = "?facetCurrentFunction=8"
_CAROUSEL = "16 associated members<br>Page 1 of 6<br>Previous Next<br>Where they live"
_GRID = "16 associated members<br>Where they live<br>What they do<br>Engineering<br>16"
_NOT_YET = "16 associated members<br>Search employees by title"

_CASES = [
    (_FILTERED, _CAROUSEL, True),
    (_FILTERED, _GRID, True),
    (_FILTERED, _NOT_YET, False),
    # without the filter the member count is the whole company, so wait for the table
    ("", _CAROUSEL, False),
]


async def _ready() -> list[bool]:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page()
        body = {"html": ""}

        async def serve(route):
            await route.fulfill(content_type="text/html", body=body["html"])

        await page.route("**/*", serve)
        got = []
        for query, content, _ in _CASES:
            body["html"] = f"<main>{content}</main>"
            await page.goto(_URL + query)
            got.append((await page.evaluate(_PEOPLE_JS))["ready"])
        await browser.close()
        return got


def test_people_page_readiness():
    try:
        got = asyncio.run(_ready())
    except PlaywrightError as error:
        pytest.skip(f"no browser to run the page script: {error}")
    assert got == [expected for _, _, expected in _CASES]
