"""Browser-DOM tests for LinkedIn's newer (Tiptap) messaging layout.

Two layouts are served depending on the account. The older one wraps the
composer in a <form> or dialog and tags messages with data-view-name /
data-event-urn; the other tests in this suite pin that layout. The newer one has
neither: the compose route moves to /messaging/thread/new/?recipientUrns=List(..),
the composer sits straight under <main>, its Send button is a plain
type="button", messages are flat [role="listitem"] rows (a sender header is a
row of its own) with no event URN, and profiles are linked by URN.

The synthetic page below mirrors that structure as measured on a live account.
No LinkedIn page is loaded and no account action is performed.
"""

from __future__ import annotations

import json
import os
from unittest.mock import AsyncMock, patch

import pytest
from patchright.async_api import async_playwright

from linkedin_mcp_server.linkedin.message_sender import (
    _MESSAGE_COMPOSER_OWNER_JS,
    _MESSAGE_COMPOSER_STATE_JS,
    MessageSender,
    _ProfileMessageTarget,
    _ProfileMessageTargetResolution,
)
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import PageSession
from linkedin_mcp_server.tools.msgkit import _DM_THREAD_JS

pytestmark = [
    pytest.mark.browser_dom,
    pytest.mark.xdist_group("browser_runtime"),
]

URN = "ACoAAB"
SELF_URN = "ACoAAS"
OTHER_URN = "ACoAAX"
MESSAGE = "UNDELIVERED SENTINEL"
NEW_ROUTE = (
    f"https://www.linkedin.com/messaging/thread/new/?recipientUrns=List%28{URN}%29"
)
TARGET = _ProfileMessageTarget(
    profile_path="/in/fadi-eliwi/",
    profile_urn=URN,
    compose_url="https://www.linkedin.com/messaging/compose/?recipient=" + URN,
    display_name="Fadi Al Eliwi",
)
TARGET_ARG = {"profilePath": TARGET.profile_path, "profileUrn": URN}


def _sender(page) -> MessageSender:
    session = PageSession(page)
    return MessageSender(session, PageNavigator(session))


@pytest.fixture
async def dom_page():
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(
                channel="chromium", headless=True
            )
            page = await browser.new_page()
        except Exception as exc:
            if os.environ.get("CI"):
                raise
            pytest.skip(f"chromium unavailable: {exc}")
        page.set_default_timeout(800)
        page.set_default_navigation_timeout(10_000)
        await page.route(
            "https://www.linkedin.com/**",
            lambda route: route.fulfill(
                status=200,
                content_type="text/html",
                body='<!DOCTYPE html><html><head><meta charset="utf-8"></head></html>',
            ),
        )
        try:
            yield page
        finally:
            await browser.close()


def _header(urn: str, name: str) -> str:
    return (
        f'<figure><a href="/in/{urn}/"><img alt="" width="8" height="8"></a></figure>'
        f'<a href="/in/{urn}/"><p>{name}</p></a><p>\u2022</p><p>12:05 PM</p>'
    )


def _history(*, last_sender: str | None = None, text: str = "Hello earlier") -> str:
    """One earlier message: its row holds the sender header and the body together."""
    if last_sender is None:
        return ""
    urn = SELF_URN if last_sender == "me" else URN
    name = "Me" if last_sender == "me" else "Fadi Al Eliwi"
    return (
        f'<div role="listitem">{_header(urn, name)}'
        f"<div><div><p>{text}</p></div></div></div>"
    )


# What the page does on a click of Send. LinkedIn shows the message first as a
# placeholder row (marked "Sending", no profile link in it) and renders the
# delivered message, with its sender header, a moment later (measured live).
SEND_DELIVERS_AS_ME = ""
SEND_DELIVERS_AS_THE_RECIPIENT = "window.__sender = 'recipient';"
SEND_STAYS_A_PLACEHOLDER = "window.__sender = 'me'; window.__stays = true;"
SEND_NEVER_SHOWS = "window.__sender = 'nobody';"
SEND_DELIVERS_WITHOUT_A_HEADER = "window.__sender = 'me'; window.__grouped = true;"

