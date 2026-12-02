"""Publication website taxonomy: the topic trees of the sites in Mindful CMS.

Each WATT website has a curated tree of topics (its sections and subsections,
e.g. grain-handling-processing/grain-elevators). Editors file every news post
under a few of them. This module syncs those trees into SiteTopic rows, with
how often each topic was used on news posts recently, so the writer can
suggest the topics an editor would actually pick.

Notes from the namespace (December 2026):
- Topics are what news posts carry (about 3 each). Mindful's "tags"
  vocabulary is a legacy free-form list no recent news post uses, so it is
  not synced.
- Some topics are placement, not subject: home/top-story, latest-news,
  news-newsletters/... Editors decide those, so they are never suggested.
- Trees also hold navigation pages (directory categories, authors, contact).
  Suggestions only offer topics used on news in the lookback window, which
  drops those without a hand-kept list.

A publication reaches its website through its House Content source's URL
(several publication_domain values are not real hostnames). The Query API
needs no token, as house_content.py notes.
"""
import html
import logging
from collections import Counter
from datetime import datetime, timedelta
from urllib.parse import urlparse

import requests
from flask import current_app

logger = logging.getLogger(__name__)

DEFAULT_NAMESPACE = 'watt/default'
LOOKBACK_DAYS = 90
PLACEMENT_ROOTS = {'home', 'latest-news', 'news-newsletters'}
MAX_POSTS = 6000          # usage counting cap: ~90 days of news across all sites
MAX_TOPICS_PER_SITE = 3000
_PAGE = 200

_WEBSITES = """{ websiteChannelConnection(pagination: {limit: 100}) {
  edges { node { _id name { default } embeddedHostname { root } } } } }"""

_TOPICS = """query Topics($site: [ObjectID!], $pagination: PaginationInput) {
  websiteChannelTopicConnection(websiteChannelEdgeNodeIds: $site, pagination: $pagination) {
    pageInfo { hasNextPage endCursor }
    edges { node { _id name { default } slug { path } description
                   parentTopicEdge { node { name { default } } } } }
  }
}"""

_POSTS = """query Usage($dates: [PostInterfaceSearchDatesInput!], $pagination: SearchPaginationInput) {
  postInterfaceSearchConnection(dates: $dates, displayTypeIds: ["NEWS"],
                                omitScheduledAndExpiredContent: true,
                                sort: {field: PUBLISHED_DATE, order: DESC},
                                pagination: $pagination) {
    pageInfo { hasNextPage endCursor }
    edges { node { embeddedWebsiteChannelPublishedEntries { topicId } } }
  }
}"""


class TaxonomyError(RuntimeError):
    pass


def bare_host(host):
    host = (host or '').lower().strip()
    return host[4:] if host.startswith('www.') else host


def _namespace():
    return current_app.config.get('MINDFUL_NAMESPACE') or DEFAULT_NAMESPACE


def _query(query, variables=None):
    url = current_app.config.get('MINDFUL_QUERY_URL', 'https://graphql.mindfulcms.com/query')
    resp = requests.post(url, json={'query': query, 'variables': variables or {}},
                         headers={'Content-Type': 'application/json', 'x-namespace': _namespace()},
                         timeout=30)
    resp.raise_for_status()
    body = resp.json()
    if body.get('errors'):
        raise TaxonomyError(f"Mindful query failed: {body['errors'][0].get('message', body['errors'])}")
    return body['data']


def _paginate(query, key, variables, cap):
    """Yield edge nodes of a cursor-paginated connection, up to `cap`."""
    variables = dict(variables, pagination={'limit': _PAGE})
    seen = 0
    while seen < cap:
        conn = _query(query, variables)[key]
        for edge in conn.get('edges') or []:
            seen += 1
            yield edge.get('node') or {}
        info = conn.get('pageInfo') or {}
        if not info.get('hasNextPage') or not info.get('endCursor'):
            return
        variables['pagination'] = {'limit': _PAGE,
                                   'cursor': {'value': info['endCursor'], 'direction': 'AFTER'}}


def fetch_websites():
    """[{id, name, hostname}] for every website in the namespace."""
    out = []
    for edge in _query(_WEBSITES)['websiteChannelConnection']['edges']:
        node = edge['node']
        host = ((node.get('embeddedHostname') or {}).get('root') or '').lower()
        if host:
            out.append({'id': node['_id'], 'name': (node.get('name') or {}).get('default'), 'hostname': host})
    return out


