"""
Auto Like: like the newest posts of the people you follow, or of your 1st connections (fork-only).

A port of the msgkit Chrome extension's Auto Like (autolike_content.js): open LinkedIn's post search
(posted by "following" and/or "first", newest first), read the posts on the page, press Like on each one
that is not liked yet, at a steady pace, and scroll for more until a stop rule fires: ``max_likes`` reached,
``max_seconds`` used, or six scrolls in a row that load no new post (the end of the results).

The caller passes the Like Blacklist as ``blacklist`` (keys like ``in/some-slug`` or ``company/some-slug``);
posts by those authors are counted and never liked. It can also leave out company-page posts, plain reposts
(a repost without the reposter's own words), posts older than ``max_age_days`` and posts that contain a skip
word. Each post it likes is returned with what was read of it (text, age, counts, images), so the server can
store it with the other posts.

The loop is plain Python over a ``page``, so a test can run it on a page shaped like the results. The browser
programs below are ports of the extension's post-root, author, headline and URN readers. A like is counted only
after the button's label changed; a press that changed nothing is counted as ``failed``.
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from datetime import datetime, timedelta, timezone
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
  // Every visible piece of text in the post, in order.
  const linesOf = (root) => {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const texts = [];
    let node;
    while ((node = walker.nextNode())) {
      const t = (node.textContent || '').replace(/\u200b/g, '').trim();
      if (t) texts.push(t);
    }
    return texts;
  };
  // The headline is the text right after the badge that says how the author relates to you ("• 1st",
  // "• 2nd", "• Following"). A company or page post has no badge, so it has no headline.
  const badgeOf = (texts) => {
    const t = texts.find((x) => /^•\s*(1st|2nd|3rd|Following|\d)/i.test(x));
    return t ? t.replace(/^•\s*/, '').trim() : '';
  };
  const headlineOf = (texts) => {
    const at = texts.findIndex((t) => /^•\s*(1st|2nd|3rd|Following|\d)/i.test(t));
    if (at < 0) return '';
    const next = texts[at + 1];
    if (!next || /^\d+\s?(s|m|h|d|w|mo|yr|y)\b/i.test(next)) return '';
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
    const texts = linesOf(root);
    // The post's own words sit in an "expandable-text-box" whose full text is in the page even behind "...more".
    // A repost with the reposter's words has a second box (the original's).
    const boxes = Array.from(root.querySelectorAll('[data-testid="expandable-text-box"]'))
      .map((e) => (e.innerText || '').trim());
    const reposted = texts.slice(0, 8).some((t) => /\breposted( this)?$/i.test(t));
    const age = texts.find((t) => /^\d+\s?(s|m|h|d|w|mo|yr|y)\b/i.test(t)) || '';
    const rIdx = texts.findIndex((t) => /^reactions?$/i.test(t));
    const reactions = rIdx > 0 ? parseInt(texts[rIdx - 1].replace(/[^\d]/g, ''), 10) : NaN;
    const cm = texts.map((t) => t.match(/^([\d,]+)\s+comments?$/i)).find((m) => m);
    out.push({
      id,
      author: ((ctrl && ctrl.getAttribute('aria-label')) || '').replace('Open control menu for post by ', '').trim(),
      author_url: a ? (a.href || '').split('?')[0] : '',
      headline: headlineOf(texts),
      degree: badgeOf(texts),
      label: like ? (like.getAttribute('aria-label') || '') : '',
      text: boxes.length ? boxes[0] : '',
      repost: reposted ? (boxes.length >= 2 ? 'quote' : 'plain') : '',
      age_label: age.replace(/\s*•.*$/, '').trim(),
      reactions: Number.isNaN(reactions) ? null : reactions,
      comments: cm ? parseInt(cm[1].replace(/,/g, ''), 10) : null,
      images: Array.from(root.querySelectorAll('img')).map((i) => i.src).filter((u) => /feedshare|articleshare/.test(u)).slice(0, 4),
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


_AGE_RE = re.compile(r"^(\d+)\s?(s|m|h|d|w|mo|yr|y)\b", re.I)
_AGE_DAYS = {
    "s": 1 / 86400,
    "m": 1 / 1440,
    "h": 1 / 24,
    "d": 1,
    "w": 7,
    "mo": 30,
    "yr": 365,
    "y": 365,
}


def age_days(label: str | None) -> float | None:
    """How old a post is, in days, from LinkedIn's age label ("14h", "3d", "1w", "2mo"); None when unreadable."""
    m = _AGE_RE.match((label or "").strip())
    return int(m.group(1)) * _AGE_DAYS[m.group(2).lower()] if m else None


