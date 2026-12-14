"""Source-type-specific scraping strategies for candidate article discovery."""
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import List, Optional
from urllib.parse import urlencode, urlparse, parse_qs, urlunparse

import feedparser
import requests
from flask import current_app

from app.text import plain_text

logger = logging.getLogger(__name__)

_PDF_TEXT_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pdf_text.py')


@dataclass
class DiscoveredItem:
    url: str
    title: Optional[str] = None
    snippet: Optional[str] = None
    author: Optional[str] = None
    published_date: Optional[datetime] = None
    metadata: dict = field(default_factory=dict)

    def __post_init__(self):
        # Feeds and scraped teasers often carry HTML; candidates store plain text.
        if self.snippet:
            self.snippet = plain_text(self.snippet) or None


def parse_google_news_date(value: Optional[str]) -> Optional[datetime]:
    """Parse SerpAPI google_news `date` fields.

    Format is e.g. '07/07/2026, 01:15 PM, +0000 UTC' — NOT ISO, so
    datetime.fromisoformat fails on every result. Returns a tz-aware datetime,
    or None if the value is missing/unparseable.
    """
    if not value:
        return None
    try:
        # strptime's %z accepts '+0000' but not the trailing ' UTC'.
        return datetime.strptime(value.replace(' UTC', '').strip(),
                                 '%m/%d/%Y, %I:%M %p, %z')
    except (ValueError, AttributeError):
        return None


# Relative-age units → seconds. YouTube (via SerpAPI) reports ages like
# '4y ago', '11mo ago', '2d ago', '13h ago'. Order matters for the regex:
# 'mo' must be tried before 'm'.
_REL_AGE_UNITS = {
    's': 1,
    'm': 60,
    'h': 3600,
    'd': 86400,
    'w': 604800,
    'mo': 2592000,      # ~30 days
    'y': 31536000,      # ~365 days
}
_REL_AGE_RE = re.compile(r'(\d+)\s*(mo|[smhdwy])\s+ago', re.IGNORECASE)


def parse_relative_date(value: Optional[str], now: Optional[datetime] = None) -> Optional[datetime]:
    """Parse relative age strings like '4y ago' / '11mo ago' / '2d ago'.

    SerpAPI's youtube engine returns these (optionally prefixed 'Streamed ').
    dateutil's fuzzy parser mis-reads them (it treats the leading number as a
    day-of-month in the current month), so a 4-year-old video looks brand new.
    Returns a tz-aware UTC datetime, or None if unparseable.
    """
    if not value:
        return None
    match = _REL_AGE_RE.search(value)
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2).lower()
    seconds = _REL_AGE_UNITS.get(unit)
    if seconds is None:
        return None
    from datetime import timezone, timedelta
    if now is None:
        now = datetime.now(timezone.utc)
    return now - timedelta(seconds=amount * seconds)


# YouTube `sp` filter tokens for the "upload date" facet, paired with the max
# age (days) each window covers. Ordered narrowest → widest. Used to pre-filter
# results server-side so we don't waste API quota pulling old videos.
_YT_UPLOAD_DATE_TOKENS = [
    (1, 'EgIIAg=='),      # today
    (7, 'EgIIAw=='),      # this week
    (30, 'EgIIBA=='),     # this month
    (365, 'EgIIBQ=='),    # this year
]


def youtube_upload_date_token(recency_days: int) -> Optional[str]:
    """Pick the `sp` token for the smallest upload-date window that still covers
    `recency_days`. Rounding UP guarantees the server-side filter is never
    tighter than the client-side cutoff (which stays the precise arbiter).
    Returns None when the window is wider than a year (no useful native filter).
    """
    for max_days, token in _YT_UPLOAD_DATE_TOKENS:
        if recency_days <= max_days:
            return token
    return None


def google_news_query(term: str, recency_days: Optional[int]) -> str:
    """Add Google News' `when:` operator so a search returns only articles from
    the last `recency_days`. Without it Google ranks by relevance across all
    dates, and most results are older than the cutoff and get thrown away in
    tasks.py, which stays the exact filter."""
    if recency_days and recency_days > 0:
        return f'{term} when:{int(recency_days)}d'
    return term


# Source types whose scrapers make one paid SerpAPI search per keyword.
SERPAPI_SOURCE_TYPES = ('Keyword Search', 'YouTube Keywords')


def parse_keyword_terms(keywords: Optional[str]) -> List[str]:
    """Split a keywords field (one term per line and/or comma-separated) into
    unique terms, preserving order and dropping case-insensitive duplicates."""
    terms = []
    seen = set()
    for t in re.split(r'[,\n\r]+', keywords or ''):
        t = t.strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            terms.append(t)
    return terms


def claim_unsearched_terms(terms: List[str], engine: str,
                           searched_terms: Optional[set]) -> List[str]:
    """Drop terms already searched on `engine` earlier in this research run and
    record the rest as searched. Each SerpAPI search is billed, and sources often
    share terms, so a term is only searched once per run. With no run-level set
    (e.g. a one-off scrape) every term is returned."""
    if searched_terms is None:
        return terms
    fresh = [t for t in terms if (engine, t.lower()) not in searched_terms]
    searched_terms.update((engine, t.lower()) for t in fresh)
    return fresh


