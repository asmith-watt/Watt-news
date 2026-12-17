"""Article templates: per-publication formats (news brief, feature, how-to).

Layers that go into a generated article, each stored once:
- Publication: who the readers are (industry_description, reader_personas,
  reader_pain_points) and the house style (style_guide, e.g. AP rules).
- ArticleTemplate: the format: structure, length, subheads, attribution verb,
  annotated examples, and `use_when` so the writer can pick one.
- AuthorProfile: the voice.

The writer follows all three; the audit checks the draft against the house
style and the template.
"""
from app.writing.seeds import feed_and_grain

SEEDS = {'feed_and_grain': feed_and_grain}


def active_templates(publication):
    from app.models import ArticleTemplate

    return (ArticleTemplate.query
            .filter_by(publication_id=publication.id, is_active=True)
            .order_by(ArticleTemplate.sort_order, ArticleTemplate.name)
            .all())


def get_template(publication, template_id):
    """An active template of this publication, or None."""
    from app.models import ArticleTemplate

    if not template_id:
        return None
    try:
        template_id = int(template_id)
    except (TypeError, ValueError):
        return None
    return ArticleTemplate.query.filter_by(id=template_id, publication_id=publication.id,
                                           is_active=True).first()


def template_ref(template, auto=False):
    """What gets saved on the article (NewsContent.extra_data['template'])."""
    if template is None:
        return None
    return {'id': template.id, 'name': template.name, 'auto': bool(auto)}


def article_template(content):
    """The template an article was written with, if it still exists."""
    from app.models import ArticleTemplate
    from app import db

    ref = (content.extra_data or {}).get('template') or {}
    if not isinstance(ref.get('id'), int):   # none, or a built-in listing format
        return None
    return db.session.get(ArticleTemplate, ref['id'])


def content_template_data(content):
    """The format an article was written in, as template data: a built-in
    listing format (app/writing/listings.py) or the publication's template."""
    from app.writing.listings import template_for_ref
    from app.writing.writer import template_data

    return (template_for_ref((content.extra_data or {}).get('template'))
            or template_data(article_template(content)))


def seed_publication(publication, seed='feed_and_grain', replace=False):
    """Load a seed set's templates (and house style, if the publication has
    none) into a publication. Returns (templates added, house style set)."""
    from app import db
    from app.models import ArticleTemplate

    data = SEEDS[seed]
    existing = ArticleTemplate.query.filter_by(publication_id=publication.id)
    if existing.count() and not replace:
        raise ValueError(f'{publication.name} already has {existing.count()} templates; '
                         'pass --replace to start over')
    if replace:
        for t in existing.all():
            db.session.delete(t)
        db.session.flush()

    for t in data.TEMPLATES:
        db.session.add(ArticleTemplate(publication_id=publication.id, **t))
    style_set = False
    if not (publication.style_guide or '').strip():
        publication.style_guide = data.HOUSE_STYLE
        style_set = True
    db.session.commit()
    return len(data.TEMPLATES), style_set
