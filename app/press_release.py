"""Turn a forwarded press-release email into a drafted article.

Flow (run by the process_press_release Celery task):
  fetch the stored MIME from Mailgun -> check the sender -> pick the
  publication -> extract text from the body and attachments -> ask Claude
  which part is the release and what the editor asked for -> save the release
  as a StaticSource -> start the native writer on it (n8n's recipe workflow
  when WRITER_ENGINE=n8n) -> finish_submission() marks it drafted or failed
  and emails the editor the link.
"""
import email
import email.policy
import hashlib
import io
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import uuid
import zipfile
from datetime import datetime, timedelta
from email.utils import parseaddr
from html.parser import HTMLParser
from urllib.parse import urlparse
from xml.etree import ElementTree

import requests
from flask import current_app, url_for
from sqlalchemy import func

from app import db
from app.models import (AuthorProfile, PressReleaseImage, PressReleaseSubmission, StaticSource,
                        User, WorkflowRun)
from app.notifications import send_email
from app.writing.listings import LABELS, TYPES, a_label, clean_listing, instructions_for, listing_fields

logger = logging.getLogger(__name__)

_PDF_TEXT_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'research', 'pdf_text.py')

MAX_ATTACHMENT_CHARS = 60_000
MAX_BODY_CHARS = 30_000
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_IMAGES = 6  # photos kept per release
MIN_IMAGE_SIDE = 400  # px; smaller images are logos and signature icons
IMAGE_MAX_SIDE = 2000
THUMB_MAX_SIDE = 600


class PressReleaseError(Exception):
    """A failure worth telling the forwarding editor about, in plain words."""


# --- Fetching -------------------------------------------------------------

def fetch_stored_mime(message_url):
    """Raw MIME bytes of a message Mailgun stored for us."""
    host = urlparse(message_url).hostname or ''
    # The API key goes with this request, so only ever send it to Mailgun
    if not (host == 'mailgun.net' or host.endswith('.mailgun.net')):
        raise PressReleaseError(f'Refusing to fetch a message from {host}')
    api_key = current_app.config.get('MAILGUN_INBOUND_API_KEY') or current_app.config.get('MAILGUN_API_KEY')
    if not api_key:
        raise RuntimeError('MAILGUN_INBOUND_API_KEY is not configured')
    resp = requests.get(message_url, auth=('api', api_key),
                        headers={'Accept': 'message/rfc2822'}, timeout=60)
    resp.raise_for_status()
    mime = resp.json().get('body-mime')
    if not mime:
        raise RuntimeError('Mailgun returned no body-mime for the stored message')
    return mime.encode('utf-8', errors='surrogateescape') if isinstance(mime, str) else mime


# --- Parsing --------------------------------------------------------------

class _TextExtractor(HTMLParser):
    _BLOCK = {'p', 'div', 'br', 'li', 'tr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'table', 'blockquote'}

    def __init__(self):
        super().__init__()
        self.parts = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'head'):
            self._skip += 1
        elif tag in self._BLOCK:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'head') and self._skip:
            self._skip -= 1
        elif tag in self._BLOCK:
            self.parts.append('\n')

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html):
    parser = _TextExtractor()
    parser.feed(html)
    text = ''.join(parser.parts).replace('\xa0', ' ')
    text = re.sub(r'[ \t]+', ' ', text)
    return re.sub(r'\n\s*\n\s*\n+', '\n\n', text).strip()


def docx_to_text(data):
    """Paragraph text of a .docx, without pulling in python-docx."""
    ns = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        root = ElementTree.fromstring(zf.read('word/document.xml'))
    paragraphs = []
    for p in root.iter(f'{ns}p'):
        text = ''.join(
            (node.text or '') if node.tag == f'{ns}t' else '\t' if node.tag == f'{ns}tab' else '\n'
            for node in p.iter() if node.tag in (f'{ns}t', f'{ns}tab', f'{ns}br')
        )
        paragraphs.append(text)
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(paragraphs)).strip()


def pdf_to_text(data, max_chars=MAX_ATTACHMENT_CHARS):
    """Extract PDF text in a subprocess (pdfplumber leaks memory; see pdf_text.py)."""
    with tempfile.NamedTemporaryFile(suffix='.pdf') as tmp:
        tmp.write(data)
        tmp.flush()
        result = subprocess.run([sys.executable, '-I', _PDF_TEXT_SCRIPT, tmp.name, str(max_chars)],
                                capture_output=True, timeout=300)
    if result.returncode != 0:
        stderr = result.stderr.decode('utf-8', errors='replace').strip()
        raise ValueError(f'PDF extraction failed: {stderr[-300:]}')
    return result.stdout.decode('utf-8', errors='replace').strip()