# NewsSource.config key holding the resolved feed endpoint for a news site,
# and how long a "this site has no feed" result stays trusted before re-probing.
_FEED_CACHE_KEY = '_feed_cache'
_FEED_CACHE_NEGATIVE_TTL_DAYS = 7


class BaseScraper:
    """Abstract base class for source scrapers."""

    def _firecrawl_headers(self):
        api_key = current_app.config.get('FIRECRAWL_API_KEY')
        return {
            'Authorization': f'Bearer {api_key}',
            'Content-Type': 'application/json',
        }

    def _firecrawl_request(self, endpoint: str, payload: dict,
                           timeout: int = 60, max_retries: int = 2) -> Optional[dict]:
        """POST to a Firecrawl endpoint with retry on transient connection errors and 429s.

        Returns the parsed JSON response or None on failure.
        """
        backoff = 5
        for attempt in range(max_retries):
            try:
                resp = requests.post(
                    f'https://api.firecrawl.dev/v2/{endpoint}',
                    headers=self._firecrawl_headers(),
                    json=payload,
                    timeout=timeout,
                )
                if resp.status_code == 429 and attempt < max_retries - 1:
                    retry_after = int(resp.headers.get('Retry-After', backoff))
                    logger.info(f"Firecrawl /{endpoint} 429, retrying after {retry_after}s")
                    time.sleep(retry_after)
                    backoff *= 2
                    continue
                resp.raise_for_status()
                return resp.json()
            except (requests.ConnectionError, requests.Timeout) as e:
                if attempt < max_retries - 1:
                    logger.warning(
                        f"Firecrawl /{endpoint} transient error (attempt {attempt + 1}), "
                        f"retrying in {backoff}s: {e}"
                    )
                    time.sleep(backoff)
                    backoff *= 2
                    continue
                logger.error(f"Firecrawl /{endpoint} failed after {max_retries} attempts: {e}")
                return None
            except requests.RequestException as e:
                logger.error(f"Firecrawl /{endpoint} request error: {e}")
                return None
        return None

    def scrape(self, source) -> List[DiscoveredItem]:
        raise NotImplementedError


class RSSFeedScraper(BaseScraper):
    """Parse RSS/Atom feeds using feedparser."""

    def scrape(self, source) -> List[DiscoveredItem]:
        if not source.url:
            return []

        try:
            feed = feedparser.parse(source.url)
        except Exception as e:
            logger.error(f"Failed to parse RSS feed {source.url}: {e}")
            return []

        items = []
        for entry in feed.entries:
            link = entry.get('link')
            if not link:
                continue

            pub_date = None
            for date_field in ('published_parsed', 'updated_parsed'):
                parsed = entry.get(date_field)
                if parsed:
                    try:
                        pub_date = datetime(*parsed[:6])
                    except Exception:
                        pass
                    break

            tags = [t.get('term', '') for t in entry.get('tags', [])]

            metadata = {'tags': tags, 'feed_title': feed.feed.get('title', '')}

            # Extract full content from feedparser (free, no API call)
            content_entries = entry.get('content', [])
            if content_entries and isinstance(content_entries, list):
                # feedparser stores content as list of dicts with 'value' key
                full_parts = [c.get('value', '') for c in content_entries if c.get('value')]
                if full_parts:
                    metadata['rss_full_content'] = '\n'.join(full_parts)

            items.append(DiscoveredItem(
                url=link,
                title=entry.get('title'),
                snippet=entry.get('summary', entry.get('description')),
                author=entry.get('author'),
                published_date=pub_date,
                metadata=metadata,
            ))

        return items


