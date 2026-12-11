"""
Auto Like: like the newest posts of the people you follow, or of your 1st connections (fork-only).

A port of the msgkit Chrome extension's Auto Like (autolike_content.js): open LinkedIn's post search
(posted by "following" and/or "first", newest first), read the posts on the page, press Like on each one
that is not liked yet, at a steady pace, and scroll for more until a stop rule fires: ``max_likes`` reached,
``max_seconds`` used, or six scrolls in a row that load no new post (the end of the results).

The caller passes the Like Blacklist as ``blacklist`` (keys like ``in/some-slug`` or ``company/some-slug``);
posts by those authors are counted and never liked.

The loop is plain Python over a ``page``, so a test can run it on a page shaped like the results. The browser
programs below are ports of the extension's post-root, author, headline and URN readers. A like is counted only
after the button's label changed; a press that changed nothing is counted as ``failed``.
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

SEARCH_BASE = (
    "https://www.linkedin.com/search/results/content/"
    "?origin=FACETED_SEARCH&sortBy=%5B%22date_posted%22%5D&postedBy="
)

#: Scrolls in a row that show no new post before the results are taken to have ended.
MAX_EMPTY_SCROLLS = 6

#: The Like button's label until it is pressed.
NO_REACTION = "no reaction"

_AUTHOR_KEY_RE = re.compile(r"/(in|company)/([^/?#]+)", re.I)


def search_url(following: bool, first: bool) -> str:
    """The post-search address. ``postedBy`` carries the same values, in the same order, as LinkedIn's own
    filter writes when both boxes are ticked."""
    who = [w for w, on in (("first", first), ("following", following)) if on]
    if not who:
        raise ValueError("pick at least one of: following, first")
    return SEARCH_BASE + "%5B" + "%2C".join(f"%22{w}%22" for w in who) + "%5D"


def author_key(link: str | None) -> str:
    """The comparable form of an author link: "in/<slug>" or "company/<slug>", lower-cased ("" otherwise)."""
    m = _AUTHOR_KEY_RE.search(link or "")
    return f"{m.group(1).lower()}/{m.group(2).lower()}" if m else ""


# Posts the page shows that this run has not looked at yet. Each post's root (the element that holds both the
# post's control-menu button and its Like button) is stamped data-msgkit-al="<n>", which is also how later
# steps find it again. A stamp lost to a re-render makes the post look new once more; a post already liked is
# then seen as liked, so it is never pressed twice.
COLLECT_JS = r"""() => {
  const out = [];
  const CTRL = 'button[aria-label^="Open control menu for post by"]';
  const LIKE = 'button[aria-label^="Reaction button state:"]';
  const rootOf = (h2) => {
    let el = h2.parentElement;
    for (let i = 0; i < 20 && el; i++) {
      if (el.querySelector(CTRL) && el.querySelector(LIKE)) return el;
      el = el.parentElement;
    }
    return null;
  };
  // The headline is the text right after the connection-degree badge ("• 1st", "• 2nd", ...). A company
  // or page post has no badge, so it has no headline.
  const headlineOf = (root) => {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const texts = [];
    let node;
    while ((node = walker.nextNode())) {
      const t = (node.textContent || '').trim();
      if (t && t.length > 2) texts.push(t);
    }
    const at = texts.findIndex((t) => /^•\s*[123]/.test(t));
    if (at < 0) return '';
    const next = texts[at + 1];
    if (!next || /^\d+[smhdwy]/.test(next)) return '';
    return next;
  };
  let next = document.querySelectorAll('[data-msgkit-al]').length;
  for (const h2 of document.querySelectorAll('h2')) {
    if ((h2.textContent || '').trim() !== 'Feed post') continue;
    const root = rootOf(h2);
    if (!root || root.hasAttribute('data-msgkit-al')) continue;
    const id = String(next++);
    root.setAttribute('data-msgkit-al', id);
    const like = root.querySelector(LIKE);
    const ctrl = root.querySelector(CTRL);
    const a = root.querySelector('a[href*="/in/"], a[href*="/company/"]');
    out.push({
      id,
      author: ((ctrl && ctrl.getAttribute('aria-label')) || '').replace('Open control menu for post by ', '').trim(),
      author_url: a ? (a.href || '').split('?')[0] : '',
      headline: headlineOf(root),
      label: like ? (like.getAttribute('aria-label') || '') : '',
    });
  }
  return out;
}"""

# Runs in the page's own world (isolated_context=False): a post's URN lives only in the React fiber props that
# LinkedIn stores on the DOM nodes, which the tool's default isolated world cannot see. Starts at the post's
# control-menu button, climbs up to 6 elements and 25 fibers, and returns the first activity/ugcPost/share URN.
POST_URN_JS = r"""(id) => {
  const root = document.querySelector('[data-msgkit-al="' + id + '"]');
  const el = root && root.querySelector('button[aria-label^="Open control menu for post by"]');
  if (!el) return null;
  const URN = /urn:li:(?:activity|ugcPost|share|groupPost):[\d-]+/;
  let node = el;
  for (let i = 0; i < 6 && node; i++) {
    const key = Object.keys(node).find((k) => k.startsWith('__reactFiber'));
    if (key) {
      let fiber = node[key];
      for (let d = 0; d < 25 && fiber; d++) {
        const props = fiber.memoizedProps;
        if (props) {
          let text = '';
          try { text = JSON.stringify(props); } catch (_) { text = ''; }
          const m = text.match(URN);
          if (m) return m[0];
        }
        fiber = fiber.return;
      }
    }
    node = node.parentElement;
  }
  return null;
}"""

# Puts the post in the middle of the window (a sticky header can cover a button at the edge).
CENTER_JS = r"""(id) => {
  const root = document.querySelector('[data-msgkit-al="' + id + '"]');
  const b = root && root.querySelector('button[aria-label^="Reaction button state:"]');
  if (!b) return false;
  b.scrollIntoView({ behavior: 'instant', block: 'center' });
  return true;
}"""

# The Like button's label, or null when the post is no longer on the page.
LABEL_JS = r"""(id) => {
  const root = document.querySelector('[data-msgkit-al="' + id + '"]');
  const b = root && root.querySelector('button[aria-label^="Reaction button state:"]');
  return b ? (b.getAttribute('aria-label') || '') : null;
}"""

# The results scroll inside an inner container, not the window.
SCROLL_JS = r"""() => {
  const feed = document.getElementById('workspace') || document.querySelector('main[id]') || document.scrollingElement;
  if (feed) feed.scrollBy({ top: 800, behavior: 'smooth' });
  else window.scrollBy({ top: 800, behavior: 'smooth' });
}"""

HAS_POSTS_JS = r"""() => Array.from(document.querySelectorAll('h2')).some((h) => (h.textContent || '').trim() === 'Feed post')"""

PAGE_TEXT_JS = (
    "() => (document.querySelector('main') || document.body || {}).innerText || ''"
)


def _is_liked(label: str | None) -> bool:
    return bool(label) and not label.endswith(NO_REACTION)


async def _random_pause(lo: float, hi: float) -> None:
    await asyncio.sleep(random.uniform(lo, hi))


async def run_autolike(
    page: Any,
    *,
    likes_per_min: float = 4,
    max_likes: int = 40,
    max_seconds: float = 1500,
    blacklist: set[str] | frozenset[str] = frozenset(),
    dry_run: bool = False,
    pause: Callable[[float, float], Awaitable[None]] = _random_pause,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Like posts on the open results page until a stop rule fires.

    Returns {likes, seen, already_liked, skipped_blacklisted, failed, stopped_reason, seconds}. ``likes`` holds
    {liked_at, author, author_url, headline, post_url} for each post liked, in order. ``stopped_reason`` is:
      max_likes  the cap was reached
      limit      max_seconds ran out
      end        six scrolls in a row showed no new post
      empty      the page showed no posts at the start (not signed in, blocked, or no results)
    With ``dry_run`` nothing is pressed: the posts that would be liked are reported (up to max_likes), unpaced.
    """
    started = clock()
    gap = 60.0 / max(0.1, likes_per_min)
    blocked = {k.lower() for k in blacklist}
    likes: list[dict[str, Any]] = []
    seen = already = skipped = failed = 0
    queue: list[dict[str, Any]] = []
    empty_scrolls = 0
    reason = ""

    def result(why: str, **extra: Any) -> dict[str, Any]:
        return {
            "likes": likes,
            "seen": seen,
            "already_liked": already,
            "skipped_blacklisted": skipped,
            "failed": failed,
            "stopped_reason": why,
            "dry_run": dry_run,
            "seconds": round(clock() - started, 1),
            **extra,
        }

    # The first posts take a moment to render.
    first_wait = 20.0
    waited = 0.0
    while not await page.evaluate(HAS_POSTS_JS):
        if waited >= first_wait:
            text = ""
            try:
                text = (await page.evaluate(PAGE_TEXT_JS)) or ""
            except Exception:
                pass
            return result("empty", empty_text=text[:600])
        await pause(1.0, 1.0)
        waited += 1.0

    while True:
        if len(likes) >= max_likes:
            reason = "max_likes"
            break
        if clock() - started >= max_seconds:
            reason = "limit"
            break

        if not queue:
            new = await page.evaluate(COLLECT_JS)
            seen += len(new)
            for p in new:
                if not p.get("label"):
                    continue
                if _is_liked(p["label"]):
                    already += 1
                elif author_key(p.get("author_url")) in blocked:
                    skipped += 1
                else:
                    queue.append(p)
            if not queue:
                empty_scrolls = empty_scrolls + 1 if not new else 0
                if empty_scrolls >= MAX_EMPTY_SCROLLS:
                    reason = "end"
                    break
                await page.evaluate(SCROLL_JS)
                await pause(2.5, 3.5)
                continue
            empty_scrolls = 0

        post = queue.pop(0)
        pid = post["id"]
        # A stale entry (the page re-rendered, or the post was liked meanwhile) is skipped.
        label = await page.evaluate(LABEL_JS, pid)
        if label is None or _is_liked(label):
            continue

        if dry_run:
            likes.append(_record(post, ""))
            continue

        try:
            await page.evaluate(CENTER_JS, pid)
            await pause(0.4, 0.9)
            post_url = ""
            try:
                urn = await page.evaluate(POST_URN_JS, pid, isolated_context=False)
                if urn:
                    post_url = f"https://www.linkedin.com/feed/update/{urn}/"
            except Exception:
                post_url = ""
            btn = page.locator(
                f'[data-msgkit-al="{pid}"] button[aria-label^="Reaction button state:"]'
            ).first
            await btn.click(timeout=5000)
            await pause(0.8, 1.4)
            after = await page.evaluate(LABEL_JS, pid)
        except Exception:
            failed += 1
            await pause(gap * 0.85, gap * 1.2)
            continue
        if _is_liked(after):
            likes.append(_record(post, post_url))
        else:
            failed += 1
        # The gap starts after the click, with a little spread so the pace is not a metronome.
        await pause(gap * 0.85, gap * 1.2)

    return result(reason)


def _record(post: dict[str, Any], post_url: str) -> dict[str, Any]:
    return {
        "liked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "author": post.get("author") or "",
        "author_url": post.get("author_url") or "",
        "headline": post.get("headline") or "",
        "post_url": post_url,
    }