def fetch_topics(website_id):
    topics = []
    for node in _paginate(_TOPICS, 'websiteChannelTopicConnection', {'site': [website_id]},
                          MAX_TOPICS_PER_SITE):
        path = ((node.get('slug') or {}).get('path') or '').strip('/')
        name = html.unescape(((node.get('name') or {}).get('default') or '').strip())
        if not path or not name:
            continue
        parent = (((node.get('parentTopicEdge') or {}).get('node') or {}).get('name') or {}).get('default')
        topics.append({
            'topic_id': node['_id'],
            'path': path,
            'name': name,
            'parent_name': html.unescape(parent) if parent else None,
            'description': html.unescape(node['description']).strip() if node.get('description') else None,
        })
    return topics


def fetch_topic_usage(lookback_days=LOOKBACK_DAYS):
    """Counter of topic id -> news posts filed under it in the lookback window."""
    since = datetime.utcnow() - timedelta(days=lookback_days)
    usage = Counter()
    variables = {'dates': [{'field': 'PUBLISHED_DATE', 'after': since.strftime('%Y-%m-%dT%H:%M:%SZ')}]}
    for node in _paginate(_POSTS, 'postInterfaceSearchConnection', variables, MAX_POSTS):
        for entry in node.get('embeddedWebsiteChannelPublishedEntries') or []:
            if entry.get('topicId'):
                usage[entry['topicId']] += 1
    return usage


def is_placement(path):
    return path.split('/')[0] in PLACEMENT_ROOTS


def sync_site_topics(lookback_days=LOOKBACK_DAYS):
    """Refresh SiteTopic rows for every website. Returns per-site stats.

    A website whose fetch fails keeps its previous rows.
    """
    from app import db
    from app.models import SiteTopic

    usage = fetch_topic_usage(lookback_days)
    now = datetime.utcnow()
    stats = {}
    for site in fetch_websites():
        try:
            topics = fetch_topics(site['id'])
        except Exception as e:
            logger.warning(f"Topic sync failed for {site['hostname']}: {e}")
            stats[site['hostname']] = {'error': str(e)}
            continue
        existing = {t.topic_id: t for t in SiteTopic.query.filter_by(website_id=site['id'])}
        for t in topics:
            row = existing.pop(t['topic_id'], None)
            if row is None:
                row = SiteTopic(topic_id=t['topic_id'])
                db.session.add(row)
            row.hostname = site['hostname']
            row.website_id = site['id']
            row.path = t['path'][:512]
            row.name = t['name'][:255]
            row.parent_name = (t['parent_name'] or '')[:255] or None
            row.description = t['description']
            row.news_count = usage.get(t['topic_id'], 0)
            row.is_placement = is_placement(t['path'])
            row.synced_at = now
        for gone in existing.values():   # topics removed from the site
            db.session.delete(gone)
        db.session.commit()
        stats[site['hostname']] = {
            'topics': len(topics),
            'used_on_news': sum(1 for t in topics if usage.get(t['topic_id'])),
            'removed': len(existing),
        }
    return stats


def _host_of(value):
    value = (value or '').strip()
    host = urlparse(value).netloc or value.split('/')[0]
    return host.lower() or None


def site_hostname_for(publication):
    """The publication's website hostname: its House Content source's, else
    its publication_domain when that is a synced site (several domains are
    not real hostnames, so the source wins)."""
    from app.models import SiteTopic
    from app.research.house_content import house_sources

    for source in house_sources(publication.news_sources):
        host = _host_of(source.url)
        if host:
            return host
    host = _host_of(publication.publication_domain)
    if host:
        synced = {bare_host(h) for (h,) in SiteTopic.query.with_entities(SiteTopic.hostname).distinct()}
        if bare_host(host) in synced:
            return host
    return None


def topics_for(publication):
    """The subject topics the writer may suggest for this publication, most
    used first: topics on its site that news posts used recently."""
    from app.models import SiteTopic

    host = site_hostname_for(publication)
    if not host:
        return []
    rows = SiteTopic.query.filter(SiteTopic.is_placement.is_(False), SiteTopic.news_count > 0).all()
    rows = [r for r in rows if bare_host(r.hostname) == bare_host(host)]
    return sorted(rows, key=lambda r: (-r.news_count, r.path))


def topic_url(row_or_dict):
    get = row_or_dict.get if isinstance(row_or_dict, dict) else (lambda k: getattr(row_or_dict, k))
    return f"https://{get('hostname')}/{get('path')}"
