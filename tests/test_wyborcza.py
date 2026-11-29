from unittest.mock import Mock

import pytest

from bot import articles, wyborcza
from bot.handlers import articles as handlers
from bot.media.store import MediaError
from bot.security_policy import extract_url_from_text, wyborcza_article_url

URL = "https://wyborcza.pl/7,123,12345678,przykladowy-artykul.html"
PAID = """<p class="text--paragraph">Pełny akapit.</p><h4>Pytanie?</h4><p>Odpowiedź z <i>wyróżnieniem</i>.</p>
<div class="text--photo"><figure><img src="https://bi.im-g.pl/test"></figure>
<div class="text--photo-caption">Podpis zdjęcia.</div></div>
<div class="text--embed"><p>Polecany tekst.</p></div><p style="display: none">Ukryty.</p>
<blockquote>Cytat.</blockquote><p>Ostatni akapit.</p>"""


def page(*, content=PAID, source=URL, logged="true", active="true", hidden=""):
    return f"""<html><head><meta charset="utf-8"><meta property="og:url" content="{source}">
    <meta name="pubdate" content="2026/06/10 10:00"><script>var activeSubscription = {active};</script>
    </head><body data-logged="{logged}"><div class="article--header"><h1>Tytuł</h1>
    <a class="metadata--authors-name">Autorka</a></div><div class="mrf-article-body"><p class="text--lead">Wprowadzenie.</p>
    <div class="article--content-free"><p>Pierwszy akapit.</p></div>
    <div id="wyborcza_article_body"><div class="article--content-paid" {hidden}><div class="paywall">{content}</div></div>
    </div></div><aside><p>Reklama.</p></aside></body></html>""".encode()


def test_wyborcza_url_policy():
    assert extract_url_from_text("Artykuł " + URL + "#s=tracking", include_articles=True) == URL
    assert (
        wyborcza_article_url(
            URL.replace("wyborcza.pl", "www.wyborcza.pl").replace(",", "%2C") + "?x=1"
        )
        == URL
    )
    for value in (
        URL.replace("https:", "http:"),
        URL.replace(".pl", ".pl.invalid"),
        URL.replace("wyborcza", "bob@wyborcza"),
        URL.replace(".pl", ".pl:8443"),
        "https://wyborcza.pl/0,123.html",
    ):
        assert not wyborcza_article_url(value, saved_html=True)
    for host in (
        "warszawa.wyborcza.pl",
        "wyborcza.biz",
        "www.wysokieobcasy.pl",
        "magazyn-kuchnia.pl",
    ):
        link = URL.replace("wyborcza.pl", host)
        assert not wyborcza_article_url(link)
        assert wyborcza_article_url(link, saved_html=True) == link
        assert articles.parse_article(page(source=link)).source == link


def test_live_editorial_content():
    article = wyborcza.parse_wyborcza_document(articles.read_article_html(page()), URL)
    assert (article.title, article.author, article.date, article.source) == (
        "Tytuł",
        "Autorka",
        "2026-06-10",
        URL,
    )
    assert ["".join(s.text for s in b.spans) for b in article.blocks] == [
        "Wprowadzenie.",
        "Pierwszy akapit.",
        "Pełny akapit.",
        "Pytanie?",
        "Odpowiedź z wyróżnieniem.",
        "Podpis zdjęcia.",
        "Cytat.",
        "Ostatni akapit.",
    ]
    assert article.blocks[4].spans[1].italic
    assert article.blocks[5].image_url == "https://bi.im-g.pl/test"


@pytest.mark.parametrize(
    "raw",
    [
        page(content=""),
        page(content='<p class="text--paragraph" aria-hidden="true">Niewidoczny</p>'),
        page(content="<p>Kup prenumeratę</p>"),
        page(hidden='style="DISPLAY: none"'),
        page(active="false"),
        page(logged="false"),
        page(source=URL.replace("12345678", "87654321")),
        b"<html><h1>Zaloguj sie</h1></html>",
    ],
    ids=[
        "empty",
        "hidden-paragraph",
        "subscription-offer",
        "hidden-section",
        "expired",
        "signed-out",
        "another-story",
        "interstitial",
    ],
)
def test_live_preview_or_wrong_story_refused(raw):
    with pytest.raises(MediaError):
        wyborcza.parse_wyborcza_document(articles.read_article_html(raw), URL)


def test_saved_preview_with_canonical_does_not_fall_back_to_generic_reader():
    raw = (
        f'<meta property="og:url" content="{URL}"><article><h1>Tytul</h1><p>Zajawka.</p></article>'
    )
    with pytest.raises(MediaError):
        articles.parse_article(raw.encode())


def test_publisher_credentials_are_scoped(monkeypatch, tmp_path):
    jar = tmp_path / "cookies.txt"
    jar.write_text("# Netscape HTTP Cookie File\n.wyborcza.pl\tTRUE\t/\tTRUE\t0\tlogin\texample\n")

    def fetch(url, *, headers_for_url, allowed_hosts, **kwargs):
        assert allowed_hosts == {"wyborcza.pl"}
        assert headers_for_url(url) == {"Cookie": "login=example"}
        with pytest.raises(MediaError):
            headers_for_url(URL.replace("wyborcza.pl", "warszawa.wyborcza.pl"))
        return page(), url

    monkeypatch.setattr(wyborcza, "fetch_public", fetch)
    images = Mock(return_value=(b"not an image", ""))
    monkeypatch.setattr(articles, "fetch_public", images)
    assert wyborcza.fetch_wyborcza(URL, jar).source == URL
    assert images.call_count == 1 and "headers_for_url" not in images.call_args.kwargs
    monkeypatch.setattr(
        wyborcza, "fetch_public", Mock(return_value=(page(), URL.replace("12345678", "123")))
    )
    with pytest.raises(MediaError):
        wyborcza.fetch_wyborcza(URL, jar)


@pytest.mark.asyncio
async def test_wyborcza_pdf_button_from_new_callback_context(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    from bot import telegram_callbacks
    from bot.handlers import inbound_media
    from tests.telegram_commands_support import _attach_runtime
    from tests.test_articles import update_context

    update, context = update_context()
    update.message = update.effective_message
    update.message.text = "Proszę " + URL + "#s=M.T"
    runtime = _attach_runtime(context, authorized_users={73})
    runtime.config.update(ADMIN_CHAT_ID="73", ARTICLE_WYBORCZA_COOKIES_FILE="publisher-session")
    monkeypatch.setattr(inbound_media, "check_rate_limit", lambda _: True)
    monkeypatch.setattr(telegram_callbacks, "check_rate_limit", lambda _: True)
    monkeypatch.setattr(handlers, "DOWNLOAD_PATH", tmp_path)
    fetch = Mock(return_value=articles.parse_article(page()))
    monkeypatch.setattr(handlers, "fetch_wyborcza", fetch)
    monkeypatch.setattr(handlers, "fetch_medium", Mock(side_effect=AssertionError))
    await inbound_media.handle_youtube_link(update, context)
    keyboard = update.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
    click, fresh = update_context()
    fresh.application = context.application
    click.callback_query.data = next(
        b.callback_data for row in keyboard for b in row if b.text == "PDF"
    )
    click.callback_query.answer = AsyncMock()
    await telegram_callbacks.handle_callback(click, fresh)
    assert fetch.call_count == 1 and fetch.call_args.args[:2] == (URL, "publisher-session")
    assert fresh.bot.send_document.await_args.kwargs["filename"].endswith(".pdf")
