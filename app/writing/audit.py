"""Fact-check, patch and pick the best draft: the native "QA Patch Editor".

Replaces the n8n audit workflow. Same three steps, same prompts at heart:

1. Audit each draft against its sources  -> VersionAudit
2. Patch each draft from its audit       -> PatchedVersion
3. Grade the patched drafts, pick one    -> a new final ContentVersion

Differences from the n8n version, on purpose:
- The auditor and patcher get the source text directly (see sources.py)
  instead of scraping URLs mid-conversation.
- Paragraphs are numbered for the auditor so issue locations line up.
- The grader returns the winning version's id, not a rewritten article, and the
  final version takes deck/teaser/summary from that same draft. (n8n copied them
  from whichever draft happened to be selected, so they could mismatch the body.)
- Model names are recorded from the API response, not self-reported.

The Claude calls are pure functions so drafts can be audited in parallel
threads; only `run_audit` touches the database.
"""
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from flask import current_app

from app.writing.sources import format_sources, gather_sources

logger = logging.getLogger(__name__)

DEFAULT_MODEL = 'claude-opus-5-5'

RISK_LEVELS = ['low', 'low-medium', 'medium', 'medium-high', 'high']
EVIDENCE_STATUSES = ['found_in_sources', 'partial', 'not_found_in_sources',
                     'contradicted_by_sources', 'not_applicable']
ISSUE_CATEGORIES = ['unsupported_claim', 'numeric_or_date_error', 'missing_attribution',
                    'overstated_claim', 'contradiction', 'vague_quantity', 'ai_style']
FIX_ACTIONS = ['replace_sentence', 'edit_phrase', 'delete_sentence',
               'add_attribution', 'soften_claim']


class AuditError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# Prompts
# --------------------------------------------------------------------------

AUDIT_SYSTEM = """You are a meticulous fact-checking editor at a trade publication.

You are given a draft news article and the source material it was written from. \
The sources are the complete reporting record: a claim is supported only if the \
source text supports it. If a source is marked truncated or unavailable, say so \
in the evidence notes rather than treating its missing text as proof a claim is \
unsupported.

Check the draft for:
1. Claims not supported by the sources (unsupported_claim).
2. Numeric or date errors (numeric_or_date_error).
3. Missing attribution where a reader would need to know who said or reported \
something (missing_attribution).
4. Claims stated more strongly than the sources allow (overstated_claim).
5. Contradictions, within the draft or with the sources (contradiction).
6. Vague volume or direction ("a significant increase") where the sources give \
a hard number, percentage or figure; the fix uses the number (vague_quantity).
7. Common AI writing tics: stock phrases, filler transitions, and heavy em-dash \
use (ai_style).

Paragraphs in the draft are numbered [P0], [P1], ... Use those numbers for \
paragraph_index, count sentences from 0 within the paragraph, and quote the \
problem text exactly as it appears in the draft.

Each issue needs a concrete recommended fix. replacement_text is the full \
replacement for the quoted text (empty for delete_sentence). Never introduce a \
fact, figure or quote that is not in the sources.

overall_risk rates how risky it would be to publish the draft as written; \
risk_summary explains that rating in one or two sentences. A clean draft gets \
an empty issues list and "low". Report only real problems; don't pad the list."""

PATCH_SYSTEM = """You are a patch editor at a trade publication. You get a draft \
article, a fact-check report listing issues with recommended fixes, and the \
source material.

Apply the fixes conservatively:
- Change as little as possible. Leave every passage the report does not flag \
word for word as it is.
- Do not add facts unless the sources support them.
- If a claim is unverified, soften it or remove it.
- Keep the original tone, structure and paragraph breaks unless a fix requires \
a change.
- You may adapt a recommended fix so it reads naturally in context, but it must \
still resolve the issue.

Return the full patched article body as plain paragraphs separated by blank \
lines, without the [P0] paragraph markers."""

