"""Product and event listings: the short entries editors post to the Mindful
CMS as PRODUCT and EVENT posts (directory / product database, event calendar),
not news stories.

A forwarded press release is written up as one of these when it announces a
product or an event (app/press_release.py). They go through the same writer
as articles (outline, draft, copy check, fact-check) with a built-in format
instead of a publication's ArticleTemplate. The formats follow what WATT's
sites publish (checked against Mindful, Dec 2026):

- Product: name as the title; a one-line tagline (Mindful's deck and excerpt,
  usually repeated as the first bullet); a body of 4 to 10 short bullet
  fragments, about 17 to 110 words. No quotes, no prose.
- Event: the event name as the title; one to three plain sentences on what
  the event covers and who it is for (often the organizer's own summary,
  reworded), 15 to 75 words. Dates, location and website are separate fields.

The structured fields (company, model number, dates, location, website) come
from the intake analysis of the release and ride on NewsContent.extra_data
['listing'] for the editor to copy into Mindful.
"""

import re

TYPES = ('news', 'product', 'event')
LABELS = {'news': 'news story', 'product': 'product listing', 'event': 'event listing'}


def a_label(kind):
    """'a news story', 'a product listing', 'an event listing'."""
    label = LABELS.get(kind, LABELS['news'])
    return ('an ' if label[0] in 'aeiou' else 'a ') + label

PRODUCT = {
    'id': 'listing:product',
    'name': 'Product listing',
    'use_when': 'A release announcing a product, machine, ingredient or service.',
    'structure': """A product directory entry, not a news story. Readers scan it to \
learn what the product is and what it does.

- title: the product's name only, as the company brands it (no company name \
unless it is part of the product name, no verbs, no "launches").
- deck: one line, a sentence fragment that says what the product is and its \
main benefit, about 6 to 15 words, no ending period. Example: "Low-voltage \
motor with intelligence integrated at the factory".
- teaser and summary: one short sentence each, plain and factual.
- body: a bulleted list, one "- " bullet per line, no blank lines between \
them. Start with the deck line as the first bullet. Then 3 to 9 bullets, each \
a short fragment carrying one concrete fact: what it does, capacity or \
specifications, key features, who it is for, formats or varieties, \
availability, where it is made. No prose paragraphs, no quotes, no \
attribution, no company background, no marketing adjectives ("innovative", \
"cutting-edge", "industry-leading"). Numbers and specifications exactly as \
the outline gives them.""",
    'examples': """Title: Dual Robot Package
Deck: Synchronized two-robot system pairs two Grain Weevil robots on a single frame
Body:
- Synchronized two-robot system pairs two Grain Weevil robots on a single frame
- Built for commercial grain facilities handling hundreds of thousands of bushels
- Keeps workers outside the bin
- Levels grain, breaks up crusted surfaces and assists with extraction
- Reduces drying time by up to 30%
- Includes two robots, two controllers and a dual-robot attachment system
- Engineered and hand-assembled in Omaha, Nebraska

Title: Bone Broth
Deck: Shelf-stable meal topper in grass-fed beef and free-range chicken varieties
Body:
- Shelf-stable meal topper in grass-fed beef and free-range chicken varieties
- Made with human-grade ingredients
- Beef recipe includes added glucosamine for joint health and mobility
- Chicken recipe includes butternut squash, ginger and apple cider vinegar for digestive health""",
    'min_words': 20,
    'max_words': 110,
    'subheads': False,
    'attribution': 'said',
    'length': '20-110 words',
    'own_fields': True,
}

EVENT = {
    'id': 'listing:event',
    'name': 'Event listing',
    'use_when': 'A release announcing a conference, trade show, seminar, webinar or other event.',
    'structure': """An event calendar entry, not a news story. The date, location \
and website are shown separately, so the body does not need to repeat them.

- title: the event's official name only (include the organizer's name only \
when it is part of the event name, e.g. "USPOULTRY Hatchery Breeder Clinic"). \
No year unless it is part of the name.
- deck: one short line on what the event is and who it is for.
- teaser and summary: one short sentence each, plain and factual.
- body: one to three plain sentences, as one paragraph: what the event \
covers and who it is for, and anything notable the outline records \
(sessions, exhibitors, a new location). Present tense. No quotes, no \
registration pitch, no prices unless the outline gives them, no hype.""",
    'examples': """Title: Poultry Processor Workshop
Body: The Poultry Processor Workshop emphasizes the importance of yield and \
grade in poultry processing and identifies the most effective methods for \
maximum results. The workshop also covers the latest processing technology and \
government inspection.

Title: Central Asia Poultry Expo
Body: The exhibition covers poultry production from hatcheries and feed to \
farm technology and processing.""",
    'min_words': 12,
    'max_words': 75,
    'subheads': False,
    'attribution': 'said',
    'length': '12-75 words',
    'own_fields': True,
}

TEMPLATES = {'product': PRODUCT, 'event': EVENT}

# The fields each listing type keeps (from the intake analysis), in the order
# the article page shows them
FIELDS = {
    'product': [('product_name', 'Product name'), ('company', 'Company'),
                ('model_number', 'Model or part number'), ('website', 'Product web page')],
    'event': [('event_name', 'Event name'), ('start_date', 'Start date'), ('end_date', 'End date'),
              ('location', 'Location'), ('organizer', 'Organizer'), ('website', 'Event website')],
}


def listing_template(kind):
    """The built-in format for a listing type, or None for news."""
    return TEMPLATES.get(kind)


def template_for_ref(ref):
    """Template data for a saved template ref that names a built-in listing."""
    if not ref:
        return None
    for t in TEMPLATES.values():
        if ref.get('id') == t['id']:
            return t
    return None


def listing_fields(kind, analysis):
    """The listing details for `kind` picked out of the intake analysis."""
    if kind not in FIELDS:
        return {}
    return {key: (analysis.get(key) or '').strip() for key, _ in FIELDS[kind]}


ANALYSIS_KEYS = ('product_name', 'company', 'model_number', 'event_name', 'start_date', 'end_date',
                 'location', 'organizer', 'website')


def clean_listing(analysis):
    """The listing details from the intake analysis, tidied: no trademark
    symbols in names (AP style; WATT's directory leaves them out) and a
    scheme on bare web addresses."""
    out = {}
    for key in ANALYSIS_KEYS:
        value = ' '.join((analysis.get(key) or '').split())
        if key in ('product_name', 'event_name', 'company', 'organizer'):
            value = re.sub(r'\s*[®™©]\s*', ' ', value).strip()
            value = re.sub(r'\s+([,.;:])', r'\1', value)
        if key == 'website' and value and not re.match(r'https?://', value, re.I) \
                and re.match(r'[\w-]+(\.[\w-]+)+(/\S*)?$', value):
            value = 'https://' + value
        out[key] = value
    return out


def instructions_for(kind, fields):
    """Writer instructions that pin the listing's name to the release's."""
    style = ' Follow house style for its capitalization, and leave out trademark symbols.'
    if kind == 'product' and fields.get('product_name'):
        return f'The product is "{fields["product_name"]}"; use that name as the title.{style}'
    if kind == 'event' and fields.get('event_name'):
        return f'The event is "{fields["event_name"]}"; use that name as the title.{style}'
    return None