_PAGE_SCRIPT = """
  const editor = document.getElementById('editor');
  const send = document.getElementById('send');
  const list = document.getElementById('list');
  document.execCommand('defaultParagraphSeparator', false, 'p');
  const draft = () => [...editor.querySelectorAll('p')]
    .map(p => p.innerText.replace(/\\n$/, '')).join('\\n').trim();
  editor.addEventListener('input', () => { send.disabled = !draft(); });
  const esc = t => t.replace(/&/g, '&amp;').replace(/</g, '&lt;');
  const header = (urn, name) =>
    '<figure><a href="/in/' + urn + '/"><img alt="" width="8" height="8"></a></figure>'
    + '<a href="/in/' + urn + '/"><p>' + name + '</p></a><p>\u2022</p><p>12:10 PM</p>';
  send.addEventListener('click', () => {
    const text = draft();
    if (!text) return;
    const who = window.__sender || 'me';
    editor.innerHTML = '<p><br></p>';
    send.disabled = true;
    if (who === 'nobody') return;   // the message never shows up
    const urn = who === 'me' ? '__SELF__' : '__URN__';
    const name = who === 'me' ? 'Me' : 'Fadi Al Eliwi';
    const row = document.createElement('div');
    row.setAttribute('role', 'listitem');
    // Placeholder: marked Sending, raw newlines, no profile link.
    row.innerHTML = '<div aria-label="Sending"></div><p>' + name + '</p><p>\u2022</p><p>12:10 PM</p>'
      + '<div><div><p style="white-space:pre-wrap">' + (window.__bodyHtml || esc(text)) + '</p></div></div>';
    list.appendChild(row);
    if (window.__stays) return;     // never delivered: the placeholder stays
    setTimeout(() => {
      const body = (window.__bodyHtml || esc(text).split('\\n').join('<br>'));
      row.innerHTML = (window.__grouped ? '' : header(urn, name))
        + '<div><div><p>' + body + '</p></div></div>';
    }, 300);
  });
"""


