"""Read the editorial content delivered by Wyborcza's article template."""

import re
from urllib.parse import urlsplit

from lxml import etree, html

from bot.articles import (
    HTML_LIMIT,
    LAYOUT_ERROR,
    Article,
    _illustrations,
    _session_headers,
    collect_article_blocks,
    read_article_html,
)
from bot.media.network import fetch_public
from bot.media.store import MediaError
from bot.security_policy import WYBORCZA_HOSTS, WYBORCZA_PATH, wyborcza_article_url

IMAGE_HOSTS = frozenset({"bi.im-g.pl"})
ACCESS_ERROR = (
    "Wyborcza nie udostępniła pełnej treści artykułu. Sprawdź, czy artykuł otwiera się "
    "po zalogowaniu, i odśwież cookies lub wyślij zapisaną stronę jako plik HTML."
)
EDITORIAL_TAGS = {"p", "h2", "h3", "h4", "h5", "h6", "blockquote", "ul", "ol", "pre"}


def _copy_photo(container, root):
    images = container.xpath(".//figure//img")
    if not images:
        return
    figure = etree.SubElement(root, "figure")
    figure.append(images[0])
    captions = container.find_class("text--photo-caption") or container.find_class(
        "related--image-caption"
    )
    if captions:
        etree.SubElement(figure, "figcaption").text = " ".join(captions[0].text_content().split())


def _article_id(source):
    return WYBORCZA_PATH.fullmatch(urlsplit(source).path)[1]


def parse_wyborcza_document(doc, source=""):
    canonical = doc.xpath('string((//meta[@property="og:url"]/@content)[1])') or doc.xpath(
        'string((//link[@rel="canonical"]/@href)[1])'
    )
    canonical = wyborcza_article_url(canonical, saved_html=not source)
    if source and (not canonical or _article_id(source) != _article_id(canonical)):
        raise MediaError(ACCESS_ERROR)
    if source:
        logged = doc.xpath('//body[@data-logged="true"]')
        subscribed = any(
            re.search(r"\bvar\s+activeSubscription\s*=\s*true\s*;", script)
            for script in doc.xpath("//script[contains(text(),'activeSubscription')]/text()")
        )
        if not logged or not subscribed:
            raise MediaError(ACCESS_ERROR)

    for node in doc.xpath(
        ".//script|.//style|.//iframe|.//aside|.//nav|.//footer|.//button|.//form|.//noscript"
        "|.//*[@hidden or (not(self::img) and translate(@aria-hidden,'TRUE','true')='true') or "
        "contains(translate(@style,'ABCDEFGHIJKLMNOPQRSTUVWXYZ ','abcdefghijklmnopqrstuvwxyz'),'display:none') or "
        "contains(translate(@style,'ABCDEFGHIJKLMNOPQRSTUVWXYZ ','abcdefghijklmnopqrstuvwxyz'),'visibility:hidden')]"
    ):
        node.drop_tree()
    bodies = doc.xpath('//*[@id="wyborcza_article_body"]')
    headers = doc.find_class("article--header")
    if len(bodies) != 1 or len(headers) != 1:
        raise MediaError(ACCESS_ERROR)
    body, header = bodies[0], headers[0]
    # The free introduction and lead can sit in a preceding sibling of the paid grid.
    editorial = next((n for n in body.iterancestors() if "mrf-article-body" in n.classes), body)
    paid = body.find_class("article--content-paid")
    full = paid[0].find_class("paywall") if len(paid) == 1 else []
    if len(full) != 1 or not any(
        node.tag == "p" and "text--paragraph" in node.classes and node.text_content().strip()
        for node in full[0]
    ):
        raise MediaError(ACCESS_ERROR)
    title = header.xpath("normalize-space((.//h1)[1])")
    if not title:
        raise MediaError(LAYOUT_ERROR)
    authors = header.find_class("metadata--authors-name")
    author = ", ".join(
        dict.fromkeys(n.text_content().strip() for n in authors if n.text_content().strip())
    )
    date = doc.xpath('string((//meta[@name="pubdate"]/@content)[1])')[:10].replace("/", "-")
    article = Article(title, author, date, canonical or "")
    root = html.Element("section")
    for photo in header.find_class("article--image"):
        _copy_photo(photo, root)
    for lead in editorial.find_class("text--lead")[:1]:
        root.append(lead)
    for section in [*editorial.find_class("article--content-free"), full[0]]:
        for node in list(section):
            if node.tag in EDITORIAL_TAGS:
                root.append(node)
            elif node.tag == "div" and "text--photo" in node.classes:
                _copy_photo(node, root)
    return collect_article_blocks(article, root)


def fetch_wyborcza(url, cookie_path, cancellation=None):
    source = wyborcza_article_url(url)
    if not source:
        raise MediaError("Wyślij link do pojedynczego artykułu na wyborcza.pl.")
    hosts = {urlsplit(source).hostname}
    try:
        raw, final = fetch_public(
            source,
            max_bytes=HTML_LIMIT,
            cancellation=cancellation,
            allowed_hosts=hosts,
            headers_for_url=_session_headers(
                cookie_path, domains=WYBORCZA_HOSTS, publisher="Wyborczej"
            ),
        )
    except MediaError as exc:
        if str(exc).endswith(("HTTP 401.", "HTTP 403.", "poza obsługiwaną domenę.")):
            raise MediaError(ACCESS_ERROR) from None
        raise
    final_source = wyborcza_article_url(final)
    if not final_source or _article_id(source) != _article_id(final_source):
        raise MediaError(ACCESS_ERROR)
    article = parse_wyborcza_document(read_article_html(raw), final_source)
    _illustrations(article, cancellation, allowed_hosts=IMAGE_HOSTS)
    return article
