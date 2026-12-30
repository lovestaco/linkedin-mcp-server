"""Browser-DOM tests for sending a PDF with a message."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from linkedin_mcp_server.linkedin import message_sender
from linkedin_mcp_server.linkedin.contracts import refuse_an_invalid_attachment
from linkedin_mcp_server.linkedin.message_sender import (
    MessageSender,
    _ProfileMessageTargetResolution,
)
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from tests.test_send_message_confirmation_dom import (
    COMPOSE_URL,
    MESSAGE,
    PROFILE_PATH,
    SERVER_REPLACEMENT_SEND_JS,
    TARGET,
    _sender,
    compose_page,
    dom_page,  # noqa: F401
)

pytestmark = [pytest.mark.browser_dom, pytest.mark.xdist_group("browser_runtime")]

NAME = "media-kit.pdf"


def attachment_page(*, uploads: bool = True, shown_after_send: bool = True) -> str:
    """The composer as LinkedIn builds it: two inputs, a preview, Send off when empty."""
    return compose_page(
        """
  const form = document.getElementById('composer-scope');
  const button = document.getElementById('send');
  const editor = document.getElementById('composer');
  form.insertAdjacentHTML('beforeend',
    '<div><input type="file" hidden accept="image/*"></div>'
    + '<div><input id="doc" type="file" hidden accept="image/*,.pdf,.doc"></div>'
    + '<div id="preview"></div>');
  let file = null;
  const refresh = () => { button.disabled = !file && !editor.innerText.trim(); };
  refresh();
  editor.addEventListener('input', refresh);
  document.getElementById('doc').addEventListener('change', event => {
    const name = event.target.files[0].name;
    document.getElementById('preview').textContent = name;
    if (__UPLOADS__) setTimeout(() => { file = name; refresh(); }, 100);
  });
  button.addEventListener('click', () => {
    document.body.dataset.sentFile = file || 'none';
    const name = file;
    setTimeout(() => {
      if (!name || !__SHOWN__) return;
      const items = document.querySelectorAll('#thread [data-view-name]');
      const card = document.createElement('div');
      card.innerHTML = '<button><div><div><p>' + name + '</p><p>933 KB</p></div>'
        + '<div><p>Download</p></div></div></button>';
      items[items.length - 1].appendChild(card);
    }, 200);
  });
""".replace("__UPLOADS__", str(uploads).lower()).replace(
            "__SHOWN__", str(shown_after_send).lower()
        )
        + SERVER_REPLACEMENT_SEND_JS,
        recipient_path=PROFILE_PATH,
    )


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / NAME
    path.write_bytes(b"%PDF-1.7\n")
    return str(path)


# As measured live: LinkedIn swaps its placeholder for one item that holds the
# text in a <p> inside two <div>s, then the file as a <button> card.
LIVE_ITEM_SEND_JS = """
  document.getElementById('send').addEventListener('click', event => {
    event.preventDefault();
    document.body.dataset.clicked = 'true';
    const lines = [...document.getElementById('composer').querySelectorAll('p')]
      .map(p => p.innerText.replace(/\\n$/, ''));
    const text = __TEXT__ || lines.join('<br>');
    document.getElementById('composer').innerHTML = '<p><br></p>';
    setTimeout(() => {
      const item = messageItem('', 'urn:li:msg_message:(self,server-new)', SELF_URN);
      item.querySelector('.message-unit').remove();
      item.insertAdjacentHTML('beforeend', '<div><div><p>' + text + '</p></div></div>'
        + '<div><button><div><div><p>media-kit.pdf</p><p>933 KB</p></div>'
        + '<div><p>Download</p></div></div></button></div>');
      document.getElementById('thread').appendChild(item);
    }, 50);
  });
