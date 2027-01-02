"""msgkit_company_leaders: reading the member list of a company People page (markup as of 2026-12)."""

import asyncio

from patchright.async_api import Error as PlaywrightError
from patchright.async_api import async_playwright
import pytest

from linkedin_mcp_server.tools.msgkit import _PEOPLE_LIST_JS

_CARD = """<div role="listitem"><div><div>
  <a href="https://www.linkedin.com/in/{slug}/?miniProfileUrn=x"><span>{name}</span></a>
  <p>· {deg}</p><p>{headline}</p><p>Based on your profile</p><button>Message</button>
</div></div></div>"""

_HTML = (
    '<main id="workspace"><h2>39 associated members</h2><div role="list">'
    + _CARD.format(
        slug="lucasff",
        name="🦉 Lucas Freitas",
        deg="3rd",
        headline="Team Lead &amp; Senior Software Engineer | TypeScript",
    )
    + _CARD.format(
        slug="mplotz",
        name="Marc Plotz",
        deg="2nd",
        headline="Optimist, Agentic Engineer &amp; Head of Engineering at GotPhoto",
    )
    # the same person twice (LinkedIn repeats a card while the list grows)
    + _CARD.format(
        slug="mplotz",
        name="Marc Plotz",
        deg="2nd",
        headline="Optimist, Agentic Engineer &amp; Head of Engineering at GotPhoto",
    )
    + '<div role="listitem"><div><p>LinkedIn Member</p><p>--</p></div></div>'
    + "</div>"
    # the sidebar's company cards are list items too; one can link to a person who follows the page
    + '<aside><div role="list"><div role="listitem"><p>SoftServe</p><p>468,572 followers</p></div>'
    + '<div role="listitem"><p>EvoluteIQ</p>'
    + '<a href="https://www.linkedin.com/in/chandru/">Chandru &amp; 2 others follow this page</a>'
    + "</div></div></aside>"
    + "</main>"
)


async def _read() -> dict:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page()

        async def serve(route):
            await route.fulfill(content_type="text/html; charset=utf-8", body=_HTML)

        await page.route("**/*", serve)
        await page.goto(
            "https://www.linkedin.com/company/acme/people/?facetCurrentFunction=8"
        )
        got = await page.evaluate(_PEOPLE_LIST_JS)
        await browser.close()
        return got


def test_people_list_cards():
    try:
        got = asyncio.run(_read())
    except PlaywrightError as error:
        pytest.skip(f"no browser to run the page script: {error}")
    assert got["hidden"] == 1
    assert got["more"] is False
    assert got["people"] == [
        {
            "url": "https://www.linkedin.com/in/lucasff",
            "name": "🦉 Lucas Freitas",
            "degree": "3rd",
            "headline": "Team Lead & Senior Software Engineer | TypeScript",
        },
        {
            "url": "https://www.linkedin.com/in/mplotz",
            "name": "Marc Plotz",
            "degree": "2nd",
            "headline": "Optimist, Agentic Engineer & Head of Engineering at GotPhoto",
        },
    ]


# A member list that grows as it is scrolled (12 at a time, inside main#workspace) and then offers "Show more
# results" once, the way LinkedIn pages long lists; 30 people in all.
_GROWING = """<main id="workspace" style="height:400px;overflow:auto">
<h2>30 associated members</h2><div role="list" id="l"></div>
<div style="height:40px"></div></main>
<script>
let n = 0, clicked = false;
const l = document.getElementById('l'), m = document.getElementById('workspace');
function add(k) {
  for (let i = 0; i < k && n < 30; i++, n++) {
    const d = document.createElement('div');
    d.setAttribute('role', 'listitem');
    d.innerHTML = '<a href="https://www.linkedin.com/in/p' + n + '/">P ' + n + '</a><p>· 3rd</p><p>Engineer ' + n
      + '</p><div style="height:60px"></div>';
    l.appendChild(d);
  }
  if (n === 24 && !clicked && !document.getElementById('more')) {
    const b = document.createElement('button');
    b.id = 'more'; b.textContent = 'Show more results';
    b.onclick = () => { clicked = true; b.remove(); add(6); };
    m.appendChild(b);
  }
}
add(12);
m.addEventListener('scroll', () => { if (m.scrollTop + m.clientHeight > m.scrollHeight - 50 && n < 24) add(12); });
</script>"""


