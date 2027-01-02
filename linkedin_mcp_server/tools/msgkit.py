"""
msgkit lead-enrichment tools (fork-only: github.com/lovestaco/linkedin-mcp-server).

Built for msgkit-server's workers, which call them directly over stdio with no
LLM in between. Each tool opens exactly one LinkedIn page and returns small,
structured data instead of the whole page text:

- msgkit_person_activity: /in/<user>/recent-activity/all/ only (no main profile
  load), the newest posts with their text, and each post's share link read
  through its own "Copy link to post" menu item.
- msgkit_person_tab: /in/<user>/recent-activity/reactions/ or /comments/, the newest
  cards' visible lines (when they last reacted or commented).
- msgkit_person_company: /in/<user>/details/experience/, for the current company link.
- msgkit_company_people: a company's People page with one function filter, for its headcount.
- msgkit_company_leaders: the same page, plus every person card in its member list
  (name, headline, profile link), read by scrolling the list to its end.
- msgkit_account: who this browser is logged in as, and whether it is Premium.
- msgkit_dm_check: read-only check of one person before a DM is prepared (degree, URN,
  existing conversation); sends nothing.
- msgkit_autolike: like the newest posts of the people you follow and/or 1st connections, from LinkedIn's
  post search, at a steady pace and up to a cap (a port of the extension's Auto Like).
- msgkit_connect: send one connection request (no note unless given) on a single
  profile view, and read the profile-tracking fields off that same page.

Copying a link never touches the machine's clipboard: the page's own
navigator.clipboard.writeText is replaced in the page's main world before the
menu item is clicked, and the copied text is read back from there.
"""

import asyncio
import logging
import random
import re
import time
from typing import Annotated, Any, Literal
from urllib.parse import quote_plus

from fastmcp import Context, FastMCP
from pydantic import Field

from linkedin_mcp_server.config.schema import DEFAULT_TOOL_TIMEOUT_SECONDS
from linkedin_mcp_server.dependencies import get_ready_extractor, tool_errors
from linkedin_mcp_server.linkedin import connection
from linkedin_mcp_server.linkedin.identifiers import normalize_person_identifier
from linkedin_mcp_server.tools.msgkit_autolike import (
    run_autolike,
    search_url as autolike_search_url,
)
from linkedin_mcp_server.tools.msgkit_connections import (
    CONNECTIONS_URL,
    list_connections,
)
from linkedin_mcp_server.tools.msgkit_inbox import register_inbox_tool
from linkedin_mcp_server.tools.msgkit_profile import build_fields

logger = logging.getLogger(__name__)

_CARD = 'main [componentkey^="update-card-focus"]'

# Per card, for the like-first step: visible lines, how many author headers it holds
# (a second one marks a repost with thoughts), the post's permalink and the Like
# button's label ("Reaction button state: no reaction" until pressed).
_LIKE_CARDS_JS = r"""(limit) => {
  const cards = [...document.querySelectorAll('main [componentkey^="update-card-focus"]')].slice(0, limit);
  return cards.map((c, i) => {
    const lines = (c.innerText || '').split('\n').map(s => s.trim()).filter(s => s && s !== '\u200b');
    const a = c.querySelector('a[href*="/feed/update/urn:li:"]');
    const b = c.querySelector('button[aria-label^="Reaction button state:"]');
    const headers = lines.filter(l => /^\d+\s?(s|m|h|d|w|mo|yr|y)$/.test(l) || /^\d+\s?(s|m|h|d|w|mo|yr|y)\s/.test(l)).length;
    return {
      index: i, lines: lines.slice(0, 14), headers,
      post_url: a ? (a.getAttribute('href') || '').split('?')[0] : null,
      like_label: b ? b.getAttribute('aria-label') : null,
    };
  });
}"""


_NOT_THEIRS_RE = re.compile(
    r"(reposted|likes this|loves this|celebrates this|supports this|commented on this|replied to a comment|finds this)",
    re.I,
)


def _pick_like_card(
    cards: list[dict[str, Any]], max_age_days: int = 0
) -> dict[str, Any] | None:
    """The first card that is the person's own post (not a repost, not a reaction of theirs) and has a Like
    button; when max_age_days > 0 it must also be at most that old. Returns the card plus its age label."""
    for c in cards:
        head = (c.get("lines") or [])[:8]
        if any(_NOT_THEIRS_RE.search(line) for line in head):
            continue  # someone else's post they reposted or reacted to
        if c.get("headers", 0) > 1:
            continue  # an embedded original: a repost with thoughts
        if not c.get("like_label"):
            continue
        age = next(
            (x for x in head if re.match(r"^\d+\s?(s|m|h|d|w|mo|yr|y)\b", x)), None
        )
        if max_age_days > 0:
            days = _age_days(age) if age else None
            if days is None or days > max_age_days:
                continue
        return {**c, "age": age.split()[0] if age else "?"}
    return None


def _age_days(label: str) -> float | None:
    m = re.match(r"^(\d+)\s?(s|m|h|d|w|mo|yr|y)\b", label.strip())
    if not m:
        return None
    n = int(m.group(1))
    return (
        n
        * {
            "s": 1 / 86400,
            "m": 1 / 1440,
            "h": 1 / 24,
            "d": 1,
            "w": 7,
            "mo": 30,
            "yr": 365,
            "y": 365,
        }[m.group(2)]
    )


# Per card: visible lines (for author/age/counts), the post text, and the link
# to an embedded original post (present on reposts).
_CARDS_JS = r"""(limit) => {
  const cards = [...document.querySelectorAll('main [componentkey^="update-card-focus"]')].slice(0, limit);
  return cards.map((c, i) => {
    const lines = (c.innerText || '').split('\n').map(s => s.trim())
      .filter(s => s && s !== '​');
    const box = c.querySelector('[data-testid="expandable-text-box"]');
    const orig = c.querySelector('a[href*="/feed/update/"]');
    const actors = [...c.querySelectorAll('a[href*="/in/"], a[href*="/company/"]')]
      .map(a => (a.getAttribute('href') || '').split('?')[0])
      .filter((h, j, all) => h && all.indexOf(h) === j).slice(0, 4);
    // The card's embed (an article, a blog, any outside link): links outside the
    // post's own text that are not a person, company, post, hashtag or search.
    const links = [];
    for (const a of c.querySelectorAll('a[href]')) {
      if (box && box.contains(a)) continue;
      let u;
      try { u = new URL(a.href, location.href); } catch (e) { continue; }
      const li = /(^|\.)linkedin\.com$/.test(u.hostname);
      if (li && !/^\/(pulse|newsletters|events)\//.test(u.pathname)) continue;
      if (!/^https?:$/.test(u.protocol)) continue;
      const href = li ? u.origin + u.pathname : u.href;
      const title = (a.innerText || '').split('\n').map(t => t.trim()).filter(Boolean)[0] || '';
      const seen = links.find(l => l.url === href);
      if (seen) { if (!seen.title && title) seen.title = title; continue; }
      if (links.length < 3) links.push({ url: href, title });
    }
    // The post's own pictures (a photo, a document's pages): LinkedIn CDN links, as
    // shown (signed; they expire after a few weeks). Not avatars or logos.
    const images = [];
    for (const im of c.querySelectorAll('img')) {
      const src = im.currentSrc || im.src || '';
      if (!/^https:\/\/media\.licdn\.com\/dms\/image\//.test(src)) continue;
      if (/profile-displayphoto|company-logo|_logo|-logo/i.test(src)) continue;
      if (/^View (.+ profile|company)/i.test(im.alt || '')) continue;
      const w = Math.max(im.naturalWidth || 0, Math.round(im.getBoundingClientRect().width));
      if (w && w < 150) continue;
      if (!images.includes(src) && images.length < 4) images.push(src);
    }
    return {
      index: i,
      lines: lines.slice(0, 60),
      text: box ? (box.innerText || box.textContent || '').replace(/\s*…\s*more\s*$/, '').trim() : '',
      original_post_url: orig ? (orig.getAttribute('href') || '').split('?')[0] : null,
      actor_links: actors,
      links,
      images,
    };
  });
}"""

# The person's follower count from the card above the first post, as "4,321 followers".
# LinkedIn shows "Followers" with the number on the next line, or both on one line.
_FOLLOWERS_JS = r"""() => {
  const lines = (document.body ? document.body.innerText : '').split('\n').map(s => s.trim()).filter(Boolean);
  for (let i = 0; i < lines.length; i++) {
    const l = lines[i];
    if (l === 'Feed post') break;
    if (/^[\d.,]+\s*[KkMm]?\s+followers?$/i.test(l)) return l;
    const next = lines[i + 1] || '';
    if (/^followers?$/i.test(l) && /^\d[\d.,]*\s*[KkMm]?$/.test(next)) return next + ' followers';
  }
  return null;
}"""

# Visible lines of the newest cards on a Reactions or Comments tab.
_TAB_CARDS_JS = r"""(limit) => {
  const cards = [...document.querySelectorAll('main [componentkey^="update-card-focus"]')].slice(0, limit);
  return cards.map((c, i) => ({
    index: i,
    lines: (c.innerText || '').split('\n').map(s => s.trim()).filter(s => s && s !== '\u200b').slice(0, 80),
  }));
}"""

_TAB_STATE_JS = r"""() => {
  if (document.querySelector('main [componentkey^="update-card-focus"]')) return 'cards';
  const t = (document.querySelector('main') || {}).innerText || '';
  return /Nothing to see for now/i.test(t) ? 'empty' : 'none';
}"""

_INSTALL_COPY_HOOK_JS = r"""() => {
  if (window.__msgkitCopyHook) { window.__msgkitCopied = []; return true; }
  window.__msgkitCopied = [];
  const keep = t => { window.__msgkitCopied.push(String(t)); return Promise.resolve(); };
  try { navigator.clipboard.writeText = keep; } catch (e) {}
  try { Object.defineProperty(navigator.clipboard, 'writeText', { value: keep, configurable: true }); } catch (e) {}
  window.__msgkitCopyHook = true;
  return true;
}"""

_TAKE_COPIED_JS = r"""() => { const v = window.__msgkitCopied || []; window.__msgkitCopied = []; return v; }"""

# How long the "..." menu may take to load, how long the short link may take after the
# click, and how long the whole card loop may run (the tool itself has 600 s).
_MENU_ITEM_TIMEOUT_MS = 15000
_COPY_WAIT_S = 20.0
_COPY_BUDGET_S = 300.0

