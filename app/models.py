import secrets
from datetime import datetime
from enum import Enum
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy.orm import validates
from app import db, login_manager


def _clip(model, key, value):
    """Trim a string to its column's length so an over-long scraped value can't fail the insert."""
    length = getattr(model.__table__.c[key].type, 'length', None)
    if isinstance(value, str) and length and len(value) > length:
        return value[:length - 1].rstrip() + '…'
    return value


class SourceType(Enum):
    NEWS_SITE = "News Site"
    RSS_FEED = "RSS Feed"
    KEYWORD_SEARCH = "Keyword Search"
    DATA = "Data"
    YOUTUBE_KEYWORDS = "YouTube Keywords"
    HOUSE_CONTENT = "House Content"
    COMPETITOR = "Competitor"

    @classmethod
    def choices(cls):
        return [(choice.value, choice.value) for choice in cls]

    @classmethod
    def values(cls):
        return [choice.value for choice in cls]


class CandidateStatus(Enum):
    NEW = "new"
    SELECTED = "selected"
    REJECTED = "rejected"
    PROCESSED = "processed"

    @classmethod
    def choices(cls):
        return [(choice.value, choice.value) for choice in cls]

    @classmethod
    def values(cls):
        return [choice.value for choice in cls]


user_roles = db.Table('user_roles',
    db.Column('user_id', db.Integer, db.ForeignKey('user.id'), primary_key=True),
    db.Column('role_id', db.Integer, db.ForeignKey('role.id'), primary_key=True)
)


user_publications = db.Table('user_publications',
    db.Column('user_id', db.Integer, db.ForeignKey('user.id'), primary_key=True),
    db.Column('publication_id', db.Integer, db.ForeignKey('publication.id'), primary_key=True)
)


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), unique=True, nullable=False, index=True)
    email = db.Column(db.String(120), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(256))
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    roles = db.relationship('Role', secondary=user_roles, backref=db.backref('users', lazy='dynamic'))
    publications = db.relationship('Publication', secondary=user_publications, backref=db.backref('users', lazy='dynamic'))

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @staticmethod
    def _reset_serializer():
        from itsdangerous import URLSafeTimedSerializer
        from flask import current_app
        return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt='password-reset')

    def _reset_fingerprint(self):
        # the tail of the current hash: setting a new password re-salts it, so a
        # used link stops working without anything stored in the database
        return (self.password_hash or '')[-16:]

    def get_reset_password_token(self):
        return self._reset_serializer().dumps([self.id, self._reset_fingerprint()])

    @staticmethod
    def verify_reset_password_token(token, max_age=3600):
        """The user a reset token was issued to, or None if it is no good."""
        from itsdangerous import BadSignature, SignatureExpired
        try:
            user_id, fingerprint = User._reset_serializer().loads(token, max_age=max_age)
        except (BadSignature, SignatureExpired, ValueError, TypeError):
            return None
        user = db.session.get(User, user_id)
        if user is None or not user.is_active or user._reset_fingerprint() != fingerprint:
            return None
        return user

    def has_role(self, role_name):
        return any(role.name == role_name for role in self.roles)

    def has_publication_access(self, publication_id):
        return any(pub.id == publication_id for pub in self.publications)

    def get_publication_ids(self):
        return [pub.id for pub in self.publications]

    def __repr__(self):
        return f'<User {self.username}>'


class Role(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), unique=True, nullable=False)
    description = db.Column(db.String(256))

    def __repr__(self):
        return f'<Role {self.name}>'


