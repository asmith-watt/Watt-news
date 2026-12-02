"""Mechanical style checks run before the audit (no model calls).

Ported from the client's ap_check.py (Feed & Grain news and feature skills),
plus checks against the article's template: length, subheads, attribution
verb. Regex can't tell context, so these are *candidates*: the auditor sees
them, confirms the real ones as issues (house_style / puffery / format) and
dismisses the rest (a puffery word inside a quote, a "9th" in a title).
"""
import re

STATES = ("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO "
          "MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY").split()

# (pattern, rule, applies inside quotes?)
RULES = [
    (r"\b[A-Z][a-zA-Z.&' -]{3,}\s\((?:[A-Z]{2,}[a-z]?s?)\)", "Parenthetical acronym: spell out, use the short form on second reference", False),
    (r",\s(?:%s)\b(?!-)" % "|".join(STATES), "Postal state code: spell out the state", False),
    (r"\b(?:January|February|August|September|October|November|December)\s\d{1,2}(?:st|nd|rd|th)?\b", "Abbreviate the month with a specific date (Jan., Feb., Aug., Sept., Oct., Nov., Dec.)", False),
    (r"\b(?:Mar|Apr|Jun|Jul)\.?\s\d{1,2}\b", "Never abbreviate March, April, June, July", False),
    (r"\bSep\.\s", "Use Sept.", False),
    (r"\b(?:Jan|Feb|Aug|Sept|Oct|Nov|Dec)\.\s\d{4}\b", "Spell out the month with a year alone", False),
    (r"\b\d{1,2}(?:st|nd|rd|th)\b", "No ordinals in dates", False),
    (r"\b\d{1,2}:00\s?(?:a\.m\.|p\.m\.)|\b\d{1,2}(?::\d{2})?\s?(?:AM|PM|am|pm)\b", "Time format: 2 p.m., 10:30 a.m.", False),
    (r"\b\d+(?:\.\d+)?\s?percent\b", "Use % with figures", False),
    (r"(?<![\d,.$])\b[1-9]\s(?!%|percent|million|billion|trillion|p\.m\.|a\.m\.)(?:[a-z]+)", "Spell out one through nine (unless an age, money, percent, dimension or date)", False),
    (r"\$\d+(?:\.\d+)?\s?[MBK]\b", "Use $15 million, not $15M, in body text", False),
    (r"\$\d{1,3}(?:,\d{3}){2,}", "Use $15 million, not $15,000,000", False),
    (r"\b\d[\d,.]*\s?(?:MT|MMT|bu|gal|L|kg)\b\.?", "Spell out the unit (metric tons, bushels, gallons, liters, kilograms)", False),
    (r"\$?\d+(?:\.\d+)?\s?-\s?\d+(?:\.\d+)?\s(?:million|billion)", "Range: $2 million to $10 million", False),
    (r"\b(?:stated|noted|shared|commented|remarked|exclaimed|ventured|opined)\b", "Attribution verb: use said (or says in features)", False),
    (r"\b(?:towards|amongst|utilize[sd]?|utilization)\b", "Word choice: toward, among, use", False),
    (r"\b(?:excited|thrilled|pleased|proud|groundbreaking|world-class|cutting-edge|best-in-class|state-of-the-art|innovative|game-changing|exciting|historic)\b", "Press-release puffery: cut unless inside a quote", False),
    (r"\b(?:today|yesterday|tomorrow|this week|last week)\b", "Relative time: use the day of the week or the date", False),
    (r"!", "Exclamation point", False),
    (r"\b\w+,\s\w+,\sand\s", "Possible Oxford comma: AP omits it in a simple series", True),
    (r"\b(?:very|really|extremely|incredibly)\s", "Weak intensifier", False),
    (r"\bMr\.|\bMrs\.|\bMs\.", "No courtesy titles", False),
    (r"\bthe State of\b", "Lowercase: the state of", True),
]
_COMPILED = [(re.compile(p), rule, in_quotes) for p, rule, in_quotes in RULES]
MAX_CANDIDATES = 40


def _in_quote(text, start):
    before = text[:start]
    return before.count('"') % 2 == 1 or before.count('“') > before.count('”')


def _paragraphs(body):
    return [p.strip() for p in (body or '').split('\n\n') if p.strip()]


def _words(text):
    return len(re.findall(r"[A-Za-z0-9][A-Za-z0-9'’.,%$-]*", text or ''))


def lint_text(field, text, paragraph_index=0):
    out = []
    if not text:
        return out
    heading = text.lstrip().startswith('#')
    for pattern, rule, in_quotes in _COMPILED:
        for m in pattern.finditer(text):
            if not in_quotes and _in_quote(text, m.start()):
                continue
            if heading and rule.startswith('Spell out one through nine'):
                continue
            out.append({'field': field, 'paragraph_index': paragraph_index,
                        'match': m.group(0).strip(), 'rule': rule})
    return out


def lint_draft(draft, template=None):
    """Candidate style problems in a Draft (deck/teaser/summary/body).

    `template` is template data (writer.template_data) or None.
    """
    found = []
    for field in ('deck', 'teaser', 'summary'):
        found += lint_text(field, getattr(draft, field, ''))
    paragraphs = _paragraphs(draft.body)
    for i, para in enumerate(paragraphs):
        found += lint_text('body', para, i)

    if template:
        body_words = sum(_words(p) for p in paragraphs if not p.startswith('#'))
        lo, hi = template.get('min_words'), template.get('max_words')
        if hi and body_words > hi * 1.1:
            found.append({'field': 'body', 'paragraph_index': 0, 'match': f'{body_words} words',
                          'rule': f"Too long for a {template['name']} ({template['length']}): trim"})
        elif lo and body_words < lo * 0.8:
            found.append({'field': 'body', 'paragraph_index': 0, 'match': f'{body_words} words',
                          'rule': f"Short for a {template['name']} ({template['length']}); "
                                  "fine if the sources are thin, never pad"})
        has_subheads = any(p.startswith('#') for p in paragraphs)
        if has_subheads and not template.get('subheads'):
            found.append({'field': 'body', 'paragraph_index': 0, 'match': 'subheads',
                          'rule': f"A {template['name']} has no subheads"})
        elif template.get('subheads') and not has_subheads and body_words > 600:
            found.append({'field': 'body', 'paragraph_index': 0, 'match': 'no subheads',
                          'rule': f"A {template['name']} uses subheads"})
        unquoted = re.sub(r'"[^"]*"|“[^”]*”', ' ', draft.body or '')
        if template.get('attribution') == 'said' and re.search(r'\bsays\b', unquoted):
            found.append({'field': 'body', 'paragraph_index': 0, 'match': 'says',
                          'rule': 'This format attributes with "said", not "says"'})
        if template.get('attribution') == 'says' and re.search(r'\bsaid\b', unquoted) \
                and re.search(r'\bsays\b', unquoted):
            found.append({'field': 'body', 'paragraph_index': 0, 'match': 'said / says',
                          'rule': 'Features use "says" for interview quotes; "said" only for a dated past remark'})
    return found[:MAX_CANDIDATES]


def format_candidates(candidates):
    if not candidates:
        return 'No automatic style flags.'
    lines = []
    for c in candidates:
        where = f"[P{c['paragraph_index']}]" if c['field'] == 'body' else c['field']
        lines.append(f"- {where} {c['rule']}: {c['match']!r}")
    return '\n'.join(lines)