"""


async def send_file(
    page, html: str, attachment_path: str | None, message: str = MESSAGE
) -> dict:
    await page.goto(COMPOSE_URL)
    await page.set_content(html)
    sender = _sender(page)
    with (
        patch.object(
            MessageSender,
            "_read_profile_message_target",
            AsyncMock(return_value=_ProfileMessageTargetResolution("resolved", TARGET)),
        ),
        patch.object(PageNavigator, "_navigate_to_page", AsyncMock()),
        patch(
            "linkedin_mcp_server.linkedin.message_sender._message_page_url_is_safe",
            return_value=True,
        ),
    ):
        return await sender.send_message(
            "fadi-eliwi",
            message,
            confirm_send=True,
            attachment_path=attachment_path,
        )


async def test_file_goes_with_the_text(dom_page, pdf):  # noqa: F811
    result = await send_file(dom_page, attachment_page(), pdf)
    assert result["status"] == "sent", result
    assert result["attachment_sent"] is True
    assert await dom_page.evaluate("document.body.dataset.sentFile") == NAME


@pytest.mark.parametrize(
    ("shown", "status"), [("null", "sent"), ("'other text'", "send_unconfirmed")]
)
async def test_multi_line_text_is_read_beside_the_file_card(
    dom_page,  # noqa: F811
    pdf,
    shown,
    status,
):
    html = attachment_page(shown_after_send=False).replace(
        SERVER_REPLACEMENT_SEND_JS, LIVE_ITEM_SEND_JS.replace("__TEXT__", shown)
    )
    html = html.replace('height:30px"></div>', 'height:30px"><p><br></p></div>')
    result = await send_file(dom_page, html, pdf, "Hey there,\n\nsee the attached PDF.")
    assert result["status"] == status, result
    assert result.get("attachment_sent") is (True if status == "sent" else None)


async def test_a_slow_file_message_is_still_confirmed(
    dom_page,  # noqa: F811
    pdf,
):
    slow = LIVE_ITEM_SEND_JS.replace("__TEXT__", "null").replace("}, 50);", "}, 4000);")
    assert "}, 4000);" in slow
    html = attachment_page(shown_after_send=False).replace(
        SERVER_REPLACEMENT_SEND_JS, slow
    )
    html = html.replace('height:30px"></div>', 'height:30px"><p><br></p></div>')
    dom_page.set_default_timeout(2_000)
    result = await send_file(dom_page, html, pdf, "Hey there,\n\nsee the attached PDF.")
    assert (result["status"], result.get("attachment_sent")) == ("sent", True), result


async def test_failed_upload_sends_nothing(dom_page, pdf, monkeypatch):  # noqa: F811
    monkeypatch.setattr(message_sender, "_ATTACHMENT_UPLOAD_TIMEOUT_MS", 500)
    result = await send_file(dom_page, attachment_page(uploads=False), pdf)
    assert result["status"] == "attachment_failed"
    assert (result["sent"], result["retry_safe"]) == (False, True)
    assert await dom_page.evaluate("document.body.dataset.clicked") is None
    assert await dom_page.inner_text("#composer") == ""


async def test_composer_without_a_file_input_sends_nothing(dom_page, pdf):  # noqa: F811
    html = compose_page(SERVER_REPLACEMENT_SEND_JS, recipient_path=PROFILE_PATH)
    result = await send_file(dom_page, html, pdf)
    assert result["status"] == "attachment_failed"
    assert await dom_page.evaluate("document.body.dataset.clicked") is None


async def test_file_not_seen_is_still_sent_text(dom_page, pdf, monkeypatch):  # noqa: F811
    monkeypatch.setattr(message_sender, "_ATTACHMENT_SEEN_TIMEOUT_SECONDS", 0.6)
    result = await send_file(dom_page, attachment_page(shown_after_send=False), pdf)
    assert result["status"] == "sent"
    assert (result["sent"], result["retry_safe"]) == (True, False)
    assert result["attachment_sent"] is False


async def test_text_only_send_touches_no_file(dom_page):  # noqa: F811
    result = await send_file(dom_page, attachment_page(), None)
    assert result["status"] == "sent"
    assert "attachment_sent" not in result
    assert await dom_page.evaluate("document.body.dataset.sentFile") == "none"


def test_only_a_real_pdf_is_accepted(tmp_path, pdf):
    fake = tmp_path / "fake.pdf"
    fake.write_bytes(b"hello")
    text = tmp_path / "notes.txt"
    text.write_text("x")
    assert refuse_an_invalid_attachment("someone", None) is None
    assert refuse_an_invalid_attachment("someone", pdf) is None
    for bad in (str(fake), str(text), str(tmp_path / "gone.pdf"), NAME):
        refusal = refuse_an_invalid_attachment("someone", bad)
        assert refusal is not None
        assert refusal["status"] == "invalid_attachment"
        assert refusal["retry_safe"] is True