class NewsSiteScraper(BaseScraper):
    """Discover articles on a news site. Tries RSS feed first, falls back to Firecrawl /map."""

    # Common RSS/API paths to probe (relative to site root)
    _FEED_PATHS = [
        '/feed', '/feed/', '/rss', '/rss/', '/feed.xml', '/rss.xml',
        '/atom.xml', '/feeds/posts/default',
        '/news/feed', '/news/rss', '/blog/feed', '/blog/rss',
    ]
    # WordPress REST API posts endpoint
    _WP_API_PATH = '/wp-json/wp/v2/posts?per_page=20&orderby=date&order=desc'

    def scrape(self, source) -> List[DiscoveredItem]:
        if not source.url:
            return []

        # Try RSS feed first — free, includes dates/titles/content
        rss_items = self._try_rss_feed(source)
        if rss_items:
            logger.info(f"RSS feed found for {source.url}, got {len(rss_items)} items")
            return rss_items

        # Fall back to Firecrawl /map
        api_key = current_app.config.get('FIRECRAWL_API_KEY')
        if not api_key:
            logger.warning("FIRECRAWL_API_KEY not configured, skipping NewsSiteScraper")
            return []

        items = self._map_site(source)
        if len(items) < 5:
            items.extend(self._scrape_links_fallback(source))

        # Cap /map results: these are undated bare URLs, so limit to avoid
        # flooding triage/enrichment with potentially old content.
        if len(items) > 15:
            logger.info(f"Capping {len(items)} /map URLs to 15 for {source.url}")
            items = items[:15]

        return items

    def _load_feed_cache(self, source) -> dict:
        cache = (source.config or {}).get(_FEED_CACHE_KEY)
        return cache if isinstance(cache, dict) else {}

    def _save_feed_cache(self, source, kind: str, feed_url: Optional[str] = None):
        """Remember which endpoint served this source so later runs skip the probe.

        Safe to commit here: discovery runs before any candidate rows are staged
        on the session, so this only flushes the source's own config.
        """
        from app import db

        config = dict(source.config or {})
        config[_FEED_CACHE_KEY] = {
            'kind': kind,  # 'rss' | 'wp' | 'none'
            'feed_url': feed_url,
            'checked_at': datetime.utcnow().isoformat(),
        }
        source.config = config  # reassign so SQLAlchemy sees the JSON change
        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            logger.warning(f"Could not persist feed cache for source {source.id}: {e}")

    def _feed_cache_expired(self, cache: dict) -> bool:
        checked_at = cache.get('checked_at')
        if not checked_at:
            return True
        try:
            ts = datetime.fromisoformat(checked_at)
        except (ValueError, TypeError):
            return True
        return (datetime.utcnow() - ts) > timedelta(days=_FEED_CACHE_NEGATIVE_TTL_DAYS)

    def _try_rss_feed(self, source) -> List[DiscoveredItem]:
        """Find the site's feed. Uses a cached endpoint before blind-probing.

        Without the cache this costs up to 13 HTTP probes plus a WordPress API
        call on every run, for every news-site source — including sites that have
        no feed at all and will never have one.
        """
        parsed = urlparse(source.url)
        base_url = f"{parsed.scheme}://{parsed.netloc}"

        cache = self._load_feed_cache(source)
        kind = cache.get('kind')

        if kind == 'rss' and cache.get('feed_url'):
            items = self._parse_rss_url(cache['feed_url'])
            if items:
                return items
            logger.info(f"Cached feed {cache['feed_url']} returned nothing, re-probing {source.url}")
        elif kind == 'wp':
            items = self._try_wp_api(base_url)
            if items:
                return items
            logger.info(f"Cached WP API for {base_url} returned nothing, re-probing")
        elif kind == 'none' and not self._feed_cache_expired(cache):
            # Known feedless; skip the probe until the TTL lapses so this source
            # goes straight to the Firecrawl /map fallback.
            logger.info(f"No feed known for {source.url} (cached), skipping probe")
            return []

        # Full probe: RSS/Atom paths, then the WordPress REST API.
        for feed_path in self._FEED_PATHS:
            feed_url = base_url + feed_path
            items = self._parse_rss_url(feed_url)
            if items:
                self._save_feed_cache(source, 'rss', feed_url)
                return items

        wp_items = self._try_wp_api(base_url)
        if wp_items:
            self._save_feed_cache(source, 'wp')
            return wp_items

        self._save_feed_cache(source, 'none')
        return []

    def _parse_rss_url(self, feed_url) -> List[DiscoveredItem]:
        """Try to fetch and parse an RSS/Atom feed URL. Returns items or empty list."""
        try:
            resp = requests.get(feed_url, timeout=5, allow_redirects=True)
            if resp.status_code != 200:
                return []

            content_type = resp.headers.get('Content-Type', '').lower()
            is_feed = any(t in content_type for t in ['xml', 'rss', 'atom', 'feed'])
            body_start = resp.text[:200].strip()
            is_xml = body_start.startswith('<?xml') or body_start.startswith('<rss') or body_start.startswith('<feed')

            if not is_feed and not is_xml:
                return []

            feed = feedparser.parse(resp.text)
            if not feed.entries:
                return []

            logger.info(f"Found RSS feed at {feed_url} with {len(feed.entries)} entries")
            items = []
            for entry in feed.entries:
                link = entry.get('link')
                if not link:
                    continue

                pub_date = None
                for date_field in ('published_parsed', 'updated_parsed'):
                    parsed_date = entry.get(date_field)
                    if parsed_date:
                        try:
                            pub_date = datetime(*parsed_date[:6])
                        except Exception:
                            pass
                        break

                tags = [t.get('term', '') for t in entry.get('tags', [])]
                metadata = {
                    'tags': tags,
                    'feed_title': feed.feed.get('title', ''),
                    'feed_url': feed_url,
                }

                # Extract full content (free enrichment)
                content_entries = entry.get('content', [])
                if content_entries and isinstance(content_entries, list):
                    full_parts = [c.get('value', '') for c in content_entries if c.get('value')]
                    if full_parts:
                        metadata['rss_full_content'] = '\n'.join(full_parts)

                items.append(DiscoveredItem(
                    url=link,
                    title=entry.get('title'),
                    snippet=entry.get('summary', entry.get('description')),
                    author=entry.get('author'),
                    published_date=pub_date,
                    metadata=metadata,
                ))

            return items

        except requests.RequestException:
            return []
        except Exception as e:
            logger.debug(f"Feed probe failed for {feed_url}: {e}")
            return []

    def _try_wp_api(self, base_url) -> List[DiscoveredItem]:
        """Try the WordPress REST API to fetch recent posts."""
        api_url = base_url + self._WP_API_PATH
        try:
            resp = requests.get(api_url, timeout=5, allow_redirects=True)
            if resp.status_code != 200:
                return []

            content_type = resp.headers.get('Content-Type', '').lower()
            if 'json' not in content_type:
                return []

            posts = resp.json()
            if not isinstance(posts, list) or not posts:
                return []

            logger.info(f"Found WordPress API at {base_url} with {len(posts)} posts")
            items = []
            for post in posts:
                link = post.get('link', '')
                if not link:
                    continue

                pub_date = None
                date_str = post.get('date_gmt') or post.get('date')
                if date_str:
                    try:
                        from dateutil.parser import parse as parse_date
                        pub_date = parse_date(date_str)
                    except (ValueError, TypeError):
                        pass

                title = ''
                title_obj = post.get('title', {})
                if isinstance(title_obj, dict):
                    title = title_obj.get('rendered', '')
                elif isinstance(title_obj, str):
                    title = title_obj

                snippet = ''
                excerpt_obj = post.get('excerpt', {})
                if isinstance(excerpt_obj, dict):
                    snippet = excerpt_obj.get('rendered', '')
                elif isinstance(excerpt_obj, str):
                    snippet = excerpt_obj

                # Strip HTML tags from title and snippet
                import re as _re
                title = _re.sub(r'<[^>]+>', '', title).strip()
                snippet = _re.sub(r'<[^>]+>', '', snippet).strip()

                # Full content from WP API (free enrichment)
                metadata = {'content_source': 'wp_api'}
                content_obj = post.get('content', {})
                if isinstance(content_obj, dict) and content_obj.get('rendered'):
                    metadata['rss_full_content'] = content_obj['rendered']

                items.append(DiscoveredItem(
                    url=link,
                    title=title,
                    snippet=snippet[:500],
                    published_date=pub_date,
                    metadata=metadata,
                ))

            return items

        except requests.RequestException:
            return []
        except Exception as e:
            logger.debug(f"WordPress API probe failed for {base_url}: {e}")
            return []

    def _map_site(self, source) -> List[DiscoveredItem]:
        payload = {
            'url': source.url,
            'limit': 50,
        }
        if source.keywords:
            payload['search'] = source.keywords

        data = self._firecrawl_request('map', payload)
        if data is None:
            logger.error(f"Firecrawl /map failed for {source.url}")
            return []

        items = []
        # v2 returns {url, title, description} objects; v1 returned bare strings
        for link_data in data.get('links', []):
            if isinstance(link_data, str):
                items.append(DiscoveredItem(url=link_data))
            elif isinstance(link_data, dict):
                items.append(DiscoveredItem(
                    url=link_data.get('url', ''),
                    title=link_data.get('title'),
                    snippet=link_data.get('description'),
                ))
        return [i for i in items if i.url]

    def _scrape_links_fallback(self, source) -> List[DiscoveredItem]:
        # maxAge 0: v2 otherwise serves a cached copy up to 2 days old, hiding new articles
        data = self._firecrawl_request('scrape', {'url': source.url, 'formats': ['links'], 'maxAge': 0})
        if data is None:
            logger.error(f"Firecrawl /scrape fallback failed for {source.url}")
            return []

        items = []
        for link in data.get('data', {}).get('links', []):
            if isinstance(link, str):
                items.append(DiscoveredItem(url=link))
        return items


