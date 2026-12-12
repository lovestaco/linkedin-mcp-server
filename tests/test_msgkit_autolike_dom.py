"""msgkit_autolike: the loop and its browser programs in headless chromium, on a page shaped like the post search.

The post structure is the one the msgkit Chrome extension reads (autolike_content.js): an <h2> "Feed post" inside an
element that also holds the post's control-menu button and its Like button (labelled "Reaction button state: ..."),
the author's link, and a "• 1st" badge followed by the headline. Skipped automatically when chromium is not installed.
"""

from __future__ import annotations

import pytest
from patchright.async_api import async_playwright

from linkedin_mcp_server.tools import msgkit_autolike as al

pytestmark = [pytest.mark.browser_dom, pytest.mark.xdist_group("browser_runtime")]

URL = al.search_url(True, False)


def post(
    slug: str,
    name: str,
    *,
    liked: bool = False,
    badge: bool = True,
    kind: str = "in",
    sticky: bool = False,
    text: str = "",
    age: str = "2h",
    degree: str = "1st",
    repost: str = "",
    reactions: int | None = None,
) -> str:
    label = "like" if liked else "no reaction"
    # A button that never changes its label stands for a press LinkedIn ignored.
    onclick = (
        ""
        if sticky
        else "this.setAttribute('aria-label','Reaction button state: like')"
    )
    # "repost" is "plain" (only the original's text box) or "quote" (the reposter's words, then the original's).
    head = f"<p>{name} reposted this</p>" if repost else ""
    boxes = ""
    if repost == "quote":
        boxes += '<div data-testid="expandable-text-box">my own thoughts</div>'
    if text:
        boxes += f'<div data-testid="expandable-text-box">{text}</div>'
    count = (
        f"<span>{reactions}</span><span>reactions</span>"
        if reactions is not None
        else ""
    )
    return f"""<div class="post" id="p-{slug}">{head}<h2>Feed post</h2>
  <div><a href="/{kind}/{slug}/?miniProfileUrn=x">{name}</a>
   {f"<span>• {degree}</span><span>Engineer at Acme</span>" if badge else ""}<span>{age} •</span>
   {boxes}{count}
   <button aria-label="Open control menu for post by {name}">...</button>
   <button id="like-{slug}" aria-label="Reaction button state: {label}" onclick="{onclick}">Like</button></div></div>"""


def page_html(*posts: str) -> str:
    return (
        '<!doctype html><html><body><main id="workspace" style="height:300px;overflow:auto">'
        + "".join(posts)
        + "</main></body></html>"
    )


async def no_pause(lo: float, hi: float) -> None:
    return None


@pytest.fixture
async def dom_page():
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(channel="chromium", headless=True)
            page = await browser.new_page()
        except Exception as exc:  # browser binary missing
            pytest.skip(f"chromium unavailable: {exc}")
        try:
            yield page
        finally:
            await browser.close()


async def serve(page, html: str) -> None:
    await page.unroute_all()
    await page.route(
        URL,
        lambda route: route.fulfill(
            status=200, content_type="text/html; charset=utf-8", body=html
        ),
    )
    await page.goto(URL)


def run(page, **kw):
    return al.run_autolike(page, pause=no_pause, **kw)


def names(out) -> list[str]:
    return [x["author"] for x in out["likes"]]


async def test_likes_unliked_posts_and_counts_the_rest(dom_page):
    await serve(
        dom_page,
        page_html(
            post("ada-lovelace", "Ada Lovelace"),
            post("grace-hopper", "Grace Hopper", liked=True),
            post("bob", "Bob Builder"),
            post("acme", "Acme Inc", badge=False, kind="company"),
        ),
    )
    out = await run(dom_page, blacklist={"in/bob"}, like_company_posts=True)
    assert names(out) == ["Ada Lovelace", "Acme Inc"]
    assert (
        out["seen"],
        out["already_liked"],
        out["skipped_blacklisted"],
        out["failed"],
    ) == (4, 1, 1, 0)
    assert out["stopped_reason"] == "end"
    assert out["likes"][0]["author_url"] == "https://www.linkedin.com/in/ada-lovelace/"
    assert out["likes"][0]["headline"] == "Engineer at Acme"
    assert (
        out["likes"][1]["headline"] == ""
    )  # a company post has no badge, so no headline
    # the blacklisted post was left alone
    assert (
        await dom_page.get_attribute("#like-bob", "aria-label")
        == "Reaction button state: no reaction"
    )
    assert (
        await dom_page.get_attribute("#like-ada-lovelace", "aria-label")
        == "Reaction button state: like"
    )


async def test_blacklist_matches_any_case(dom_page):
    await serve(dom_page, page_html(post("Bob-Builder", "Bob Builder")))
    out = await run(dom_page, blacklist={"in/BOB-builder"})
    assert out["likes"] == [] and out["skipped_blacklisted"] == 1


async def test_a_press_that_changes_nothing_is_a_failure_not_a_like(dom_page):
    await serve(dom_page, page_html(post("ada", "Ada", sticky=True)))
    out = await run(dom_page)
    assert out["likes"] == [] and out["failed"] == 1


