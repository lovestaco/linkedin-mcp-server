"""msgkit_inbox: ceilings, stop rules and parsing, over scripted answers (no browser, no LinkedIn)."""

import json
from urllib.parse import unquote

import pytest

from linkedin_mcp_server.tools import msgkit_inbox as inbox

ME = "urn:li:fsd_profile:ME"


def conv(i, at, group=False):
    people = [
        {"hostIdentityUrn": ME},
        {
            "hostIdentityUrn": f"urn:li:fsd_profile:P{i}",
            "participantType": {
                "member": {
                    "firstName": {"text": f"First{i}"},
                    "lastName": {"text": "L"},
                    "headline": {"text": "h"},
                    "profileUrl": f"https://www.linkedin.com/in/P{i}",
                }
            },
        },
    ]
    return {
        "entityUrn": f"urn:li:msg_conversation:({ME},{i})",
        "conversationUrl": f"https://x/{i}",
        "lastActivityAt": at,
        "unreadCount": 0,
        "groupChat": group,
        "conversationParticipants": people,
    }


def msg(t, sender, text="hi", **extra):
    return {
        "deliveredAt": t,
        "sender": {"hostIdentityUrn": sender},
        "body": {"text": text},
        **extra,
    }


class Inbox:
    """Pages of conversations; every history has one message from them."""

    def __init__(self, pages, statuses=None):
        self.pages, self.statuses, self.urls = pages, statuses or {}, []

    async def __call__(self, url):
        self.urls.append(url)
        if len(self.urls) in self.statuses:
            return {"status": self.statuses[len(self.urls)], "text": ""}
        if "messengerConversations" in url:
            n = (
                int(unquote(url).split("nextCursor:c")[1].rstrip(")"))
                if "nextCursor:" in url
                else 0
            )
            meta = {"nextCursor": f"c{n + 1}"} if n + 1 < len(self.pages) else {}
            data = {
                "messengerConversationsByCategoryQuery": {
                    "elements": self.pages[n],
                    "metadata": meta,
                }
            }
        else:
            data = {
                "messengerMessagesBySyncToken": {
                    "elements": [msg(5, "urn:li:fsd_profile:P0")]
                }
            }
        return {"status": 200, "text": json.dumps({"data": data})}


def pages(count, size=20, top=10_000):
    return [
        [conv(p * size + i, top - (p * size + i)) for i in range(size)]
        for p in range(count)
    ]


async def run(fake, **kw):
    gaps = []

    async def pause(lo, hi):
        gaps.append((lo, hi))

    out = await inbox.read_inbox(fake, mailbox=ME, pause=pause, **kw)
    return out, gaps


@pytest.mark.asyncio
async def test_ceilings_hold_whatever_the_caller_asks():
    fake = Inbox(pages(10))
    out, gaps = await run(fake, max_list_pages=100, max_histories=1000)
    assert out["stopped_reason"] == "limit"
    assert len(out["conversations"]) == 40
    assert (
        out["next_cursor"] == "c2"
    )  # the third page was listed but not read: resume at it
    assert out["requests_made"] == len(fake.urls) == 43
    assert gaps == [(inbox.PAUSE_MIN_S, inbox.PAUSE_MAX_S)] * 42


@pytest.mark.asyncio
async def test_resume_from_cursor_reaches_the_end():
    fake = Inbox(pages(3))
    out, _ = await run(fake, cursor="c2")
    assert (out["stopped_reason"], out["next_cursor"], len(out["conversations"])) == (
        "end",
        None,
        20,
    )


@pytest.mark.asyncio
async def test_stops_at_since_and_reports_newest():
    fake = Inbox(pages(3))
    out, _ = await run(fake, since_ms=10_000 - 3)
    assert out["stopped_reason"] == "since"
    assert len(out["conversations"]) == 3
    assert out["newest_activity_ms"] == 10_000
    assert out["requests_made"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,reason",
    [
        (429, "blocked"),
        (403, "blocked"),
        (999, "blocked"),
        (400, "stale_query"),
        (500, "error"),
    ],
)
async def test_first_bad_status_stops_without_retry(status, reason):
    fake = Inbox(pages(2), statuses={3: status})
    out, _ = await run(fake)
    assert out["stopped_reason"] == reason
    assert len(fake.urls) == 3  # nothing after the bad answer
    assert len(out["conversations"]) == 1  # what was read is kept
    assert (
        out["next_cursor"] is None
    )  # the unfinished (top) page is read again next time


@pytest.mark.asyncio
async def test_empty_top_page_is_a_failure():
    out, _ = await run(Inbox([[]]))
    assert out["stopped_reason"] == "empty"


@pytest.mark.asyncio
async def test_group_chats_cost_no_history_request():
    fake = Inbox([[conv(1, 100, group=True), conv(2, 90)]])
    out, _ = await run(fake)
    assert len(out["conversations"]) == 1 and out["requests_made"] == 2


def test_sender_not_actor_and_what_counts_as_a_reply():
    them = "urn:li:fsd_profile:T"
    got = inbox.parse_messages(
        [
            msg(3, them, ""),  # a reaction only: nothing
            msg(4, them, "", renderContent=[{"hostUrnData": {"type": "FEED_UPDATE"}}]),
            msg(5, them, "", renderContent=[{"file": {}}]),
            msg(1, ME, "hello", actor={"hostIdentityUrn": them}),
        ],
        ME,
    )
    assert got == [
        {"t": 1, "from_me": True, "text": "hello"},
        {"t": 5, "from_me": False, "text": "[attachment]"},
    ]


def test_page_requests_and_urn_encoding():
    found = inbox.read_page_requests(
        [
            "https://x/graphql?queryId=messengerConversations.5c0c&variables=(mailboxUrn:urn%3Ali%3Afsd_profile%3AME,syncToken:x)",
            "https://x/graphql?queryId=messengerConversations.ab12&variables=(query:(predicateUnions:List()),mailboxUrn:urn%3Ali%3Afsd_profile%3AME)",
            "https://x/graphql?queryId=messengerMessages.9f&variables=(conversationUrn:urn%3Ax,countBefore:20)",
        ]
    )
    assert found == {
        "mailbox": ME,
        "conversations": "messengerConversations.ab12",
        "messages": None,
    }
    url = inbox.history_url("urn:li:msg_conversation:(a,b==)", "q")
    assert url.endswith(
        "(conversationUrn:urn%3Ali%3Amsg_conversation%3A%28a%2Cb%3D%3D%29)"
    )


async def test_read_thread_is_one_get_of_that_conversation():
    asked = []

    async def fetch(url):
        asked.append(url)
        data = {"messengerMessagesBySyncToken": {"elements": [msg(5, "me", "yo")]}}
        return {"status": 200, "text": json.dumps({"data": data})}

    out = await inbox.read_thread(fetch, mailbox="me", conversation_urn="urn:c(1)")
    assert len(asked) == 1 and "urn:c(1)" in unquote(asked[0])
    assert out["stopped_reason"] == "end" and out["requests_made"] == 1
    assert out["conversations"] == [
        {"urn": "urn:c(1)", "messages": [{"t": 5, "from_me": True, "text": "yo"}]}
    ]


@pytest.mark.parametrize("status,reason", [(429, "blocked"), (400, "stale_query")])
async def test_read_thread_reports_a_refusal(status, reason):
    async def fetch(url):
        return {"status": status, "text": ""}

    out = await inbox.read_thread(fetch, mailbox="me", conversation_urn="urn:c")
    assert out["stopped_reason"] == reason and out["conversations"] == []