def skip_reason(
    post: dict[str, Any],
    *,
    like_company_posts: bool,
    like_plain_reposts: bool,
    max_age_days: int,
    skip_words: list[str],
) -> str:
    """Why a post is not liked, as company / repost / old / word; "" when it passes. A post whose age cannot be
    read is not called old."""
    if (
        author_key(post.get("author_url")).startswith("company/")
        and not like_company_posts
    ):
        return "company"
    if post.get("repost") == "plain" and not like_plain_reposts:
        return "repost"
    if max_age_days > 0:
        days = age_days(post.get("age_label"))
        if days is not None and days > max_age_days:
            return "old"
    text = (post.get("text") or "").lower()
    if text and any(w and w in text for w in skip_words):
        return "word"
    return ""


async def _random_pause(lo: float, hi: float) -> None:
    await asyncio.sleep(random.uniform(lo, hi))


async def run_autolike(
    page: Any,
    *,
    likes_per_min: float = 4,
    max_likes: int = 40,
    max_seconds: float = 1500,
    blacklist: set[str] | frozenset[str] = frozenset(),
    like_company_posts: bool = False,
    like_plain_reposts: bool = False,
    max_age_days: int = 0,
    skip_words: list[str] | None = None,
    dry_run: bool = False,
    pause: Callable[[float, float], Awaitable[None]] = _random_pause,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Like posts on the open results page until a stop rule fires.

    Returns {likes, seen, already_liked, skipped_blacklisted, skipped_keys, skipped_filtered, skipped_by,
    failed, stopped_reason, seconds}. ``likes`` holds {liked_at, author, author_url, headline, degree, post_url, text,
    posted_at, age_label, reactions, comments, images, repost} for each post liked, in order. ``skipped_keys``
    counts the blacklist hits per author key; ``skipped_by`` counts the filtered posts per reason (company,
    repost, old, word). ``max_age_days`` 0 means any age; ``skip_words`` match anywhere in the post's text,
    in any case. ``stopped_reason`` is:
      max_likes  the cap was reached
      limit      max_seconds ran out
      end        six scrolls in a row showed no new post
      empty      the page showed no posts at the start (not signed in, blocked, or no results)
    With ``dry_run`` nothing is pressed: the posts that would be liked are reported (up to max_likes), unpaced.
    """
    started = clock()
    gap = 60.0 / max(0.1, likes_per_min)
    blocked = {k.lower() for k in blacklist}
    words = [w.strip().lower() for w in (skip_words or []) if w and w.strip()]
    skipped_keys: dict[str, int] = {}
    skipped_by: dict[str, int] = {}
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
            "skipped_keys": skipped_keys,
            "skipped_filtered": sum(skipped_by.values()),
            "skipped_by": skipped_by,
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
            except Exception:  # noqa: BLE001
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
                    k = author_key(p.get("author_url"))
                    skipped_keys[k] = skipped_keys.get(k, 0) + 1
                elif why := skip_reason(
                    p,
                    like_company_posts=like_company_posts,
                    like_plain_reposts=like_plain_reposts,
                    max_age_days=max_age_days,
                    skip_words=words,
                ):
                    skipped_by[why] = skipped_by.get(why, 0) + 1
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
            except Exception:  # noqa: BLE001
                post_url = ""
            btn = page.locator(
                f'[data-msgkit-al="{pid}"] button[aria-label^="Reaction button state:"]'
            ).first
            await btn.click(timeout=5000)
            await pause(0.8, 1.4)
            after = await page.evaluate(LABEL_JS, pid)
        except Exception:  # noqa: BLE001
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
    now = datetime.now(timezone.utc)
    days = age_days(post.get("age_label"))
    return {
        "liked_at": now.isoformat(timespec="seconds"),
        "author": post.get("author") or "",
        "author_url": post.get("author_url") or "",
        "headline": post.get("headline") or "",
        "degree": post.get("degree") or "",
        "post_url": post_url,
        "text": post.get("text") or "",
        "age_label": post.get("age_label") or "",
        "posted_at": (now - timedelta(days=days)).isoformat(timespec="seconds")
        if days is not None
        else "",
        "reactions": post.get("reactions"),
        "comments": post.get("comments"),
        "images": post.get("images") or [],
        "repost": post.get("repost") or "",
    }
