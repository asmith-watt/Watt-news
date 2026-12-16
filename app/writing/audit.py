"""Fact-check and patch a draft: the native "QA Patch Editor".

Replaces the n8n audit workflow, minus its grading step (the client no longer
writes each article in three LLMs, so there is nothing to choose between):

1. Audit the draft against its sources  -> VersionAudit
2. Patch the draft from its audit       -> PatchedVersion
3. Save the patched draft               -> a new final ContentVersion

Differences from the n8n version, on purpose:
- The auditor and patcher get the source text directly (see sources.py)
  instead of scraping URLs mid-conversation.
- Paragraphs are numbered for the auditor so issue locations line up.
- Deck, teaser and summary are audited and patched with the body. (n8n checked
  only the body, and copied the rest from whichever draft happened to be
  selected, so they could mismatch or contradict it.)
- Model names are recorded from the API response, not self-reported.

The Claude calls are pure functions; only `run_audit` touches the database.
"""
import json
import logging
from dataclasses import dataclass

from flask import current_app

from app.writing.llm import WritingError, call_json, make_client, obj_schema
from app.writing.progress import StepTracker
from app.writing.sources import format_sources, gather_sources

logger = logging.getLogger(__name__)

DEFAULT_MODEL = 'claude-opus-5-5'

RISK_LEVELS = ['low', 'low-medium', 'medium', 'medium-high', 'high']
EVIDENCE_STATUSES = ['found_in_sources', 'partial', 'not_found_in_sources',
                     'contradicted_by_sources', 'not_applicable']
ISSUE_FIELDS = ['body', 'deck', 'teaser', 'summary']
ISSUE_CATEGORIES = ['unsupported_claim', 'numeric_or_date_error', 'missing_attribution',
                    'overstated_claim', 'contradiction', 'vague_quantity', 'ai_style',
                    'house_style', 'puffery', 'format']
# Style issues; everything else is a factual issue. Risk rates facts only.
STYLE_CATEGORIES = {'ai_style', 'house_style', 'puffery', 'format'}
FIX_ACTIONS = ['replace_sentence', 'edit_phrase', 'delete_sentence',
               'add_attribution', 'soften_claim', 'trim', 'restructure']


class AuditError(WritingError):
    pass


# --------------------------------------------------------------------------
# Prompts
# --------------------------------------------------------------------------

_AUDIT_TEMPLATE = """You are a meticulous fact-checking editor at a trade publication.

You are given a draft news article (its deck, teaser, summary and body) and the \
source material it was written from. \
The sources are the complete reporting record: a claim is supported only if the \
source text supports it. If a source is marked truncated or unavailable, say so \
in the evidence notes rather than treating its missing text as proof a claim is \
unsupported.

Check the draft for:
1. Claims not supported by the sources (unsupported_claim). This includes \
the writer's own commentary: an assessment of why something matters, whom it \
affects or what readers should watch that no source makes, and remarks on what \
a source did not say, specify or disclose. The fix for those is \
delete_sentence.
2. Numeric or date errors (numeric_or_date_error).
3. Missing attribution where a reader would need to know who said or reported \
something (missing_attribution).
4. Claims stated more strongly than the sources allow (overstated_claim).
5. Contradictions, within the draft or with the sources (contradiction).
6. Vague volume or direction ("a significant increase") where the sources give \
a hard number, percentage or figure; the fix uses the number (vague_quantity).
7. Common AI writing tics: stock phrases, filler transitions, and heavy em-dash \
use (ai_style).

Hold the deck, teaser and summary to the same standard as the body. They are \
what most readers see first, so a claim there needs the same support, and they \
must not contradict the body or the sources. If the same error appears in the \
body and in the deck, report it once for each field.

Set field to where the problem is. Paragraphs in the body are numbered [P0], \
[P1], ... For body issues use those numbers for paragraph_index and count \
sentences from 0 within the paragraph; for deck, teaser and summary issues, \
count sentences from 0 within that field and set paragraph_index to 0. Quote \
the problem text exactly as it appears in that field.

Each issue needs a concrete recommended fix. replacement_text is the full \
replacement for the quoted text (empty for delete_sentence). Never introduce a \
fact, figure or quote that is not in the sources.{style_section}

overall_risk rates how risky it would be to publish the draft as written, \
judged on factual issues only; risk_summary explains that rating in one or \
two sentences. A clean draft gets \
an empty issues list and "low". Report only real problems; don't pad the list."""

