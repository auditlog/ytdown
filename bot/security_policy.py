"""URL policy, platform detection, and file-size estimation helpers."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse, urlsplit

from bot.platforms import all_domains, detect_by_domain, get_platform

# Matches http(s) URLs; trailing punctuation is trimmed after the match.
_URL_PATTERN = re.compile(r'https?://[^\s<>"\'`]+')
_URL_TRAILING_PUNCT = '.,;:!?)]}>"\''

# Kept as a module attribute for backward compatibility with external code
# (tests, downstream imports). Prefer bot.platforms.all_domains() in new code.
ALLOWED_DOMAINS = sorted(all_domains())


def _normalize_domain(url: str) -> str | None:
    """Extract and normalize domain from URL. Return None on error."""

    try:
        if not url or not url.startswith('https://'):
            return None
        parsed = urlparse(url)
        return parsed.netloc.lower()
    except Exception:
        return None


def normalize_url(url: str, _depth: int = 0) -> str:
    """Resolve supported redirect URLs to their canonical form."""

    if _depth > 5:
        return url
    try:
        parsed = urlparse(url)
        domain = parsed.netloc.lower()

        if domain == 'd.castbox.fm':
            link_param = parse_qs(parsed.query).get('link', [None])[0]
            if link_param and 'castbox.fm' in link_param:
                return normalize_url(link_param, _depth + 1)

        if (domain in ('castbox.fm', 'www.castbox.fm')
                and '/episode/' not in parsed.path
                and parsed.path not in ('', '/')):
            from urllib.request import Request, urlopen

            try:
                req = Request(url, method='HEAD', headers={'User-Agent': 'Mozilla/5.0'})
                with urlopen(req, timeout=5) as resp:
                    if resp.url != url:
                        return normalize_url(resp.url, _depth + 1)
            except Exception:
                pass
    except Exception:
        pass
    return url


def get_media_label(platform: str | None) -> str:
    """Return Polish locative noun for media type."""

    config = get_platform(platform)
    if config is None:
        return "filmie"
    return config.media_label


def validate_url(url) -> bool:
    """Validate URL against all supported platforms."""

    domain = _normalize_domain(url)
    if domain is None:
        return False
    if domain in ALLOWED_DOMAINS:
        return True
    if domain.startswith('www.'):
        return domain[4:] in ALLOWED_DOMAINS
    return False


def _offline_redirect_target(url: str) -> str | None:
    """Resolve supported redirect URLs without network I/O.

    Mirrors the offline branch of normalize_url so extract_url_from_text can
    recognize Castbox share links (d.castbox.fm?link=...) as supported. Network
    resolution (HEAD on castbox.fm/ch/...) stays in normalize_url, which runs
    in an executor off the event loop.
    """

    try:
        parsed = urlparse(url)
        if parsed.netloc.lower() == 'd.castbox.fm':
            link_param = parse_qs(parsed.query).get('link', [None])[0]
            if link_param and 'castbox.fm' in link_param:
                return link_param
    except Exception:
        pass
    return None


MEDIUM_HOSTS = frozenset({"medium.com", "www.medium.com"})
STORY_PATH = re.compile(r"/(?:p/|(?:[@\w.%-]+/)?(?:[\w.%-]+-)?)([a-f\d]{12})/?$")


def medium_story_url(url):
    try:
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.netloc.lower() in MEDIUM_HOSTS and STORY_PATH.fullmatch(parts.path):
            return f"https://{parts.netloc.lower()}{parts.path}"
    except (ValueError, TypeError):
        pass
    return None


WYBORCZA_HOSTS = frozenset({"wyborcza.pl"})
WYBORCZA_PATH = re.compile(r"/(?:[a-z0-9-]+/)*(?:1|7),[0-9]+,([0-9]+),[a-zA-Z0-9_~-][a-zA-Z0-9_.~-]*\.html")


def wyborcza_article_url(url, *, saved_html=False):
    """Recognize a story URL. Sibling publications are supported for offline import only."""
    try:
        parts = urlsplit(url)
        host = parts.netloc.lower()
        if host == "www.wyborcza.pl":
            host = "wyborcza.pl"
        path = re.sub("%2c", ",", parts.path, flags=re.IGNORECASE)
        offline_host = saved_html and (
            re.fullmatch(r"[a-z0-9-]+\.wyborcza\.pl", host)
            or host.removeprefix("www.") in {"wyborcza.biz", "wysokieobcasy.pl", "magazyn-kuchnia.pl"}
        )
        if parts.scheme == "https" and (host in WYBORCZA_HOSTS or offline_host) and WYBORCZA_PATH.fullmatch(path):
            return f"https://{host}{path}"
    except (ValueError, TypeError):
        pass
    return None


def article_url(url):
    return medium_story_url(url) or wyborcza_article_url(url)


def extract_url_from_text(text, *, include_articles=False) -> str | None:
    """Return the first supported URL found in free-form text, or None.

    Handles messages where the user prefixes the link with descriptive text
    (e.g. "please download this: https://youtu.be/abc"). Trailing punctuation
    like '.', ',', ')' is stripped so copy-pasted URLs still validate.
    Redirect links resolvable without network I/O (e.g. d.castbox.fm share
    URLs) are resolved up-front so the returned candidate passes validate_url.
    """

    if not isinstance(text, str) or not text:
        return None
    for match in _URL_PATTERN.finditer(text):
        candidate = match.group(0).rstrip(_URL_TRAILING_PUNCT)
        if include_articles:
            story = medium_story_url(candidate) or wyborcza_article_url(candidate, saved_html=True)
            if story:
                return story
        resolved = _offline_redirect_target(candidate) or candidate
        if validate_url(resolved):
            return resolved
    return None


def detect_platform(url) -> str | None:
    """Detect source platform name from URL."""

    domain = _normalize_domain(url)
    if domain is None:
        return None

    config = detect_by_domain(domain)
    if config is None and domain.startswith("www."):
        config = detect_by_domain(domain[4:])
    return config.name if config else None


def estimate_file_size(info):
    """Estimate media size in MB from yt-dlp info when possible."""

    try:
        formats = info.get('formats', [])
        for fmt in formats:
            if fmt.get('filesize'):
                return fmt['filesize'] / (1024 * 1024)

        duration = info.get('duration', 0)
        if duration:
            bitrate_mbps = 5
            return duration * bitrate_mbps * 0.125
        return None
    except Exception:
        return None