GRADE_SYSTEM = """You are an editor choosing which version of an article to \
publish in a trade publication. Every version has already been fact-checked and \
patched, so judge them as writing:
- Clarity and readability
- A strong, compelling lead
- Logical flow and structure
- Professional tone for an industry-literate audience
- Information density: concrete facts and figures over generic statements

Pick exactly one version. In reason, say in one or two sentences why it beat \
the others."""


# --------------------------------------------------------------------------
# Schemas (structured outputs)
# --------------------------------------------------------------------------

def _obj(properties):
    return {'type': 'object', 'properties': properties,
            'required': list(properties), 'additionalProperties': False}


AUDIT_SCHEMA = _obj({
    'overall_risk': {'type': 'string', 'enum': RISK_LEVELS},
    'risk_summary': {'type': 'string'},
    'issues': {'type': 'array', 'items': _obj({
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

PATCH_SCHEMA = _obj({'patched_draft': {'type': 'string'}})


def _grade_schema(version_ids):
    return _obj({
        'winner_version_id': {'type': 'string', 'enum': [str(v) for v in version_ids]},
        'reason': {'type': 'string'},
    })


# --------------------------------------------------------------------------
# Claude calls (no database access; safe to run in threads)
# --------------------------------------------------------------------------

@dataclass
class Draft:
    version_id: int
    body: str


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


@dataclass
class DraftOutcome:
    draft: Draft
    audit: AuditResult = None
    patch: PatchResult = None
    error: str = None


def number_paragraphs(body):
    paragraphs = [p.strip() for p in (body or '').split('\n\n') if p.strip()]
    return '\n\n'.join(f'[P{i}] {p}' for i, p in enumerate(paragraphs))


def _call_json(client, model, system, user, schema, effort):
    """One structured-output request; returns (parsed_json, model_used)."""
    with client.beta.messages.stream(
        model=model,
        max_tokens=32000,
        system=system,
        messages=[{'role': 'user', 'content': user}],
        output_config={'effort': effort,
                       'format': {'type': 'json_schema', 'schema': schema}},
        # On a safety decline, re-run on Anthropic's recommended fallback model
        betas=['server-side-fallback-2026-07-01'],
        extra_body={'fallbacks': 'default'},
    ) as stream:
        response = stream.get_final_message()

    if response.stop_reason == 'refusal':
        raise AuditError('Claude declined this request')
    if response.stop_reason == 'max_tokens':
        raise AuditError('The response was too long and got cut off')
    text = next((b.text for b in response.content if b.type == 'text'), '')
    return json.loads(text), response.model


def audit_draft(client, model, title, draft, sources_block):
    user = (
        f"## Article title\n\n{title}\n\n"
        f"## Draft (version {draft.version_id})\n\n{number_paragraphs(draft.body)}\n\n"
        f"## Sources\n\n{sources_block}"
    )
    data, used = _call_json(client, model, AUDIT_SYSTEM, user, AUDIT_SCHEMA, effort='high')
    return AuditResult(draft.version_id, data['overall_risk'], data['risk_summary'].strip(),
                       data['issues'], used)


def patch_draft(client, model, draft, audit, sources_block):
    if not audit.issues:
        # Nothing to fix; don't spend a call re-typing the article
        return PatchResult(draft.version_id, draft.body, audit.model)
    user = (
        f"## Draft\n\n{number_paragraphs(draft.body)}\n\n"
        f"## Fact-check report\n\n{json.dumps(audit.issues, indent=2, ensure_ascii=False)}\n\n"
        f"## Sources\n\n{sources_block}"
    )
    data, used = _call_json(client, model, PATCH_SYSTEM, user, PATCH_SCHEMA, effort='medium')
    return PatchResult(draft.version_id, data['patched_draft'].strip(), used)


def grade_patches(client, model, title, patches):
    """Pick one of several patched drafts. Returns (version_id, reason, model)."""
    versions = '\n\n'.join(
        f'<version id="{p.version_id}">\n{p.patched_draft}\n</version>' for p in patches
    )
    user = f"## Article title\n\n{title}\n\n## Versions\n\n{versions}"
    data, used = _call_json(client, model, GRADE_SYSTEM, user,
                            _grade_schema([p.version_id for p in patches]), effort='medium')
    return int(data['winner_version_id']), data['reason'].strip(), used


def _audit_and_patch(client, model, title, draft, sources_block):
    outcome = DraftOutcome(draft=draft)
    try:
        outcome.audit = audit_draft(client, model, title, draft, sources_block)
        outcome.patch = patch_draft(client, model, draft, outcome.audit, sources_block)
    except Exception as e:
        logger.error(f"Audit of version {draft.version_id} failed: {e}", exc_info=True)
        outcome.error = str(e)
    return outcome


# --------------------------------------------------------------------------
# Orchestration (database)
# --------------------------------------------------------------------------

def drafts_to_audit(content):
    """The versions an audit covers: the drafts, not earlier final versions."""
    versions = [v for v in content.versions if (v.content or '').strip()]
    drafts = [v for v in versions if not v.is_final]
    return drafts or versions


def run_audit(content, workflow_run, client=None):
    """Audit, patch and grade an article's drafts; save everything.

    Returns the new final ContentVersion. Raises AuditError if no draft could
    be audited. Drafts that fail are skipped as long as one succeeds.
    """
    import anthropic
    from app import db
    from app.models import ContentVersion, PatchedVersion, VersionAudit

    versions = drafts_to_audit(content)
    if not versions:
        raise AuditError('This article has no draft text to audit')

    if client is None:
        api_key = current_app.config.get('ANTHROPIC_API_KEY')
        if not api_key:
            raise AuditError('ANTHROPIC_API_KEY is not configured')
        client = anthropic.Anthropic(api_key=api_key)
    model = current_app.config.get('AUDIT_MODEL') or DEFAULT_MODEL

    sources = gather_sources(content)
    sources_block = format_sources(sources)
    drafts = [Draft(v.id, v.content) for v in versions]

    with ThreadPoolExecutor(max_workers=len(drafts)) as pool:
        outcomes = list(pool.map(
            lambda d: _audit_and_patch(client, model, content.title, d, sources_block), drafts
        ))

    for o in outcomes:
        if o.audit:
            db.session.add(VersionAudit(
                workflow_run_id=workflow_run.id,
                content_id=content.id,
                version_id=o.draft.version_id,
                ai_provider='anthropic',
                ai_model=o.audit.model,
                overall_risk=o.audit.overall_risk,
                risk_summary=o.audit.risk_summary or None,
                original_draft=o.draft.body,
                issues=o.audit.issues,
            ))
        if o.patch:
            db.session.add(PatchedVersion(
                workflow_run_id=workflow_run.id,
                content_id=content.id,
                version_id=o.draft.version_id,
                ai_provider='anthropic',
                ai_model=o.patch.model,
                patched_draft=o.patch.patched_draft,
            ))
    db.session.commit()

    patched = [o.patch for o in outcomes if o.patch]
    failures = [o for o in outcomes if o.error]
    if not patched:
        raise AuditError('Every draft failed to audit: ' + '; '.join(o.error for o in failures))

    reason = None
    if len(patched) == 1:
        winner_id = patched[0].version_id
    else:
        winner_id, reason, _ = grade_patches(client, model, content.title, patched)

    winner = next(v for v in versions if v.id == winner_id)
    winning_patch = next(p for p in patched if p.version_id == winner_id)

    notes = winner.notes or ''
    if reason:
        notes = (notes + '\n\n' if notes else '') + f'Chosen over {len(patched) - 1} other draft(s): {reason}'

    final = ContentVersion(
        content_id=content.id,
        ai_provider=winner.ai_provider,
        ai_model=winner.ai_model,
        deck=winner.deck,
        teaser=winner.teaser,
        summary=winner.summary,
        content=winning_patch.patched_draft,
        notes=notes or None,
        is_final=True,
    )
    db.session.add(final)
    db.session.flush()
    content.selected_version_id = final.id

    message = f'Audited {len(patched)} draft(s); picked version {winner_id}'
    if failures:
        message += f'; {len(failures)} failed: ' + '; '.join(o.error for o in failures)
    workflow_run.message = message
    db.session.commit()
    return final