class Publication(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(128), unique=True, nullable=False)
    publication_domain = db.Column(db.String(128), unique=True, nullable=False, index=True)
    industry_description = db.Column(db.Text)
    reader_personas = db.Column(db.Text)
    reader_pain_points = db.Column(db.Text)
    # House style for generated articles (e.g. the publication's AP rules);
    # the writer follows it and the audit checks articles against it
    style_guide = db.Column(db.Text)
    access_api_key = db.Column(db.String(256))
    cms_url = db.Column(db.String(256))
    cms_api_key = db.Column(db.String(256))
    ghost_url = db.Column(db.String(256))
    ghost_admin_api_key = db.Column(db.String(256))
    ghost_newsletter_slug = db.Column(db.String(128))
    sponsy_api_key = db.Column(db.String(256))
    sponsy_publication_id = db.Column(db.String(128))
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # Scheduling fields for automated content generation
    schedule_enabled = db.Column(db.Boolean, default=False)
    schedule_frequency = db.Column(db.String(32))  # 'daily' or 'weekly'
    schedule_time = db.Column(db.String(5))  # 'HH:MM' format (UTC)
    schedule_day_of_week = db.Column(db.Integer)  # 0-6 for weekly (Monday=0)
    last_scheduled_run = db.Column(db.DateTime)
    next_scheduled_run = db.Column(db.DateTime, index=True)

    # Candidate content generation schedule
    candidate_schedule_enabled = db.Column(db.Boolean, default=False)
    candidate_schedule_frequency = db.Column(db.String(32))  # 'daily' or 'weekly'
    candidate_schedule_time = db.Column(db.String(5))  # 'HH:MM' format (UTC)
    candidate_schedule_day_of_week = db.Column(db.Integer)  # 0-6 for weekly (Monday=0)
    last_candidate_schedule_run = db.Column(db.DateTime)
    next_candidate_schedule_run = db.Column(db.DateTime, index=True)

    # Research fields
    last_research_run = db.Column(db.DateTime, nullable=True)
    require_candidate_review = db.Column(db.Boolean, default=False)

    # Notification settings
    notification_emails = db.Column(db.Text)  # Comma-separated email addresses

    news_sources = db.relationship('NewsSource', backref='publication', lazy='dynamic', cascade='all, delete-orphan')
    news_content = db.relationship('NewsContent', backref='publication', lazy='dynamic', cascade='all, delete-orphan')
    candidate_articles = db.relationship('CandidateArticle', backref='publication', lazy='dynamic', cascade='all, delete-orphan')
    newsletter_templates = db.relationship('NewsletterTemplate', backref='publication', lazy='dynamic', cascade='all, delete-orphan')
    newsletters = db.relationship('Newsletter', backref='publication', lazy='dynamic', cascade='all, delete-orphan')

    def __repr__(self):
        return f'<Publication {self.name}>'


