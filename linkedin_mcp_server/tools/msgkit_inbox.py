"""
Read the account's own LinkedIn inbox (fork-only, read-only).

Open /messaging/ once, then GET the same GraphQL resources the page itself uses, from inside the page:
the conversation list (newest first, cursor paginated, 20 a page) and the latest messages of each
conversation. Nothing is typed, clicked or posted: every request is a GET.

This runs unattended against a real account, so it is deliberately small and slow: hard ceilings on
list pages, histories and time (whatever the caller asks for), a random pause between requests, and
it stops at the first answer that is not a plain 200. It never retries.

A list page is read completely or not at all, so ``next_cursor`` never skips a conversation.

Direction comes from ``sender``, never ``actor`` (on some first messages ``actor`` is the recipient).
"""

from __future__ import annotations

import json
import re
import time
from typing import Annotated, Any, Awaitable, Callable
from urllib.parse import quote, unquote

from fastmcp import Context, FastMCP
from pydantic import Field

from linkedin_mcp_server.dependencies import get_ready_extractor, tool_errors

MESSAGING_URL = "https://www.linkedin.com/messaging/"
GRAPHQL = "https://www.linkedin.com/voyager/api/voyagerMessagingGraphQL/graphql"

# The page's own request ids are used when seen; these are the fallback (they change with LinkedIn builds).
CONVERSATIONS_QID = "messengerConversations.9501074288a12f3ae9e3c7ea243bccbf"
MESSAGES_QID = "messengerMessages.5846eeb71c981f11e0134cb6626cc314"

PAGE_SIZE = 20
MAX_LIST_PAGES = 5
MAX_HISTORIES = 40
MAX_SECONDS = 300
PAUSE_MIN_S = 1.5
PAUSE_MAX_S = 4.0
MAX_TEXT = 2000

#: Statuses that mean "LinkedIn does not want this": the caller must leave the inbox alone for a day.
BLOCKED_STATUSES = (401, 403, 429, 999)

Fetch = Callable[[str], Awaitable[dict[str, Any]]]
Pause = Callable[[float, float], Awaitable[None]]

# One authenticated GET from inside the page, with the headers the web client sends.
FETCH_JS = r"""async (url) => {
  const cookie = document.cookie.match(/JSESSIONID="?([^";]+)"?/);
  const r = await fetch(url, {
    method: 'GET',
    credentials: 'include',
    headers: {
      'csrf-token': cookie ? cookie[1] : '',
      'x-restli-protocol-version': '2.0.0',
      accept: 'application/graphql',
      'x-li-lang': 'en_US',
    },
  });
  return { status: r.status, text: await r.text() };
}"""


def read_page_requests(urls: list[str]) -> dict[str, str | None]:
    """The mailbox URN and query ids, from the URLs the messaging page requested."""
    found: dict[str, str | None] = {
        "mailbox": None,
        "conversations": None,
        "messages": None,
    }
    for url in urls:
        m = re.search(r"mailboxUrn:([^,&)]+)", url)
        if m and not found["mailbox"]:
            found["mailbox"] = unquote(m.group(1))
        # The page also runs other queries under the same names (a sync-token list, an anchored history), whose
        # answers have another shape: take an id only from a request shaped like ours.
        for key, name, shape in (
            ("conversations", "messengerConversations", r"predicateUnions"),
            ("messages", "messengerMessages", r"variables=\(conversationUrn:[^,]+\)$"),
        ):
            q = re.search(r"queryId=(" + name + r"\.[0-9a-f]+)", url)
            if q and not found[key] and re.search(shape, url):
                found[key] = q.group(1)
    return found


def _enc(value: str) -> str:
    # LinkedIn rejects bare parentheses inside a URN, so nothing is left unencoded.
    return quote(value, safe="")


def list_url(mailbox: str, cursor: str | None, query_id: str) -> str:
    variables = (
        "(query:(predicateUnions:List((conversationCategoryPredicate:(category:PRIMARY_INBOX)))),"
        f"count:{PAGE_SIZE},mailboxUrn:{_enc(mailbox)}"
    )
    if cursor:
        variables += f",nextCursor:{_enc(cursor)}"
    return f"{GRAPHQL}?queryId={query_id}&variables={variables})"


def history_url(conversation_urn: str, query_id: str) -> str:
    return f"{GRAPHQL}?queryId={query_id}&variables=(conversationUrn:{_enc(conversation_urn)})"


def _text(value: Any) -> str:
    if isinstance(value, dict):
        return value.get("text") or ""
    return value or ""


def parse_conversation(element: dict[str, Any], mailbox: str) -> dict[str, Any] | None:
    """One list row as {urn, url, unread, last_activity_ms, person}; None for group and non-person chats."""
    others = [
        p
        for p in element.get("conversationParticipants") or []
        if p.get("hostIdentityUrn") != mailbox
    ]
    if element.get("groupChat") or len(others) != 1:
        return None
    member = (others[0].get("participantType") or {}).get("member")
    if not member:
        return None
    return {
        "urn": element.get("entityUrn"),
        "url": element.get("conversationUrl"),
        "unread": element.get("unreadCount") or 0,
        "last_activity_ms": element.get("lastActivityAt") or 0,
        "person": {
            "urn": others[0].get("hostIdentityUrn"),
            "name": (
                _text(member.get("firstName")) + " " + _text(member.get("lastName"))
            ).strip(),
            "headline": _text(member.get("headline")),
            "profile_url": member.get("profileUrl"),
        },
    }