_EXPERIENCE_JS = r"""() => {
  const main = document.querySelector('main');
  if (!main) return { entries: [] };
  // Experience entries in page order: one per company link (newest first),
  // with the visible lines of that entry (company, title, dates).
  const byHref = new Map();
  for (const a of main.querySelectorAll('a[href*="/company/"], a[href*="/school/"]')) {
    const href = (a.getAttribute('href') || '').split('?')[0];
    if (!href) continue;
    const lines = (a.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
    if (!byHref.has(href)) byHref.set(href, []);
    byHref.get(href).push(...lines);
  }
  const entries = [...byHref.entries()].slice(0, 6).map(([url, lines]) => ({
    url, lines: [...new Set(lines)].slice(0, 12),
  }));
  return { entries };
}"""

_ACCOUNT_JS = r"""() => {
  const body = document.body ? document.body.innerText : '';
  const notPremium = /Try Premium|Reactivate Premium|Retry Premium|Get Premium/i.test(body);
  const premiumIcon = document.querySelectorAll('[aria-label="Premium" i], [alt="Premium" i]').length > 0;
  const main = document.querySelector('main');
  const nameEl = main && (main.querySelector('h1') || main.querySelector('h2'));
  return {
    name: nameEl ? nameEl.innerText.trim() : null,
    profile_url: location.href.split('?')[0],
    premium: notPremium ? false : (premiumIcon ? true : null),
  };
}"""


_PEOPLE_JS = r"""() => {
  const m = document.querySelector('main');
  const text = m ? m.innerText : '';
  // The company's numeric id: its own "<size> employees" link searches
  // currentCompany=["<id>"] (a "connections work here" link may name another).
  let id = null;
  for (const a of document.querySelectorAll('a[href*="currentCompany"]')) {
    const mm = decodeURIComponent(a.href).match(/currentCompany=\["?(\d+)/);
    if (mm && /employees/i.test(a.innerText || '')) { id = mm[1]; break; }
  }
  const slug = (location.pathname.match(/\/company\/([^/]+)/) || [])[1] || null;
  return {
    text,
    company_id: id,
    slug,
    // A narrow window draws the insight cards as a carousel ("Page 1 of 6"),
    // so "What they do" is not on screen. With the function filter in the
    // address, "N associated members" is that function's headcount anyway.
    ready: /associated members?/i.test(text) && (/What they do/i.test(text) ||
      (/facetCurrentFunction=/.test(location.search) && /Page 1 of \d+/i.test(text) && /Where they live/i.test(text))),
    // What the page showed instead, for the failure note: its title, where it
    // ended up (a redirect), and the body when there is no <main>.
    title: document.title,
    at: location.href,
    body: m ? '' : (document.body ? document.body.innerText : '').slice(0, 1500),
  };
}"""

# The people cards on a company People page (each a [role=listitem] with the person's /in/ link): name, the
# connection degree ("· 2nd"), and the headline, which is the line after the degree. Out-of-network members show
# as "LinkedIn Member" with no link; they are only counted. The page scrolls inside main#workspace, not the window.
_PEOPLE_LIST_JS = r"""() => {
  const root = document.querySelector('main#workspace') || document.querySelector('main') || document.body;
  const degRe = /^·?\s*(1st|2nd|3rd\+?)$/i;
  const people = [];
  const seen = new Set();
  let hidden = 0;
  // The member list is the [role=list] with the most person cards; the sidebar's "People also follow" cards are
  // list items too, and one of them can link to a person ("Chandru & 2 others follow this page").
  const personItems = l => [...l.querySelectorAll('[role="listitem"]')].filter(i => i.querySelector('a[href*="/in/"]')).length;
  let list = null, best = 0;
  for (const l of root.querySelectorAll('[role="list"]')) {
    const n = personItems(l);
    if (n > best) { best = n; list = l; }
  }
  for (const item of (list || root).querySelectorAll('[role="listitem"]')) {
    const lines = (item.innerText || '').split('\n').map(s => s.trim()).filter(s => s && s !== '​');
    const a = item.querySelector('a[href*="/in/"]');
    if (!a) {
      if (lines[0] === 'LinkedIn Member') hidden++;
      continue;
    }
    const m = (a.getAttribute('href') || '').match(/linkedin\.com\/in\/([^/?#]+)/) || (a.href || '').match(/linkedin\.com\/in\/([^/?#]+)/);
    if (!m) continue;
    const url = 'https://www.linkedin.com/in/' + m[1];
    if (seen.has(url)) continue;
    seen.add(url);
    const di = lines.findIndex(l => degRe.test(l));
    const name = (di > 0 ? lines[0] : (lines[0] || '')).replace(/\s*·\s*(1st|2nd|3rd\+?)$/i, '').trim();
    let headline = '';
    if (di >= 0) headline = lines[di + 1] || '';
    else if (lines.length > 1) headline = lines[1];
    if (/^(based on your profile|message|follow|connect)$/i.test(headline)) headline = '';
    people.push({ url, name, degree: di >= 0 ? lines[di].replace(/^·\s*/, '') : '', headline });
  }
  // Some accounts still get the older People page: each card is a section with .org-people-profile-card__profile-info
  // and no list roles; name, degree and headline sit in the artdeco-entity-lockup parts.
  if (!people.length && !hidden) {
    const txt = e => e ? (e.innerText || '').replace(/\s+/g, ' ').trim() : '';
    for (const card of root.querySelectorAll('.org-people-profile-card__profile-info')) {
      const name = txt(card.querySelector('.artdeco-entity-lockup__title'));
      const a = card.querySelector('a[href*="/in/"]');
      const m = a && (a.href || '').match(/linkedin\.com\/in\/([^/?#]+)/);
      if (!m) {
        if (/^LinkedIn Member$/i.test(name)) hidden++;
        continue;
      }
      const url = 'https://www.linkedin.com/in/' + m[1];
      if (seen.has(url)) continue;
      seen.add(url);
      const deg = (txt(card.querySelector('.artdeco-entity-lockup__degree')).match(/(1st|2nd|3rd\+?)/i) || [''])[0];
      people.push({ url, name, degree: deg, headline: txt(card.querySelector('.artdeco-entity-lockup__subtitle')) });
    }
  }
  const more = [...root.querySelectorAll('button')].find(b => /^show more results$/i.test((b.innerText || '').trim()));
  const atEnd = root.scrollHeight - root.scrollTop - root.clientHeight < 40;
  return { people, hidden, more: !!more, at_end: atEnd };
}"""

_SHOW_MORE_JS = r"""() => {
  const root = document.querySelector('main#workspace') || document.querySelector('main') || document.body;
  const b = [...root.querySelectorAll('button')].find(b => /^show more results$/i.test((b.innerText || '').trim()));
  if (!b) return false;
  b.scrollIntoView({ block: 'center' });
  b.click();
  return true;
}"""

_SCROLL_LIST_JS = r"""(dy) => {
  const root = document.querySelector('main#workspace');
  if (root && root.scrollHeight > root.clientHeight) { root.scrollBy(0, dy); return root.scrollTop; }
  window.scrollBy(0, dy);
  return window.scrollY;
}"""


async def _wait_people_ready(page: Any) -> dict[str, Any]:
    """Poll a company People page until its insights have rendered (at most 45s), nudging the lazy cards."""
    info: dict[str, Any] = {}
    # 45s: on a slow laptop the insights take over 20s to appear.
    deadline = asyncio.get_running_loop().time() + 45
    while True:
        await _pause(1.2, 2.0)
        info = await page.evaluate(_PEOPLE_JS)
        if info.get("ready") or asyncio.get_running_loop().time() > deadline:
            return info
        # The insights cards render lazily: nudge the page.
        await page.mouse.wheel(0, random.randint(500, 900))