# Facts only (no house style or template to check against)
AUDIT_SYSTEM = _AUDIT_TEMPLATE.replace('{style_section}', '')

PATCH_SYSTEM = """You are a patch editor at a trade publication. You get a draft \
article (deck, teaser, summary and body), a fact-check report listing issues \
with recommended fixes, and the source material. Each issue names the field it \
applies to.

Apply the fixes conservatively:
- Change as little as possible. Leave every passage the report does not flag \
word for word as it is.
- Do not add facts unless the sources support them.
- If a claim is unverified, soften it or remove it.
- Keep the original tone, structure and paragraph breaks unless a fix requires \
a change.
- You may adapt a recommended fix so it reads naturally in context, but it must \
still resolve the issue.
- If a fix to the body changes a fact that the deck, teaser or summary also \
states, bring that field into line even if the report missed it. Otherwise leave \
those fields exactly as they are.
- Style fixes never change text inside quotation marks; quotes are verbatim.
- For a "trim" fix, cut the least important material until the article fits; \
never pad a short article. For "restructure", change only what the issue \
describes (add or remove subheads, move a paragraph).

Return every field in full, including ones you did not change. Return the body \
as plain paragraphs separated by blank lines, without the [P0] paragraph \
markers."""

STYLE_SECTION = """

Then check style against the house style and the article format below. Report \
each real problem once, with these categories:
- house_style: a house style (AP) rule is broken.
- puffery: press-release language (excited, groundbreaking, world-class...) \
outside a quote.
- format: the article doesn't fit its format: length outside the range \
(fix with action "trim" naming what to cut; never pad a short article), \
subheads where the format has none or missing where it needs them (action \
"restructure"), the wrong attribution verb, or the format's rules for the \
dek, lede or ending.
Never flag text inside quotation marks for style: quotes are verbatim. \
The automatic style flags in the message come from regex checks and are often \
wrong about context; confirm each against the rules before reporting it, and \
report style problems they missed. Style issues don't change overall_risk."""


def build_audit_system(house_style=None, template=None):
    """The auditor's instructions, with style checks when the publication has
    a house style or the article a template (template data, or None)."""
    if not (house_style or template):
        return AUDIT_SYSTEM
    section = STYLE_SECTION
    if house_style:
        section += "\n\nHOUSE STYLE\n\n" + house_style.strip()
    if template:
        section += "\n\n" + format_rules(template)
    return _AUDIT_TEMPLATE.replace('{style_section}', section)


def format_rules(template):
    """The template's checkable rules (structure, length, subheads,
    attribution), without its long examples."""
    lines = [f"ARTICLE FORMAT: {template['name']}", "", (template.get('structure') or '').strip()]
    if template.get('length'):
        lines += ["", f"Length: {template['length']} in the body."]
    lines += ["Subheads: " + ("yes" if template.get('subheads') else "none"),
              f"Attribution verb: \"{template.get('attribution') or 'said'}\"."]
    return '\n'.join(lines)


# --------------------------------------------------------------------------
# Schemas (structured outputs)
# --------------------------------------------------------------------------

_obj = obj_schema


AUDIT_SCHEMA = _obj({
    'overall_risk': {'type': 'string', 'enum': RISK_LEVELS},
    'risk_summary': {'type': 'string'},
    'issues': {'type': 'array', 'items': _obj({
        'field': {'type': 'string', 'enum': ISSUE_FIELDS},
        'category': {'type': 'string', 'enum': ISSUE_CATEGORIES},
        'location': _obj({
            'paragraph_index': {'type': 'integer'},
            'sentence_index': {'type': 'integer'},
            'quote': {'type': 'string'},
        }),
        'problem': {'type': 'string'},
        'evidence': _obj({
            'status': {'type': 'string', 'enum': EVIDENCE_STATUSES},
            'source_url': {'type': 'string'},
            'notes': {'type': 'string'},
        }),
        'recommended_fix': _obj({
            'action': {'type': 'string', 'enum': FIX_ACTIONS},
            'replacement_text': {'type': 'string'},
        }),
    })},
})