def _part_text(part):
    try:
        content = part.get_content()
    except (LookupError, ValueError):
        content = (part.get_payload(decode=True) or b'').decode('utf-8', errors='replace')
    if isinstance(content, bytes):
        content = content.decode('utf-8', errors='replace')
    if part.get_content_type() == 'text/html':
        return html_to_text(content)
    return content.strip()


def _body_text(msg):
    body = msg.get_body(preferencelist=('plain', 'html'))
    return _part_text(body) if body is not None else ''


def _attachment_text(part, name, content_type):
    """(text, note). note explains anything we could not read."""
    data = part.get_payload(decode=True) or b''
    if len(data) > MAX_ATTACHMENT_BYTES:
        return '', 'too large'
    lower = name.lower()
    if content_type == 'application/pdf' or lower.endswith('.pdf'):
        return pdf_to_text(data), None
    if lower.endswith('.docx') or content_type == 'application/vnd.openxmlformats-officedocument.wordprocessingml.document':
        return docx_to_text(data), None
    if content_type in ('text/plain', 'text/html', 'text/markdown') or lower.endswith(('.txt', '.md', '.htm', '.html')):
        return _part_text(part), None
    if lower.endswith('.doc') or lower.endswith('.msg'):
        return '', 'format not supported yet'
    return '', None  # images, calendar files, etc.: not source text


def parse_email(raw):
    """Pull the pieces we need out of a raw MIME message.

    Returns dict(from_email, subject, headers, body, attachments, images) where
    attachments is a list of dict(name, content_type, text, note) and images a
    list of dict(name, data) with the raw bytes of every image part. An
    attached email (Outlook "forward as attachment") contributes its body as
    an attachment and its own attachments and images alongside.
    """
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    attachments, images = [], []
    _collect_attachments(msg, attachments, images)
    return {
        'from_email': parseaddr(str(msg.get('From', '')))[1].strip().lower(),
        'subject': str(msg.get('Subject', '') or ''),
        'headers': msg,
        'body': _body_text(msg)[:MAX_BODY_CHARS],
        'attachments': attachments,
        'images': images,
    }


def _leaf_parts(msg):
    """Non-container parts, not descending into attached emails."""
    for part in msg.iter_parts():
        if part.get_content_type() == 'message/rfc822':
            yield part
        elif part.is_multipart():
            yield from _leaf_parts(part)
        else:
            yield part


def _collect_attachments(msg, out, images, depth=0):
    if not msg.is_multipart():
        return out
    body = msg.get_body(preferencelist=('plain', 'html'))
    for part in _leaf_parts(msg):
        if part is body:
            continue
        content_type = part.get_content_type()
        if content_type == 'message/rfc822':
            inner = next(part.iter_parts(), None)
            if depth < 3 and inner is not None:
                out.append({
                    'name': f"Attached email: {inner.get('Subject', '(no subject)')}",
                    'content_type': content_type,
                    'text': _body_text(inner)[:MAX_ATTACHMENT_CHARS],
                    'note': None,
                })
                _collect_attachments(inner, out, images, depth + 1)
            continue
        name = part.get_filename() or ''
        if part.get_content_maintype() == 'image':
            # Photos and logos alike; save_images keeps only the big ones
            data = part.get_payload(decode=True) or b''
            if 0 < len(data) <= MAX_ATTACHMENT_BYTES:
                images.append({'name': name, 'data': data})
            continue
        # Unnamed text parts are alternative bodies
        if not name:
            continue
        try:
            text, note = _attachment_text(part, name, content_type)
        except Exception as e:  # one bad attachment shouldn't sink the email
            logger.warning(f'Press release: could not read attachment {name!r}: {e}')
            text, note = '', 'could not be read'
        out.append({'name': name, 'content_type': content_type,
                    'text': text[:MAX_ATTACHMENT_CHARS], 'note': note})
    return out


def dkim_passed(msg):
    """True when Mailgun's MX verified a DKIM signature aligned with the From domain.

    Mailgun prepends an Authentication-Results header, so only the topmost
    one is trusted (lower ones could come from the sender). Its dkim=pass
    must be for the From domain or a parent of it, otherwise a validly
    signed message from any domain could claim any From address.
    """
    results = msg.get_all('Authentication-Results') or []
    if not results:
        return False
    header = ' '.join(str(results[0]).split())
    authserv = header.split(';', 1)[0].strip().lower()
    if not authserv.endswith('.mailgun.org'):
        return False
    from_domain = parseaddr(str(msg.get('From', '')))[1].rpartition('@')[2].strip().lower()
    if not from_domain:
        return False
    for clause in header.split(';')[1:]:
        m = re.match(r'\s*dkim=pass\b.*?\bheader\.d=([^\s;]+)', clause, re.I)
        if m:
            d = m.group(1).strip().lower()
            if from_domain == d or from_domain.endswith('.' + d):
                return True
    return False