class NewsSource(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    publication_id = db.Column(db.Integer, db.ForeignKey('publication.id'), nullable=False)
    name = db.Column(db.String(128), nullable=False)
    source_type = db.Column(db.String(64))
    url = db.Column(db.String(512))
    keywords = db.Column(db.Text)
    config = db.Column(db.JSON)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def __repr__(self):
        return f'<NewsSource {self.name}>'


class ResearchLog(db.Model):
    """Structured error/event log for the research pipeline."""
    id = db.Column(db.Integer, primary_key=True)
    publication_id = db.Column(db.Integer, db.ForeignKey('publication.id'), nullable=False, index=True)
    news_source_id = db.Column(db.Integer, db.ForeignKey('news_source.id'), nullable=True, index=True)
    phase = db.Column(db.String(32), nullable=False, index=True)  # discovery, dedup, triage, scoring, enrichment, save
    level = db.Column(db.String(16), nullable=False, default='error', index=True)  # error, warning, info
    message = db.Column(db.Text, nullable=False)
    url = db.Column(db.String(1024), nullable=True)
    details = db.Column(db.JSON, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    publication = db.relationship('Publication', backref='research_logs')
    news_source = db.relationship('NewsSource', backref='research_logs')

    @validates('url')
    def _clip_url(self, key, value):
        return _clip(ResearchLog, key, value)

    def __repr__(self):
        return f'<ResearchLog {self.level} {self.phase}: {self.message[:50]}>'


class ResearchRun(db.Model):
    """One execution of the research pipeline, with live progress for the UI.

    The task writes progress on its own connection (see app.research.progress)
    so updates show up while candidates are still uncommitted in the task's
    session.
    """
    ACTIVE_STATUSES = ('queued', 'running')
    # A run whose heartbeat is older than this is assumed dead (worker restart,
    # hard time limit). The task's hard limit is 60 minutes, and progress is
    # written at least every few items, so 15 quiet minutes means it's gone.
    STALE_AFTER_SECONDS = 15 * 60

    id = db.Column(db.Integer, primary_key=True)
    publication_id = db.Column(db.Integer, db.ForeignKey('publication.id'), nullable=False, index=True)
    trigger = db.Column(db.String(32), nullable=False, default='manual')  # manual, schedule, api, admin
    status = db.Column(db.String(16), nullable=False, default='queued', index=True)  # queued, running, completed, failed
    phase = db.Column(db.String(32), nullable=True)  # discovery, triage, scoring, saving
    message = db.Column(db.String(512), nullable=True)
    progress_done = db.Column(db.Integer, nullable=False, default=0)
    progress_total = db.Column(db.Integer, nullable=False, default=0)
    stats = db.Column(db.JSON, nullable=True)
    error = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    started_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    publication = db.relationship('Publication', backref=db.backref('research_runs', lazy='dynamic'))

    @property
    def is_stale(self):
        if self.status not in self.ACTIVE_STATUSES:
            return False
        last = self.updated_at or self.created_at
        return last is not None and (datetime.utcnow() - last).total_seconds() > self.STALE_AFTER_SECONDS

    @property
    def is_active(self):
        return self.status in self.ACTIVE_STATUSES and not self.is_stale

    def to_dict(self):
        def iso(dt):
            return dt.isoformat() + 'Z' if dt else None
        return {
            'id': self.id,
            'publication_id': self.publication_id,
            'trigger': self.trigger,
            'status': 'stale' if self.is_stale else self.status,
            'active': self.is_active,
            'phase': self.phase,
            'message': self.message,
            'progress_done': self.progress_done,
            'progress_total': self.progress_total,
            'stats': self.stats,
            'error': self.error,
            'created_at': iso(self.created_at),
            'started_at': iso(self.started_at),
            'finished_at': iso(self.finished_at),
            'updated_at': iso(self.updated_at),
        }

    def __repr__(self):
        return f'<ResearchRun {self.id} pub={self.publication_id} {self.status}>'


class SourceAudit(db.Model):
    """A user-triggered holistic audit of a publication's news sources.

    Combines deterministic per-source technical health checks, candidate yield
    signals, and an LLM coverage assessment (is the publication watching the
    right places for its stated industry?). Findings are stored as JSON so the
    findings UI can render per-source status and one-click apply actions.
    """
    id = db.Column(db.Integer, primary_key=True)
    publication_id = db.Column(db.Integer, db.ForeignKey('publication.id'), nullable=False, index=True)
    triggered_by_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    status = db.Column(db.String(32), default='pending', index=True)  # pending, running, completed, failed
    message = db.Column(db.Text)  # error detail when status == 'failed'

    # 0-100 headline scores, null until computed
    health_score = db.Column(db.Integer)    # technical: are sources correctly configured & reachable?
    coverage_score = db.Column(db.Integer)  # strategic: are the right places being watched?

    summary = db.Column(db.Text)            # short human-readable overview
    findings = db.Column(db.JSON)           # list of finding dicts (see app/research/audit.py)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    completed_at = db.Column(db.DateTime)

    publication = db.relationship('Publication', backref='source_audits')
    triggered_by = db.relationship('User', backref='triggered_source_audits')

    def __repr__(self):
        return f'<SourceAudit {self.id} pub={self.publication_id} ({self.status})>'


class AuthorProfile(db.Model):
    """An author writing style/personality for content generation."""
    id = db.Column(db.Integer, primary_key=True)
    publication_id = db.Column(db.Integer, db.ForeignKey('publication.id'), nullable=False, index=True)
    name = db.Column(db.String(128), nullable=False)
    style_guide = db.Column(db.Text)
    sample_articles = db.Column(db.JSON)
    is_default = db.Column(db.Boolean, default=False)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    publication = db.relationship('Publication', backref='author_profiles')

    def __repr__(self):
        return f'<AuthorProfile {self.name}>'


recipe_candidates = db.Table(
    'recipe_candidates',
    db.Column('recipe_id', db.Integer, db.ForeignKey('content_recipe.id', ondelete='CASCADE'), primary_key=True),
    db.Column('candidate_id', db.Integer, db.ForeignKey('candidate_article.id', ondelete='CASCADE'), primary_key=True),
)


recipe_static_sources = db.Table(
    'recipe_static_sources',
    db.Column('recipe_id', db.Integer, db.ForeignKey('content_recipe.id', ondelete='CASCADE'), primary_key=True),
    db.Column('static_source_id', db.Integer, db.ForeignKey('static_source.id', ondelete='CASCADE'), primary_key=True),
)


class StaticSource(db.Model):
    """Reusable pasted source material (e.g. an interview transcript) exposed at
    a public token URL so n8n can fetch/scrape it like any other source."""
    id = db.Column(db.Integer, primary_key=True)
    publication_id = db.Column(db.Integer, db.ForeignKey('publication.id'), nullable=False, index=True)
    name = db.Column(db.String(256), nullable=False)
    content = db.Column(db.Text, nullable=False)
    token = db.Column(db.String(48), nullable=False, unique=True, index=True,
                      default=lambda: secrets.token_urlsafe(24))
    created_by_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    publication = db.relationship('Publication', backref='static_sources')
    created_by = db.relationship('User')

    def __repr__(self):
        return f'<StaticSource {self.name}>'


class ContentRecipe(db.Model):
    """A saved, reusable set of candidate articles + author voice + override
    instructions that n8n synthesizes into a single article."""
    id = db.Column(db.Integer, primary_key=True)
    publication_id = db.Column(db.Integer, db.ForeignKey('publication.id'), nullable=False, index=True)
    name = db.Column(db.String(256), nullable=False)
    author_profile_id = db.Column(db.Integer, db.ForeignKey('author_profile.id'), nullable=True)
    override_instructions = db.Column(db.Text, nullable=True)
    # None = let the writer pick the publication's best-fitting template
    article_template_id = db.Column(db.Integer, db.ForeignKey('article_template.id', ondelete='SET NULL'),
                                    nullable=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    last_run_at = db.Column(db.DateTime, nullable=True)
    last_workflow_run_id = db.Column(db.String(36), db.ForeignKey('workflow_run.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    publication = db.relationship('Publication', backref='content_recipes')
    author_profile = db.relationship('AuthorProfile')
    created_by = db.relationship('User')
    candidates = db.relationship('CandidateArticle', secondary=recipe_candidates, backref='recipes')
    static_sources = db.relationship('StaticSource', secondary=recipe_static_sources, backref='recipes')

    def __repr__(self):
        return f'<ContentRecipe {self.name}>'


class WeeklyBriefing(db.Model):
    """Weekly summary of candidate article activity for a publication."""
    id = db.Column(db.Integer, primary_key=True)
    publication_id = db.Column(db.Integer, db.ForeignKey('publication.id'), nullable=False, index=True)
    summary = db.Column(db.Text, nullable=False)
    period_start = db.Column(db.Date, nullable=False)
    period_end = db.Column(db.Date, nullable=False)
    candidate_count = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    publication = db.relationship('Publication', backref='weekly_briefings')

    def __repr__(self):
        return f'<WeeklyBriefing {self.publication_id} {self.period_start}–{self.period_end}>'


class NewsContent(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    publication_id = db.Column(db.Integer, db.ForeignKey('publication.id'), nullable=False)
    title = db.Column(db.String(512), nullable=False)
    # Legacy content fields - kept for backward compatibility
    deck = db.Column(db.Text)
    teaser = db.Column(db.Text)
    content = db.Column(db.Text)
    summary = db.Column(db.Text)
    notes = db.Column(db.Text)
    author = db.Column(db.String(256))
    source_url = db.Column(db.Text)
    source_name = db.Column(db.String(128))
    keywords = db.Column(db.Text)
    image_url = db.Column(db.String(512))
    image_thumbnail = db.Column(db.String(512))
    published_date = db.Column(db.DateTime)

    status = db.Column(db.String(32), default='staged', index=True)
    rejection_reason = db.Column(db.Text)

    extra_data = db.Column(db.JSON)

    # Legacy CMS push tracking - kept for backward compatibility
    pushed_to_cms = db.Column(db.Boolean, default=False)
    cms_id = db.Column(db.String(128))
    pushed_at = db.Column(db.DateTime)
    pushed_by_id = db.Column(db.Integer, db.ForeignKey('user.id'))

    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Multi-version support
    selected_version_id = db.Column(db.Integer, db.ForeignKey('content_version.id', use_alter=True))

    pushed_by = db.relationship('User', backref='pushed_content')
    selected_version = db.relationship('ContentVersion', foreign_keys=[selected_version_id], post_update=True)

    def __repr__(self):
        return f'<NewsContent {self.title[:50]}>'

    def get_display_version(self):
        """Returns the selected version or falls back to legacy content fields."""
        if self.selected_version:
            return self.selected_version
        # Return self for backward compatibility (legacy content in parent)
        return self


class ContentVersion(db.Model):
    """Represents a single AI-generated version of an article."""
    id = db.Column(db.Integer, primary_key=True)
    content_id = db.Column(db.Integer, db.ForeignKey('news_content.id'), nullable=False, index=True)

    # AI Provider info
    ai_provider = db.Column(db.String(32), nullable=False)  # 'openai', 'anthropic', 'gemini', 'final'
    ai_model = db.Column(db.String(64))  # 'gpt-4', 'claude-3-opus', 'gemini-pro'
    quality_score = db.Column(db.Float)  # Optional score from n8n (0-100)
    is_final = db.Column(db.Boolean, default=False)  # True if this is the audited/patched final version

    # Content fields
    deck = db.Column(db.Text)
    teaser = db.Column(db.Text)
    content = db.Column(db.Text)
    summary = db.Column(db.Text)
    notes = db.Column(db.Text)

    # CMS push tracking (per-version)
    pushed_to_cms = db.Column(db.Boolean, default=False)
    cms_id = db.Column(db.String(128))
    pushed_at = db.Column(db.DateTime)
    pushed_by_id = db.Column(db.Integer, db.ForeignKey('user.id'))

    # Ghost push tracking
    pushed_to_ghost = db.Column(db.Boolean, default=False)
    ghost_post_id = db.Column(db.String(128))
    ghost_post_url = db.Column(db.String(512))
    ghost_pushed_at = db.Column(db.DateTime)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # Relationships
    news_content = db.relationship('NewsContent', foreign_keys=[content_id], backref='versions')
    pushed_by = db.relationship('User')

    def __repr__(self):
        return f'<ContentVersion {self.ai_provider} for content {self.content_id}>'


class WorkflowRun(db.Model):
    id = db.Column(db.String(36), primary_key=True)  # UUID
    publication_id = db.Column(db.Integer, db.ForeignKey('publication.id'), nullable=False)
    triggered_by_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    workflow_type = db.Column(db.String(64), default='content_generation')
    status = db.Column(db.String(32), default='pending', index=True)  # pending, running, completed, failed
    message = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    completed_at = db.Column(db.DateTime)

    publication = db.relationship('Publication', backref='workflow_runs')
    triggered_by = db.relationship('User', backref='triggered_workflows')

    def __repr__(self):
        return f'<WorkflowRun {self.id} ({self.status})>'


class VersionAudit(db.Model):
    """Stores audit bot findings for a specific article version."""
    id = db.Column(db.Integer, primary_key=True)
    workflow_run_id = db.Column(db.String(36), db.ForeignKey('workflow_run.id'), index=True)
    content_id = db.Column(db.Integer, db.ForeignKey('news_content.id'), nullable=False, index=True)
    version_id = db.Column(db.Integer, db.ForeignKey('content_version.id'), nullable=False, index=True)

    # Audit metadata
    ai_provider = db.Column(db.String(32))
    ai_model = db.Column(db.String(64))
    overall_risk = db.Column(db.String(32))  # 'low', 'low-medium', 'medium', 'medium-high', 'high'
    risk_summary = db.Column(db.Text)  # the audit bot's explanation of the risk, when it sends one
    original_draft = db.Column(db.Text)  # Original text that was audited

    # Issues found (JSON array)
    issues = db.Column(db.JSON, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # Relationships
    workflow_run = db.relationship('WorkflowRun', backref='version_audits')
    news_content = db.relationship('NewsContent', backref='version_audits')
    version = db.relationship('ContentVersion', backref='audits')


class PatchedVersion(db.Model):
    """Stores editor bot patched draft for a specific article version."""
    id = db.Column(db.Integer, primary_key=True)
    workflow_run_id = db.Column(db.String(36), db.ForeignKey('workflow_run.id'), index=True)
    content_id = db.Column(db.Integer, db.ForeignKey('news_content.id'), nullable=False, index=True)
    version_id = db.Column(db.Integer, db.ForeignKey('content_version.id'), nullable=False, index=True)

    # Editor bot metadata
    ai_provider = db.Column(db.String(32))
    ai_model = db.Column(db.String(64))

    # Patched content
    patched_draft = db.Column(db.Text, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # Relationships
    workflow_run = db.relationship('WorkflowRun', backref='patched_versions')
    news_content = db.relationship('NewsContent', backref='patched_versions')
    version = db.relationship('ContentVersion', backref='patched_versions')


class VersionRevision(db.Model):
    """An editor's free-text revision request applied to a FINAL version by Claude.

    The revised fields are held here as a preview until the editor applies them.
    `original` snapshots the version's fields when the request was made, so apply
    can refuse if the version was edited in the meantime, and so the pre-revision
    text is never lost.
    """
    id = db.Column(db.Integer, primary_key=True)
    content_id = db.Column(db.Integer, db.ForeignKey('news_content.id'), nullable=False, index=True)
    version_id = db.Column(db.Integer, db.ForeignKey('content_version.id'), nullable=False, index=True)
    requested_by_id = db.Column(db.Integer, db.ForeignKey('user.id'))

    instructions = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(32), default='pending', index=True)  # pending, running, completed, failed, applied, discarded
    message = db.Column(db.Text)  # error detail when status == 'failed'
    ai_model = db.Column(db.String(64))

    original = db.Column(db.JSON)  # version fields at request time
    revised = db.Column(db.JSON)   # full set of revised fields
    change_summary = db.Column(db.Text)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    completed_at = db.Column(db.DateTime)
    applied_at = db.Column(db.DateTime)

    news_content = db.relationship('NewsContent', backref='revisions')
    version = db.relationship('ContentVersion', backref='revisions')
    requested_by = db.relationship('User')

    def __repr__(self):
        return f'<VersionRevision {self.id} v={self.version_id} ({self.status})>'


class CandidateArticle(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    publication_id = db.Column(db.Integer, db.ForeignKey('publication.id'), nullable=False, index=True)
    news_source_id = db.Column(db.Integer, db.ForeignKey('news_source.id'), nullable=True, index=True)
    url = db.Column(db.String(1024), nullable=False)
    url_hash = db.Column(db.String(64), nullable=False, index=True)
    title = db.Column(db.String(512), nullable=True)
    snippet = db.Column(db.Text, nullable=True)
    author = db.Column(db.String(256), nullable=True)
    published_date = db.Column(db.DateTime, nullable=True)

    # Scoring
    relevance_score = db.Column(db.Float, default=0, index=True)
    keyword_score = db.Column(db.Float, default=0)
    recency_score = db.Column(db.Float, default=0)
    source_weight = db.Column(db.Float, default=0)

    status = db.Column(db.String(32), default='new', index=True)
    rejection_reason = db.Column(db.Text, nullable=True)
    extra_metadata = db.Column('metadata', db.JSON, nullable=True)

    # Link to generated article
    news_content_id = db.Column(db.Integer, db.ForeignKey('news_content.id'), nullable=True)

    discovered_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('publication_id', 'url_hash', name='uq_candidate_pub_url'),
    )

    news_source = db.relationship('NewsSource', backref='candidate_articles')
    news_content = db.relationship('NewsContent', backref='candidate_article')

    @validates('title', 'author', 'url')
    def _clip_strings(self, key, value):
        return _clip(CandidateArticle, key, value)

    def __repr__(self):
        return f'<CandidateArticle {self.title[:50] if self.title else self.url[:50]}>'


class NewsletterTemplate(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    publication_id = db.Column(db.Integer, db.ForeignKey('publication.id'), nullable=False)
    name = db.Column(db.String(128), nullable=False)
    header_html = db.Column(db.Text)
    footer_html = db.Column(db.Text)
    primary_color = db.Column(db.String(7), default='#1a2b3c')
    secondary_color = db.Column(db.String(7), default='#f5f5f5')
    include_intro = db.Column(db.Boolean, default=True)
    max_articles = db.Column(db.Integer, default=10)
    sponsy_top_placement_id = db.Column(db.String(128))
    sponsy_mid_placement_id = db.Column(db.String(128))
    sponsy_top_ad_block_id = db.Column(db.String(128))
    sponsy_mid_ad_block_id = db.Column(db.String(128))
    sponsy_mid_position = db.Column(db.Integer, default=3)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    newsletters = db.relationship('Newsletter', backref='template', lazy='dynamic')

    def __repr__(self):
        return f'<NewsletterTemplate {self.name}>'


class Newsletter(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    publication_id = db.Column(db.Integer, db.ForeignKey('publication.id'), nullable=False)
    template_id = db.Column(db.Integer, db.ForeignKey('newsletter_template.id'), nullable=False)
    name = db.Column(db.String(256), nullable=False)
    issue_date = db.Column(db.Date)
    intro_text = db.Column(db.Text)
    status = db.Column(db.String(32), default='draft')
    created_by_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Ghost push tracking
    pushed_to_ghost = db.Column(db.Boolean, default=False)
    ghost_post_id = db.Column(db.String(128))
    ghost_post_url = db.Column(db.String(512))
    ghost_pushed_at = db.Column(db.DateTime)

    created_by = db.relationship('User', backref='newsletters')
    items = db.relationship('NewsletterItem', backref='newsletter', lazy='dynamic',
                            cascade='all, delete-orphan', order_by='NewsletterItem.sort_order')

    def __repr__(self):
        return f'<Newsletter {self.name}>'


class NewsletterItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    newsletter_id = db.Column(db.Integer, db.ForeignKey('newsletter.id'), nullable=False)
    news_content_id = db.Column(db.Integer, db.ForeignKey('news_content.id'), nullable=False)
    display_mode = db.Column(db.String(32), default='title_teaser')
    sort_order = db.Column(db.Integer, default=0)
    custom_summary = db.Column(db.Text)

    news_content = db.relationship('NewsContent', backref='newsletter_items')

    def __repr__(self):
        return f'<NewsletterItem {self.id} newsletter={self.newsletter_id}>'


@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


class SiteTopic(db.Model):
    """One topic from a publication website's taxonomy in Mindful CMS.

    Synced daily by app.writing.taxonomy. Topics belong to a website (several
    publications can share one); a publication reaches its site through its
    House Content source. `news_count` is how many news posts were filed under
    the topic in the sync's lookback window, so unused navigation pages
    (directory, authors, contact) can be left out of suggestions.
    """
    id = db.Column(db.Integer, primary_key=True)
    hostname = db.Column(db.String(255), nullable=False, index=True)   # www.feedandgrain.com
    website_id = db.Column(db.String(32), nullable=False)
    topic_id = db.Column(db.String(32), nullable=False, unique=True)   # Mindful _id
    path = db.Column(db.String(512), nullable=False)                   # grain-handling-processing/grain-elevators
    name = db.Column(db.String(255), nullable=False)
    parent_name = db.Column(db.String(255))
    description = db.Column(db.Text)
    news_count = db.Column(db.Integer, default=0, nullable=False)
    is_placement = db.Column(db.Boolean, default=False, nullable=False)  # home, latest-news, newsletters
    synced_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def __repr__(self):
        return f'<SiteTopic {self.hostname}/{self.path}>'


class ArticleTemplate(db.Model):
    """An article format for a publication: a news brief, a feature, a how-to.

    Chosen when an article is written (or picked by the writer from
    `use_when`). The writer follows its structure, length and attribution
    style; the audit checks the draft against them. Voice comes from the
    AuthorProfile and house style from Publication.style_guide, so neither
    is repeated here.
    """
    id = db.Column(db.Integer, primary_key=True)
    publication_id = db.Column(db.Integer, db.ForeignKey('publication.id'), nullable=False, index=True)
    name = db.Column(db.String(128), nullable=False)
    use_when = db.Column(db.Text)            # what source material suits this format
    structure = db.Column(db.Text)           # headline, dek, lede, body, ending rules
    examples = db.Column(db.Text)            # annotated breakdowns of published pieces
    min_words = db.Column(db.Integer)
    max_words = db.Column(db.Integer)
    subheads = db.Column(db.Boolean, default=False, nullable=False)
    attribution = db.Column(db.String(8), default='said', nullable=False)   # 'said' or 'says'
    is_default = db.Column(db.Boolean, default=False, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    publication = db.relationship('Publication', backref=db.backref('article_templates', lazy='dynamic'))

    def length_label(self):
        if self.min_words and self.max_words:
            return f"{self.min_words:,}-{self.max_words:,} words"
        if self.max_words:
            return f"up to {self.max_words:,} words"
        if self.min_words:
            return f"at least {self.min_words:,} words"
        return ''

    def __repr__(self):
        return f'<ArticleTemplate {self.name}>'


class PressReleaseSubmission(db.Model):
    """A press release an editor forwarded to the inbound mailbox.

    Mailgun stores the email and notifies us; a Celery task fetches it, pulls
    the release text out of the body or attachments, saves it as a
    StaticSource, and fires the recipe workflow to draft the rewrite.

    Status: received -> processing -> generating -> drafted, with
    awaiting_publication between processing and generating when the sender
    has several publications and must pick one (main.press_release_choice);
    or rejected (unknown/unauthenticated sender), needs_routing (sender has no
    publication), failed.
    """
    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.String(512), unique=True, nullable=False)
    message_url = db.Column(db.String(1024))  # Mailgun storage URL, kept ~3 days
    from_email = db.Column(db.String(256), index=True)
    subject = db.Column(db.String(1024))
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    publication_id = db.Column(db.Integer, db.ForeignKey('publication.id'), nullable=True, index=True)
    status = db.Column(db.String(32), default='received', index=True)
    error = db.Column(db.Text)

    headline = db.Column(db.String(512))
    organization = db.Column(db.String(256))
    extracted_text = db.Column(db.Text)
    editor_instructions = db.Column(db.Text)
    embargo_until = db.Column(db.String(128))  # as written in the release
    attachments = db.Column(db.JSON)  # [{name, content_type, chars, used}]
    # What to write: 'news' (an article), 'product' or 'event' (a short
    # listing; app/writing/listings.py). suggested_type is the intake's guess.
    entry_type = db.Column(db.String(16), default='news', nullable=False, server_default='news')
    suggested_type = db.Column(db.String(16))
    listing = db.Column(db.JSON)  # product/event details from the release (listings.FIELDS)

    static_source_id = db.Column(db.Integer, db.ForeignKey('static_source.id', ondelete='SET NULL'), nullable=True)
    workflow_run_id = db.Column(db.String(36), db.ForeignKey('workflow_run.id'), nullable=True, index=True)

    received_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = db.relationship('User')
    publication = db.relationship('Publication', backref='press_release_submissions')
    static_source = db.relationship('StaticSource')
    workflow_run = db.relationship('WorkflowRun')

    def __repr__(self):
        return f'<PressReleaseSubmission {self.id} ({self.status})>'


class PressReleaseImage(db.Model):
    """A photo attached to a forwarded press release, resized to JPEG.

    Kept in the database because Mailgun drops stored emails after ~3 days
    and the app has no file storage. Linked to the drafted article once it
    exists; served by main.press_release_image.
    """
    id = db.Column(db.Integer, primary_key=True)
    submission_id = db.Column(db.Integer, db.ForeignKey('press_release_submission.id', ondelete='CASCADE'),
                              nullable=False, index=True)
    content_id = db.Column(db.Integer, db.ForeignKey('news_content.id', ondelete='SET NULL'),
                           nullable=True, index=True)
    position = db.Column(db.Integer, default=0)  # order in the email
    filename = db.Column(db.String(256))  # original attachment name
    width = db.Column(db.Integer)
    height = db.Column(db.Integer)
    data = db.Column(db.LargeBinary, nullable=False)  # JPEG, longest side <= 2000px
    thumbnail = db.Column(db.LargeBinary, nullable=False)  # JPEG, longest side <= 600px
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    submission = db.relationship('PressReleaseSubmission', backref=db.backref(
        'images', order_by='PressReleaseImage.position', cascade='all, delete-orphan', passive_deletes=True))
    content = db.relationship('NewsContent', backref=db.backref(
        'press_release_images', order_by='PressReleaseImage.position', passive_deletes=True))

    @property
    def download_name(self):
        stem = (self.filename or f'photo-{self.id}').rsplit('.', 1)[0]
        return f'{stem}.jpg'

    def __repr__(self):
        return f'<PressReleaseImage {self.id} {self.filename!r}>'
