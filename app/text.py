"""Small text helpers shared by the research pipeline and templates."""
import html
import re

_COMMENT = re.compile(r'<!--.*?-->', re.S)
_SCRIPT_STYLE = re.compile(r'<\s*(script|style)\b.*?<\s*/\s*\1\s*>', re.I | re.S)
_TAG = re.compile(r'</?[A-Za-z!][^>]*>')
_SPACE = re.compile(r'\s+')


def plain_text(value):
    """Turn an HTML fragment (an RSS description, a scraped teaser) into one
    line of plain text: tags dropped, entities decoded, whitespace collapsed.

    Runs a second pass when decoding entities reveals more markup, for feeds
    that escape their HTML (``&lt;p&gt;Text&lt;/p&gt;``).
    """
    if not value:
        return ''
    text = str(value)
    for _ in range(2):
        text = _COMMENT.sub(' ', text)
        text = _SCRIPT_STYLE.sub(' ', text)
        text = _TAG.sub(' ', text)
        decoded = html.unescape(text)
        if decoded == text:
            break
        text = decoded
    return _SPACE.sub(' ', text).strip()