# --- Photos -------------------------------------------------------------------

def _to_jpeg(img, max_side):
    copy = img.copy()
    copy.thumbnail((max_side, max_side))
    out = io.BytesIO()
    copy.save(out, 'JPEG', quality=85, optimize=True, progressive=True)
    return out.getvalue()


def prepare_image(data):
    """(jpeg, thumbnail_jpeg, width, height) for a photo, or None for
    something too small to be one (logos, icons) or unreadable."""
    from PIL import Image, ImageOps
    try:
        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img)
        if min(img.size) < MIN_IMAGE_SIDE:
            return None
        if img.mode in ('RGBA', 'LA', 'P'):
            img = img.convert('RGBA')
            background = Image.new('RGB', img.size, 'white')
            background.paste(img, mask=img.getchannel('A'))
            img = background
        elif img.mode != 'RGB':
            img = img.convert('RGB')
        full = _to_jpeg(img, IMAGE_MAX_SIDE)
        width, height = Image.open(io.BytesIO(full)).size
        return full, _to_jpeg(img, THUMB_MAX_SIDE), width, height
    except Exception as e:  # corrupt files, decompression bombs, odd formats
        logger.info(f'Press release: skipping unreadable image: {e}')
        return None


def save_images(submission, images):
    """Store the release's photos, in the order they appear in the email."""
    seen = set()
    position = 0
    for item in images:
        if position >= MAX_IMAGES:
            break
        digest = hashlib.sha256(item['data']).digest()
        if digest in seen:
            continue
        seen.add(digest)
        prepared = prepare_image(item['data'])
        if prepared is None:
            continue
        full, thumb, width, height = prepared
        db.session.add(PressReleaseImage(
            submission_id=submission.id, position=position, filename=(item['name'] or None) and item['name'][:256],
            width=width, height=height, data=full, thumbnail=thumb))
        position += 1
    db.session.commit()
    return position


def _image_path(content_id, image_id, thumb=False):
    args = {'id': content_id, 'image_id': image_id}
    if thumb:
        args['size'] = 'thumb'
    from flask import has_request_context
    if has_request_context():
        return url_for('main.press_release_image', **args)
    with current_app.test_request_context():
        return url_for('main.press_release_image', **args)


def attach_images(submission, content):
    """Link the release's photos to its article; the first becomes the
    featured image unless the article already has one. A second draft of the
    same release (another type) shares them through press_release_id."""
    if content is None:
        return
    data = dict(content.extra_data or {})
    data['press_release_id'] = submission.id
    content.extra_data = data
    images = list(submission.images)
    if not images:
        db.session.commit()
        return
    for image in images:
        if image.content_id is None:
            image.content_id = content.id
    if not content.image_url:
        content.image_url = _image_path(content.id, images[0].id)
        content.image_thumbnail = _image_path(content.id, images[0].id, thumb=True)
    db.session.commit()


def content_images(content):
    """The press-release photos an article can use: its release's, or (for
    articles from before press_release_id was recorded) those linked to it."""
    sub_id = (content.extra_data or {}).get('press_release_id')
    if sub_id:
        return (PressReleaseImage.query.filter_by(submission_id=sub_id)
                .order_by(PressReleaseImage.position, PressReleaseImage.id).all())
    return sorted(content.press_release_images, key=lambda i: (i.position or 0, i.id))


def content_image(content, image_id):
    """One of content_images(content), by id, or None."""
    return next((i for i in content_images(content) if i.id == image_id), None)


# --- Sender and publication -------------------------------------------------

def find_sender(from_email):
    if not from_email:
        return None
    return User.query.filter(func.lower(User.email) == from_email.lower(), User.is_active.is_(True)).first()


def sender_publications(user):
    """The active publications an editor can forward releases for."""
    return sorted((p for p in user.publications if p.is_active), key=lambda p: p.name.strip().lower())


def _norm(name):
    return ' '.join((name or '').split()).lower()


def publication_from_subject(publications, subject):
    """The publication named in brackets in the subject, e.g.
    "Fwd: [Feed Strategy] New plant", if it is one of the sender's."""
    tags = {_norm(t) for t in re.findall(r'\[([^\[\]]{2,80})\]', subject or '')}
    matches = [p for p in publications if _norm(p.name) in tags]
    return matches[0] if len(matches) == 1 else None


