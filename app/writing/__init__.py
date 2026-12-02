"""Native article-writing pipeline, replacing the n8n writing workflows.

Each stage is a plain function that calls Claude and writes to the existing
models (ContentVersion, VersionAudit, PatchedVersion), run from Celery tasks.
Stages move over from n8n one at a time; see `audit.py` for the first.
"""
