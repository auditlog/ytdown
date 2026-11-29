"""Read an online story or an offline article document into ordered text blocks."""

from __future__ import annotations

import json
import re
import time
import warnings
from dataclasses import dataclass, field
from http.cookiejar import DefaultCookiePolicy, MozillaCookieJar
from io import BytesIO
from urllib.parse import urljoin, urlsplit
from urllib.request import Request

from lxml import etree, html
from PIL import Image

from bot.media.network import fetch_public
from bot.media.store import MediaError
from bot.security_policy import MEDIUM_HOSTS, STORY_PATH, medium_story_url, wyborcza_article_url

IMAGE_HOSTS = frozenset({"miro.medium.com"})
HTML_LIMIT = 5 * 1024**2
ACCESS_ERROR = "Medium udostępniło tylko podgląd. Sprawdź sesję Medium lub wyślij pełny artykuł jako plik HTML."
LAYOUT_ERROR = (
    "Nie udało się rozpoznać pełnej treści artykułu. Możesz wysłać stronę zapisaną jako HTML."
)


@dataclass
class Span:
    text: str
    bold: bool = False
    italic: bool = False
    href: str = ""


@dataclass
class Block:
    kind: str
    spans: list[Span]
    image_url: str = ""
    image: bytes | None = None


@dataclass
class Article:
    title: str
    author: str
    date: str
    source: str
    blocks: list[Block] = field(default_factory=list)


def _link(raw, base):
    if not raw:
        return ""
    try:
        value = urljoin(base, raw)
        parts = urlsplit(value)
        if (
            parts.scheme in {"https", "http"}
            and parts.hostname
            and not parts.username
            and not parts.password
        ):
            return value
    except ValueError:
        pass
    return ""


def _figure_url(figure, image):
    if image.get("src"):
        return image.get("src")
    for source in [*figure.xpath(".//picture/source[@srcset]"), image]:
        if source.get("type") not in (None, "image/jpeg", "image/png", "image/webp"):
            continue
        candidates = []
        for candidate in source.get("srcset", "").split(","):
            match = re.fullmatch(r"\s*(https://[^\s,]+)\s+(\d{1,5})w\s*", candidate)
            if match:
                candidates.append((int(match[2]), match[1]))
        if candidates:
            candidates.sort()
            return next((url for width, url in candidates if width >= 1000), candidates[-1][1])
    return ""


def _spans(node, source, preserve=False):
    spans = []

    def append(text, bold, italic, href):
        if text:
            spans.append(Span(text if preserve else re.sub(r"\s+", " ", text), bold, italic, href))

    def walk(element, bold=False, italic=False, href=""):
        bold = bold or element.tag in {"b", "strong"}
        italic = italic or element.tag in {"i", "em"}
        if element.tag == "a":
            href = _link(element.get("href"), source)
        append(element.text, bold, italic, href)
        for child in element:
            if child.tag == "br":
                spans.append(Span("\n"))
            elif isinstance(child.tag, str) and child.tag not in {"ul", "ol", "figure"}:
                walk(child, bold, italic, href)
            append(child.tail, bold, italic, href)

    walk(node)
    if spans and not preserve:
        spans[0].text = spans[0].text.lstrip()
        spans[-1].text = spans[-1].text.rstrip()
    return [s for s in spans if s.text]


def _story_access(doc, story_id) -> bool | None:
    """Use statements about this story, never about a recommended post."""

    def resolve(state, value):
        if not isinstance(value, dict):
            return {}
        return state.get(value["__ref"], {}) if "__ref" in value else value

    for script in doc.xpath("//script[contains(text(),'__APOLLO_STATE__')]/text()"):
        match = re.search(r"(?:window\.)?__APOLLO_STATE__\s*=\s*", script)
        if not match:
            continue
        try:
            state, _ = json.JSONDecoder().raw_decode(script[match.end() :])
            post = state.get("Post:" + story_id, {})
            if post.get("id", story_id) != story_id:
                continue
            # Apollo keys queried with arguments include their serialized arguments.
            # A post can be member-only while its content is fully unlocked for this viewer.
            previews = []
            for key, value in post.items():
                if key == "content" or key.startswith("content("):
                    flag = resolve(state, value).get("isLockedPreviewOnly")
                    if isinstance(flag, bool):
                        previews.append(flag)
            if previews:
                return not any(previews)
            edge = resolve(state, post.get("viewerEdge"))
            content = resolve(state, edge.get("fullContent"))
            if content.get("isLockedPreviewOnly") is False:
                return True
            if content.get("isLockedPreviewOnly") is True:
                return False
        except (ValueError, TypeError, AttributeError, RecursionError):
            continue
    if doc.xpath("//article//*[normalize-space(text())='Member-only story']"):
        return None
    for script in doc.xpath('//script[@type="application/ld+json"]/text()'):
        try:
            data = json.loads(script)
        except (ValueError, RecursionError):
            continue
        entries = data if isinstance(data, list) else [data]
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("@type") not in (
                "Article",
                "BlogPosting",
                "NewsArticle",
                "SocialMediaPosting",
            ):
                continue
            url = medium_story_url(entry.get("url", ""))
            if (
                url
                and url.rstrip("/").endswith(story_id)
                and entry.get("isAccessibleForFree") in (True, "True", "true")
            ):
                return True
    return None