_TYPE_TAGS = {'news': 'news', 'article': 'news', 'story': 'news',
              'product': 'product', 'products': 'product', 'new product': 'product',
              'event': 'event', 'events': 'event'}


def type_from_subject(subject):
    """'news', 'product' or 'event' when the subject has a tag like
    "[Product]", else None."""
    found = {_TYPE_TAGS[t] for t in (_norm(t) for t in re.findall(r'\[([^\[\]]{2,80})\]', subject or ''))
             if t in _TYPE_TAGS}
    return found.pop() if len(found) == 1 else None


def resolve_publication(user, subject=''):
    """The publication to draft for: the only one the sender has, or the one
    named in the subject. None when the sender has 0, or 2+ and no tag."""
    pubs = sender_publications(user)
    if len(pubs) == 1:
        return pubs[0]
    return publication_from_subject(pubs, subject)


# --- Claude ----------------------------------------------------------------

_OUTPUT_SCHEMA = {
    'type': 'object',
    'properties': {
        'is_press_release': {'type': 'boolean'},
        'source': {'type': 'string', 'enum': ['body', 'attachment']},
        'attachment_number': {'type': 'integer'},
        'press_release_text': {'type': 'string'},
        'headline': {'type': 'string'},
        'organization': {'type': 'string'},
        'editor_instructions': {'type': 'string'},
        'embargo_until': {'type': 'string'},
        'reason': {'type': 'string'},
        'entry_type': {'type': 'string', 'enum': list(TYPES)},
        'product_name': {'type': 'string'},
        'company': {'type': 'string'},
        'model_number': {'type': 'string'},
        'event_name': {'type': 'string'},
        'start_date': {'type': 'string'},
        'end_date': {'type': 'string'},
        'location': {'type': 'string'},
        'organizer': {'type': 'string'},
        'website': {'type': 'string'},
    },
    'required': ['is_press_release', 'source', 'attachment_number', 'press_release_text', 'headline',
                 'organization', 'editor_instructions', 'embargo_until', 'reason', 'entry_type',
                 'product_name', 'company', 'model_number', 'event_name', 'start_date', 'end_date',
                 'location', 'organizer', 'website'],
    'additionalProperties': False,
}

_SYSTEM_PROMPT = """You sort emails that editors at a news publication forward to an intake mailbox. \
Each one should contain a press release the editor wants written up: as a news article, or as a \
short product directory entry or event calendar entry.

Work out:
- whether the email contains a press release (or similar announcement) that could be written up. \
Set is_press_release false for anything else, and say why in reason.
- where the release is. If one of the numbered attachments holds the full release, set source to \
"attachment", attachment_number to its number, and leave press_release_text empty. Otherwise set \
source to "body", attachment_number to 0, and copy the release from the email body into \
press_release_text word for word, removing only forwarding headers ("From:/Sent:/To:/Subject:" \
blocks), email signatures, legal disclaimers, and unsubscribe footers. Do not rewrite or summarise it.
- editor_instructions: anything the forwarding editor wrote themselves, usually above the forwarded \
message, about how to cover it (angle, length, what to emphasise). Copy it as written; empty if none. \
A bare "FYI" or "see below" is not an instruction.
- headline: the release's own headline, or a short factual one if it has none.
- organization: who issued the release.
- embargo_until: the embargo date and time exactly as the release states it, or empty if there is none.
- entry_type: how the publication would run it. "product" when the release's main news is a \
product, machine, ingredient, software or service being introduced or updated (it would go in \
the product directory). "event" when it mainly announces an upcoming conference, trade show, \
seminar, webinar or similar (it would go in the event calendar). "news" for everything else: \
acquisitions, expansions, plant openings, people, results, research, recalls, and product or \
event news that is really a business story. An editor's instruction about this wins.
- For a product, fill product_name (as the company brands it), company (the maker, short name, \
e.g. "ABB" not "ABB Ltd."), model_number (only if the release gives one) and website (the \
product's web page if the release gives one, else the company's). Leave event fields empty.
- For an event, fill event_name (its official name), start_date and end_date (YYYY-MM-DD; the \
same date twice for a one-day event; empty if not given), location (venue and city, as written), \
organizer (short name) and website (the event's page). Leave product fields empty.
- For news, leave all of those empty. Never guess a value the release doesn't give."""