async def _read_people_list(
    page: Any, max_people: int, max_seconds: float
) -> dict[str, Any]:
    """Scroll a People page's member list to its end (clicking "Show more results" when LinkedIn shows it) and read
    every card. Stops when the list stops growing, at max_people, or after max_seconds."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_seconds
    got = await page.evaluate(_PEOPLE_LIST_JS)
    still = scrolls = clicks = 0
    while len(got["people"]) < max_people and loop.time() < deadline:
        before = len(got["people"])
        if got.get("more"):
            if await page.evaluate(_SHOW_MORE_JS):
                clicks += 1
                await _pause(1.5, 2.8)
        else:
            await page.evaluate(_SCROLL_LIST_JS, random.randint(900, 1600))
            scrolls += 1
            await _pause(0.9, 1.8)
        got = await page.evaluate(_PEOPLE_LIST_JS)
        if len(got["people"]) > before or got.get("more"):
            still = 0
            continue
        still += 1
        # At the bottom with nothing new three times running: the list is complete.
        if got.get("at_end") and still >= 3:
            break
        if still >= 8:
            break
    people = got["people"][:max_people]
    return {
        "people": people,
        "hidden_members": got.get("hidden", 0),
        "complete": len(got["people"]) < max_people and loop.time() < deadline,
        "scrolls": scrolls,
        "show_more_clicks": clicks,
    }


# One profile page: everything msgkit_connect needs to fill the profile-tracking
# fields. The Experience card is lazy, so it is scrolled into view and polled
# until it has text (the extension's PT button does the same), then the page is
# scrolled back to the top where the action buttons are.
_PROFILE_JS = r"""async () => {
  const sections = [...document.querySelectorAll('[componentkey^="com.linkedin.sdui.profile.card"]')]
    .map(e => e.closest('section')).filter(Boolean);
  const h2 = sections[1] && sections[1].querySelector('h2');
  let exp = document.querySelector('[id^="profileCardsExperienceOnly"]');
  let expText = '', expUrl = null;
  if (exp) {
    exp.scrollIntoView({ block: 'center' });
    for (let i = 0; i < 18; i++) {
      exp = document.querySelector('[id^="profileCardsExperienceOnly"]');
      if (exp && (exp.innerText || '').trim()) break;
      await new Promise(r => setTimeout(r, 400));
    }
    if (exp) {
      expText = exp.innerText || '';
      const a = exp.querySelector('a[href*="/company/"]');
      expUrl = a ? a.href.split('?')[0] : null;
    }
    window.scrollTo(0, 0);
  }
  // The top card's Message button: the first visible messaging link in the page's main part
  // (the people-also-viewed cards come later in the page).
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const msg = [...document.querySelectorAll('main a[href*="/messaging/thread/"], main a[href*="/messaging/compose/"]')].filter(vis)[0];
  return {
    name: h2 ? h2.innerText : null,
    message_url: msg ? msg.href : null,
    title: document.title,
    text: document.body ? document.body.innerText : '',
    experience_text: expText,
    experience_company_url: expUrl,
  };
}"""

# The profile's own Connect control (checked on live pages, 2026-11):
#   * visible in the top card's button row:
#       <a componentkey="ConnectButtonstate:invitation:urn:li:member:<id>_connect"
#          aria-label="Invite <Name> to connect" href="https://www.linkedin.com/">
#   * or, on profiles whose primary buttons are Follow / Message, a menu item in
#     the three-dots menu: <a role="menuitem" componentkey="ConnectButton...">.
# Neither has a /preload/custom-invite/ address, so the stock invite-anchor signal
# misses both (and its Pending signal, a labelled link in the row, fires on the
# Connect link itself). The page draws the top card twice (one copy hidden), and
# the people-also-viewed cards carry the same control for other people, so only
# VISIBLE controls in the top card's row count. The match is tagged so the click
# targets exactly it.
#   mode "top":  Connect in the top card's row
#   mode "more": tag the top card's More button
#   mode "menu": Connect inside the open More menu
_CONNECT_JS = r"""(mode) => {
  document.querySelectorAll('[data-msgkit-connect],[data-msgkit-more]').forEach(e => {
    e.removeAttribute('data-msgkit-connect'); e.removeAttribute('data-msgkit-more');
  });
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const main = document.querySelector('main');
  if (!main) return { found: false };
  const sections = [...document.querySelectorAll('[componentkey^="com.linkedin.sdui.profile.card"]')]
    .map(e => e.closest('section')).filter(Boolean);
  const h2 = sections[1] && sections[1].querySelector('h2');
  const name = h2 ? h2.innerText.trim().toLowerCase() : '';
  // The top card's More control. Usually <button aria-label="More">, but on some accounts (seen on
  // 2026-11-21: 15 profiles in a row on one laptop) it is labelled by its text only, or is not a
  // <button>; any visible button-like control whose own label is "More" / "More actions" counts.
  const isMore = e => {
    const a = (e.getAttribute('aria-label') || '').trim();
    return /^more( actions)?$/i.test(a) || (!a && /^more$/i.test((e.innerText || '').trim()));
  };
  const mores = root => [...root.querySelectorAll('button, [role="button"], a')].filter(e => vis(e) && isMore(e));
  // The top card's button row: the smallest ancestor of its Message link that holds the More control.
  let row = null;
  const compose = [...main.querySelectorAll('a[href*="/messaging/compose/"]')].filter(vis)[0];
  for (let el = compose, i = 0; el && i < 6; el = el.parentElement, i++) {
    if (mores(el).length) { row = el; break; }
  }
  const tag = (e, attr) => { e.setAttribute(attr, '1'); return e; };
  // The same ConnectButton control turns into "Pending" once a request is out, and clicking it then
  // opens LinkedIn's Withdraw dialog (on 2026-11-21 a retry withdrew a pending invitation that way).
  // Only a control that says Connect counts; a Pending / Withdraw one means a request is pending.
  const label = e => ((e.getAttribute('aria-label') || '') + ' ' + (e.innerText || '')).trim();
  const isPending = e => /\bpending\b|withdraw/i.test(label(e)) || /_pending$|withdraw/i.test(e.getAttribute('componentkey') || '');
  const isConnect = e => !isPending(e) && (
    /_connect$/.test(e.getAttribute('componentkey') || '') ||
    /^invite .+ to connect$/i.test((e.getAttribute('aria-label') || '').trim()) ||
    /^connect$/i.test((e.innerText || '').trim()) ||
    /\/preload\/custom-invite\//.test(e.getAttribute('href') || ''));
  const controls = root => [...root.querySelectorAll('[componentkey^="ConnectButton"], a[href*="/preload/custom-invite/"]')];
  if (mode === 'menu') {
    for (const m of [...document.querySelectorAll('[role="menu"]')].filter(vis)) {
      const all = controls(m);
      if (all.some(isPending) || [...m.querySelectorAll('[role="menuitem"], a, button')].some(isPending)) return { found: false, pending: true, where: 'menu' };
      const c = all.find(isConnect);
      if (c) { tag(c, 'data-msgkit-connect'); return { found: true, where: 'menu', tag: c.tagName, key: c.getAttribute('componentkey') }; }
    }
    return { found: false, menu_open: [...document.querySelectorAll('[role="menu"]')].some(vis) };
  }
  if (mode === 'more') {
    const more = row && mores(row)[0];
    if (!more) return { found: false };
    tag(more, 'data-msgkit-more');
    return { found: true };
  }
  let pool = [...main.querySelectorAll('[componentkey^="ConnectButton"]')].filter(vis);
  if (row) pool = pool.filter(e => row.contains(e));
  else if (name) pool = pool.filter(e => (e.getAttribute('aria-label') || '').toLowerCase().includes(name));
  else pool = [];
  const rowPending = row && [...row.querySelectorAll('button, a')].filter(vis).some(isPending);
  if (pool.some(isPending) || rowPending) return { found: false, pending: true, where: 'top' };
  pool = pool.filter(isConnect);
  if (!pool.length) return { found: false, row: !!row };
  const hit = tag(pool[0], 'data-msgkit-connect');
  return { found: true, where: 'top', tag: hit.tagName, label: hit.getAttribute('aria-label'), key: hit.getAttribute('componentkey') };
}"""

_CONNECT_TARGET = '[data-msgkit-connect="1"]'
_MORE_TARGET = '[data-msgkit-more="1"]'

# --- direct messages: read-only check of one person before a DM is ever prepared ---
#
# The profile's own "Message" link (checked on live pages, 2026-11): a compose link
# /messaging/compose/?profileUrn=urn:li:fsd_profile:ACoAA...&recipient=... (the second
# compose link, "Say hello", carries a `body` parameter and is skipped). The compose
# page keeps its address but shows an existing conversation inline: the same page held
# 102 msg-s-event nodes for a person with a long thread and 0 for people without one.
_DM_PROFILE_JS = r"""() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const main = document.querySelector('main');
  if (!main) return { ok: false };
  const sections = [...document.querySelectorAll('[componentkey^="com.linkedin.sdui.profile.card"]')]
    .map(e => e.closest('section')).filter(Boolean);
  const h2 = sections[1] && sections[1].querySelector('h2');
  const text = main.innerText || '';
  const d = text.match(/[·•]\s*(1st|2nd|3rd)\b/);
  const links = [...main.querySelectorAll('a[href*="/messaging/compose/"]')].filter(vis)
    .filter(a => { try { return !new URL(a.href).searchParams.has('body'); } catch (e) { return true; } });
  const a = links[0] || null;
  let urn = null;
  if (a) { try { urn = new URL(a.href).searchParams.get('profileUrn'); } catch (e) {} }
  return {
    ok: true,
    name: h2 ? h2.innerText.trim() : null,
    title: document.title,
    degree: d ? d[1] : null,
    compose_url: a ? a.href : null,
    profile_urn: urn,
  };
}"""

# The compose page after it settled: the conversation shown with the composer.
#
# Two layouts exist. The older one tags its messages with msg-s-* classes. The newer one (the
# compose page moves to /messaging/thread/new/?recipientUrns=List(...)) has none of them: the
# messages are flat [role=listitem] rows in the pane that holds the composer and the thread
# header, and the composer sits under <main> with no <form> or dialog around it. Its editor and
# rows render a few seconds after the page, so ``layout`` tells the caller how long to wait
# before it may call a thread empty.
_DM_THREAD_JS = r"""() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const editor = [...document.querySelectorAll('[contenteditable="true"][role="textbox"]')].find(vis) || null;
  let events = document.querySelectorAll('[class*="msg-s-event"]').length;
  const list = document.querySelector('[class*="msg-s-message-list-content"], [class*="msg-s-message-list"]');
  let senders = [...new Set([...document.querySelectorAll('[class*="msg-s-message-group__name"], [class*="msg-s-event-listitem__name"]')]
    .map(e => (e.innerText || '').trim()).filter(Boolean))].slice(0, 6);
  let text = list ? (list.innerText || '').replace(/\n{3,}/g, '\n\n').trim() : '';
  let layout = 'legacy';
  if (!events && editor && !editor.closest('form, dialog, [role="dialog"]')) {
    layout = 'tiptap';
    let pane = editor.parentElement;
    while (pane && pane.tagName !== 'MAIN' && !(pane.querySelector('a[href*="/in/"]') && pane.querySelector('[role="listitem"]'))) {
      pane = pane.parentElement;
    }
    if (pane && pane.tagName !== 'MAIN') {
      const rows = [...pane.querySelectorAll('[role="listitem"]')].filter(r => vis(r) && !r.contains(editor));
      events = rows.length;
      senders = [...new Set(rows.flatMap(r => [...r.querySelectorAll('a[href*="/in/"]')])
        .map(a => (a.innerText || '').trim().split('\n')[0]).filter(Boolean))].slice(0, 6);
      text = rows.map(r => (r.innerText || '').trim()).filter(Boolean).join('\n\n').replace(/\n{3,}/g, '\n\n');
    }
  }
  return {
    events,
    composer: !!(editor || document.querySelector('.msg-form__contenteditable')),
    layout,
    senders,
    text: text.slice(-3500),
    path: location.pathname,
  };
}"""


_INVITE_ANCHOR = 'a[href*="/preload/custom-invite/"][href*="vanityName={u}"]'


def _parts(extractor: Any) -> tuple[Any, Any]:
    capture = extractor._capture
    return capture._session, capture._navigator


async def _open(extractor: Any, url: str) -> Any:
    """Open one LinkedIn page with the server's own auth/rate-limit checks."""
    session, navigator = _parts(extractor)
    await navigator._navigate_to_page(url)
    await session.check_rate_limit()
    try:
        await session.page.wait_for_selector("main", timeout=15000)
    except Exception:  # noqa: BLE001
        pass
    await session.dismiss_modal()
    return session


# The Message button's link on a profile or activity page (the first visible messaging link in
# the page's main part; the people-also-viewed cards come later). A conversation
# (/messaging/thread/...) when one exists, otherwise the compose link.
_MESSAGE_URL_JS = r"""() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  // The person's name from the tab title ("Activity | Name | LinkedIn", "(3) Name | LinkedIn").
  const parts = document.title.replace(/^\(\d+\+?\)\s*/, '').split('|').map(t => t.trim()).filter(Boolean);
  const name = (parts.find(t => !/^(activity|linkedin)$/i.test(t)) || '').toLowerCase();
  const links = [...document.querySelectorAll('main a[href*="/messaging/thread/"], main a[href*="/messaging/compose/"]')].filter(vis);
  for (const a of links) {
    if (!name) return a.href.split('#')[0];
    // only the person's own header card: the card around the button names them
    let card = a;
    for (let i = 0; i < 8 && card.parentElement; i++) {
      card = card.parentElement;
      if ((card.innerText || '').toLowerCase().includes(name)) return a.href.split('#')[0];
    }
  }
  return null;
}"""


