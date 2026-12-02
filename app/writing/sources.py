"""Gather the source material behind an article, as text for a prompt.

n8n only ever handed its agents the source URLs and let them scrape. We usually
have the text already: enriched candidates carry the page content, and recipe /
press-release sources are StaticSource rows. Firecrawl is the fallback.
"""
import logging
import re
from dataclasses import dataclass
from urllib.parse import urlparse

from flask import current_app

logger = logging.getLogger(__name__)

# Per-source cap so one huge page can't crowd out the rest. Prompts say when a
# source was cut so the model doesn't treat missing text as "not in sources".
MAX_SOURCE_CHARS = 60000

_STATIC_SOURCE_PATH = re.compile(r'^/source/([A-Za-z0-9_\-]+)/?$')


@dataclass
class Source:
    url: str
    title: str
    text: str
    origin: str          # 'candidate', 'static_source', 'firecrawl', 'snippet', 'unavailable'
    truncated: bool = False


def parse_source_urls(source_url_str):
    """Split NewsContent.source_url ("url (date) | url2") into bare URLs."""
    if not source_url_str:
        return []
    urls = []
    for part in source_url_str.split(' | '):
        clean = re.sub(r'\s*\(.*?\)\s*$', '', part.strip())
        if clean and clean not in urls:
            urls.append(clean)
    return urls


def gather_sources(content):
    """Return a list of Source for a NewsContent, best text first per URL."""
    from app.models import CandidateArticle, StaticSource

    urls = parse_source_urls(content.source_url)

    # Candidates linked to this article, plus any matching one of its URLs
    candidates = {c.url: c for c in (content.candidate_article or [])}
    if urls:
        for c in CandidateArticle.query.filter(
            CandidateArticle.publication_id == content.publication_id,
            CandidateArticle.url.in_(urls),
        ).all():
            candidates.setdefault(c.url, c)
    for url in candidates:
        if url not in urls:
            urls.append(url)

    sources = []
    for url in urls:
        static = _static_source_for(url, StaticSource)
        if static is not None:
            sources.append(_make(url, static.name, static.content, 'static_source'))
            continue

        cand = candidates.get(url)
        meta = (cand.extra_metadata or {}) if cand else {}
        if meta.get('full_content'):
            sources.append(_make(url, cand.title or url, meta['full_content'], 'candidate'))
            continue

        scraped = _scrape(url)
        if scraped:
            sources.append(_make(url, scraped[0] or (cand.title if cand else url), scraped[1], 'firecrawl'))
        elif cand and cand.snippet:
            sources.append(_make(url, cand.title or url, cand.snippet, 'snippet'))
        else:
            sources.append(Source(url=url, title=url, text='', origin='unavailable'))
    return sources


def format_sources(sources):
    """Render sources as a prompt block."""
    if not sources:
        return "No source material is on record for this article."
    blocks = []
    for i, s in enumerate(sources, 1):
        header = f'<source index="{i}" url="{s.url}" title="{_attr(s.title)}" origin="{s.origin}"'
        if s.truncated:
            header += ' truncated="true"'
        header += '>'
        if s.origin == 'unavailable':
            body = "(The text of this source could not be retrieved.)"
        elif s.origin == 'snippet':
            body = "(Only a short snippet of this source is available.)\n" + s.text
        else:
            body = s.text
        blocks.append(f"{header}\n{body}\n</source>")
    return '\n\n'.join(blocks)


def _make(url, title, text, origin):
    text = text or ''
    truncated = len(text) > MAX_SOURCE_CHARS
    if truncated:
        text = text[:MAX_SOURCE_CHARS]
    return Source(url=url, title=title or url, text=text, origin=origin, truncated=truncated)


def _static_source_for(url, StaticSource):
    match = _STATIC_SOURCE_PATH.match(urlparse(url).path or '')
    if not match:
        return None
    return StaticSource.query.filter_by(token=match.group(1)).first()


def _scrape(url):
    """(title, markdown) from Firecrawl, or None."""
    from app.research.enrichment import _firecrawl_scrape

    api_key = current_app.config.get('FIRECRAWL_API_KEY')
    if not api_key:
        return None
    try:
        data = _firecrawl_scrape(url, api_key) or {}
    except Exception as e:  # never let one source sink the audit
        logger.warning(f"Source scrape failed for {url}: {e}")
        return None
    markdown = data.get('markdown')
    if not markdown:
        return None
    return (data.get('metadata') or {}).get('title'), markdown


def _attr(value):
    return (value or '').replace('"', "'").replace('\n', ' ')[:300]