def analyze_email(parsed):
    import anthropic

    api_key = current_app.config.get('ANTHROPIC_API_KEY')
    if not api_key:
        raise RuntimeError('ANTHROPIC_API_KEY is not configured')

    parts = [f"Subject: {parsed['subject']}\n\n## Email body\n\n{parsed['body'] or '(empty)'}"]
    for i, att in enumerate(parsed['attachments'], start=1):
        if att['text']:
            parts.append(f"## Attachment {i}: {att['name']}\n\n{att['text']}")
        else:
            parts.append(f"## Attachment {i}: {att['name']}\n\n(no readable text{': ' + att['note'] if att['note'] else ''})")

    client = anthropic.Anthropic(api_key=api_key)
    response = client.beta.messages.create(
        model=current_app.config.get('PRESS_RELEASE_MODEL', 'claude-opus-5-5'),
        max_tokens=16000,
        system=_SYSTEM_PROMPT,
        messages=[{'role': 'user', 'content': '\n\n'.join(parts)}],
        output_config={'effort': 'low', 'format': {'type': 'json_schema', 'schema': _OUTPUT_SCHEMA}},
        # On a safety decline, re-run on Anthropic's recommended fallback model
        betas=['server-side-fallback-2026-07-01'],
        extra_body={'fallbacks': 'default'},
    )
    if response.stop_reason == 'refusal':
        raise PressReleaseError('The email could not be processed automatically.')
    if response.stop_reason == 'max_tokens':
        raise PressReleaseError('The press release was too long to process from the email body; '
                                'try forwarding it as a PDF or Word attachment.')
    text = next((b.text for b in response.content if b.type == 'text'), '')
    return json.loads(text)


def choose_release_text(parsed, analysis):
    if analysis['source'] == 'attachment':
        n = analysis.get('attachment_number') or 0
        if 1 <= n <= len(parsed['attachments']) and parsed['attachments'][n - 1]['text']:
            return parsed['attachments'][n - 1]['text'], n
    text = (analysis.get('press_release_text') or '').strip()
    return text, None


# --- Generation -------------------------------------------------------------

def _default_author(publication_id):
    return (AuthorProfile.query
            .filter_by(publication_id=publication_id, is_default=True, is_active=True)
            .first())


def _save_release_source(submission):
    if submission.static_source is not None and submission.static_source.publication_id == submission.publication_id:
        return submission.static_source   # a redo (another type) reuses it
    headline = submission.headline or submission.subject or 'Press release'
    source = StaticSource(
        publication_id=submission.publication_id,
        name=f'Press release: {headline}'[:256],
        content=f'# {headline}\n\n{submission.extracted_text}',
        created_by_id=submission.user_id,
    )
    db.session.add(source)
    db.session.flush()
    submission.static_source_id = source.id
    return source


def trigger_draft(submission, base_url):
    """Save the release as a StaticSource and start the writer on it.

    Native: one article job (outline, draft, copy check, first fact-check),
    which calls finish_submission() when it ends. n8n: the recipe workflow,
    whose completion callback does the same.
    """
    if current_app.config.get('WRITER_ENGINE') == 'native':
        from app.tasks import start_article_job
        source = _save_release_source(submission)
        author = _default_author(submission.publication_id)
        kind = submission.entry_type if submission.entry_type in ('product', 'event') else None
        instructions = '\n\n'.join(filter(None, [
            submission.editor_instructions,
            instructions_for(kind, listing_fields(kind, submission.listing or {})),
        ])) or None
        run = start_article_job(
            submission.publication, 'press_release', triggered_by_id=submission.user_id,
            static_source_ids=[source.id],
            author_profile_id=author.id if author else None,
            instructions=instructions,
            finish_base_url=base_url,
            listing=kind,
        )
        submission.workflow_run_id = run.id
        submission.status = 'generating'
        db.session.commit()
        return

    workflow_url = current_app.config.get('N8N_RECIPE_WORKFLOW_URL')
    if not workflow_url:
        raise RuntimeError('N8N_RECIPE_WORKFLOW_URL is not configured')

    source = _save_release_source(submission)
    workflow_id = str(uuid.uuid4())
    run = WorkflowRun(id=workflow_id, publication_id=submission.publication_id,
                      triggered_by_id=submission.user_id, workflow_type='press_release', status='pending')
    db.session.add(run)
    db.session.flush()
    submission.workflow_run_id = workflow_id
    db.session.commit()

    with current_app.test_request_context(base_url=base_url):
        source_url = url_for('main.serve_static_source', token=source.token, _external=True)

    payload = {
        'publication_id': submission.publication_id,
        'workflow_id': workflow_id,
        'recipe_name': source.name,
        'candidates': [{'id': source.id, 'title': source.name, 'url': source_url}],
    }
    author = _default_author(submission.publication_id)
    if author and author.style_guide:
        payload['author_name'] = author.name
        payload['author_style_guide'] = author.style_guide
    if submission.editor_instructions:
        payload['override_instructions'] = submission.editor_instructions

    try:
        requests.post(workflow_url, json=payload, headers={'Content-Type': 'application/json'}, timeout=5)
    except requests.exceptions.Timeout:
        pass  # fire-and-forget: n8n has it, the response just didn't come back in time
    except requests.exceptions.RequestException as e:
        run.status = 'failed'
        run.message = str(e)
        db.session.commit()
        raise RuntimeError(f'Could not reach the content workflow: {e}')

    run.status = 'running'
    submission.status = 'generating'
    db.session.commit()