class KeywordSearchScraper(BaseScraper):
    """Use SerpAPI Google News to find articles by keyword."""

    def scrape(self, source, searched_terms: Optional[set] = None) -> List[DiscoveredItem]:
        keywords = source.keywords
        if not keywords:
            logger.info(f"KeywordSearchScraper: source {source.id} ('{source.name}') has no keywords, skipping")
            return []

        api_key = current_app.config.get('SERPAPI_API_KEY')
        if not api_key:
            logger.warning("SERPAPI_API_KEY not configured, skipping KeywordSearchScraper")
            return []

        # Google News matches a single coherent query, so run one search per keyword
        # rather than sending the whole blob (which returns zero results).
        unique_terms = parse_keyword_terms(keywords)

        if not unique_terms:
            logger.info(f"KeywordSearchScraper: source {source.id} keywords parsed to zero terms, skipping")
            return []

        parsed_count = len(unique_terms)
        unique_terms = claim_unsearched_terms(unique_terms, 'google_news', searched_terms)
        if len(unique_terms) < parsed_count:
            logger.info(
                f"KeywordSearchScraper: source {source.id} ('{source.name}') skipping "
                f"{parsed_count - len(unique_terms)} keywords already searched this run"
            )
        if not unique_terms:
            return []

        try:
            from serpapi import GoogleSearch
        except Exception as e:
            logger.error(f"KeywordSearchScraper: failed to import serpapi: {e}")
            return []

        # Restrict to the recency window server-side, as YouTube does, so each
        # paid search returns recent articles rather than mostly old ones.
        recency_days = current_app.config.get('RESEARCH_RECENCY_DAYS', 30)

        items = []
        seen_urls = set()
        for term in unique_terms:
            try:
                params = {
                    'engine': 'google_news',
                    'q': google_news_query(term, recency_days),
                    'gl': 'us',
                    'hl': 'en',
                    'api_key': api_key,
                }
                results = GoogleSearch(params).get_dict()
            except Exception as e:
                logger.error(f"SerpAPI search failed for keyword '{term}': {e}")
                continue

            error = results.get('error')
            news_results = results.get('news_results', [])
            if error:
                logger.info(f"KeywordSearchScraper: keyword '{term}' returned no results ({error})")
                continue

            term_added = 0
            for article in news_results:
                url = article.get('link', '')
                if not url or url in seen_urls:
                    continue
                seen_urls.add(url)

                pub_date = parse_google_news_date(article.get('date'))

                items.append(DiscoveredItem(
                    url=url,
                    title=article.get('title'),
                    snippet=article.get('snippet'),
                    author=article.get('source', {}).get('name'),
                    published_date=pub_date,
                    metadata={
                        'source_name': article.get('source', {}).get('name'),
                        'thumbnail': article.get('thumbnail'),
                        'keyword': term,
                    },
                ))
                term_added += 1

            logger.info(f"KeywordSearchScraper: keyword '{term}' → {len(news_results)} results, {term_added} new")

        logger.info(
            f"KeywordSearchScraper: source {source.id} ('{source.name}') searched "
            f"{len(unique_terms)} keywords → {len(items)} unique items"
        )
        return items


