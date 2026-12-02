"""Editor notes from the writer: how they're written down and shown.

Notes are plain text so editors can still edit them in a textarea. The
writer returns them as tagged items, saved as short headed lists:

    Missing from the sources:
    - No bill number or Senate timeline.

    Worth checking:
    - Release says "3.2 million gallons"; likely billion.

`group_notes` turns any notes text (that format, or an older single
paragraph) into [{heading, items}] for the article page.
"""
import re

NOTE_KINDS = {
    'missing': 'Missing from the sources',
    'verify': 'Worth checking',
    'judgment': 'Judgment calls',
    'gap': 'Reporting gaps',
}

# Endings that look like a sentence end but aren't: U.S. / Inc. / Jan. / e.g.
_NOT_AN_END = re.compile(
    r'(?:\b(?:[A-Z]\.){1,3}|\b(?:Mr|Ms|Mrs|Dr|St|Inc|Co|Corp|Ltd|Jr|Sr|No|vs|approx|est|'
    r'Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec|e\.g|i\.e|etc)\.)$')
_SENTENCE_BREAK = re.compile(r'(?<=[.!?])\s+(?=[A-Z0-9"“(\'])')
_HEADING = re.compile(r'^([A-Z][^.:]{2,60}):\s*(.*)$')
_BULLET = re.compile(r'^\s*(?:[-*•]|\d+[.)])\s+')


def format_note_items(items):
    """Tagged writer notes ([{kind, note}]) as grouped plain text."""
    groups = {}
    for item in items or []:
        note = ' '.join((item.get('note') or '').split())
        if note:
            groups.setdefault(item.get('kind') or 'verify', []).append(note)
    blocks = []
    for kind, heading in NOTE_KINDS.items():
        if groups.get(kind):
            blocks.append(f"{heading}:\n" + '\n'.join(f"- {n}" for n in groups[kind]))
    return '\n\n'.join(blocks)


def append_note_block(notes, heading, items):
    """Add a headed list (e.g. copy-check leftovers) to notes text."""
    items = [i for i in items if i]
    if not items:
        return notes or ''
    block = f"{heading}:\n" + '\n'.join(f"- {i}" for i in items)
    return f"{notes}\n\n{block}" if notes else block


def split_sentences(text):
    parts = _SENTENCE_BREAK.split(text.strip())
    out = []
    for part in parts:
        if out and _NOT_AN_END.search(out[-1]):
            out[-1] = f"{out[-1]} {part}"
        else:
            out.append(part)
    return [p for p in out if p]


def group_notes(text):
    """[{heading or None, items: [str]}] for display. Never raises."""
    groups = []

    def group(heading):
        if not groups or groups[-1]['heading'] != heading or heading is None and groups[-1]['items']:
            groups.append({'heading': heading, 'items': []})
        return groups[-1]

    current = None
    for block in re.split(r'\n\s*\n', (text or '').strip()):
        lines = [l.rstrip() for l in block.split('\n') if l.strip()]
        if not lines:
            continue
        for line in lines:
            if _BULLET.match(line):
                (current or group(None))['items'].append(_BULLET.sub('', line).strip())
                continue
            m = _HEADING.match(line.strip())
            # Only a line that is nothing but "Heading:" starts a group; a
            # sentence like "Byline conflict: the page..." stays a sentence.
            # Older notes put copy-check leftovers inline after "Copy check:".
            if m and (not m.group(2) or m.group(1) == 'Copy check'):
                current = group(m.group(1).strip())
                if m.group(2):
                    current['items'].append(m.group(2).strip())
                continue
            # A plain paragraph (older notes): one bullet per sentence
            current = current if current is not None and current['heading'] else group(None)
            current['items'].extend(split_sentences(line))
        if not any(_BULLET.match(l) for l in lines):
            current = None
    return [g for g in groups if g['items']]