async def test_stops_at_max_likes(dom_page):
    await serve(dom_page, page_html(*[post(f"p{i}", f"Person {i}") for i in range(5)]))
    out = await run(dom_page, max_likes=2)
    assert len(out["likes"]) == 2 and out["stopped_reason"] == "max_likes"
    assert (
        await dom_page.get_attribute("#like-p2", "aria-label")
        == "Reaction button state: no reaction"
    )


async def test_dry_run_presses_nothing(dom_page):
    await serve(dom_page, page_html(post("ada", "Ada"), post("bob", "Bob")))
    out = await run(dom_page, dry_run=True)
    assert names(out) == ["Ada", "Bob"] and out["dry_run"] is True
    assert (
        await dom_page.get_attribute("#like-ada", "aria-label")
        == "Reaction button state: no reaction"
    )


async def test_time_limit_stops_the_run(dom_page):
    await serve(dom_page, page_html(post("ada", "Ada")))
    ticks = iter(range(0, 10_000, 100))
    out = await al.run_autolike(
        dom_page, pause=no_pause, clock=lambda: float(next(ticks)), max_seconds=150
    )
    assert out["stopped_reason"] == "limit"


async def test_the_post_link_comes_from_the_react_fiber(dom_page):
    await serve(dom_page, page_html(post("ada", "Ada")))
    # LinkedIn keeps the post's URN in React props on the DOM node; set one the way React does, in the page's world.
    await dom_page.evaluate(
        """() => { const b = document.querySelector('#p-ada button[aria-label^="Open control menu"]');
                   b['__reactFiber$x'] = { memoizedProps: { urn: 'urn:li:activity:7480655695013617664' }, return: null }; }""",
        isolated_context=False,
    )
    out = await run(dom_page)
    assert (
        out["likes"][0]["post_url"]
        == "https://www.linkedin.com/feed/update/urn:li:activity:7480655695013617664/"
    )


async def test_a_post_without_a_urn_is_still_liked_with_an_empty_link(dom_page):
    await serve(dom_page, page_html(post("ada", "Ada")))
    out = await run(dom_page)
    assert len(out["likes"]) == 1 and out["likes"][0]["post_url"] == ""


async def test_a_page_with_no_posts_is_empty(dom_page):
    await serve(dom_page, page_html("<p>No results found</p>"))
    out = await run(dom_page)
    assert out["stopped_reason"] == "empty" and "No results found" in out["empty_text"]


async def test_a_followed_author_has_a_headline_too(dom_page):
    await serve(dom_page, page_html(post("ada", "Ada", degree="Following")))
    out = await run(dom_page)
    assert out["likes"][0]["headline"] == "Engineer at Acme"
    assert out["likes"][0]["degree"] == "Following"


async def test_the_post_is_returned_with_what_was_read_of_it(dom_page):
    await serve(
        dom_page,
        page_html(post("ada", "Ada", text="We shipped it", age="3d", reactions=26)),
    )
    out = await run(dom_page)
    like = out["likes"][0]
    assert like["text"] == "We shipped it"
    assert like["age_label"] == "3d"
    assert like["reactions"] == 26
    assert like["repost"] == ""
    assert like["posted_at"].startswith("20")


async def test_company_posts_are_left_out_unless_asked_for(dom_page):
    html = page_html(
        post("ada", "Ada"), post("acme", "Acme Inc", badge=False, kind="company")
    )
    await serve(dom_page, html)
    out = await run(dom_page)
    assert names(out) == ["Ada"]
    assert out["skipped_by"] == {"company": 1} and out["skipped_filtered"] == 1
    assert (
        await dom_page.get_attribute("#like-acme", "aria-label")
        == "Reaction button state: no reaction"
    )


async def test_a_plain_repost_is_left_out_but_one_with_thoughts_is_liked(dom_page):
    html = page_html(
        post("plain", "Plain", repost="plain", text="their post"),
        post("quote", "Quote", repost="quote", text="their post"),
    )
    await serve(dom_page, html)
    out = await run(dom_page)
    assert names(out) == ["Quote"]
    assert out["likes"][0]["repost"] == "quote"
    assert out["skipped_by"] == {"repost": 1}
    await serve(dom_page, html)
    out = await run(dom_page, like_plain_reposts=True)
    assert names(out) == ["Plain", "Quote"]


async def test_old_posts_and_skip_words_are_left_out(dom_page):
    await serve(
        dom_page,
        page_html(
            post("new", "New", age="5h", text="fresh news"),
            post("old", "Old", age="2w", text="fresh news"),
            post("hire", "Hire", age="1h", text="We are HIRING engineers"),
            post("noage", "NoAge", age="", text="no age on this one"),
        ),
    )
    out = await run(dom_page, max_age_days=7, skip_words=["hiring"])
    assert names(out) == ["New", "NoAge"]
    assert out["skipped_by"] == {"old": 1, "word": 1}


async def test_blacklist_hits_are_counted_per_author(dom_page):
    await serve(dom_page, page_html(post("Bob", "Bob"), post("ada", "Ada")))
    out = await run(dom_page, blacklist={"in/bob"})
    assert out["skipped_keys"] == {"in/bob": 1}
