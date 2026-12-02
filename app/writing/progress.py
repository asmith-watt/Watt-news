"""Step-by-step progress for native writing runs, shown live in the UI.

Progress rides on WorkflowRun.message as "progress:<json>" (the same trick as
the audit's "content_id:N"), so it needs no schema change. GET
/api/workflow/<id>/status decodes it into a `progress` object and keeps
`message` a readable one-line summary. Older pages and n8n runs never see the
JSON.

Shape:
    {"kind": "writing" | "article" | "audit",
     "started": ISO time, "summary": "one line",
     "items": [{"id": ..., "label": "...", "step": "...", "detail": "...",
                "content_id": int | null}]}

Steps, in order, per kind (the UI draws them as a chain):
    writing: sources, outline, draft, copy_check, saved
    article: sources, outline, draft, copy_check, fact_check, patch, saved
             (an on-demand article with its first fact-check)
    audit:   sources, audit, patch, saved
plus queued (created, no worker yet: every step still to come) and the end
states failed and skipped. `detail` says more about the current
step, e.g. "rewriting 3 passages".

The tracker is thread-safe: writer threads report steps, and only the main
thread writes the run (see flush).
"""
import json
import threading
from datetime import datetime

PREFIX = 'progress:'


def encode(progress):
    return PREFIX + json.dumps(progress, ensure_ascii=False)


def decode(message):
    """(progress dict or None, readable message)."""
    if not message or not message.startswith(PREFIX):
        return None, message
    try:
        progress = json.loads(message[len(PREFIX):])
    except ValueError:
        return None, message
    return progress, progress.get('summary') or ''


class StepTracker:
    def __init__(self, kind, workflow_run):
        self.kind = kind
        self.run = workflow_run
        self.started = datetime.utcnow().isoformat() + 'Z'
        self.summary = ''
        self.items = {}          # id -> item dict, in insertion order
        self._lock = threading.Lock()
        self._version = 0
        self._flushed = -1

    def add(self, item_id, label, step='waiting', detail=None):
        with self._lock:
            self.items[item_id] = {'id': item_id, 'label': label, 'step': step,
                                   'detail': detail, 'content_id': None}
            self._version += 1

    def step(self, item_id, step, detail=None, content_id=None):
        """Move an item to `step`. Safe to call from any thread."""
        with self._lock:
            item = self.items[item_id]
            if step in ('failed', 'skipped') and item['step'] not in ('failed', 'skipped'):
                item['stopped_at'] = item['step']   # which step to mark in the UI
            item['step'] = step
            item['detail'] = detail
            if content_id is not None:
                item['content_id'] = content_id
            self._version += 1

    def reporter(self, item_id):
        """A callback bound to one item, for code that runs in a thread."""
        return lambda step, detail=None: self.step(item_id, step, detail)

    def set_summary(self, summary):
        with self._lock:
            self.summary = summary
            self._version += 1

    def snapshot(self):
        with self._lock:
            return {'kind': self.kind, 'started': self.started, 'summary': self.summary,
                    'items': [dict(i) for i in self.items.values()]}

    def flush(self, force=False):
        """Write to the run if anything changed. Main thread only (commits)."""
        from app import db

        with self._lock:
            version = self._version
        if not force and version == self._flushed:
            return
        self.run.message = encode(self.snapshot())
        db.session.commit()
        self._flushed = version