def read_article_html(raw):
    if not raw or len(raw) > HTML_LIMIT:
        raise MediaError("Plik HTML jest pusty lub przekracza limit 5 MiB.")
    try:
        # Medium serves UTF-8. For offline files honour an explicitly declared charset.
        declared = re.search(rb'<meta\b[^>]*charset\s*=\s*["\']?([\w-]+)', raw[:4096], re.I)
        encoding = declared[1].decode("ascii") if declared else "utf-8"
        doc = html.document_fromstring(
            raw, parser=html.HTMLParser(encoding=encoding, no_network=True)
        )
    except (LookupError, ValueError, etree.LxmlError):
        raise MediaError(LAYOUT_ERROR) from None
    return doc


def parse_article(raw, source=""):
    doc = read_article_html(raw)
    canonical = doc.xpath(
        'string((//meta[@property="og:url"]/@content | //link[@rel="canonical"]/@href)[1])'
    )
    if not source and (
        doc.xpath('//*[@id="wyborcza_article_body"]')
        or wyborcza_article_url(canonical, saved_html=True)
    ):
        from bot.wyborcza import parse_wyborcza_document

        return parse_wyborcza_document(doc)
    bodies = doc.xpath("//article")
    if not bodies:
        raise MediaError(LAYOUT_ERROR)
    body = bodies[0]
    if body.xpath(
        './/*[contains(@data-testid,"paywall") and not(contains(@data-testid,"icon"))]'
    ) or doc.xpath('//*[@data-testid="paywallView"]'):
        raise MediaError(ACCESS_ERROR)
    live = bool(source)
    if not source:
        canonical = doc.xpath('string((//link[@rel="canonical"]/@href)[1])')
        source = medium_story_url(canonical) or ""
    if source:
        match = STORY_PATH.fullmatch(urlsplit(source).path)
        access = _story_access(doc, match[1]) if match else None
        if access is False or (live and access is not True):
            raise MediaError(ACCESS_ERROR)
    for elem in body.xpath(
        ".//script|.//style|.//iframe|.//nav|.//aside|.//footer|.//button|.//form|.//noscript|.//*[@hidden]"
    ):
        elem.drop_tree()
    title = body.xpath("normalize-space((.//h1)[1])") or doc.xpath(
        'string((//meta[@property="og:title"]/@content)[1])'
    )
    author = doc.xpath('string((//meta[@name="author"]/@content)[1])') or body.xpath(
        'normalize-space((.//*[@data-testid="authorName"])[1])'
    )
    date = doc.xpath(
        'string((//meta[@property="article:published_time"]/@content)[1])'
    ) or body.xpath("string((.//time/@datetime)[1])")
    if not title.strip():
        raise MediaError(LAYOUT_ERROR)
    article = Article(title.strip(), author.strip(), date[:10], source)
    sections = body.xpath(
        './/*[contains(concat(" ", normalize-space(@class), " "), " e-content ")]'
    )
    root = sections[0] if sections else body
    return collect_article_blocks(article, root)