def parse_messages(
    elements: list[dict[str, Any]], mailbox: str
) -> list[dict[str, Any]]:
    """Oldest first: {t, from_me, text}. Reactions and shared posts are not replies and are left out."""
    out = []
    for m in elements:
        sender = (m.get("sender") or {}).get("hostIdentityUrn")
        if not sender or not m.get("deliveredAt"):
            continue
        text = _text(m.get("body")).strip()
        if not text:
            render = m.get("renderContent") or []
            if not render or any(
                "hostUrnData" in r and r["hostUrnData"] for r in render
            ):
                continue
            text = "[attachment]"
        out.append(
            {
                "t": m["deliveredAt"],
                "from_me": sender == mailbox,
                "text": text[:MAX_TEXT],
            }
        )
    return sorted(out, key=lambda x: x["t"])


def _reason_for(status: int) -> str:
    if status in BLOCKED_STATUSES:
        return "blocked"
    return "stale_query" if status == 400 else "error"


async def read_inbox(
    fetch: Fetch,
    *,
    mailbox: str,
    since_ms: int = 0,
    cursor: str | None = None,
    max_list_pages: int = MAX_LIST_PAGES,
    max_histories: int = MAX_HISTORIES,
    max_seconds: float = MAX_SECONDS,
    pause: Pause,
    conversations_qid: str = CONVERSATIONS_QID,
    messages_qid: str = MESSAGES_QID,
) -> dict[str, Any]:
    """
    Read conversations active after ``since_ms``, newest first, from ``cursor`` (None = the top).

    stopped_reason: "since" (reached since_ms) or "end" (end of the list): complete; "limit" or "time":
    more is left, continue from next_cursor; "blocked", "stale_query", "error", "empty": the run failed
    (whatever was read before is still returned).
    """
    max_list_pages = max(1, min(max_list_pages, MAX_LIST_PAGES))
    max_histories = max(0, min(max_histories, MAX_HISTORIES))
    deadline = time.monotonic() + max(1.0, min(max_seconds, MAX_SECONDS))
    conversations: list[dict[str, Any]] = []
    requests = histories = pages = newest = 0
    here = cursor  # the cursor of the page being read: where to resume if it cannot be finished

    def done(reason: str, resume: str | None, detail: str = "") -> dict[str, Any]:
        return {
            "stopped_reason": reason,
            "detail": detail,
            "next_cursor": resume,
            "newest_activity_ms": newest,
            "requests_made": requests,
            "conversations": conversations,
        }

    async def get(url: str) -> tuple[dict[str, Any] | None, str, str]:
        nonlocal requests
        if requests:
            await pause(PAUSE_MIN_S, PAUSE_MAX_S)
        requests += 1
        res = await fetch(url)
        if res.get("status") != 200:
            status = int(res.get("status") or 0)
            return None, _reason_for(status), f"HTTP {status}"
        try:
            return json.loads(res["text"])["data"], "", ""
        except (ValueError, KeyError, TypeError):
            return None, "error", "the answer was not the expected JSON"

    while True:
        if pages >= max_list_pages:
            return done("limit", here)
        if time.monotonic() >= deadline:
            return done("time", here)
        data, reason, detail = await get(list_url(mailbox, here, conversations_qid))
        if data is None:
            return done(reason, here, detail)
        pages += 1
        block = data.get("messengerConversationsByCategoryQuery")
        if block is None:
            # name what did come back (field names only), so a changed request can be told from a refusal
            got = ", ".join(sorted(data)) if isinstance(data, dict) else "no data"
            return done(
                "error",
                here,
                f"no conversation list in the answer ({conversations_qid}: {got})",
            )
        elements = block.get("elements") or []
        if not elements:
            # An empty top page is a failure (signed out, blocked, changed), never "up to date".
            return done("empty" if cursor is None and pages == 1 else "end", None)
        newest = max(newest, max(e.get("lastActivityAt") or 0 for e in elements))
        fresh = [e for e in elements if (e.get("lastActivityAt") or 0) > since_ms]
        rows = [r for r in (parse_conversation(e, mailbox) for e in fresh) if r]
        if histories + len(rows) > max_histories:
            return done("limit", here)

        page_rows: list[dict[str, Any]] = []
        for row in rows:
            if time.monotonic() >= deadline:
                return done("time", here)
            data, reason, detail = await get(history_url(row["urn"], messages_qid))
            if data is None:
                conversations.extend(page_rows)
                return done(reason, here, detail)
            histories += 1
            messages = (data.get("messengerMessagesBySyncToken") or {}).get("elements")
            if messages is None:
                conversations.extend(page_rows)
                return done("error", here, "no messages in the answer")
            page_rows.append({**row, "messages": parse_messages(messages, mailbox)})
        conversations.extend(page_rows)

        if len(fresh) < len(elements):
            return done("since", None)
        here = (block.get("metadata") or {}).get("nextCursor")
        if not here:
            return done("end", None)