async def _message_url(page: Any) -> str | None:
    try:
        return await page.evaluate(_MESSAGE_URL_JS)
    except Exception:  # noqa: BLE001  # never lose the posts over the message link
        return None


async def _followers(page: Any) -> str | None:
    try:
        return await page.evaluate(_FOLLOWERS_JS)
    except Exception:  # noqa: BLE001  # never lose the posts over the follower count
        return None


async def _connect_control(page: Any, mode: str = "top") -> dict[str, Any]:
    try:
        return await page.evaluate(_CONNECT_JS, mode) or {"found": False}
    except Exception:  # noqa: BLE001
        return {"found": False}


# What the top card offered, for the failure message when no Connect control is found: the
# visible button/link labels near the profile header and any open menu's items (text only).
_CONNECT_DIAG_JS = r"""() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const lab = e => ((e.getAttribute('aria-label') || e.innerText || '').trim().replace(/\s+/g, ' ')).slice(0, 28);
  const main = document.querySelector('main');
  const compose = main && [...main.querySelectorAll('a[href*="/messaging/compose/"]')].filter(vis)[0];
  let row = compose;
  for (let i = 0; row && i < 4; i++) row = row.parentElement;
  const near = row ? [...row.querySelectorAll('button, a')].filter(vis).map(lab).filter(Boolean) : [];
  const menus = [...document.querySelectorAll('[role="menu"]')].filter(vis).map(m => (m.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 160));
  // How each control that reads "More" is built, so a new layout can be matched from the failure message.
  const more = row ? [...row.querySelectorAll('*')].filter(e => vis(e) && /^more$/i.test(lab(e)) && !e.querySelector('*:not(svg):not(path):not(span):not(use)'))
    .slice(0, 3).map(e => [e.tagName.toLowerCase(), e.getAttribute('role'), e.getAttribute('aria-label'), e.getAttribute('aria-haspopup') || e.getAttribute('aria-expanded'),
      (e.getAttribute('componentkey') || '').slice(0, 40)].map(x => x || '').join('|')) : [];
  return { compose: !!compose, w: window.innerWidth, h: window.innerHeight, near: [...new Set(near)].slice(0, 12), more, menus };
}"""


async def _connect_diag(page: Any) -> str:
    try:
        return str(await page.evaluate(_CONNECT_DIAG_JS))[:700]
    except Exception:  # noqa: BLE001
        return "diag unavailable"


async def _open_more_for_connect(page: Any, conn: Any) -> dict[str, Any]:
    """Open the top card's More menu and find Connect in it ({found: False} if none)."""
    if not (await _connect_control(page, "more")).get("found"):
        return {"found": False, "more": "not found"}
    more = page.locator(_MORE_TARGET).first
    # A real click first; when something covers the button (or it is still settling), the
    # same click forced, then the page's own element.click().
    clicked, errors = None, []
    for name, act in (
        ("click", lambda: more.click(timeout=4000)),
        ("forced", lambda: more.click(timeout=3000, force=True)),
        ("js", lambda: more.evaluate("e => e.click()")),
    ):
        try:
            await act()
            clicked = name
            break
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}:{type(exc).__name__}")
    if clicked is None:
        return {"found": False, "more": "click failed " + ",".join(errors)}
    await asyncio.sleep(1.0)
    ctl = await _connect_control(page, "menu")
    if clicked != "click":
        ctl["more"] = clicked
    if not ctl.get("found"):
        try:
            await conn._press_escape()
        except Exception:
            logger.debug("Escape after More menu failed", exc_info=True)
    return ctl


# The invite dialog (checked on live pages, 2026-11): a native <dialog open> holding a
# Dismiss button and a "Send without a note" button ("Add a note" is a link). The
# primary action is the LAST button; no label text is relied on. Older layouts used
# the extension's ".send-invite" web component, which this also covers.
_SEND_TARGET = '[data-msgkit-send="1"]'
_TAG_SEND_JS = r"""() => {
  document.querySelectorAll('[data-msgkit-send]').forEach(e => e.removeAttribute('data-msgkit-send'));
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const deep = (root, sel, acc = []) => {
    root.querySelectorAll(sel).forEach(e => acc.push(e));
    root.querySelectorAll('*').forEach(e => { if (e.shadowRoot) deep(e.shadowRoot, sel, acc); });
    return acc;
  };
  for (const d of deep(document, 'dialog[open], [role="dialog"], [aria-modal="true"], .artdeco-modal, .send-invite').filter(vis)) {
    if (d.querySelector('textarea')) continue;            // the note editor, not the send step
    // A chat window LinkedIn keeps open across pages is a dialog too (it has a composer and
    // dozens of buttons); its last button is "Open send options", never the invite's Send.
    if (d.querySelector('[contenteditable="true"]') || d.closest('[class*="msg-overlay"]')) continue;
    const btns = [...d.querySelectorAll('button')].filter(vis);
    if (btns.length < 2 || btns.length > 6) continue;     // dismiss + primary (+ add a note)
    const says = (d.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 300);
    // A pending request's dialog offers Withdraw: never click anything in it.
    if (btns.some(b => /withdraw/i.test(b.innerText || b.getAttribute('aria-label') || '')) || /\bwithdraw/i.test(says)) {
      return { found: false, withdraw: true, says };
    }
    const last = btns[btns.length - 1];
    if (!/\bsend\b/i.test((last.innerText || last.getAttribute('aria-label') || '').trim())) {
      return { found: false, other: true, says, text: (last.innerText || '').trim() };
    }
    last.setAttribute('data-msgkit-send', '1');
    // Some people can only be invited with their email address: the dialog then holds an input and
    // keeps Send disabled until it is filled.
    const inputs = [...d.querySelectorAll('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"])')].filter(vis).length;
    return {
      found: true, text: (last.innerText || '').trim(), buttons: btns.length, inputs,
      disabled: last.disabled || last.getAttribute('aria-disabled') === 'true',
      says,
    };
  }
  return { found: false };
}"""
# What dialogs/modals are on the page, for the failure message when no send button is found.
_DIALOG_DIAG_JS = r"""() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const deep = (root, sel, acc = []) => {
    root.querySelectorAll(sel).forEach(e => acc.push(e));
    root.querySelectorAll('*').forEach(e => { if (e.shadowRoot) deep(e.shadowRoot, sel, acc); });
    return acc;
  };
  return deep(document, 'dialog, [role="dialog"], [aria-modal="true"], .artdeco-modal, .send-invite')
    .filter(vis).slice(0, 3).map(d => d.tagName.toLowerCase() + (d.hasAttribute('open') ? '[open]' : '') +
      ' buttons=[' + [...d.querySelectorAll('button, a[role="button"]')].map(b => (b.innerText || b.getAttribute('aria-label') || '').trim().slice(0, 24) + (vis(b) ? '' : '(hidden)')).join(' | ') + ']' +
      (d.querySelector('textarea') ? ' has-textarea' : '')).join(' ;; ') || 'no dialog on the page';
}"""
_DIALOG_OPEN_JS = r"""() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const deep = (root, sel, acc = []) => {
    root.querySelectorAll(sel).forEach(e => acc.push(e));
    root.querySelectorAll('*').forEach(e => { if (e.shadowRoot) deep(e.shadowRoot, sel, acc); });
    return acc;
  };
  return deep(document, 'dialog[open], .send-invite').filter(vis).length;
}"""
# What LinkedIn says after a send (a toast or alert), for the result and the log.
# A video on the page has its own status line ("Muted", "Play"...): never a notice from LinkedIn
# (on 2026-11-21 "Muted" was taken for the send's answer and a sent invitation was reported failed).
_NOTICES_JS = r"""() => [...document.querySelectorAll('[role="alert"], [role="status"], [class*="toast" i]')]
  .filter(e => !e.closest('video, audio, [class*="video" i], [class*="media-player" i], [class*="vjs" i]'))
  .map(e => (e.innerText || '').trim().replace(/\s+/g, ' '))
  .filter(t => t && !/^(un)?muted$|^(play|pause|playing|paused|replay|loaded:?.*)$/i.test(t))
  .slice(0, 5).map(t => t.slice(0, 160))"""


async def _invite_dialog_open(page: Any, conn: Any, timeout_s: float = 5.0) -> bool:
    """The invite dialog is up (native <dialog open>, a role=dialog, or .send-invite)."""
    end = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < end:
        try:
            if await page.evaluate(_DIALOG_OPEN_JS) or await conn._dialog_is_open(
                timeout=300
            ):
                return True
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(0.3)
    return False


async def _dialog_closed_within(page: Any, seconds: float) -> bool:
    end = asyncio.get_running_loop().time() + seconds
    while asyncio.get_running_loop().time() < end:
        await asyncio.sleep(0.3)
        try:
            if not await page.evaluate(_DIALOG_OPEN_JS):
                return True
        except Exception:  # noqa: BLE001
            return True
    return False


# What _send_without_note answers when the dialog is LinkedIn's Withdraw dialog of a pending request.
PENDING_DIALOG = "\x00pending"


