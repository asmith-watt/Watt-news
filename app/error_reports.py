"""Email the team when the app hits an unhandled error.

Covers web requests that end in a 500 and Celery tasks that fail. Recipients
come from ERROR_REPORT_EMAILS (comma separated); with none set, nothing is sent.

The same error (place + exception type + message) is emailed at most once per
THROTTLE_SECONDS per process, and no process sends more than HOURLY_CAP a
hour, so a crash loop can't flood the inbox. Reporting never raises.
"""
import logging
import re
import socket
import threading
import time
import traceback

logger = logging.getLogger(__name__)

THROTTLE_SECONDS = 15 * 60
HOURLY_CAP = 20

_app = None
_lock = threading.Lock()
_last_sent = {}      # signature -> monotonic time last emailed
_suppressed = {}     # signature -> repeats swallowed since then
_recent = []         # monotonic times of sends in the last hour


def _recipients(app):
    raw = app.config.get('ERROR_REPORT_EMAILS') or ''
    return [e for e in re.split(r'[,\s]+', raw) if e]


def _should_send(signature):
    """Throttle check. Returns (send?, repeats suppressed since the last email)."""
    now = time.monotonic()
    with _lock:
        _recent[:] = [t for t in _recent if now - t < 3600]
        last = _last_sent.get(signature)
        if (last is not None and now - last < THROTTLE_SECONDS) or len(_recent) >= HOURLY_CAP:
            _suppressed[signature] = _suppressed.get(signature, 0) + 1
            return False, 0
        _last_sent[signature] = now
        _recent.append(now)
        return True, _suppressed.pop(signature, 0)


def report_error(where, exc, details=None, app=None):
    """Email an error report. ``where`` names the request or task that failed."""
    try:
        app = app or _app
        if app is None:
            return
        recipients = _recipients(app)
        if not recipients:
            return
        message = str(exc)
        signature = (where, type(exc).__name__, message[:200])
        send, repeats = _should_send(signature)
        if not send:
            return

        tb = ''.join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        lines = [f'Where: {where}', f'Error: {type(exc).__name__}: {message[:2000]}',
                 f'Host: {socket.gethostname()}']
        for key, value in (details or {}).items():
            lines.append(f'{key}: {str(value)[:1000]}')
        if repeats:
            lines.append(f'(This error happened {repeats} more time(s) since the last email.)')
        text = '\n'.join(lines) + '\n\n' + tb[-20000:]

        subject = f'[WATT error] {type(exc).__name__} in {where}: {message[:80]}'
        subject = ' '.join(subject.split())  # no newlines in a header

        from app.notifications import send_email
        with app.app_context():
            for to in recipients:
                try:
                    send_email(to, subject, text)
                except Exception as e:
                    logger.warning(f'Could not send error report to {to}: {e}')
    except Exception as e:
        logger.warning(f'Error reporting failed: {e}')


def _on_request_exception(sender, exception, **extra):
    from flask import request
    from flask_login import current_user
    details = {'URL': f'{request.method} {request.url}'}
    try:
        if current_user.is_authenticated:
            details['User'] = current_user.username
    except Exception:
        pass
    report_error(f'{request.method} {request.path}', exception, details, app=sender)


def _on_task_failure(sender=None, task_id=None, exception=None, args=None, kwargs=None,
                     einfo=None, **extra):
    name = getattr(sender, 'name', None) or 'celery task'
    report_error(name, exception,
                 {'Task id': task_id, 'Args': args, 'Kwargs': kwargs})


def init_error_reports(app):
    """Hook reporting into Flask (500s) and Celery (task failures)."""
    global _app
    _app = app
    from flask import got_request_exception
    from celery.signals import task_failure
    got_request_exception.connect(_on_request_exception, app)
    task_failure.connect(_on_task_failure, weak=False, dispatch_uid='watt-error-reports')