# --- Orchestration ------------------------------------------------------------

def _recent_count(submission):
    since = datetime.utcnow() - timedelta(hours=1)
    return PressReleaseSubmission.query.filter(
        PressReleaseSubmission.user_id == submission.user_id,
        PressReleaseSubmission.id != submission.id,
        PressReleaseSubmission.received_at >= since,
        PressReleaseSubmission.status.in_(('generating', 'drafted', 'processing', 'awaiting_publication')),
    ).count()


def process_submission(submission, base_url):
    """Run one submission from fetched email to triggered workflow.

    Sets submission.status and replies to the editor; raises only for
    unexpected errors (which the task records as failed).
    """
    submission.status = 'processing'
    db.session.commit()

    parsed = parse_email(fetch_stored_mime(submission.message_url))
    submission.from_email = parsed['from_email'] or submission.from_email
    submission.subject = parsed['subject'][:1024] or submission.subject

    user = find_sender(submission.from_email)
    if user is None:
        # No reply: we don't send mail back to arbitrary addresses
        return _finish(submission, 'rejected', f'{submission.from_email} is not a WATT user')
    submission.user_id = user.id
    if current_app.config.get('PRESS_RELEASE_REQUIRE_DKIM', True) and not dkim_passed(parsed['headers']):
        # The From header may be forged, so don't reply to it either
        return _finish(submission, 'rejected', 'DKIM check did not pass')
    if _recent_count(submission) >= current_app.config.get('PRESS_RELEASE_MAX_PER_HOUR', 20):
        _finish(submission, 'rejected', 'Hourly limit reached')
        return notify_editor(submission, 'limit')

    if not sender_publications(user):
        _finish(submission, 'needs_routing', 'Sender has no active publication')
        return notify_editor(submission, 'needs_routing')
    # None when the sender has several and the subject doesn't name one:
    # the release is read and saved below, then the editor picks.
    publication = resolve_publication(user, submission.subject)
    if publication is not None:
        submission.publication_id = publication.id

    submission.attachments = [
        {'name': a['name'], 'content_type': a['content_type'], 'chars': len(a['text']), 'note': a['note']}
        for a in parsed['attachments']
    ]
    if not parsed['body'] and not any(a['text'] for a in parsed['attachments']):
        _finish(submission, 'failed', 'No readable text in the email or its attachments')
        return notify_editor(submission, 'failed')

    analysis = analyze_email(parsed)
    submission.headline = (analysis.get('headline') or '')[:512] or None
    submission.organization = (analysis.get('organization') or '')[:256] or None
    submission.editor_instructions = (analysis.get('editor_instructions') or '').strip() or None
    submission.embargo_until = (analysis.get('embargo_until') or '').strip()[:128] or None
    submission.suggested_type = analysis.get('entry_type') if analysis.get('entry_type') in TYPES else 'news'
    submission.entry_type = type_from_subject(submission.subject) or submission.suggested_type
    submission.listing = clean_listing(analysis)
    if not analysis.get('is_press_release'):
        _finish(submission, 'failed', f"Not a press release: {analysis.get('reason') or ''}".strip())
        return notify_editor(submission, 'not_press_release')

    text, used = choose_release_text(parsed, analysis)
    if not text:
        _finish(submission, 'failed', 'Could not find the release text')
        return notify_editor(submission, 'failed')
    submission.extracted_text = text
    if used:
        submission.attachments[used - 1] = {**submission.attachments[used - 1], 'used': True}
    db.session.commit()

    if not submission.images:  # a retried task may have saved them already
        try:
            save_images(submission, parsed['images'])
        except Exception as e:  # photos are a bonus; still write the draft
            db.session.rollback()
            logger.error(f'Press release {submission.id}: saving photos failed: {e}', exc_info=True)

    if publication is None:
        _finish(submission, 'awaiting_publication')
        return notify_editor(submission, 'choose_publication', base_url=base_url)

    trigger_draft(submission, base_url)
    notify_editor(submission, 'generating', base_url=base_url)