def collect_article_blocks(article, root):
    source = article.source
    block_tags = {"p", "blockquote", "pre", "li", "h1", "h2", "h3", "h4", "h5", "h6", "figure"}
    if sum(1 for _ in root.iter()) > 40_000 or len(root.text_content()) > 500_000:
        raise MediaError("Treść artykułu przekracza limit eksportu.")

    def collect(element):
        start = element.get("start", "1")
        number = int(start) if re.fullmatch(r"-?\d{1,6}", start) else 1
        for node in element:
            if node.tag not in block_tags:
                if isinstance(node.tag, str) and node.tag != "header":
                    collect(node)
                continue
            if node.tag == "figure":
                images = node.xpath(".//img")
                captions = node.xpath(".//figcaption")
                spans = _spans(captions[0], source) if captions else []
                if images and not spans:
                    spans = [Span(images[0].get("alt") or "Ilustracja")]
                article.blocks.append(
                    Block("figure", spans, _figure_url(node, images[0]) if images else "")
                )
                continue
            spans = _spans(node, source, preserve=node.tag == "pre")
            text = "".join(s.text for s in spans).strip()
            if text and text != article.title:
                if node.tag == "li":
                    prefix = "• "
                    if element.tag == "ol":
                        prefix = f"{number}. "
                        number += 1
                    spans.insert(0, Span(prefix))
                article.blocks.append(Block(node.tag, spans))
            if node.tag == "li":
                for nested in node.xpath("./ul|./ol"):
                    collect(nested)

    collect(root)
    if not any(b.kind in {"p", "li", "pre", "blockquote"} for b in article.blocks):
        raise MediaError(LAYOUT_ERROR)
    return article


def _session_headers(path, *, domains=MEDIUM_HOSTS, publisher="Medium"):
    if not path:
        raise MediaError(f"Brak konfiguracji pliku cookies {publisher}.")
    jar = MozillaCookieJar(
        str(path),
        policy=DefaultCookiePolicy(strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain),
    )
    try:
        # cookiejar emits raw input lines in warnings on malformed exports.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            jar.load(ignore_discard=True, ignore_expires=True)
            for cookie in list(jar):
                if cookie.domain.lower().lstrip(".") not in domains:
                    jar.clear(cookie.domain, cookie.path, cookie.name)
                elif cookie.expires == 0:
                    # Browser exports use zero for a cookie valid until browser exit.
                    cookie.expires = None
                    cookie.discard = True
    except (OSError, ValueError):
        raise MediaError(
            f"Nie można odczytać sesji {publisher}. Sprawdź plik cookies w formacie Netscape."
        ) from None

    def headers(url):
        if urlsplit(url).hostname not in domains:
            raise MediaError("Adres poza zakresem sesji wydawcy.")
        req = Request(url)
        jar.add_cookie_header(req)
        cookie = req.get_header("Cookie")
        if not cookie:
            raise MediaError(
                f"Sesja {publisher} wygasła lub jest pusta. Odśwież plik cookies {publisher}."
            )
        return {"Cookie": cookie}

    return headers


def _illustrations(article, cancellation, *, allowed_hosts=IMAGE_HOSTS):
    remaining = 6 * 1024**2
    deadline = time.monotonic() + 30
    figures = [b for b in article.blocks if b.image_url]
    for block in figures[:8]:
        if remaining <= 0 or time.monotonic() >= deadline:
            break
        if cancellation and cancellation.event.is_set():
            raise MediaError("Przerwano pobieranie artykułu.")
        try:
            if urlsplit(block.image_url).hostname not in allowed_hosts:
                continue
            raw, _ = fetch_public(
                block.image_url,
                max_bytes=min(remaining, 2 * 1024**2),
                cancellation=cancellation,
                allowed_hosts=allowed_hosts,
            )
            remaining -= len(raw)
            with Image.open(BytesIO(raw), formats=["JPEG", "PNG", "WEBP"]) as im:
                if im.width * im.height > 12_000_000:
                    continue
                im.thumbnail((1000, 1100))
                out = BytesIO()
                im.convert("RGB").save(out, format="JPEG", quality=80)
                block.image = out.getvalue()
        except (OSError, ValueError, Image.DecompressionBombError):
            continue


def fetch_medium(url, cookie_path, cancellation=None):
    source = medium_story_url(url)
    if not source:
        raise MediaError("Wyślij link do pojedynczego artykułu na medium.com.")
    try:
        raw, final = fetch_public(
            source,
            max_bytes=HTML_LIMIT,
            cancellation=cancellation,
            allowed_hosts=MEDIUM_HOSTS,
            headers_for_url=_session_headers(cookie_path),
        )
    except MediaError as exc:
        if str(exc).endswith("HTTP 403."):
            raise MediaError(
                "Medium odmówiło dostępu. Otwórz pełny artykuł w przeglądarce, zapisz stronę jako HTML i wyślij plik tutaj."
            ) from None
        raise
    final_source = medium_story_url(final)
    if not final_source:
        raise MediaError(ACCESS_ERROR)
    if (
        STORY_PATH.fullmatch(urlsplit(source).path)[1]
        != STORY_PATH.fullmatch(urlsplit(final_source).path)[1]
    ):
        raise MediaError("Medium przekierowało do innego artykułu.")
    article = parse_article(raw, final_source)
    _illustrations(article, cancellation)
    return article
