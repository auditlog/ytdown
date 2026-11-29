"""Regression coverage for account boundaries, article extraction and both exporters."""

import io
import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from docx import Document
from PIL import Image

from bot import articles
from bot.article_documents import write_docx, write_pdf
from bot.handlers import articles as handlers
from bot.handlers.callback_parsing import is_work_callback
from bot.media import network
from bot.media.store import MediaError
from bot.security_policy import extract_url_from_text, medium_story_url
from bot.services.auth_service import consume_pending_action, store_pending_action

URL = "https://medium.com/publication/title-abc012def345"
STORY_ID = "abc012def345"
BODY = """<article><h1>Zażółć gęślą</h1><section><p>Wstęp z <b>wyróżnieniem</b>.</p>
<h2>Rozdział</h2><ol><li>jeden</li><li>dwa</li></ol><blockquote>Cytat.</blockquote>
<pre>  code &lt;x&gt;</pre><figure><img src="https://miro.medium.com/one.jpg" alt="Ilustracja"/></figure>
<p><a href="https://example.org/a">Źródło</a><a href="file:///etc/passwd">plik</a></p>
<p>Ostatni akapit.</p></section><footer><p>Rekomendacje</p></footer></article>"""


def page(body=BODY, locked=False, key=STORY_ID):
    state = {
        "Post:" + key: {"viewerEdge": {"fullContent": {"__ref": "Content:1"}}},
        "Content:1": {"isLockedPreviewOnly": locked},
    }
    return (
        '<meta name="author" content="Autor"><script>window.__APOLLO_STATE__ = '
        + json.dumps(state)
        + ";</script>"
        + body
    ).encode()


def test_link_scope_and_mixed_text():
    assert medium_story_url(URL + "?source=feed") == URL
    assert medium_story_url("https://medium.com/p/" + STORY_ID)
    for url in (
        URL.replace("https:", "http:"),
        URL.replace("medium.com", "medium.com.other.org"),
        URL.replace("medium.com", "user@medium.com"),
        "https://medium.com/publication",
    ):
        assert medium_story_url(url) is None
    video = "https://youtu.be/example"
    assert extract_url_from_text(f"{URL} {video}", include_articles=True) == URL
    assert extract_url_from_text(f"{video} {URL}", include_articles=True) == video
    assert extract_url_from_text(URL) is None


@pytest.mark.parametrize(
    "raw",
    [
        page(locked=True),
        page(key="not-this-post"),
        BODY.encode(),
        page(body=BODY.replace("<section>", '<section data-testid="paywall">')),
    ],
)
def test_preview_or_unknown_state_refused(raw):
    with pytest.raises(MediaError):
        articles.parse_article(raw, URL)


def test_public_short_article():
    ld = json.dumps({"@type": "Article", "url": URL, "isAccessibleForFree": True})
    raw = f'<script type="application/ld+json">{ld}</script><article><h1>Title</h1><p>Short.</p></article>'
    assert articles.parse_article(raw.encode(), URL).title == "Title"


@pytest.mark.parametrize("locked", [True, False])
def test_member_access_from_argument_keyed_post_content(locked):
    post = {
        "id": STORY_ID,
        "isLocked": True,
        'content({"postMeteringOptions":{}})': {"isLockedPreviewOnly": locked},
    }
    state = json.dumps({"Post:" + STORY_ID: post})
    raw = f"<script>window.__APOLLO_STATE__ = {state};</script>{BODY}".encode()
    if locked:
        with pytest.raises(MediaError):
            articles.parse_article(raw, URL)
    else:
        assert articles.parse_article(raw, URL).blocks[-1].spans[0].text == "Ostatni akapit."


def test_actual_documents(tmp_path):
    article = articles.parse_article(page(), URL)
    assert article.author == "Autor"
    docx, pdf = tmp_path / "one.docx", tmp_path / "one.pdf"
    write_docx(article, docx)
    write_pdf(article, pdf)
    document = Document(docx)
    texts = [p.text for p in document.paragraphs]
    assert texts[0] == "Zażółć gęślą" and texts[-1] == "Ostatni akapit."
    assert "1. jeden" in texts and "2. dwa" in texts and "Rekomendacje" not in texts
    assert "Ilustracja" in texts and "  code <x>" in texts
    assert any(run.bold for p in document.paragraphs for run in p.runs)
    assert not any(
        r.target_ref.startswith("file:") for r in document.part.rels.values() if r.is_external
    )
    assert pdf.read_bytes().startswith(b"%PDF-")
    if shutil.which("pdftotext"):
        text = subprocess.check_output(["pdftotext", str(pdf), "-"], encoding="utf-8")
    else:
        reader = pytest.importorskip("pypdf").PdfReader(pdf)
        text = "\n".join(p.extract_text() for p in reader.pages)
    assert "Zażółć gęślą" in text and "Ostatni akapit." in text and "Rekomendacje" not in text