def choose_publication(submission, publication, base_url, entry_type=None):
    """The editor picked a publication (and maybe the type) for a parked
    release: start the draft.

    Returns False when another request already claimed the submission (a
    double click, or two links opened). Raises if the draft can't start,
    after marking the submission failed.
    """
    claimed = (PressReleaseSubmission.query
               .filter_by(id=submission.id, status='awaiting_publication')
               .update({'status': 'processing', 'publication_id': publication.id,
                        'entry_type': entry_type if entry_type in TYPES else submission.entry_type},
                       synchronize_session=False))
    db.session.commit()
    if not claimed:
        return False
    db.session.refresh(submission)
    try:
        trigger_draft(submission, base_url)
    except Exception as e:
        db.session.rollback()
        _finish(submission, 'failed', f'Could not start the draft: {e}')
        raise
    return True


REDRAFT_STATUSES = ('generating', 'drafted', 'failed')


def redraft(submission, entry_type, base_url):
    """Write the release again as another type (news story, product or
    event listing) for the same publication. The earlier draft stays.

    Returns False when it can't be redone now (another request claimed it,
    or it never got as far as a publication and release text).
    """
    if entry_type not in TYPES or not submission.publication_id or not submission.extracted_text:
        return False
    claimed = (PressReleaseSubmission.query
               .filter(PressReleaseSubmission.id == submission.id,
                       PressReleaseSubmission.status.in_(REDRAFT_STATUSES))
               .update({'status': 'processing', 'entry_type': entry_type, 'error': None},
                       synchronize_session=False))
    db.session.commit()
    if not claimed:
        return False
    db.session.refresh(submission)
    try:
        trigger_draft(submission, base_url)
    except Exception as e:
        db.session.rollback()
        _finish(submission, 'failed', f'Could not start the draft: {e}')
        raise
    return True


def _finish(submission, status, error=None):
    submission.status = status
    submission.error = error
    db.session.commit()


# --- Replies -------------------------------------------------------------------

def notify_editor(submission, kind, content_url=None, base_url=None):
    """Reply to the editor who forwarded the release. Never raises."""
    if not submission.from_email:
        return
    subject_ref = submission.headline or submission.subject or 'your press release'
    pub = submission.publication.name if submission.publication else None
    entry = submission.entry_type if submission.entry_type in TYPES else 'news'
    label = LABELS[entry]
    if kind == 'generating':
        subject = f'[WATT] Drafting: {subject_ref}'
        what = 'A draft of' if entry == 'news' else f'{a_label(entry).capitalize()} from'
        text = (f'Got it. {what} "{subject_ref}" is being written for {pub}. '
                'You\'ll get another email when it is ready.')
        text += '\n\n' + _type_line(submission, base_url)
        if submission.editor_instructions:
            text += f'\n\nYour notes, passed to the writer:\n{submission.editor_instructions}'
        if submission.embargo_until:
            text += f'\n\nNote: the release is embargoed until {submission.embargo_until}. Hold the draft until then.'
    elif kind == 'drafted':
        subject = f'[WATT] Draft ready: {subject_ref}'
        what = 'draft of' if entry == 'news' else f'{label} from'
        text = f'The {what} "{subject_ref}" for {pub} is ready to review'
        text += f':\n\n{content_url}' if content_url else ' in WATT.'
        if submission.embargo_until:
            text += f'\n\nReminder: embargoed until {submission.embargo_until}.'
    elif kind == 'choose_publication':
        subject = f'[WATT] Which publication? {subject_ref}'
        pubs = sender_publications(submission.user) if submission.user else []
        links = '\n'.join(
            f'{p.name.strip()}: {_external_url("main.press_release_choice", base_url, id=submission.id, publication_id=p.id)}'
            for p in pubs)
        text = (f'Which publication is "{subject_ref}" for? You work on more than one, so open the link for the '
                f'right one and confirm, and the draft will start:\n\n{links}\n\n'
                f'It looks like {_type_phrase(entry)}, so it will be written as {a_label(entry)}. '
                'You can change that on the same page.\n\n'
                'Tip: to skip this step, put the publication name in square brackets in the subject when you '
                'forward, for example [' + (pubs[0].name.strip() if pubs else 'Feed & Grain') + ']. '
                'Add [Product], [Event] or [News] to say what to write.')
    elif kind == 'needs_routing':
        subject = f'[WATT] Not drafted: {subject_ref}'
        text = ("This press release wasn't drafted because your WATT account isn't linked to a publication. "
                "Ask an admin to add you to one, then forward it again.")
    elif kind == 'not_press_release':
        subject = f'[WATT] Not drafted: {subject_ref}'
        text = ("This email doesn't look like a press release, so no draft was written."
                + (f'\n\nReason: {submission.error}' if submission.error else ''))
    elif kind == 'limit':
        subject = f'[WATT] Not drafted: {subject_ref}'
        text = "You've forwarded a lot of press releases in the last hour. Please wait a while and forward this one again."
    elif kind == 'error':
        # Internal failure: the details are on the submission, not for the email
        subject = f'[WATT] Could not draft: {subject_ref}'
        text = 'Something went wrong drafting this press release. The WATT team has the details.'
    else:  # failed
        subject = f'[WATT] Could not draft: {subject_ref}'
        text = 'Something went wrong drafting this press release.' + (
            f'\n\n{submission.error}' if submission.error else '')
    try:
        send_email(submission.from_email, subject, text)
    except Exception as e:
        logger.error(f'Press release {submission.id}: reply email failed: {e}')