class YouTubeSearchScraper(BaseScraper):
    """Use SerpAPI YouTube engine to find videos by keyword."""

    def scrape(self, source, searched_terms: Optional[set] = None) -> List[DiscoveredItem]:
        keywords = source.keywords
        if not keywords:
            logger.info(f"YouTubeSearchScraper: source {source.id} ('{source.name}') has no keywords, skipping")
            return []

        api_key = current_app.config.get('SERPAPI_API_KEY')
        if not api_key:
            logger.warning("SERPAPI_API_KEY not configured, skipping YouTubeSearchScraper")
            return []

        # YouTube search matches a single coherent query, so run one search per
        # keyword rather than sending the whole blob (which returns nothing).
        unique_terms = parse_keyword_terms(keywords)

        if not unique_terms:
            logger.info(f"YouTubeSearchScraper: source {source.id} keywords parsed to zero terms, skipping")
            return []

        parsed_count = len(unique_terms)
        unique_terms = claim_unsearched_terms(unique_terms, 'youtube', searched_terms)
        if len(unique_terms) < parsed_count:
            logger.info(
                f"YouTubeSearchScraper: source {source.id} ('{source.name}') skipping "
                f"{parsed_count - len(unique_terms)} keywords already searched this run"
            )
        if not unique_terms:
            return []

        try:
            from serpapi import GoogleSearch
        except Exception as e:
            logger.error(f"YouTubeSearchScraper: failed to import serpapi: {e}")
            return []

        # Pre-filter by upload date server-side so we don't burn API quota on
        # old videos. The client-side cutoff in tasks.py remains the exact filter.
        recency_days = current_app.config.get('RESEARCH_RECENCY_DAYS', 30)
        sp_token = youtube_upload_date_token(recency_days)

        items = []
        seen_urls = set()
        for term in unique_terms:
            try:
                params = {
                    'engine': 'youtube',
                    'search_query': term,
                    'gl': 'us',
                    'hl': 'en',
                    'api_key': api_key,
                }
                if sp_token:
                    params['sp'] = sp_token
                results = GoogleSearch(params).get_dict()
            except Exception as e:
                logger.error(f"SerpAPI YouTube search failed for keyword '{term}': {e}")
                continue

            error = results.get('error')
            video_results = results.get('video_results', [])
            if error:
                logger.info(f"YouTubeSearchScraper: keyword '{term}' returned no results ({error})")
                continue

            term_added = 0
            for video in video_results:
                link = video.get('link', '')
                if not link or link in seen_urls:
                    continue
                seen_urls.add(link)

                pub_date = parse_relative_date(video.get('published_date'))

                channel = video.get('channel', {})
                views = video.get('views')

                items.append(DiscoveredItem(
                    url=link,
                    title=video.get('title'),
                    snippet=video.get('description'),
                    author=channel.get('name'),
                    published_date=pub_date,
                    metadata={
                        'content_type': 'youtube_video',
                        'channel_name': channel.get('name'),
                        'channel_link': channel.get('link'),
                        'channel_verified': channel.get('verified', False),
                        'views': views,
                        'length': video.get('length'),
                        'thumbnail': video.get('thumbnail', {}).get('static') if isinstance(video.get('thumbnail'), dict) else video.get('thumbnail'),
                        'video_id': video.get('video_id'),
                        'keyword': term,
                    },
                ))
                term_added += 1

            logger.info(f"YouTubeSearchScraper: keyword '{term}' → {len(video_results)} results, {term_added} new")

        logger.info(
            f"YouTubeSearchScraper: source {source.id} ('{source.name}') searched "
            f"{len(unique_terms)} keywords → {len(items)} unique items"
        )
        return items


class CompetitorScraper(NewsSiteScraper):
    """Same as NewsSiteScraper but marks metadata with is_competitor flag."""

    def scrape(self, source) -> List[DiscoveredItem]:
        items = super().scrape(source)
        for item in items:
            item.metadata['is_competitor'] = True
        return items


_DATA_POINT_SCHEMA = {
    'type': 'object',
    'properties': {
        'metric': {'type': 'string'},
        'value': {'type': 'string'},
        'previous': {'type': 'string'},
        'change': {'type': 'string'},
    },
    'required': ['metric', 'value', 'previous', 'change'],
    'additionalProperties': False,
}