def test_cookie_scope_and_expiry(tmp_path):
    file = tmp_path / "test.txt"
    file.write_text(
        "# Netscape HTTP Cookie File\n"
        "medium.com\tFALSE\t/\tTRUE\t0\thost\tvalue\n"
        ".com\tTRUE\t/\tTRUE\t0\tforeign\tvalue\n"
        ".medium.com\tTRUE\t/else\tTRUE\t0\totherpath\tvalue\n"
    )
    headers = articles._session_headers(file)
    assert headers(URL) == {"Cookie": "host=value"}
    with pytest.raises(MediaError):
        headers(URL.replace("medium.com", "www.medium.com"))
    file.write_text(file.read_text().replace("\t0\t", "\t1\t"))
    with pytest.raises(MediaError):
        articles._session_headers(file)(URL)


def test_redirect_denied_before_headers_or_connection(monkeypatch):
    connection = Mock()
    resp = connection.getresponse.return_value
    resp.status = 302
    resp.getheader.return_value = "https://outside.example/story"
    dial = Mock(return_value=connection)
    headers = Mock(return_value={"Cookie": "test=value"})
    monkeypatch.setattr(network, "public_address", lambda host: "8.8.8.8")
    monkeypatch.setattr(network, "_PinnedHTTPS", dial)
    with pytest.raises(MediaError, match="domenę"):
        network.fetch_public(URL, allowed_hosts=articles.MEDIUM_HOSTS, headers_for_url=headers)
    headers.assert_called_once_with(URL)
    assert dial.call_count == 1


def test_image_request_is_credential_free(monkeypatch):
    buf = io.BytesIO()
    Image.new("RGB", (12, 8)).save(buf, format="PNG")
    fetch = Mock(return_value=(buf.getvalue(), ""))
    monkeypatch.setattr(articles, "fetch_public", fetch)
    result = articles.parse_article(page(), URL)
    articles._illustrations(result, None)
    assert fetch.call_count == 1 and "headers_for_url" not in fetch.call_args.kwargs
    assert any(block.image for block in result.blocks)


def test_medium_picture_uses_responsive_source_and_keeps_caption():
    raw = b"""<article><h1>Story</h1><p>Body.</p><figure><picture>
      <source type="image/webp" srcset="https://miro.medium.com/small 640w, https://miro.medium.com/large 1100w">
      <img alt="Image"></picture><figcaption>Photo caption</figcaption></figure></article>"""
    figure = articles.parse_article(raw).blocks[-1]
    assert figure.image_url == "https://miro.medium.com/large"
    assert figure.spans[0].text == "Photo caption"


def update_context(user=73, chat_type="private"):
    msg = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=user),
        effective_chat=SimpleNamespace(id=user, type=chat_type),
        effective_message=msg,
        callback_query=SimpleNamespace(message=msg, edit_message_text=AsyncMock()),
    )
    return update, SimpleNamespace(user_data={}, bot=SimpleNamespace(send_document=AsyncMock()))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("uid", "kind", "owner"), [(41, "private", "73"), (73, "group", "73"), (73, "private", "")]
)
async def test_no_access_to_personal_session(monkeypatch, uid, kind, owner):
    update, context = update_context(uid, kind)
    monkeypatch.setattr(handlers, "get_authorized_user_ids_for", lambda _: {uid})
    monkeypatch.setattr(handlers, "get_config_value_for", lambda *_: owner)
    fetch = Mock()
    monkeypatch.setattr(handlers, "fetch_medium", fetch)
    await handlers.offer_article(update, context, url=URL)
    await handlers.export_article(update, context, "article_pdf_token")
    assert handlers.FIELD not in context.user_data
    fetch.assert_not_called()


@pytest.mark.asyncio
async def test_single_retrieval_and_replay(monkeypatch, tmp_path):
    update, context = update_context()
    monkeypatch.setattr(handlers, "get_authorized_user_ids_for", lambda _: {73})
    monkeypatch.setattr(handlers, "get_config_value_for", lambda *_: "73")
    monkeypatch.setattr(handlers, "DOWNLOAD_PATH", tmp_path)
    fetch = Mock(return_value=articles.parse_article(page(), URL))
    monkeypatch.setattr(handlers, "fetch_medium", fetch)
    await handlers.offer_article(update, context, url=URL)
    token = context.user_data[handlers.FIELD]["token"]
    data = f"article_both_{token}"
    assert is_work_callback(data)
    await handlers.export_article(update, context, data)
    await handlers.export_article(update, context, data)
    assert fetch.call_count == 1 and context.bot.send_document.await_count == 2
    assert not list((tmp_path / "73").iterdir())