async def _send_without_note(page: Any, trace: list[str]) -> tuple[bool, str | None]:
    """Click the invite dialog's primary button ("Send without a note"); (True, None) once the dialog closed.

    (False, what the dialog says) when LinkedIn will not take the request from this dialog at all:
    Send stays disabled, or the dialog asks for more (the person's email address). Nothing is
    clicked then, and the caller must not try another way.

    A real click first; if the dialog is still up, the same click forced past any overlay, then
    the page's own element.click() (what the msgkit extension does), then Enter on the focused
    button. A step is only tried when the previous one left the dialog open, so a request that
    went out is never sent twice.
    """
    tagged: dict[str, Any] = {"found": False}
    for _ in range(16):  # the dialog may still be rendering: wait up to ~8 s
        try:
            tagged = await page.evaluate(_TAG_SEND_JS)
        except Exception as exc:  # noqa: BLE001
            trace.append(f"tag failed: {exc}")
            return False, None
        if tagged.get("withdraw"):
            trace.append(
                f"the dialog offers Withdraw (a request is pending); nothing clicked: {str(tagged.get('says'))[:160]}"
            )
            return False, PENDING_DIALOG
        if (
            tagged.get("found")
            and not tagged.get("disabled")
            and not tagged.get("inputs")
        ):
            break
        await asyncio.sleep(0.5)
    if tagged.get("other"):
        says = str(tagged.get("says") or "")
        trace.append(
            f"the dialog's main button is {tagged.get('text')!r}, not Send; nothing clicked: {says[:160]}"
        )
        return False, says or "an unexpected dialog"
    if not tagged.get("found"):
        try:
            seen = await page.evaluate(_DIALOG_DIAG_JS)
        except Exception as exc:  # noqa: BLE001
            seen = f"diag failed: {exc}"
        trace.append(f"send button not found; page has: {seen}")
        return False, None
    trace.append(f"send button {tagged.get('text')!r} of {tagged.get('buttons')}")
    if tagged.get("disabled") or tagged.get("inputs"):
        says = str(tagged.get("says") or "")
        trace.append(
            (
                "send button disabled"
                if tagged.get("disabled")
                else "dialog asks for more"
            )
            + f"; it says: {says[:200]}"
        )
        return False, says or "the Send button stayed disabled"
    btn = page.locator(_SEND_TARGET).first
    await _pause(0.5, 1.2)
    steps = [
        ("click", lambda: btn.click(timeout=4000)),
        ("forced click", lambda: btn.click(timeout=3000, force=True)),
        ("js click", lambda: btn.evaluate("e => e.click()")),
        ("enter", lambda: btn.press("Enter", timeout=3000)),
    ]
    for name, act in steps:
        try:
            await act()
        except Exception as exc:  # noqa: BLE001
            trace.append(f"{name} raised {type(exc).__name__}")
            continue
        if await _dialog_closed_within(page, 5.0):
            trace.append(f"{name}: dialog closed")
            return True, None
        trace.append(f"{name}: dialog still open")
    try:  # what the dialog that would not close says, for the failure message
        again = await page.evaluate(_TAG_SEND_JS)
        if again.get("says"):
            trace.append(f"dialog says: {str(again['says'])[:200]}")
    except Exception:  # noqa: BLE001
        pass
    return False, None


def _says_sent(text: str) -> bool:
    """A notice that says the invitation went out. "Invitation to Mehul withdrawn." names the person
    too, and was once taken for a send: only a notice that says sent counts, never a withdrawal."""
    if re.search(r"withdr", text, re.I):
        return False
    return bool(re.search(r"\binvitation sent\b|\bsent\b", text, re.I))


async def _page_notices(page: Any) -> list[str]:
    try:
        return list(await page.evaluate(_NOTICES_JS) or [])
    except Exception:  # noqa: BLE001
        return []


async def _pause(lo: float, hi: float) -> None:
    await asyncio.sleep(random.uniform(lo, hi))


async def _wait_copied(page: Any, seconds: float) -> list[str]:
    """Wait until the page copies something; [] when nothing came in time."""
    deadline = time.monotonic() + seconds
    while True:
        copied = await page.evaluate(_TAKE_COPIED_JS, isolated_context=False)
        if copied or time.monotonic() >= deadline:
            return copied or []
        await asyncio.sleep(0.25)


async def _copy_card_links(page: Any, posts: list[dict[str, Any]]) -> list[str]:
    """Fill each card's share_url from its "Copy link to post" item; returns the errors.
    A slow link must never land on the next card, so a card whose link never came stops the rest."""
    errors: list[str] = []
    await page.evaluate(_INSTALL_COPY_HOOK_JS, isolated_context=False)
    cards = page.locator(_CARD)
    started = time.monotonic()
    stop: str | None = None
    for post in posts:
        i = post["index"]
        post["share_url"] = None
        if stop is None and time.monotonic() - started > _COPY_BUDGET_S:
            stop = "out of time"
        if stop is not None:
            errors.append(f"card {i}: skipped, {stop}")
            continue
        clicked = False
        try:
            card = cards.nth(i)
            await card.scroll_into_view_if_needed(timeout=5000)
            await _pause(0.6, 1.4)
            await card.locator('button[aria-label^="Open control menu"]').first.click(
                timeout=5000
            )
            item = page.get_by_role("menuitem", name="Copy link to post").first
            await item.wait_for(state="visible", timeout=_MENU_ITEM_TIMEOUT_MS)
            clicked = True
            await item.click(timeout=5000)
            copied = await _wait_copied(page, _COPY_WAIT_S)
            if copied:
                post["share_url"] = copied[-1]
            else:
                errors.append(f"card {i}: nothing copied")
                stop = f"card {i} never gave its link"
        except Exception as e:  # noqa: BLE001  # one stubborn card must not lose the rest
            errors.append(f"card {i}: {type(e).__name__}: {str(e)[:120]}")
            if clicked:
                # The click may have gone through: its link could still come.
                stop = f"card {i} never gave its link"
            try:
                await page.keyboard.press("Escape")
            except Exception:  # noqa: BLE001
                pass
        await _pause(0.8, 2.0)
    return errors


async def _scroll_round_trip(page: Any) -> None:
    """Scroll to the bottom of the page and back to the top (never fails the caller)."""
    try:
        await page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
        await _pause(0.8, 1.4)
        await page.evaluate("() => window.scrollTo(0, 0)")
    except Exception:
        logger.debug("Scroll round trip failed", exc_info=True)


