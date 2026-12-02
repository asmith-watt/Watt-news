"""Find passages of an article that reuse a source's wording.

The writer never sees the source (it works from the outline), but names,
figures and stock phrases can still carry through the outline's notes. This
check finds runs of N or more consecutive words that appear in a source,
ignoring text inside quotation marks (direct quotes are meant to match).
"""
import re

DEFAULT_RUN_WORDS = 10

_TOKEN = re.compile(r"[A-Za-z0-9]+(?:['’.,][A-Za-z0-9]+)*")
_QUOTED = re.compile(r'"[^"\n]*"|“[^”\n]*”')


def _norm(word):
    return word.lower().replace('’', "'")


def _tokens(text):
    return [(m.start(), m.end(), _norm(m.group())) for m in _TOKEN.finditer(text or '')]


def source_ngrams(source_texts, n=DEFAULT_RUN_WORDS):
    grams = set()
    for text in source_texts:
        words = [w for _, _, w in _tokens(text)]
        grams.update(tuple(words[i:i + n]) for i in range(len(words) - n + 1))
    return grams


def copied_passages(text, grams, n=DEFAULT_RUN_WORDS):
    """Passages of `text` (as written in it) that share an n-word run with a source."""
    if not text or not grams:
        return []
    tokens = _tokens(text)
    quoted = [m.span() for m in _QUOTED.finditer(text)]
    in_quote = [any(a <= s and e <= b for a, b in quoted) for s, e, _ in tokens]
    words = [w for _, _, w in tokens]

    hit = [False] * len(tokens)
    for i in range(len(tokens) - n + 1):
        if any(in_quote[i:i + n]):
            continue
        if tuple(words[i:i + n]) in grams:
            for j in range(i, i + n):
                hit[j] = True

    passages, start = [], None
    for i, h in enumerate(hit + [False]):
        if h and start is None:
            start = i
        elif not h and start is not None:
            passages.append(text[tokens[start][0]:tokens[i - 1][1]])
            start = None
    return passages


def check_fields(fields, source_texts, n=DEFAULT_RUN_WORDS):
    """{field: [passages]} for each field that reuses source wording."""
    grams = source_ngrams(source_texts, n)
    found = {name: copied_passages(value, grams, n) for name, value in fields.items()}
    return {name: p for name, p in found.items() if p}