_DATA_ANALYSIS_SCHEMA = {
    'type': 'object',
    'properties': {
        'report_summary': {'type': 'string'},
        'key_figures': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {'metric': {'type': 'string'}, 'value': {'type': 'string'}},
                'required': ['metric', 'value'],
                'additionalProperties': False,
            },
        },
        'story_angles': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'headline': {'type': 'string'},
                    'summary': {'type': 'string'},
                    'commodity': {'type': 'string'},
                    'data_points': {'type': 'array', 'items': _DATA_POINT_SCHEMA},
                    'significance': {'type': 'string', 'enum': ['high', 'medium', 'low']},
                    'angle_type': {
                        'type': 'string',
                        'enum': ['supply_shift', 'demand_change', 'price_impact', 'trade_flow',
                                 'policy_change', 'weather_impact', 'other'],
                    },
                },
                'required': ['headline', 'summary', 'commodity', 'data_points', 'significance', 'angle_type'],
                'additionalProperties': False,
            },
        },
    },
    'required': ['report_summary', 'key_figures', 'story_angles'],
    'additionalProperties': False,
}


class DataScraper(BaseScraper):
    """Scrape government PDF reports, extract text, and use Claude to identify story angles."""

    REQUIRED_CONFIG_FIELDS = {'discovery_mode', 'document_type', 'report_name', 'publisher', 'cadence', 'analysis_prompt'}
    # Text sent to Claude is capped here, so extraction stops once it has this much
    MAX_TEXT_CHARS = 150000

    def scrape(self, source) -> List[DiscoveredItem]:
        config = source.config
        if not config or not self._validate_config(config):
            logger.warning(f"DataScraper: source '{source.name}' (id={source.id}) has invalid or missing config")
            return []

        api_key = current_app.config.get('ANTHROPIC_API_KEY')
        if not api_key:
            logger.warning("ANTHROPIC_API_KEY not configured, skipping DataScraper")
            return []

        report_urls = self._discover_report_urls(source)
        if not report_urls:
            logger.info(f"DataScraper: no report URLs discovered for source '{source.name}'")
            return []

        # Oldest first, so previous_report_data ends up holding the newest report
        report_urls.sort(key=lambda r: r.get('date') or '')
        analyzed = set(config.get('analyzed_report_urls') or [])

        all_items = []
        for report_info in report_urls:
            if report_info['url'] in analyzed:
                logger.info(f"DataScraper: already analysed {report_info['url']}, skipping")
                continue
            try:
                text = self._download_and_extract_text(report_info['url'])
                if not text or len(text.strip()) < 100:
                    logger.warning(f"DataScraper: insufficient text extracted from {report_info['url']}")
                    continue

                analysis = self._analyze_with_claude(text, config, api_key)
                if not analysis:
                    continue

                items = self._parse_angles_to_items(
                    analysis=analysis,
                    pdf_url=report_info['url'],
                    report_date=report_info.get('date'),
                    config=config,
                    source=source,
                )
                all_items.extend(items)

                self._update_previous_report_data(source, analysis, report_info.get('date'), report_info['url'])

            except Exception as e:
                logger.error(f"DataScraper: error processing {report_info['url']}: {e}", exc_info=True)
                continue

        return all_items

    def _validate_config(self, config: dict) -> bool:
        missing = self.REQUIRED_CONFIG_FIELDS - set(config.keys())
        if missing:
            logger.warning(f"DataScraper: missing config fields: {missing}")
            return False

        mode = config.get('discovery_mode')
        if mode == 'url_pattern' and 'url_pattern' not in config:
            logger.warning("DataScraper: url_pattern mode requires 'url_pattern' in config")
            return False
        if mode == 'landing_page' and not config.get('landing_page_url'):
            logger.warning("DataScraper: landing_page mode requires 'landing_page_url' in config")
            return False
        if mode == 'api' and not config.get('api_url'):
            logger.warning("DataScraper: api mode requires 'api_url' in config")
            return False
        if mode == 'api' and not config.get('pdf_json_path'):
            logger.warning("DataScraper: api mode requires 'pdf_json_path' in config")
            return False

        return True

    def _discover_report_urls(self, source) -> List[dict]:
        config = source.config
        mode = config.get('discovery_mode')

        if mode == 'url_pattern':
            return self._discover_via_pattern(config)
        elif mode == 'landing_page':
            return self._discover_via_landing_page(source)
        elif mode == 'api':
            return self._discover_via_api(config)

        logger.warning(f"DataScraper: unknown discovery_mode '{mode}'")
        return []

    def _discover_via_pattern(self, config: dict) -> List[dict]:
        from dateutil.relativedelta import relativedelta

        pattern = config['url_pattern']
        lookback = config.get('lookback_months', 2)
        now = datetime.utcnow()
        urls = []

        for months_back in range(lookback):
            target_date = now - relativedelta(months=months_back)
            mmyy = target_date.strftime('%m%y')
            url = pattern.replace('{MMYY}', mmyy)

            try:
                resp = requests.head(url, timeout=10, allow_redirects=True)
                if resp.status_code == 200:
                    content_type = resp.headers.get('Content-Type', '')
                    if 'pdf' in content_type.lower() or url.lower().endswith('.pdf'):
                        urls.append({
                            'url': url,
                            'date': target_date.strftime('%Y-%m'),
                        })
                        logger.info(f"DataScraper: found report at {url}")
                    else:
                        logger.debug(f"DataScraper: {url} returned 200 but Content-Type is '{content_type}'")
                else:
                    logger.debug(f"DataScraper: HEAD {url} returned {resp.status_code}")
            except requests.RequestException as e:
                logger.debug(f"DataScraper: HEAD check failed for {url}: {e}")

        return urls

    def _discover_via_landing_page(self, source) -> List[dict]:
        config = source.config
        landing_url = config.get('landing_page_url') or source.url
        if not landing_url:
            return []

        api_key = current_app.config.get('FIRECRAWL_API_KEY')
        if not api_key:
            logger.warning("FIRECRAWL_API_KEY not configured, cannot scrape landing page for PDFs")
            return []

        # maxAge 0: v2 otherwise serves a cached copy up to 2 days old, hiding new reports
        data = self._firecrawl_request(
            'scrape', {'url': landing_url, 'formats': ['links'], 'maxAge': 0}, timeout=30
        )
        if data is None:
            logger.error(f"DataScraper: Firecrawl scrape failed for {landing_url}")
            return []

        urls = []
        for link in data.get('data', {}).get('links', []):
            if isinstance(link, str) and link.lower().endswith('.pdf'):
                urls.append({'url': link, 'date': None})

        return urls

    @staticmethod
    def _resolve_json_path(data, path: str) -> list:
        """Resolve a simple dot/bracket JSON path like 'rows[].outlookReport' into a list of values.

        Supports:
          - 'field'           → data['field']
          - 'field[]'         → iterate over data['field']
          - 'field[].child'   → [item['child'] for item in data['field']]
          - 'a.b[].c.d'      → nested traversal
        """
        parts = []
        for segment in path.split('.'):
            if segment.endswith('[]'):
                parts.append(('iter', segment[:-2]))
            else:
                parts.append(('key', segment))

        def _walk(obj, remaining_parts):
            if not remaining_parts:
                return [obj] if obj is not None else []

            kind, key = remaining_parts[0]
            rest = remaining_parts[1:]

            if kind == 'iter':
                collection = obj.get(key, []) if isinstance(obj, dict) else []
                results = []
                for item in collection:
                    results.extend(_walk(item, rest))
                return results
            else:
                child = obj.get(key) if isinstance(obj, dict) else None
                if child is None:
                    return []
                return _walk(child, rest)

        return _walk(data, parts)

    def _discover_via_api(self, config: dict) -> List[dict]:
        """Fetch a JSON API endpoint and extract PDF URLs using configured JSON paths."""
        from dateutil.parser import parse as parse_date
        from dateutil.relativedelta import relativedelta

        api_url = config['api_url']
        pdf_path = config['pdf_json_path']
        date_path = config.get('date_json_path')
        lookback = config.get('lookback_months', 2)

        try:
            resp = requests.get(api_url, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.error(f"DataScraper: API request failed for {api_url}: {e}")
            return []

        pdf_urls = self._resolve_json_path(data, pdf_path)

        # Extract dates if a date path is configured
        dates = []
        if date_path:
            dates = self._resolve_json_path(data, date_path)

        # Pair URLs with dates (pad dates list if shorter)
        urls = []
        cutoff = datetime.utcnow() - relativedelta(months=lookback)

        for idx, pdf_url in enumerate(pdf_urls):
            if not pdf_url or not isinstance(pdf_url, str):
                continue

            # Parse the corresponding date if available
            report_date = None
            date_str = None
            if idx < len(dates) and dates[idx]:
                try:
                    parsed_dt = parse_date(str(dates[idx]))
                    report_date = parsed_dt.strftime('%Y-%m')
                    # Skip reports older than lookback window
                    if parsed_dt.replace(tzinfo=None) < cutoff:
                        logger.debug(f"DataScraper: skipping {pdf_url} — older than {lookback} months")
                        continue
                except (ValueError, TypeError):
                    pass

            urls.append({
                'url': pdf_url,
                'date': report_date,
            })
            logger.info(f"DataScraper: found report via API at {pdf_url} (date={report_date})")

        return urls

    def _download_and_extract_text(self, url: str) -> str:
        """Download a PDF to a temp file and extract its text in a subprocess.

        Extraction runs out of process because pdfplumber can add hundreds of MB
        to the worker that are never returned (see pdf_text.py).
        """
        with tempfile.NamedTemporaryFile(suffix='.pdf') as tmp:
            try:
                with requests.get(url, timeout=60, stream=True) as resp:
                    resp.raise_for_status()
                    for chunk in resp.iter_content(chunk_size=1024 * 1024):
                        tmp.write(chunk)
                tmp.flush()
            except requests.RequestException as e:
                logger.error(f"DataScraper: failed to download PDF {url}: {e}")
                return ''

            try:
                result = subprocess.run(
                    [sys.executable, '-I', _PDF_TEXT_SCRIPT, tmp.name, str(self.MAX_TEXT_CHARS)],
                    capture_output=True, timeout=300,
                )
            except subprocess.TimeoutExpired:
                logger.error(f"DataScraper: pdfplumber extraction timed out for {url}")
                return ''

        if result.returncode != 0:
            stderr = result.stderr.decode('utf-8', errors='replace').strip()
            logger.error(f"DataScraper: pdfplumber extraction failed for {url}: {stderr[-500:]}")
            return ''
        return result.stdout.decode('utf-8', errors='replace')

    def _analyze_with_claude(self, text: str, config: dict, api_key: str) -> Optional[dict]:
        import anthropic

        max_angles = config.get('max_angles', 5)
        model = config.get('claude_model') or current_app.config.get('DATA_SCRAPER_MODEL', 'claude-opus-5')
        analysis_prompt = config['analysis_prompt']

        # Include previous report data for month-over-month context
        previous_context = ''
        prev_data = config.get('previous_report_data')
        if prev_data:
            previous_context = (
                f"\n\n## Previous Report Data (for month-over-month comparison)\n"
                f"Report date: {prev_data.get('report_date', 'unknown')}\n"
                f"Summary: {prev_data.get('report_summary', 'N/A')}\n"
                f"Key figures: {json.dumps(prev_data.get('key_figures', {}), indent=2)}\n"
            )

        # Truncate text to stay within reasonable token limits
        if len(text) > self.MAX_TEXT_CHARS:
            text = text[:self.MAX_TEXT_CHARS] + "\n\n[... document truncated ...]"

        user_message = (
            f"{analysis_prompt}\n"
            f"{previous_context}\n\n"
            f"## Document Text\n\n{text}\n\n"
            f"## Response Instructions\n\n"
            f"report_summary: brief 2-3 sentence overview of the report.\n"
            f"key_figures: the report's headline metrics.\n"
            f"story_angles: each with a compelling news headline, a 2-3 paragraph summary "
            f"suitable for an article, the relevant commodity or sector, and supporting data points.\n"
            f'Return up to {max_angles} story angles, ordered by significance.'
        )

        try:
            client = anthropic.Anthropic(api_key=api_key)
            response = client.messages.create(
                model=model,
                max_tokens=16000,
                messages=[{'role': 'user', 'content': user_message}],
                # Schema-constrained output, so quotes in the text can't break the JSON
                output_config={'format': {'type': 'json_schema', 'schema': _DATA_ANALYSIS_SCHEMA}},
            )
            if response.stop_reason != 'end_turn':
                logger.error(f"DataScraper: Claude stopped early ({response.stop_reason})")
                return None

            # Thinking blocks may precede the answer, so take the text block
            response_text = next(
                (b.text for b in response.content if b.type == 'text'), ''
            )
            analysis = json.loads(response_text)
            # The schema needs fixed keys, so key_figures comes back as a list; keep the dict shape
            analysis['key_figures'] = {
                f['metric']: f['value'] for f in analysis.get('key_figures', [])
            }
            return analysis

        except json.JSONDecodeError as e:
            logger.error(f"DataScraper: Claude returned invalid JSON: {e}")
            return None
        except Exception as e:
            logger.error(f"DataScraper: Claude API call failed: {e}", exc_info=True)
            return None

    def _parse_angles_to_items(self, analysis: dict, pdf_url: str, report_date: Optional[str],
                                config: dict, source) -> List[DiscoveredItem]:
        items = []
        angles = analysis.get('story_angles', [])

        # Use actual report date if available, otherwise fall back to now
        pub_date = None
        if report_date:
            try:
                from dateutil.parser import parse as parse_date
                pub_date = parse_date(report_date)
            except (ValueError, TypeError):
                pass
        if not pub_date:
            pub_date = datetime.utcnow()

        for idx, angle in enumerate(angles, start=1):
            # Create unique URL per angle using query param
            parsed = urlparse(pdf_url)
            params = parse_qs(parsed.query)
            params['angle'] = [str(idx)]
            unique_url = urlunparse((
                parsed.scheme, parsed.netloc, parsed.path,
                parsed.params, urlencode(params, doseq=True), '',
            ))

            items.append(DiscoveredItem(
                url=unique_url,
                title=angle.get('headline'),
                snippet=angle.get('summary'),
                author=config.get('publisher'),
                published_date=pub_date,
                metadata={
                    'source_type': 'Data',
                    'report_name': config.get('report_name'),
                    'publisher': config.get('publisher'),
                    'report_date': report_date,
                    'commodity': angle.get('commodity'),
                    'data_points': angle.get('data_points', []),
                    'significance': angle.get('significance'),
                    'angle_type': angle.get('angle_type'),
                    'angle_index': idx,
                    'pdf_url': pdf_url,
                },
            ))

        return items

    def _update_previous_report_data(self, source, analysis: dict, report_date: Optional[str], pdf_url: str):
        try:
            from app import db

            if source.config is None:
                source.config = {}

            # SQLAlchemy needs a new dict reference to detect JSON changes
            updated_config = dict(source.config)
            updated_config['previous_report_data'] = {
                'report_date': report_date,
                'report_summary': analysis.get('report_summary'),
                'key_figures': analysis.get('key_figures', {}),
            }
            # Remember analysed reports so later runs don't pay to re-analyse them
            analyzed = [u for u in updated_config.get('analyzed_report_urls') or [] if u != pdf_url]
            updated_config['analyzed_report_urls'] = (analyzed + [pdf_url])[-24:]
            source.config = updated_config
            db.session.commit()
        except Exception as e:
            logger.error(f"DataScraper: failed to update previous_report_data: {e}")


SCRAPER_REGISTRY = {
    'RSS Feed': RSSFeedScraper,
    'News Site': NewsSiteScraper,
    'News': NewsSiteScraper,
    'Keyword Search': KeywordSearchScraper,
    'YouTube Keywords': YouTubeSearchScraper,
    'Data': DataScraper,
}


def get_scraper(source_type: str) -> Optional[BaseScraper]:
    """Factory function to get a scraper instance for the given source type."""
    scraper_class = SCRAPER_REGISTRY.get(source_type)
    if scraper_class:
        return scraper_class()
    return None