PATCH_SCHEMA = _obj({
    'deck': {'type': 'string'},
    'teaser': {'type': 'string'},
    'summary': {'type': 'string'},
    'patched_draft': {'type': 'string'},
})


# --------------------------------------------------------------------------
# Claude calls (no database access)
# --------------------------------------------------------------------------

@dataclass
class Draft:
    version_id: int
    body: str
    deck: str = ''
    teaser: str = ''
    summary: str = ''


@dataclass
class AuditResult:
    version_id: int
    overall_risk: str
    risk_summary: str
    issues: list
    model: str


@dataclass
class PatchResult:
    version_id: int
    patched_draft: str
    model: str
    deck: str = ''
    teaser: str = ''
    summary: str = ''


def number_paragraphs(body):
    paragraphs = [p.strip() for p in (body or '').split('\n\n') if p.strip()]
    return '\n\n'.join(f'[P{i}] {p}' for i, p in enumerate(paragraphs))


def format_draft(draft):
    """Deck, teaser, summary and numbered body as one prompt block."""
    def section(name, text):
        return f"### {name}\n\n{(text or '').strip() or '(empty)'}"
    return '\n\n'.join([
        section('Deck', draft.deck),
        section('Teaser', draft.teaser),
        section('Summary', draft.summary),
        section('Body', number_paragraphs(draft.body)),
    ])


def _call_json(client, model, system, user, schema, effort):
    return call_json(client, model, system, user, schema, effort, error=AuditError)


def audit_draft(client, model, title, draft, sources_block, system=None, lint=None):
    """`system`: build_audit_system(...) when style is checked (default: facts
    only). `lint`: style_lint candidates to confirm or dismiss."""
    user = (
        f"## Article title\n\n{title}\n\n"
        f"## Draft (version {draft.version_id})\n\n{format_draft(draft)}\n\n"
        f"## Sources\n\n{sources_block}"
    )
    if lint is not None:
        from app.writing.style_lint import format_candidates
        user += f"\n\n## Automatic style flags (confirm or dismiss)\n\n{format_candidates(lint)}"
    data, used = _call_json(client, model, system or build_audit_system(), user, AUDIT_SCHEMA,
                            effort='high')
    return AuditResult(draft.version_id, data['overall_risk'], data['risk_summary'].strip(),
                       data['issues'], used)


def patch_draft(client, model, draft, audit, sources_block):
    if not audit.issues:
        # Nothing to fix; don't spend a call re-typing the article
        return PatchResult(draft.version_id, draft.body, audit.model,
                           draft.deck, draft.teaser, draft.summary)
    user = (
        f"## Draft\n\n{format_draft(draft)}\n\n"
        f"## Fact-check report\n\n{json.dumps(audit.issues, indent=2, ensure_ascii=False)}\n\n"
        f"## Sources\n\n{sources_block}"
    )
    data, used = _call_json(client, model, PATCH_SYSTEM, user, PATCH_SCHEMA, effort='medium')
    return PatchResult(draft.version_id, data['patched_draft'].strip(), used,
                       _keep_empty(draft.deck, data['deck']),
                       _keep_empty(draft.teaser, data['teaser']),
                       _keep_empty(draft.summary, data['summary']))


def _keep_empty(original, patched):
    """A field the draft left empty stays empty (the prompt shows it as '(empty)')."""
    if not (original or '').strip():
        return original or ''
    return (patched or '').strip()


# --------------------------------------------------------------------------
# Orchestration (database)
# --------------------------------------------------------------------------