def test_html_replayed_after_pin():
    state = {}
    store_pending_action(state, kind="article_html", payload="file-id")
    action = consume_pending_action(state)
    assert (action.kind, action.payload) == ("article_html", "file-id")


@pytest.mark.asyncio
async def test_pdf_button_in_fresh_runtime_chat(monkeypatch, tmp_path):
    from bot import telegram_callbacks
    from bot.handlers import inbound_media
    from tests.telegram_commands_support import _attach_runtime

    link, context = update_context()
    link.message = link.effective_message
    link.message.text = URL
    runtime = _attach_runtime(context, authorized_users={73})
    runtime.config["ADMIN_CHAT_ID"] = "73"
    monkeypatch.setattr(inbound_media, "check_rate_limit", lambda _: True)
    monkeypatch.setattr(telegram_callbacks, "check_rate_limit", lambda _: True)
    monkeypatch.setattr(handlers, "DOWNLOAD_PATH", tmp_path)
    monkeypatch.setattr(
        handlers, "fetch_medium", Mock(return_value=articles.parse_article(page(), URL))
    )

    await inbound_media.handle_youtube_link(link, context)
    keyboard = link.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
    button = next(b for row in keyboard for b in row if b.text == "PDF")

    click, callback_context = update_context()
    callback_context.application = context.application
    click.callback_query.data = button.callback_data
    click.callback_query.answer = AsyncMock()
    await telegram_callbacks.handle_callback(click, callback_context)

    callback_context.bot.send_document.assert_awaited_once()
    assert callback_context.bot.send_document.await_args.kwargs["filename"].endswith(".pdf")
    await telegram_callbacks.handle_callback(click, callback_context)
    callback_context.bot.send_document.assert_awaited_once()


@pytest.mark.asyncio
async def test_import_saved_file_via_normal_handlers(monkeypatch, tmp_path):
    from bot import telegram_callbacks
    from bot.handlers import command_access

    update, context = update_context()
    update.message = update.effective_message
    update.message.document = SimpleNamespace(file_id="from-telegram", file_size=len(BODY.encode()))
    update.callback_query.answer = AsyncMock()
    monkeypatch.setattr(command_access, "handle_pin", AsyncMock(return_value=False))
    monkeypatch.setattr(handlers, "get_authorized_user_ids_for", lambda _: {73})
    monkeypatch.setattr(handlers, "get_config_value_for", lambda *_: "73")
    monkeypatch.setattr(handlers, "check_rate_limit", lambda _: True)
    monkeypatch.setattr(telegram_callbacks, "check_rate_limit", lambda _: True)
    monkeypatch.setattr(handlers, "DOWNLOAD_PATH", tmp_path)
    monkeypatch.setattr(articles, "fetch_public", Mock(side_effect=AssertionError("network used")))
    file = SimpleNamespace(
        file_size=len(BODY.encode()), download_as_bytearray=AsyncMock(return_value=BODY.encode())
    )
    context.bot.get_file = AsyncMock(return_value=file)
    await handlers.handle_html_upload(update, context)
    keyboard = update.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
    update.callback_query.data = keyboard[0][2].callback_data
    await telegram_callbacks.handle_callback(update, context)
    assert context.bot.send_document.await_count == 2
    assert not list((tmp_path / "73").iterdir())


@pytest.mark.asyncio
async def test_stop_before_delivery_and_partial_failure(monkeypatch, tmp_path):
    update, context = update_context()
    monkeypatch.setattr(handlers, "get_authorized_user_ids_for", lambda _: {73})
    monkeypatch.setattr(handlers, "get_config_value_for", lambda *_: "73")
    monkeypatch.setattr(handlers, "DOWNLOAD_PATH", tmp_path)
    article = articles.parse_article(page(), URL)

    def stop(url, path, cancellation):
        cancellation.event.set()
        return article

    monkeypatch.setattr(handlers, "fetch_medium", stop)
    await handlers.offer_article(update, context, url=URL)
    await handlers.export_article(
        update, context, "article_both_" + context.user_data[handlers.FIELD]["token"]
    )
    context.bot.send_document.assert_not_awaited()
    assert "Przerwano" in update.effective_message.reply_text.await_args.args[0]
    monkeypatch.setattr(handlers, "fetch_medium", Mock(return_value=article))
    context.bot.send_document.side_effect = [None, RuntimeError()]
    await handlers.offer_article(update, context, url=URL)
    await handlers.export_article(
        update, context, "article_both_" + context.user_data[handlers.FIELD]["token"]
    )
    assert "Wysłano już DOCX" in update.effective_message.reply_text.await_args.args[0]
    assert not handlers.job_registry.list_for_chat(73)
    assert not list((tmp_path / "73").iterdir())
