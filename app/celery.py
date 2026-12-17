from celery import Celery
from celery.schedules import crontab

celery = Celery('wattautomation')


def make_celery(app):
    """Create and configure Celery instance with Flask app context."""
    celery.conf.update(
        broker_url=app.config['CELERY_BROKER_URL'],
        result_backend=app.config['CELERY_RESULT_BACKEND'],
        task_serializer='json',
        result_serializer='json',
        accept_content=['json'],
        timezone='UTC',
        enable_utc=True,
        task_track_started=True,
        task_time_limit=30 * 60,  # 30 minutes max per task
        # Heroku Redis Mini allows 20 connections across web, worker and clock.
        # Nothing reads task results, so don't open backend connections to
        # store them, and keep each process's broker connection pool small.
        task_ignore_result=True,
        broker_pool_limit=2,
        redis_max_connections=4,
    )

    # Configure beat schedule for periodic tasks
    celery.conf.beat_schedule = {
        'check-candidate-content-schedules': {
            'task': 'app.tasks.check_candidate_content_schedules',
            'schedule': 60.0,  # Every 60 seconds
        },
        # NOTE: There is intentionally no automatic baseline research scan.
        # Research / candidate discovery runs ONLY when a publication has the
        # explicit "Research / Candidate Discovery" schedule enabled (handled by
        # check_candidate_content_schedules), or when triggered manually via the
        # "Run Research" button.
        # Publication websites' topic trees (writer suggests topics from them)
        'sync-site-topics': {
            'task': 'app.tasks.sync_site_topics',
            'schedule': crontab(hour=6, minute=15),  # Daily 6:15 AM UTC
        },
        'generate-weekly-briefings': {
            'task': 'app.tasks.generate_weekly_briefings',
            'schedule': crontab(day_of_week=0, hour=8, minute=0),  # Mondays 8 AM UTC
        },
    }

    class ContextTask(celery.Task):
        """Wrap tasks with Flask app context for database access."""
        def __call__(self, *args, **kwargs):
            with app.app_context():
                return self.run(*args, **kwargs)

    celery.Task = ContextTask

    from celery.signals import worker_process_init

    @worker_process_init.connect(weak=False, dispatch_uid='watt-dispose-db-pool')
    def _fresh_db_pool(**kwargs):
        # A forked worker must not reuse the parent's open DB sockets
        from app import db
        with app.app_context():
            db.engine.dispose(close=False)
    return celery