def register_msgkit_tools(
    mcp: FastMCP, *, tool_timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS
) -> None:
    """Register the msgkit enrichment tools."""

    register_inbox_tool(mcp, open_page=_open, pause=_pause, tool_timeout=tool_timeout)

    @mcp.tool(
        timeout=max(tool_timeout, 600),
        title="msgkit: Person Activity",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"person", "msgkit"},
    )
    @tool_errors
    async def msgkit_person_activity(
        linkedin_username: str,
        ctx: Context,
        limit: Annotated[int, Field(ge=1, le=30)] = 10,
        copy_links: bool = True,
        max_scrolls: Annotated[int, Field(ge=0, le=20)] = 6,
    ) -> dict[str, Any]:
        """
        Read a person's newest activity from /in/<user>/recent-activity/all/
        (one page load; the main profile page is not opened).

        Returns {url, posts: [{index, lines, text, original_post_url,
        actor_links, links, share_url}], cards_seen, copy_errors, followers_text, message_url};
        links is the card's embed ([{url, title}]: an article, a blog, an outside link);
        images are the post's own pictures (LinkedIn CDN links, signed: they expire).
        share_url is the link LinkedIn's "Copy link to post" gives (an lnkd.in
        short link); followers_text is the person's "N followers" line or null;
        message_url is the Message button's link (a conversation or the compose link) or null.
        """
        username = normalize_person_identifier(linkedin_username)
        extractor = await get_ready_extractor(ctx, tool_name="msgkit_person_activity")
        url = f"https://www.linkedin.com/in/{username}/recent-activity/all/"
        session = await _open(extractor, url)
        page = session.page

        try:
            await page.wait_for_selector(_CARD, timeout=12000)
        except Exception:  # noqa: BLE001
            text = await page.evaluate(
                "() => (document.querySelector('main')||{}).innerText || ''"
            )
            return {
                "url": url,
                "posts": [],
                "cards_seen": 0,
                "copy_errors": [],
                "empty_text": text[:600],
                "followers_text": await _followers(page),
                "message_url": await _message_url(page),
            }

        for _ in range(max_scrolls):
            if await page.locator(_CARD).count() >= limit:
                break
            await page.mouse.wheel(0, random.randint(1400, 2200))
            await _pause(1.0, 2.2)

        posts: list[dict[str, Any]] = await page.evaluate(_CARDS_JS, limit)
        copy_errors: list[str] = []
        if copy_links and posts:
            copy_errors = await _copy_card_links(page, posts)

        return {
            "url": url,
            "posts": posts,
            "cards_seen": await page.locator(_CARD).count(),
            "copy_errors": copy_errors,
            "followers_text": await _followers(page),
            "message_url": await _message_url(page),
        }

    @mcp.tool(
        timeout=tool_timeout,
        title="msgkit: Person Reactions / Comments",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"person", "msgkit"},
    )
    @tool_errors
    async def msgkit_person_tab(
        linkedin_username: str,
        tab: Literal["reactions", "comments"],
        ctx: Context,
        limit: Annotated[int, Field(ge=1, le=10)] = 3,
    ) -> dict[str, Any]:
        """
        Open /in/<user>/recent-activity/<tab>/ (one page load) and return the
        newest cards' visible lines: {url, tab, cards: [{index, lines}], empty_text}.
        A Reactions card shows only the post's age; a Comments card also shows
        the comment's own age, on a line of its own below the commenter's name.
        """
        username = normalize_person_identifier(linkedin_username)
        extractor = await get_ready_extractor(ctx, tool_name="msgkit_person_tab")
        url = f"https://www.linkedin.com/in/{username}/recent-activity/{tab}/"
        session = await _open(extractor, url)
        page = session.page
        # Cards, or LinkedIn's "Nothing to see for now" when the tab is empty.
        state = "none"
        for _ in range(24):
            state = await page.evaluate(_TAB_STATE_JS)
            if state != "none":
                break
            await asyncio.sleep(0.5)
        if state != "cards":
            text = await page.evaluate(
                "() => (document.querySelector('main')||{}).innerText || ''"
            )
            return {"url": url, "tab": tab, "cards": [], "empty_text": text[:600]}
        await _pause(1.0, 2.5)
        # Just after loading, a card's text can come back as one line: wait for its lines.
        cards: list[dict[str, Any]] = []
        for _ in range(16):
            cards = await page.evaluate(_TAB_CARDS_JS, limit)
            if cards and len(cards[0]["lines"]) >= 4:
                break
            await asyncio.sleep(0.5)
        return {"url": url, "tab": tab, "cards": cards, "empty_text": ""}

    @mcp.tool(
        timeout=tool_timeout,
        title="msgkit: Person Current Company",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"person", "msgkit"},
    )
    @tool_errors
    async def msgkit_person_company(
        linkedin_username: str, ctx: Context
    ) -> dict[str, Any]:
        """
        Open /in/<user>/details/experience/ (one page load) and return the
        experience entries in page order: {url, entries: [{url, lines}]}.
        The first entry whose lines contain "Present" is the current job;
        company links there are numeric (/company/<id>/).
        """
        username = normalize_person_identifier(linkedin_username)
        extractor = await get_ready_extractor(ctx, tool_name="msgkit_person_company")
        url = f"https://www.linkedin.com/in/{username}/details/experience/"
        session = await _open(extractor, url)
        await _pause(1.5, 3.0)
        info = await session.page.evaluate(_EXPERIENCE_JS)
        info["url"] = url
        return info

    @mcp.tool(
        timeout=max(tool_timeout, 120),
        title="msgkit: Company People (one function)",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"company", "msgkit"},
    )
    @tool_errors
    async def msgkit_company_people(
        company_slug: str,
        ctx: Context,
        function_id: Annotated[int, Field(ge=1, le=100)] = 8,
    ) -> dict[str, Any]:
        """
        Open /company/<slug>/people/?facetCurrentFunction=<id> (one page load;
        8 = Engineering) and wait until the insights have rendered. With the
        filter, "N associated members" and the pinned first row of "What they
        do" are that function's headcount, the same for every viewer (the
        "People highlights" line is personalised and is not used).

        Returns {url, text, company_id, slug, ready, title, at, body};
        ready=false means the insights never appeared (retry later rather than
        trusting the text); title/at/body say what the page showed instead.
        """
        slug = company_slug.strip().strip("/").split("/")[-1].lower()
        extractor = await get_ready_extractor(ctx, tool_name="msgkit_company_people")
        url = f"https://www.linkedin.com/company/{slug}/people/?facetCurrentFunction={function_id}"
        session = await _open(extractor, url)
        info = await _wait_people_ready(session.page)
        info["url"] = url
        return info

    @mcp.tool(
        timeout=max(tool_timeout, 420),
        title="msgkit: Company People list (one function)",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"company", "msgkit"},
    )
    @tool_errors
    async def msgkit_company_leaders(
        company_slug: str,
        ctx: Context,
        function_id: Annotated[int, Field(ge=1, le=100)] = 8,
        max_people: Annotated[int, Field(ge=1, le=5000)] = 2000,
        max_seconds: Annotated[int, Field(ge=10, le=360)] = 300,
    ) -> dict[str, Any]:
        """
        Open /company/<slug>/people/?facetCurrentFunction=<id> (one page load,
        the same page msgkit_company_people reads; 8 = Engineering), wait for
        the insights, then scroll the member list under them to its end and
        read every person card. Scrolling and "Show more results" open no new
        page.

        Returns msgkit_company_people's fields {url, text, company_id, slug,
        ready, title, at, body} (text is read before the list is scrolled)
        plus {people: [{url, name, degree, headline}], hidden_members (cards
        LinkedIn shows only as "LinkedIn Member"), complete (the list ended
        before max_people / max_seconds), scrolls, show_more_clicks}.
        """
        slug = company_slug.strip().strip("/").split("/")[-1].lower()
        extractor = await get_ready_extractor(ctx, tool_name="msgkit_company_leaders")
        url = f"https://www.linkedin.com/company/{slug}/people/?facetCurrentFunction={function_id}"
        session = await _open(extractor, url)
        page = session.page
        info = await _wait_people_ready(page)
        info["url"] = url
        if not info.get("ready"):
            info.update(
                people=[],
                hidden_members=0,
                complete=False,
                scrolls=0,
                show_more_clicks=0,
            )
            return info
        info.update(await _read_people_list(page, max_people, float(max_seconds)))
        try:  # back to the top, as a reader would leave it
            await page.evaluate(_SCROLL_LIST_JS, -(10**7))
        except Exception:  # noqa: BLE001
            pass
        return info

    @mcp.tool(
        timeout=max(tool_timeout, 180),
        title="msgkit: Idle Like a Reader",
        annotations={"readOnlyHint": True, "openWorldHint": False},
        tags={"msgkit"},
    )
    @tool_errors
    async def msgkit_idle(
        seconds: Annotated[float, Field(ge=1, le=150)],
        ctx: Context,
    ) -> dict[str, Any]:
        """
        Spend `seconds` on the page that is already open the way a person
        reading it would: small uneven wheel scrolls (mostly down, sometimes
        back up), smooth mouse moves and reading pauses. Never clicks, types
        or navigates, so it opens no new page. On a blank or non-LinkedIn page
        it only waits. Returns {seconds, scrolls, moves, url}.
        """
        extractor = await get_ready_extractor(ctx, tool_name="msgkit_idle")
        session, _ = _parts(extractor)
        page = session.page
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        url = page.url or ""
        scrolls = moves = 0
        if "linkedin.com" not in url:
            await asyncio.sleep(seconds)
            return {"seconds": seconds, "scrolls": 0, "moves": 0, "url": url}

        vp = page.viewport_size or {"width": 1280, "height": 800}
        w, h = vp["width"], vp["height"]
        x, y = random.uniform(0.3, 0.7) * w, random.uniform(0.3, 0.7) * h

        async def rest(lo: float, hi: float) -> None:
            left = deadline - loop.time()
            if left > 0:
                await asyncio.sleep(min(left, random.uniform(lo, hi)))

        while loop.time() < deadline:
            r = random.random()
            try:
                if r < 0.55:  # scroll a little, in uneven wheel ticks
                    direction = -1 if random.random() < 0.18 else 1
                    for _ in range(random.randint(1, 4)):
                        await page.mouse.wheel(0, direction * random.randint(60, 260))
                        await asyncio.sleep(random.uniform(0.05, 0.25))
                    scrolls += 1
                elif r < 0.85:  # drift the pointer somewhere else on the page
                    nx = min(max(x + random.gauss(0, w * 0.18), 20), w - 20)
                    ny = min(max(y + random.gauss(0, h * 0.15), 80), h - 20)
                    await page.mouse.move(nx, ny, steps=random.randint(8, 30))
                    x, y = nx, ny
                    moves += 1
                # else: just keep reading
            except (
                Exception  # noqa: BLE001
            ):  # a detached page or closed overlay: stop moving, keep waiting
                await rest(deadline - loop.time(), deadline - loop.time())
                break
            await rest(1.5, 6.0)
        return {"seconds": seconds, "scrolls": scrolls, "moves": moves, "url": url}

    @mcp.tool(
        timeout=tool_timeout,
        title="msgkit: Logged-in Account",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"msgkit"},
    )
    @tool_errors
    async def msgkit_account(ctx: Context) -> dict[str, Any]:
        """
        Open the logged-in member's own profile (/in/me/) and return {name,
        profile_url, premium} (premium is null when it cannot be told).
        """
        extractor = await get_ready_extractor(ctx, tool_name="msgkit_account")
        session = await _open(extractor, "https://www.linkedin.com/in/me/")
        await _pause(1.5, 3.0)
        return await session.page.evaluate(_ACCOUNT_JS)

    @mcp.tool(
        timeout=max(tool_timeout, 3600),
        title="msgkit: List connections",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"msgkit"},
    )
    @tool_errors
    async def msgkit_list_connections(
        ctx: Context,
        stop_at_profile: str = "",
        max_rows: Annotated[int, Field(ge=1, le=20000)] = 5000,
        max_seconds: Annotated[int, Field(ge=30, le=3000)] = 2400,
        pause_min_s: Annotated[float, Field(ge=1, le=60)] = 5.0,
        pause_max_s: Annotated[float, Field(ge=1, le=120)] = 10.0,
    ) -> dict[str, Any]:
        """
        List the logged-in member's connections, newest first, from
        /mynetwork/invite-connect/connections/ (one page load, then scrolling).

        Stops at ``stop_at_profile`` (a profile link already stored: it and everything
        after it are left out), at the end of the list, when three scrolls load
        nothing new, or at max_rows / max_seconds.

        Returns {rows: [{profile_link, name, tagline, connected_on, message_link}],
        stopped_reason, total_visible, scrolls, seconds}. stopped_reason is
        "checkpoint", "end", "stale", "limit" (rows are good, the list is not finished)
        or "empty" (the page showed no connections: not signed in, blocked, or the
        page changed; empty_text holds what the page said).
        """
        extractor = await get_ready_extractor(ctx, tool_name="msgkit_list_connections")
        session = await _open(extractor, CONNECTIONS_URL)
        page = session.page
        try:
            await page.wait_for_function(
                "() => Array.from(document.querySelectorAll('p')).some(p => (p.innerText || '').trim().startsWith('Connected on '))",
                timeout=20000,
            )
        except Exception:  # noqa: BLE001
            pass  # list_connections reports an empty first read as stopped_reason "empty"
        out = await list_connections(
            page,
            stop_at_profile=stop_at_profile,
            max_rows=max_rows,
            max_seconds=max_seconds,
            pause_min_s=pause_min_s,
            pause_max_s=max(pause_max_s, pause_min_s),
            pause=_pause,
        )
        out["url"] = CONNECTIONS_URL
        return out

    @mcp.tool(
        timeout=tool_timeout,
        title="msgkit: DM check (read-only)",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"person", "msgkit"},
    )
    @tool_errors
    async def msgkit_dm_check(linkedin_username: str, ctx: Context) -> dict[str, Any]:
        """
        Read-only check of one person before a direct message is prepared. Sends nothing
        and types nothing.

        Opens /in/<user>/ once (degree, name, the Message link and the profile URN it
        carries), then opens that Message link's compose page, which shows any existing
        conversation inline, and reads it. Returns {url, name, degree, has_message,
        profile_urn, compose_url, conversation: {exists, events, senders, text, composer}}.
        ``text`` is the tail of the visible conversation (up to ~3500 characters).
        """
        username = normalize_person_identifier(linkedin_username)
        extractor = await get_ready_extractor(ctx, tool_name="msgkit_dm_check")
        url = f"https://www.linkedin.com/in/{username}/"
        session = await _open(extractor, url)
        await _pause(1.5, 3.0)
        try:
            prof = await session.page.evaluate(_DM_PROFILE_JS)
        except Exception:  # noqa: BLE001
            prof = {"ok": False}
        out: dict[str, Any] = {
            "url": url,
            "name": (prof or {}).get("name"),
            "degree": (prof or {}).get("degree"),
            "has_message": bool((prof or {}).get("compose_url")),
            "profile_urn": (prof or {}).get("profile_urn"),
            "compose_url": (prof or {}).get("compose_url"),
            "conversation": {
                "exists": False,
                "events": 0,
                "senders": [],
                "text": "",
                "composer": False,
            },
            "read": bool((prof or {}).get("ok")),
        }
        compose = out["compose_url"]
        if not compose or out["degree"] != "1st":
            return out  # nothing to read: not connected here, or no Message action
        await _pause(1.0, 2.0)
        session = await _open(extractor, str(compose))
        info: dict[str, Any] = {}
        seen = None  # the poll at which the newer layout's composer first showed
        for poll in range(36):  # the thread loads after the page: wait up to ~18 s
            await asyncio.sleep(0.5)
            try:
                info = await session.page.evaluate(_DM_THREAD_JS)
            except Exception:  # noqa: BLE001
                info = {}
            if info.get("events"):
                break
            if info.get("composer") and info.get("layout") != "tiptap" and poll >= 6:
                break
            # The newer layout renders its rows some seconds after the composer, so an
            # empty thread is believed only after the composer has stood for ~4 s.
            if info.get("composer") and info.get("layout") == "tiptap":
                seen = poll if seen is None else seen
                if poll - seen >= 8:
                    break
        out["conversation"] = {
            "exists": bool(info.get("events")),
            "events": int(info.get("events") or 0),
            "senders": info.get("senders") or [],
            "text": info.get("text") or "",
            "composer": bool(info.get("composer")),
            "path": info.get("path"),
        }
        return out

    @mcp.tool(
        timeout=tool_timeout,
        title="msgkit: Like Post",
        annotations={"destructiveHint": True, "openWorldHint": True},
        tags={"person", "msgkit"},
    )
    @tool_errors
    async def msgkit_like_post(
        post_url: str,
        ctx: Context,
        dry_run: Annotated[
            bool,
            Field(
                description="Open the post and report its Like button; like nothing."
            ),
        ] = False,
    ) -> dict[str, Any]:
        """
        Open one post by its link and press Like on it (the post itself, never a comment).

        One page load. The link is a linkedin.com/posts/..., /feed/update/... or an
        lnkd.in short link. The post's Like is the first "Reaction button state:" button
        on the page; the click is checked by the button's label changing.

        Returns {url, status, message, post_url, liked}. Statuses: liked, already_liked
        (nothing pressed), not_found (no Like button on the page), would_like (dry_run),
        failed (the button did not change: do not assume it was liked).
        """
        url = (post_url or "").strip()
        if not re.match(
            r"^https://(www\.linkedin\.com/(posts|feed/update)/|lnkd\.in/)", url
        ):
            raise ValueError(
                "post_url must be a linkedin.com/posts/, /feed/update/ or lnkd.in link"
            )
        extractor = await get_ready_extractor(ctx, tool_name="msgkit_like_post")
        out: dict[str, Any] = {
            "url": url,
            "status": "not_found",
            "message": "",
            "post_url": None,
            "liked": False,
        }
        session = await _open(extractor, url)
        page = session.page
        btn_sel = 'button[aria-label^="Reaction button state:"]'
        try:
            await page.wait_for_selector(btn_sel, timeout=15000)
        except Exception:  # noqa: BLE001
            out["message"] = (
                "No Like button on the page (deleted post, or not shown to this account)."
            )
            return out
        out["post_url"] = page.url
        await _pause(1.0, 2.0)
        btn = page.locator(btn_sel).first
        before = await btn.get_attribute("aria-label") or ""
        if not before.endswith("no reaction"):
            out.update(status="already_liked", message="Already reacted to this post.")
            return out
        if dry_run:
            out.update(status="would_like", message="Would like it.")
            return out
        try:
            await btn.scroll_into_view_if_needed(timeout=5000)
            await _pause(1.2, 2.5)
            await btn.click(timeout=5000)
            await _pause(1.2, 2.0)
            label = await btn.get_attribute("aria-label") or ""
        except Exception as e:  # noqa: BLE001
            out.update(
                status="failed",
                message=f"Like click failed: {type(e).__name__}: {str(e)[:150]}",
            )
            return out
        if label and not label.endswith("no reaction"):
            out.update(status="liked", liked=True, message="Liked.")
        else:
            out.update(
                status="failed",
                message="The Like button did not change after the click.",
            )
        return out

    @mcp.tool(
        timeout=tool_timeout,
        title="msgkit: Like Recent Post",
        annotations={"destructiveHint": True, "openWorldHint": True},
        tags={"person", "msgkit"},
    )
    @tool_errors
    async def msgkit_like_recent_post(
        linkedin_username: str,
        ctx: Context,
        max_age_days: Annotated[
            int, Field(ge=0, le=3650, description="0: any age (the first own post).")
        ] = 0,
        dry_run: Annotated[
            bool, Field(description="Find the post and report it; like nothing.")
        ] = False,
    ) -> dict[str, Any]:
        """
        Like the first own post on the person's activity page (never a repost), to warm
        them up before a connection request. Any age, unless ``max_age_days`` is set.

        One page load: /in/<user>/recent-activity/all/. Looks at the first few
        cards, skips reposts (cards led by "<name> reposted this", or with a second
        author's header), then presses Like on the first one left and checks the
        button changed.

        Returns {url, status, message, post_url, age, liked}. Statuses: liked,
        already_liked (nothing pressed), no_recent_post, would_like (dry_run),
        failed (the button did not change: do not assume it was liked).
        """
        username = normalize_person_identifier(linkedin_username)
        extractor = await get_ready_extractor(ctx, tool_name="msgkit_like_recent_post")
        url = f"https://www.linkedin.com/in/{username}/recent-activity/all/"
        out: dict[str, Any] = {
            "url": url,
            "status": "no_recent_post",
            "message": "",
            "post_url": None,
            "share_url": None,
            "age": None,
            "liked": False,
        }
        session = await _open(extractor, url)
        page = session.page
        try:
            await page.wait_for_selector(_CARD, timeout=12000)
        except Exception:  # noqa: BLE001
            out["message"] = "No activity cards on the page."
            return out
        await _pause(1.0, 2.0)
        cards = await page.evaluate(_LIKE_CARDS_JS, 6)
        pick = _pick_like_card(cards, max_age_days)
        if pick is None:
            out["message"] = (
                f"No own (non-repost) post in the first {len(cards)} cards."
            )
            return out
        out["post_url"], out["age"] = pick["post_url"], pick["age"]
        if not pick["like_label"].endswith("no reaction"):
            out.update(status="already_liked", message="Already reacted to this post.")
            return out
        if dry_run:
            out.update(status="would_like", message="Would like it.")
            return out
        card = page.locator(_CARD).nth(pick["index"])
        btn = card.locator('button[aria-label^="Reaction button state:"]').first
        try:
            await btn.scroll_into_view_if_needed(timeout=5000)
            await _pause(1.2, 2.5)
            await btn.click(timeout=5000)
            await _pause(1.2, 2.0)
            label = await btn.get_attribute("aria-label") or ""
        except Exception as e:  # noqa: BLE001
            out.update(
                status="failed",
                message=f"Like click failed: {type(e).__name__}: {str(e)[:150]}",
            )
            return out
        if label and not label.endswith("no reaction"):
            out.update(status="liked", liked=True, message="Liked.")
            if not out["post_url"]:
                # Some cards carry no permalink: take the "Copy link to post" link (an lnkd.in
                # short link the server resolves), so the like can be logged against the post.
                try:
                    await page.evaluate(_INSTALL_COPY_HOOK_JS, isolated_context=False)
                    await card.locator(
                        'button[aria-label^="Open control menu"]'
                    ).first.click(timeout=5000)
                    await page.get_by_role(
                        "menuitem", name="Copy link to post"
                    ).first.click(timeout=5000)
                    await _pause(0.5, 1.0)
                    copied = await page.evaluate(
                        _TAKE_COPIED_JS, isolated_context=False
                    )
                    out["share_url"] = copied[-1] if copied else None
                except Exception as e:  # noqa: BLE001
                    out["message"] = (
                        f"Liked; could not copy the post link: {type(e).__name__}"
                    )
                    try:
                        await page.keyboard.press("Escape")
                    except Exception:  # noqa: BLE001
                        pass
        else:
            out.update(
                status="failed",
                message="The Like button did not change after the click.",
            )
        return out

    @mcp.tool(
        timeout=max(tool_timeout, 3600),
        title="msgkit: Auto Like",
        annotations={"destructiveHint": True, "openWorldHint": True},
        tags={"msgkit"},
    )
    @tool_errors
    async def msgkit_autolike(
        ctx: Context,
        following: Annotated[
            bool, Field(description="Posts from people and pages you follow.")
        ] = True,
        first: Annotated[
            bool, Field(description="Posts from your 1st connections.")
        ] = False,
        likes_per_min: Annotated[int, Field(ge=1, le=10)] = 4,
        max_likes: Annotated[int, Field(ge=1, le=200)] = 40,
        max_seconds: Annotated[int, Field(ge=30, le=3000)] = 1500,
        blacklist: Annotated[
            list[str] | None,
            Field(
                description='Authors never liked, as "in/<slug>" or "company/<slug>" (any case).'
            ),
        ] = None,
        like_company_posts: Annotated[
            bool, Field(description="Like posts by company pages too.")
        ] = False,
        like_plain_reposts: Annotated[
            bool,
            Field(
                description="Like a repost that carries no words of the reposter's own."
            ),
        ] = False,
        max_age_days: Annotated[
            int, Field(ge=0, le=365, description="Leave out older posts. 0: any age.")
        ] = 0,
        skip_words: Annotated[
            list[str] | None,
            Field(
                description="Leave out a post whose text contains any of these (any case)."
            ),
        ] = None,
        dry_run: Annotated[
            bool,
            Field(
                description="Read the posts and report what would be liked; press nothing."
            ),
        ] = False,
    ) -> dict[str, Any]:
        """
        Like the newest posts of the people you follow and/or your 1st connections.

        One page load: LinkedIn's post search, posted by "following" and/or "first", newest first. Reads the
        posts on the page, presses Like on each one that is not liked yet (never a post by a ``blacklist``
        author), waits 60 / likes_per_min seconds after each, and scrolls for more. Stops at ``max_likes``,
        after ``max_seconds``, or when six scrolls load no new post. A like is counted only after the
        button's label changed.

        Returns {url, likes: [{liked_at, author, author_url, headline, degree, post_url, text, posted_at, age_label,
        reactions, comments, images, repost}], seen, already_liked, skipped_blacklisted, skipped_keys,
        skipped_filtered, skipped_by, failed, stopped_reason, seconds}. stopped_reason: max_likes, limit, end, or
        empty (the page showed no posts: not signed in, blocked, or no results; empty_text holds what the
        page said).
        """
        url = autolike_search_url(following, first)
        extractor = await get_ready_extractor(ctx, tool_name="msgkit_autolike")
        session = await _open(extractor, url)
        await _pause(1.5, 3.0)
        out = await run_autolike(
            session.page,
            likes_per_min=likes_per_min,
            max_likes=max_likes,
            max_seconds=max_seconds,
            blacklist=frozenset(blacklist or []),
            like_company_posts=like_company_posts,
            like_plain_reposts=like_plain_reposts,
            max_age_days=max_age_days,
            skip_words=skip_words,
            dry_run=dry_run,
            pause=_pause,
        )
        out["url"] = url
        return out

    @mcp.tool(
        timeout=tool_timeout,
        title="msgkit: Connect",
        annotations={"destructiveHint": True, "openWorldHint": True},
        tags={"person", "msgkit"},
    )
    @tool_errors
    async def msgkit_connect(
        linkedin_username: str,
        ctx: Context,
        note: Annotated[
            str | None,
            Field(description="Invitation note. Omit to send without a note."),
        ] = None,
        dry_run: Annotated[
            bool,
            Field(
                description="Read the profile and report what would happen; send nothing."
            ),
        ] = False,
    ) -> dict[str, Any]:
        """
        Send one LinkedIn connection request on a single profile view and read
        the profile-tracking fields off that same page.

        Opens /in/<user>/ once, reads followers, place, country, company,
        company_position and headline, then (unless dry_run) opens the invite
        dialog from the Connect button and sends it without a note (or with
        ``note``). The result is checked on the same page, not by reloading.

        Returns {url, status, message, via, note_sent, would_send, fields,
        extra_profile_view}. Statuses: sent, pending (already pending),
        already_connected, follow_only, connect_unavailable, self,
        custom_note_limit_reached, dry_run, sent_unverified (the invite went out but the
        page never showed it: do not retry), send_failed, unavailable.
        """
        username = normalize_person_identifier(linkedin_username)
        extractor = await get_ready_extractor(ctx, tool_name="msgkit_connect")
        conn = extractor._connection
        url = f"https://www.linkedin.com/in/{username}/"
        out: dict[str, Any] = {
            "url": url,
            "status": "unavailable",
            "message": "",
            "via": "button",
            "note_sent": False,
            "would_send": False,
            "extra_profile_view": False,
            "fields": {},
        }

        session = await _open(extractor, url)
        await _pause(1.5, 3.0)
        try:
            raw = await session.page.evaluate(_PROFILE_JS)
        except Exception:  # noqa: BLE001
            raw = {}
        fields = build_fields(raw or {})
        out["fields"] = fields
        if not (raw or {}).get("text"):
            out["message"] = "Could not read the profile page."
            return out

        signals = await conn._read_action_signals(username)
        state = connection.detect_connection_state(signals)
        page = session.page
        blocked = state in ("self_profile", "incoming_request")
        # Connect is either a visible button in the top card's row or, on
        # profiles led by Follow / Message, an item in the three-dots menu.
        ctl = await _connect_control(page, "top")
        if ctl.get("pending") and not blocked:
            state = "pending"  # the top card shows Pending: never click it (that is Withdraw)
        via_menu = False
        tries = 1
        if (
            not ctl.get("found")
            and not blocked
            and state != "pending"
            and fields.get("degree") != "1st"
        ):
            ctl = await _open_more_for_connect(page, conn)  # left open when found
            via_menu = bool(ctl.get("found"))
            if ctl.get("pending"):
                state = "pending"
            # About a third of the profiles led by Follow / Message failed here although
            # Connect sat in their More menu: the top card's button row had not finished
            # drawing yet (or the menu opened late). Look again, up to twice, with a pause.
            while not ctl.get("found") and not ctl.get("pending") and tries < 3:
                tries += 1
                # Scroll to the bottom and back to the top: LinkedIn draws parts of the top
                # card (and its menu) lazily, and the scroll makes it finish.
                await _scroll_round_trip(page)
                await _pause(1.5, 2.5)
                ctl = await _connect_control(page, "top")
                if not ctl.get("found") and not ctl.get("pending"):
                    ctl = await _open_more_for_connect(page, conn)
                    via_menu = bool(ctl.get("found"))
                else:
                    via_menu = False
                if ctl.get("pending"):
                    state = "pending"
                    break
                if ctl.get("found"):
                    signals = await conn._read_action_signals(username)
                    state = connection.detect_connection_state(signals)
                    break
        out["connect_control"] = ctl
        if ctl.get("found") and not blocked:
            # The profile's own Connect control is there: whatever the stock
            # signals made of the labelled link next to it, it is not pending.
            state = "connectable"
        logger.info(
            "msgkit_connect %s: state=%s connect_control=%s", username, state, ctl
        )

        if state == "self_profile":
            out.update(status="self", message="This is your own profile.")
            return out
        if state == "incoming_request":
            out.update(
                status="connect_unavailable",
                message="They sent you a request; accept it on LinkedIn.",
            )
            return out
        if state == "pending":
            out.update(status="pending", message="A request is already pending.")
            return out
        if state == "already_connected":
            if fields.get("degree") in ("2nd", "3rd"):
                # Message as the primary action but not a 1st-degree link:
                # the invitation is pending with its control under More.
                out.update(status="pending", message="A request is already pending.")
            else:
                out.update(status="already_connected", message="Already connected.")
            return out
        if state != "connectable":
            out.update(
                status="follow_only" if state == "follow_only" else "unavailable",
                message="LinkedIn did not offer a Connect action for this profile."
                f" (state={state}, looked {tries}x, control={ctl}, page={await _connect_diag(page)})",
            )
            return out

        out["would_send"] = True
        if dry_run:
            if via_menu:
                await conn._press_escape()
            out.update(status="dry_run", message="Dry run: nothing sent.")
            return out

        # Open the dialog from the page's own Connect control (no second page).
        if ctl.get("found"):
            anchor = page.locator(_CONNECT_TARGET).first
        else:
            anchor = page.locator(_INVITE_ANCHOR.replace("{u}", username)).first
        opened = False
        try:
            await _pause(0.6, 1.4)
            await anchor.click(timeout=5000)
            opened = await _invite_dialog_open(page, conn)
        except Exception:
            logger.debug("Connect link click failed", exc_info=True)
        if not opened:
            # The link was in the More menu or did not open in place: use the
            # invite page (one navigation, then the profile again to verify).
            invite = (
                "https://www.linkedin.com/preload/custom-invite/"
                f"?vanityName={quote_plus(username)}"
            )
            out["via"] = "deeplink"
            await conn._navigator._navigate_to_page(invite)
            await _invite_dialog_open(page, conn)

        trace: list[str] = []
        submitted, note_sent, limit_msg = False, False, None
        # Notices already on the page are not the answer to this send.
        notices_before = set(await _page_notices(page))
        if not note:
            # The dialog's primary (last) button is "Send without a note".
            submitted, blocked = await _send_without_note(page, trace)
            if blocked is not None:
                try:
                    await conn._press_escape()
                except Exception:
                    logger.debug(
                        "Escape after a blocked invite dialog failed", exc_info=True
                    )
                if blocked == PENDING_DIALOG:
                    out.update(
                        status="pending",
                        message="A request is already pending (LinkedIn offered to withdraw it; nothing was clicked).",
                    )
                    out["trace"] = trace
                    logger.warning(
                        "msgkit_connect %s: pending | steps: %s",
                        username,
                        "; ".join(trace),
                    )
                    return out
                who = str(fields.get("name") or "this person").split(" ")[0]
                asks_email = bool(re.search(r"e-?mail", blocked, re.I))
                out.update(
                    status="connect_unavailable",
                    message=(
                        f"LinkedIn asks for {who}'s email address before it lets you connect; nothing was sent."
                        if asks_email
                        else "LinkedIn's invite dialog would not let us send (Send stayed disabled); nothing was sent."
                    )
                    + f" The dialog said: {blocked[:200]}",
                )
                out["trace"] = trace
                logger.warning(
                    "msgkit_connect %s: blocked | steps: %s", username, "; ".join(trace)
                )
                return out
        if not submitted:
            submitted, note_sent, limit_msg = await conn._submit_invite_dialog(note)
        if limit_msg is not None:
            out.update(status="custom_note_limit_reached", message=limit_msg)
            return out
        if not submitted:
            out.update(
                status="connect_unavailable",
                message="The invite dialog did not accept the request."
                + (f" Steps: {'; '.join(trace)}." if trace else ""),
            )
            return out
        out["note_sent"] = bool(note_sent)

        if out["via"] == "deeplink":
            session = await _open(extractor, url)  # a second profile view
            out["extra_profile_view"] = True

        # LinkedIn repaints the button a moment after sending; check for a while.
        async def still_connectable() -> bool:
            after = await conn._read_action_signals(username)
            ctl_now = await _connect_control(session.page, "top")
            if not ctl_now.get("found") and via_menu and out["via"] == "button":
                ctl_now = await _open_more_for_connect(session.page, conn)
                if ctl_now.get("found"):
                    await conn._press_escape()
            return bool(after.has_invite_anchor or ctl_now.get("found"))

        # LinkedIn confirms with a toast ("Invitation sent to <First name>") within a second or
        # two, and keeps drawing Connect on the profile for a while after: the toast is the
        # proof (checked on a live send: the toast appeared, Sent invitations listed the
        # person, and the profile still showed Connect after a reload).

        # Wait up to ~4 s for a new notice that says the invitation went out; any other new
        # notice is kept for the message but does not end the wait.
        notices = ""
        for _ in range(8):
            fresh = [
                n for n in await _page_notices(session.page) if n not in notices_before
            ]
            if fresh:
                notices = " | ".join(fresh)[:300]
                if _says_sent(notices):
                    break
            await asyncio.sleep(0.5)
        toast_says_sent = bool(notices and _says_sent(notices))
        if notices:
            out["notice"] = notices
            trace.append(f"toast: {notices[:80]}")
        sent = toast_says_sent
        if not sent:
            for _ in range(4):
                await asyncio.sleep(3.0)
                if not await still_connectable():
                    sent = True
                    break
        if not sent:
            # Still Connect after ~12 s: read the profile fresh (one more view) so the
            # answer is sent or not sent, never "unknown".
            session = await _open(extractor, url)
            out["extra_profile_view"] = True
            await _pause(1.5, 2.5)
            sent = not await still_connectable()
        if sent:
            out.update(status="sent", message="Invitation sent.")
        else:
            out.update(
                status="send_failed",
                message="LinkedIn did not accept the invitation: the profile still shows "
                "Connect after reloading."
                + (f" LinkedIn said: {notices}." if notices else "")
                + (f" Steps: {'; '.join(trace)}." if trace else ""),
            )
        out["trace"] = trace
        logger.warning(
            "msgkit_connect %s: %s | steps: %s",
            username,
            out["status"],
            "; ".join(trace),
        )
        return out