async def read_thread(
    fetch: Fetch,
    *,
    mailbox: str,
    conversation_urn: str,
    messages_qid: str = MESSAGES_QID,
) -> dict[str, Any]:
    """
    Read one conversation's latest messages: a single GET, no conversation list.

    Same answer shape as read_inbox, with the one conversation as {urn, messages}; stopped_reason is
    "end" on success, else "blocked", "stale_query" or "error".
    """
    res = await fetch(history_url(conversation_urn, messages_qid))
    reason, detail, found = "end", "", []
    if res.get("status") != 200:
        status = int(res.get("status") or 0)
        reason, detail = _reason_for(status), f"HTTP {status}"
    else:
        try:
            data = json.loads(res["text"])["data"]
            elements = data["messengerMessagesBySyncToken"]["elements"]
            found = [
                {"urn": conversation_urn, "messages": parse_messages(elements, mailbox)}
            ]
        except (ValueError, KeyError, TypeError):
            reason, detail = "error", "no messages in the answer"
    return {
        "stopped_reason": reason,
        "detail": detail,
        "next_cursor": None,
        "newest_activity_ms": 0,
        "requests_made": 1,
        "conversations": found,
    }


def register_inbox_tool(
    mcp: FastMCP,
    *,
    open_page: Callable[[Any, str], Awaitable[Any]],
    pause: Pause,
    tool_timeout: float,
) -> None:
    """Register msgkit_inbox. ``open_page`` is msgkit's navigation with the server's auth checks."""

    @mcp.tool(
        timeout=max(tool_timeout, MAX_SECONDS + 120),
        title="msgkit: Inbox (read-only)",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"person", "msgkit"},
    )
    @tool_errors
    async def msgkit_inbox(
        ctx: Context,
        since_ms: Annotated[int, Field(ge=0)] = 0,
        cursor: str = "",
        max_list_pages: Annotated[int, Field(ge=1, le=MAX_LIST_PAGES)] = MAX_LIST_PAGES,
        max_histories: Annotated[int, Field(ge=0, le=MAX_HISTORIES)] = MAX_HISTORIES,
        max_seconds: Annotated[int, Field(ge=1, le=MAX_SECONDS)] = MAX_SECONDS,
        conversation_urn: str = "",
    ) -> dict[str, Any]:
        """
        Read this account's own Focused inbox: 1:1 conversations active after since_ms, newest
        first, each with its latest messages. GET requests only; sends nothing and types nothing.
        Opening the messaging page may mark its top conversation as read.

        Returns {stopped_reason, detail, next_cursor, newest_activity_ms, requests_made,
        conversations: [{urn, url, unread, last_activity_ms,
        person: {urn, name, headline, profile_url}, messages: [{t, from_me, text}]}]}.
        stopped_reason is "since" or "end" (complete), "limit" or "time" (continue from
        next_cursor), or "blocked", "stale_query", "error", "empty", "no_mailbox" (failed).

        With conversation_urn (a urn an earlier call returned), only that conversation's latest
        messages are read, as {urn, messages}; the other arguments are ignored.
        """
        extractor = await get_ready_extractor(ctx, tool_name="msgkit_inbox")
        page = extractor._capture._session.page
        urls: list[str] = []

        def capture(request: Any) -> None:
            if "messaging" in request.url.lower() or "mailboxUrn" in request.url:
                urls.append(request.url)

        page.on("request", capture)
        try:
            session = await open_page(extractor, MESSAGING_URL)
            await pause(4.0, 6.0)
            found = read_page_requests(urls)
            if not found["mailbox"]:
                return {
                    "stopped_reason": "no_mailbox",
                    "detail": "the messaging page made no mailbox request",
                    "next_cursor": cursor or None,
                    "newest_activity_ms": 0,
                    "requests_made": 0,
                    "conversations": [],
                }

            async def fetch(url: str) -> dict[str, Any]:
                return await session.page.evaluate(FETCH_JS, url)

            if conversation_urn:
                return await read_thread(
                    fetch,
                    mailbox=found["mailbox"],
                    conversation_urn=conversation_urn,
                    messages_qid=found["messages"] or MESSAGES_QID,
                )

            return await read_inbox(
                fetch,
                mailbox=found["mailbox"],
                since_ms=since_ms,
                cursor=cursor or None,
                max_list_pages=max_list_pages,
                max_histories=max_histories,
                max_seconds=max_seconds,
                pause=pause,
                conversations_qid=found["conversations"] or CONVERSATIONS_QID,
                messages_qid=found["messages"] or MESSAGES_QID,
            )
        finally:
            page.remove_listener("request", capture)
            try:
                # leave the messaging page: its live updates would keep running and mark things read
                await page.goto("about:blank")
            except Exception:  # noqa: BLE001
                pass


__all__ = [
    "register_inbox_tool",
    "read_inbox",
    "read_thread",
    "parse_conversation",
    "parse_messages",
    "read_page_requests",
]
