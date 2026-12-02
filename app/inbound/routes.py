"""Webhooks for inbound email.

Mailgun's route stores the message and POSTs a notification here; the email
itself is fetched later by the worker, so nothing large passes through the web
dyno. Auth is Mailgun's HMAC signature, not an API key.
"""
import hashlib
import hmac
import logging
import time

from flask import current_app, jsonify, request
from sqlalchemy.exc import IntegrityError

from app import db
from app.inbound import bp
from app.models import PressReleaseSubmission

logger = logging.getLogger(__name__)

# Mailgun signs (timestamp, token); refuse replays of old notifications
_MAX_SIGNATURE_AGE = 15 * 60


def verify_mailgun_signature(signing_key, timestamp, token, signature):
    if not (signing_key and timestamp and token and signature):
        return False
    try:
        if abs(time.time() - int(timestamp)) > _MAX_SIGNATURE_AGE:
            return False
    except ValueError:
        return False
    expected = hmac.new(signing_key.encode(), f'{timestamp}{token}'.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


@bp.route('/mailgun', methods=['POST'])
def mailgun_inbound():
    """Mailgun store(notify=...) notification for a forwarded press release."""
    form = request.form
    if not verify_mailgun_signature(
        current_app.config.get('MAILGUN_WEBHOOK_SIGNING_KEY'),
        form.get('timestamp'), form.get('token'), form.get('signature'),
    ):
        return jsonify({'error': 'Invalid signature'}), 403

    message_url = form.get('message-url')
    message_id = (form.get('Message-Id') or form.get('message-id') or '').strip()
    if not message_url or not message_id:
        # Not something we can process; 406 tells Mailgun not to retry
        return jsonify({'error': 'Missing message-url or Message-Id'}), 406

    submission = PressReleaseSubmission(
        message_id=message_id[:512],
        message_url=message_url[:1024],
        from_email=(form.get('sender') or '')[:256],
        subject=(form.get('subject') or form.get('Subject') or '')[:1024],
        status='received',
    )
    db.session.add(submission)
    try:
        db.session.commit()
    except IntegrityError:
        # Mailgun retry or the same email forwarded twice: already queued
        db.session.rollback()
        return jsonify({'success': True, 'duplicate': True})

    from app.tasks import process_press_release
    process_press_release.delay(submission.id, request.url_root)
    return jsonify({'success': True, 'id': submission.id})