def _type_phrase(entry):
    return {'product': 'a product announcement', 'event': 'an event announcement'}.get(entry, 'news')


def _type_line(submission, base_url=None):
    """The 'written as X; change it here' line for the Drafting email."""
    entry = submission.entry_type if submission.entry_type in TYPES else 'news'
    others = ' or '.join(a_label(t) for t in TYPES if t != entry)
    url = _external_url('main.press_release_choice', base_url, id=submission.id)
    line = f'It is being written as {a_label(entry)}.'
    if url:
        line += f' If it should be {others} instead, choose here: {url}'
    line += '\n(Add [Product], [Event] or [News] to the subject when you forward to set this yourself.)'
    return line


def record_listing(submission, content):
    """Put the listing details from the release on the article for the
    editor to copy into the CMS (content.extra_data['listing'])."""
    if content is None or submission.entry_type not in ('product', 'event'):
        return
    data = dict(content.extra_data or {})
    data['listing'] = {'type': submission.entry_type,
                       'fields': listing_fields(submission.entry_type, submission.listing or {}),
                       'submission_id': submission.id}
    content.extra_data = data   # reassign so SQLAlchemy sees the change
    db.session.commit()


def finish_submission(workflow, content=None, base_url=None):
    """A press-release writing run ended: mark the submission drafted or
    failed and email the editor. Called by the native article job (with the
    article it saved) and by n8n's completion callback. Never raises."""
    submission = PressReleaseSubmission.query.filter_by(workflow_run_id=workflow.id).first()
    if submission is None or submission.status != 'generating':
        return
    try:
        if workflow.status == 'failed':
            submission.status = 'failed'
            submission.error = workflow.message or 'The writer failed'
            db.session.commit()
            notify_editor(submission, 'error')
            return
        submission.status = 'drafted'
        db.session.commit()
        content = content or find_drafted_content(submission)
        try:
            record_listing(submission, content)
        except Exception as e:
            db.session.rollback()
            logger.error(f'Press release {submission.id}: saving listing details failed: {e}', exc_info=True)
        try:
            attach_images(submission, content)
        except Exception as e:
            db.session.rollback()
            logger.error(f'Press release {submission.id}: attaching photos failed: {e}', exc_info=True)
        notify_editor(submission, 'drafted', content_url=_content_url(submission, content, base_url))
    except Exception as e:
        db.session.rollback()
        logger.error(f'Press release {submission.id}: finishing failed: {e}', exc_info=True)


def _content_url(submission, content, base_url=None):
    """Link for the editor's email; built outside a request in the worker."""
    endpoint, args = (('main.view_content', {'id': content.id}) if content
                      else ('main.dashboard', {'publication_id': submission.publication_id}))
    return _external_url(endpoint, base_url, **args)


def _external_url(endpoint, base_url=None, **args):
    from flask import has_request_context
    if has_request_context() or not base_url:
        try:
            return url_for(endpoint, _external=True, **args)
        except RuntimeError:   # no request and no SERVER_NAME
            return None
    with current_app.test_request_context(base_url=base_url):
        return url_for(endpoint, _external=True, **args)


def find_drafted_content(submission):
    """The NewsContent written from this submission's static source, if we can tell."""
    from app.models import NewsContent
    if not submission.static_source:
        return None
    token = submission.static_source.token
    return (NewsContent.query
            .filter(NewsContent.publication_id == submission.publication_id,
                    NewsContent.source_url.contains(token))
            .order_by(NewsContent.created_at.desc())
            .first())