def draft_to_audit(content):
    """The version an audit covers: the one the editor has selected, else the
    newest draft (not an earlier final), else the newest version with text."""
    versions = sorted((v for v in content.versions if (v.content or '').strip()),
                      key=lambda v: v.id)
    selected = next((v for v in versions if v.id == content.selected_version_id), None)
    if selected:
        return selected
    drafts = [v for v in versions if not v.is_final]
    return (drafts or versions or [None])[-1]


def run_audit(content, workflow_run, client=None, report=None, sources=None):
    """Audit and patch an article's draft; save the audit, the patch and a new
    final version. Returns the final ContentVersion; raises AuditError.

    On its own (the "Fact-check and fix" button) it reports its steps on
    workflow_run. Inside a writing job, pass `report(step, detail)` to report
    into the writer's tracker instead (steps 'fact_check' and 'patch'), and
    `sources` to reuse the sources the writer already gathered.
    """
    from app import db
    from app.models import ContentVersion, PatchedVersion, VersionAudit

    version = draft_to_audit(content)
    if version is None:
        raise AuditError('This article has no draft text to audit')

    if client is None:
        client = make_client()
    model = current_app.config.get('AUDIT_MODEL') or DEFAULT_MODEL

    tracker = None
    if report is None:
        tracker = StepTracker('audit', workflow_run)
        label = f"Version {version.id}" + (f" ({version.ai_model})" if version.ai_model else '')
        tracker.add(version.id, label, step='sources')
        tracker.set_summary('Fact-checking the draft')
        tracker.flush(force=True)

        def report(step, detail=None):
            tracker.step(version.id, {'fact_check': 'audit'}.get(step, step), detail)
            tracker.flush()

    if sources is None:
        sources = gather_sources(content)
    sources_block = format_sources(sources)
    report('fact_check', f"against {len(sources)} source{'s' if len(sources) != 1 else ''}")
    draft = Draft(version.id, version.content, version.deck or '',
                  version.teaser or '', version.summary or '')

    # Style: the publication's house style and the format the article was
    # written in. Articles from before templates are checked for facts and
    # house style only.
    from app.writing.article_templates import article_template
    from app.writing.style_lint import lint_draft
    from app.writing.writer import template_data
    house_style = (getattr(content.publication, 'style_guide', None) or '').strip() or None
    template = template_data(article_template(content))
    lint = lint_draft(draft, template) if (house_style or template) else None
    audit = audit_draft(client, model, content.title, draft, sources_block,
                        system=build_audit_system(house_style, template), lint=lint)
    db.session.add(VersionAudit(
        workflow_run_id=workflow_run.id,
        content_id=content.id,
        version_id=version.id,
        ai_provider='anthropic',
        ai_model=audit.model,
        overall_risk=audit.overall_risk,
        risk_summary=audit.risk_summary or None,
        original_draft=draft.body,
        issues=audit.issues,
    ))
    # Keep the audit even if the patch fails, so editors can still read it
    db.session.commit()

    n = len(audit.issues)
    report('patch', f"fixing {n} issue{'s' if n != 1 else ''}" if n else 'no issues found')
    patch = patch_draft(client, model, draft, audit, sources_block)
    db.session.add(PatchedVersion(
        workflow_run_id=workflow_run.id,
        content_id=content.id,
        version_id=version.id,
        ai_provider='anthropic',
        ai_model=patch.model,
        patched_draft=patch.patched_draft,
    ))

    final = ContentVersion(
        content_id=content.id,
        ai_provider=version.ai_provider,
        ai_model=version.ai_model,
        deck=patch.deck or None,
        teaser=patch.teaser or None,
        summary=patch.summary or None,
        content=patch.patched_draft,
        notes=version.notes,
        is_final=True,
    )
    db.session.add(final)
    db.session.flush()
    content.selected_version_id = final.id

    final.audit_result = audit   # for callers' messages; not a column
    if tracker is None:
        db.session.commit()
        return final
    tracker.step(version.id, 'saved', f'risk {audit.overall_risk}', content_id=content.id)
    tracker.set_summary(f'Audited version {version.id}: {n} issue(s), risk {audit.overall_risk}')
    tracker.flush(force=True)   # commits the final version too
    return final