async def _read_growing() -> dict:
    from linkedin_mcp_server.tools import msgkit as mk

    async def no_pause(lo: float, hi: float) -> None:
        await asyncio.sleep(0.05)

    real_pause = mk._pause
    mk._pause = no_pause  # ty: ignore[invalid-assignment]
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page()

            async def serve(route):
                await route.fulfill(
                    content_type="text/html; charset=utf-8", body=_GROWING
                )

            await page.route("**/*", serve)
            await page.goto(
                "https://www.linkedin.com/company/acme/people/?facetCurrentFunction=8"
            )
            got = await mk._read_people_list(page, max_people=2000, max_seconds=30)
            await browser.close()
            return got
    finally:
        mk._pause = real_pause


def test_people_list_scrolls_to_the_end():
    try:
        got = asyncio.run(_read_growing())
    except PlaywrightError as error:
        pytest.skip(f"no browser to run the page script: {error}")
    assert [p["url"] for p in got["people"]] == [
        f"https://www.linkedin.com/in/p{i}" for i in range(30)
    ]
    assert got["show_more_clicks"] == 1
    assert got["complete"] is True


# The older People page some accounts still get (2026-12): cards are sections, no list roles. Trimmed from a real card.
_OLD_CARD = """<li><section class="artdeco-card full-width"><div class="org-people-profile-card__profile-info">
  <div class="artdeco-entity-lockup artdeco-entity-lockup--stacked-center">
    <div class="artdeco-entity-lockup__image"><a href="https://www.linkedin.com/in/{slug}?miniProfileUrn=x"><img alt="{name}"></a></div>
    <div class="artdeco-entity-lockup__content">
      <div class="artdeco-entity-lockup__title"><a aria-label="View {name}’s profile" href="https://www.linkedin.com/in/{slug}?miniProfileUrn=x">
        <div class="lt-line-clamp">
      {name}
  </div></a></div>
      <div class="artdeco-entity-lockup__badge"><span class="a11y-text">2nd degree connection</span>
        <span class="artdeco-entity-lockup__degree" aria-hidden="true">·&nbsp;{deg}</span></div>
      <div class="artdeco-entity-lockup__subtitle"><div class="t-14"><div class="lt-line-clamp">
      {headline}
  </div></div></div>
    </div></div>
  <span>Ohans Emmanuel is a mutual connection</span></div>
  <footer><button aria-label="Invite {name} to connect">Connect</button></footer></section></li>"""

_OLD_HTML = (
    '<main id="main"><h2>1,203 associated members</h2><ul>'
    + _OLD_CARD.format(
        slug="rajat14",
        name="Rajat Kumar",
        deg="2nd",
        headline="Senior Frontend Engineer at HelloFresh",
    )
    + _OLD_CARD.format(
        slug="rajat14",
        name="Rajat Kumar",
        deg="2nd",
        headline="Senior Frontend Engineer at HelloFresh",
    )
    + '<li><section class="artdeco-card"><div class="org-people-profile-card__profile-info">'
    + '<div class="artdeco-entity-lockup__title"><div>LinkedIn Member</div></div></div></section></li>'
    + "</ul></main>"
)


def test_people_list_older_layout():
    global _HTML
    saved = _HTML
    _HTML = _OLD_HTML
    try:
        got = asyncio.run(_read())
    except PlaywrightError as error:
        pytest.skip(f"no browser to run the page script: {error}")
    finally:
        _HTML = saved
    assert got["hidden"] == 1
    assert got["people"] == [
        {
            "url": "https://www.linkedin.com/in/rajat14",
            "name": "Rajat Kumar",
            "degree": "2nd",
            "headline": "Senior Frontend Engineer at HelloFresh",
        }
    ]