def _page(
    *,
    header_href: str = f"/in/{URN}/",
    history: str = "",
    sender_script: str = "",
    sidebar_text: str = "",
    with_form_elsewhere: bool = True,
) -> str:
    """The newer layout: sidebar list, then a pane of header, rows and composer."""
    other = (
        '<form><input aria-label="Search" type="text"></form>'
        '<div role="dialog" style="display:none">noise</div>'
        if with_form_elsewhere
        else ""
    )
    script = _PAGE_SCRIPT.replace("__SELF__", SELF_URN).replace("__URN__", URN)
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>
      {other}
      <main>
        <div id="sidebar">
          <ul><li role="listitem"><span>{sidebar_text}</span> Fadi Al Eliwi</li></ul>
        </div>
        <div id="pane">
          <h2>Messaging</h2>
          <a href="{header_href}">Fadi Al Eliwi</a>
          <div id="list">{history}</div>
          <div id="composer-wrap"><div><div>
            <div id="editor" role="textbox" contenteditable="true" tabindex="0"
                 style="display:block;width:300px;height:40px"><p><br></p></div>
          </div></div>
          <div id="tools">
            <button type="button" aria-label="Emoji">e</button>
            <button type="button" id="send" disabled>Send</button>
          </div></div>
        </div>
      </main>
      <script>{script}{sender_script}</script>
    </body></html>"""


async def _open(page, html: str, route: str = NEW_ROUTE) -> None:
    await page.goto(route)
    await page.set_content(html)


async def _send(page, html: str, *, message: str = MESSAGE) -> dict:
    await _open(page, html)
    sender = _sender(page)
    with (
        patch.object(PageNavigator, "_navigate_to_page", new_callable=AsyncMock),
        patch.object(
            sender,
            "_read_profile_message_target",
            new_callable=AsyncMock,
            return_value=_ProfileMessageTargetResolution("resolved", TARGET),
        ),
    ):
        return await sender.send_message("fadi-eliwi", message, confirm_send=True)


class TestComposerState:
    async def test_the_composer_without_form_or_dialog_is_recognised(self, dom_page):
        await _open(dom_page, _page(history=_history(last_sender="me")))

        state = await dom_page.evaluate(_MESSAGE_COMPOSER_STATE_JS, TARGET_ARG)

        assert state["status"] == "valid"
        assert state["submitCount"] == 1
        assert state["empty"] is True
        assert state["enterToSend"] is False
        # Empty draft: the Send button exists but is not usable yet.
        assert state["submitUsable"] is False

    async def test_the_header_link_by_urn_names_the_target(self, dom_page):
        await _open(dom_page, _page(header_href=f"/in/{URN}/"))
        state = await dom_page.evaluate(_MESSAGE_COMPOSER_STATE_JS, TARGET_ARG)
        assert state["status"] == "valid"

    async def test_the_header_link_by_vanity_name_names_the_target(self, dom_page):
        await _open(dom_page, _page(header_href="/in/fadi-eliwi/"))
        state = await dom_page.evaluate(_MESSAGE_COMPOSER_STATE_JS, TARGET_ARG)
        assert state["status"] == "valid"

    async def test_a_header_link_to_someone_else_is_a_mismatch(self, dom_page):
        await _open(dom_page, _page(header_href=f"/in/{OTHER_URN}/"))
        state = await dom_page.evaluate(_MESSAGE_COMPOSER_STATE_JS, TARGET_ARG)
        assert state["status"] == "recipient_mismatch"

    async def test_history_links_do_not_count_as_a_contradiction(self, dom_page):
        # Our own header row links someone else (us); it is history, not identity.
        await _open(dom_page, _page(history=_history(last_sender="me")))
        state = await dom_page.evaluate(_MESSAGE_COMPOSER_STATE_JS, TARGET_ARG)
        assert state["status"] == "valid"

    async def test_no_send_button_is_not_usable(self, dom_page):
        html = _page().replace(">Send</button>", ">Schedule</button>")
        await _open(dom_page, html)
        state = await dom_page.evaluate(_MESSAGE_COMPOSER_STATE_JS, TARGET_ARG)
        # With no Send button there is no composer box to pin.
        assert state["status"] == "missing_owner"
        assert state["submitCount"] == 0


class TestRoute:
    async def _owner(self, page, route: str):
        await _open(page, _page(), route)
        return await page.evaluate_handle(
            _MESSAGE_COMPOSER_OWNER_JS,
            {"target": TARGET_ARG, "expectedRoute": route},
        )

    async def test_the_new_thread_route_naming_the_target_pins(self, dom_page):
        owner = await self._owner(dom_page, NEW_ROUTE)
        assert await owner.json_value() is not None

    @pytest.mark.parametrize(
        "route",
        [
            # another recipient
            f"https://www.linkedin.com/messaging/thread/new/?recipientUrns=List%28{OTHER_URN}%29",
            # the target and someone else
            f"https://www.linkedin.com/messaging/thread/new/?recipientUrns=List%28{URN}%2C{OTHER_URN}%29",
            # no recipient named at all
            "https://www.linkedin.com/messaging/thread/new/",
            # a recipient that is not a List(...)
            f"https://www.linkedin.com/messaging/thread/new/?recipientUrns={URN}",
        ],
    )
    async def test_any_other_new_thread_route_is_refused(self, dom_page, route):
        owner = await self._owner(dom_page, route)
        assert await owner.json_value() is None


class TestSend:
    async def test_a_sent_message_is_confirmed(self, dom_page):
        result = await _send(dom_page, _page(history=_history(last_sender="me")))

        assert result["status"] == "sent"
        assert result["sent"] is True
        assert result["recipient_selected"] is True

    async def test_a_sent_message_is_confirmed_in_a_thread_with_no_history(
        self, dom_page
    ):
        result = await _send(dom_page, _page())
        assert result["status"] == "sent"

    async def test_a_sent_message_is_confirmed_after_the_recipients_message(
        self, dom_page
    ):
        result = await _send(
            dom_page, _page(history=_history(last_sender="them", text="Hi there"))
        )
        assert result["status"] == "sent"

    async def test_a_multi_line_message_is_confirmed(self, dom_page):
        # The row holds a header and a body: the body is one of several <p>.
        result = await _send(dom_page, _page(), message="line one\nline two")
        assert result["status"] == "sent"

    async def test_a_multi_line_message_is_written_when_paragraphs_carry_a_class(
        self, dom_page
    ):
        # LinkedIn's Tiptap editor gives every paragraph it holds a generated
        # class (December 2026). That used to read as "not our text", so every
        # multi-line send stopped with compose_interact_failed.
        classed = """
          const ed = document.getElementById('editor');
          const mark = () => ed.querySelectorAll('p').forEach(p => {
            if (!p.hasAttribute('class')) p.setAttribute('class', 'aoxjy1');
          });
          new MutationObserver(mark).observe(ed, {childList: true, subtree: true});
        """
        result = await _send(
            dom_page,
            _page(sender_script=classed),
            message="line one\n\nline two\nline three",
        )
        assert result["status"] == "sent"

    async def test_a_multi_line_message_is_written_over_the_placeholder(self, dom_page):
        # The empty editor is one paragraph carrying data-placeholder. Chrome
        # copies it onto every line insertText creates, and Tiptap removes it
        # only afterwards, so the read-back in the same instant still sees it.
        placeholder = """
          const ed = document.getElementById('editor');
          ed.innerHTML = '<p class="aoxjy1" data-placeholder="Write a message"><br></p>';
          new MutationObserver(() => {
            const lines = ed.querySelectorAll('p');
            if (lines.length > 1) lines.forEach(p => p.removeAttribute('data-placeholder'));
          }).observe(ed, {childList: true, subtree: true});
        """
        result = await _send(
            dom_page,
            _page(sender_script=placeholder),
            message="line one\n\nline two\nline three",
        )
        assert result["status"] == "sent"

    async def test_a_paragraph_with_another_attribute_is_still_refused(self, dom_page):
        # Only a class is tolerated: a style, id or data attribute means the
        # editor holds something this tool did not write.
        styled = """
          const ed = document.getElementById('editor');
          const mark = () => ed.querySelectorAll('p').forEach(p => {
            if (!p.hasAttribute('data-x')) p.setAttribute('data-x', '1');
          });
          new MutationObserver(mark).observe(ed, {childList: true, subtree: true});
        """
        result = await _send(
            dom_page, _page(sender_script=styled), message="line one\nline two"
        )
        assert result["status"] != "sent"

    async def test_a_message_that_never_appears_is_unconfirmed(self, dom_page):
        result = await _send(dom_page, _page(sender_script=SEND_NEVER_SHOWS))

        assert result["status"] == "send_unconfirmed"
        assert result.get("sent") is not True
        assert result["retry_safe"] is False

    async def test_a_placeholder_row_is_not_yet_a_send(self, dom_page):
        # The message shows as "Sending" with no sender header and never gets one.
        result = await _send(dom_page, _page(sender_script=SEND_STAYS_A_PLACEHOLDER))
        assert result["status"] == "send_unconfirmed"
        assert result.get("sent") is not True

    async def test_a_profile_link_in_the_body_is_not_a_sender_header(self, dom_page):
        # A message that links a profile has an anchor in its body; on a row still
        # marked Sending that anchor must not pass for a sender header.
        message = "see Someone"
        body = f'see <a href="/in/{OTHER_URN}/">Someone</a>'
        result = await _send(
            dom_page,
            _page(
                sender_script=SEND_STAYS_A_PLACEHOLDER
                + f"window.__bodyHtml = {json.dumps(body)};"
            ),
            message=message,
        )
        assert result["status"] == "send_unconfirmed"

    async def test_a_delivered_row_without_a_header_stays_unconfirmed(self, dom_page):
        # Conservative: a follow-up rendered with no header carries no sender to read.
        result = await _send(
            dom_page,
            _page(
                history=_history(last_sender="me"),
                sender_script=SEND_DELIVERS_WITHOUT_A_HEADER,
            ),
        )
        assert result["status"] == "send_unconfirmed"

    async def test_the_same_text_from_the_recipient_does_not_confirm(self, dom_page):
        result = await _send(
            dom_page,
            _page(
                history=_history(last_sender="them", text="Hi there"),
                sender_script=SEND_DELIVERS_AS_THE_RECIPIENT,
            ),
        )

        assert result["status"] == "send_unconfirmed"

    async def test_the_same_text_already_in_the_thread_does_not_confirm(self, dom_page):
        # The text was sent before: only one MORE copy than before may confirm,
        # so a send that adds nothing must not be mistaken for the old one.
        result = await _send(
            dom_page,
            _page(
                history=_history(last_sender="me", text=MESSAGE),
                sender_script=SEND_NEVER_SHOWS,
            ),
        )

        assert result["status"] == "send_unconfirmed"

    async def test_a_sidebar_row_with_the_same_text_is_not_counted(self, dom_page):
        # A conversation-list preview outside the pane must not stand in for the message.
        result = await _send(
            dom_page,
            _page(sidebar_text=MESSAGE, sender_script=SEND_NEVER_SHOWS),
        )
        assert result["status"] == "send_unconfirmed"

    async def test_a_contradicting_header_stops_the_send(self, dom_page):
        result = await _send(dom_page, _page(header_href=f"/in/{OTHER_URN}/"))

        # No valid composer is ever seen, so the send stops before text entry.
        assert result["status"] in {
            "composer_unavailable",
            "recipient_resolution_failed",
        }
        assert result.get("sent") is not True
        assert (
            await dom_page.evaluate(
                "document.getElementById('editor').innerText.trim()"
            )
            == ""
        )

    async def test_a_new_thread_route_for_someone_else_stops_the_send(self, dom_page):
        await dom_page.goto(
            f"https://www.linkedin.com/messaging/thread/new/?recipientUrns=List%28{OTHER_URN}%29"
        )
        await dom_page.set_content(_page())
        sender = _sender(dom_page)
        with (
            patch.object(PageNavigator, "_navigate_to_page", new_callable=AsyncMock),
            patch.object(
                sender,
                "_read_profile_message_target",
                new_callable=AsyncMock,
                return_value=_ProfileMessageTargetResolution("resolved", TARGET),
            ),
        ):
            result = await sender.send_message("fadi-eliwi", MESSAGE, confirm_send=True)

        assert result["status"] == "recipient_resolution_failed"
        assert (
            await dom_page.evaluate(
                "document.getElementById('editor').innerText.trim()"
            )
            == ""
        )


class TestDmCheckRead:
    async def test_rows_in_the_thread_pane_are_the_conversation(self, dom_page):
        await _open(dom_page, _page(history=_history(last_sender="them", text="Hi")))

        info = await dom_page.evaluate(_DM_THREAD_JS)

        assert info["layout"] == "tiptap"
        assert info["composer"] is True
        assert (
            info["events"] == 1
        )  # one row (header and body); the sidebar row is excluded
        assert "Fadi Al Eliwi" in info["senders"]
        assert "Hi" in info["text"]

    async def test_an_empty_thread_has_no_events(self, dom_page):
        await _open(dom_page, _page())

        info = await dom_page.evaluate(_DM_THREAD_JS)

        assert info["layout"] == "tiptap"
        assert info["events"] == 0

    async def test_the_older_layout_is_still_read_by_its_own_classes(self, dom_page):
        await dom_page.goto(
            "https://www.linkedin.com/messaging/compose/?recipient=" + URN
        )
        await dom_page.set_content(
            """<main><div class="msg-s-message-list-content">
                 <div class="msg-s-event-listitem__body">Hello old</div>
                 <div class="msg-s-event-listitem__body">Hello again</div>
               </div>
               <form><div role="textbox" contenteditable="true"
                 style="display:block;width:100px;height:20px"></div></form></main>"""
        )

        info = await dom_page.evaluate(_DM_THREAD_JS)

        assert info["layout"] == "legacy"
        assert info["events"] == 2  # [class*="msg-s-event"] matches both bodies
        assert "Hello old" in info["text"]
