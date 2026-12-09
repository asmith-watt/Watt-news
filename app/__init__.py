from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_login import LoginManager
from flask_wtf.csrf import CSRFProtect
from markupsafe import Markup
import markdown
from config import Config

db = SQLAlchemy()
migrate = Migrate()
login_manager = LoginManager()
csrf = CSRFProtect()

# Blueprints that authenticate without cookies, so CSRF tokens don't apply:
# the n8n API (X-API-Key) and the Mailgun inbound webhook (HMAC signature)
CSRF_EXEMPT_BLUEPRINTS = ('api', 'inbound')


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)
    # Heroku's router terminates TLS; trust its X-Forwarded-Proto/Host so
    # external URLs (e.g. password reset links) come out as https
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)
    # Every cookie-authenticated POST needs a CSRF token: forms carry it in a
    # hidden field, page scripts send it as an X-CSRFToken header (base.html)
    csrf.init_app(app)
    login_manager.login_view = 'auth.login'
    login_manager.login_message = 'Please log in to access this page.'

    @login_manager.unauthorized_handler
    def handle_unauthorized():
        """Answer an expired session in the shape the caller asked for.

        Redirecting to the login page is right for a browser navigation, but a
        fetch() follows the redirect and gets HTML where it expected JSON. For
        JSON callers return a 401 they can report; everyone else gets
        Flask-Login's normal behaviour.
        """
        from flask import flash, jsonify, redirect, request
        from flask_login import login_url

        if request.is_json or request.accept_mimetypes.best == 'application/json':
            return jsonify({
                'error': 'Your session has expired — reload the page and log in again.'
            }), 401

        flash(login_manager.login_message, login_manager.login_message_category)
        return redirect(login_url(login_manager.login_view, next_url=request.url))

    # Initialize Celery with app context
    from app.celery import make_celery
    make_celery(app)

    # Email ERROR_REPORT_EMAILS about 500s and failed background tasks
    from app.error_reports import init_error_reports
    init_error_reports(app)

    from app.auth import bp as auth_bp
    from app.main import bp as main_bp
    from app.api import bp as api_bp
    from app.admin import bp as admin_bp
    from app.newsletter import bp as newsletter_bp
    from app.inbound import bp as inbound_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(newsletter_bp)
    app.register_blueprint(inbound_bp)

    @app.route('/favicon.ico')
    def favicon():
        # Browsers ask for /favicon.ico on pages that don't link one (and on
        # non-HTML responses); serve the R2R icon from static.
        return app.send_static_file('img/favicon.ico')

    for name in CSRF_EXEMPT_BLUEPRINTS:
        if name in app.blueprints:
            csrf.exempt(app.blueprints[name])

    from flask_wtf.csrf import CSRFError

    @app.errorhandler(CSRFError)
    def handle_csrf_error(e):
        """A missing or stale token: say so in the shape the caller expects."""
        from flask import flash, jsonify, redirect, request
        message = 'This page is out of date. Reload it and try again.'
        if request.is_json or request.accept_mimetypes.best == 'application/json' \
                or request.headers.get('X-CSRFToken') is not None:
            return jsonify({'error': message}), 400
        flash(message, 'error')
        # Back to the page the form was on, but never off-site (on a forged
        # cross-site POST the referrer is the attacker's page)
        from urllib.parse import urlparse
        ref = urlparse(request.referrer or '')
        same_site = ref.netloc == request.host and ref.scheme in ('http', 'https')
        return redirect(request.referrer if same_site else '/')

    # Register CLI commands
    from app.cli import register_commands
    register_commands(app)

    # Register custom Jinja filters
    @app.template_filter('markdown')
    def markdown_filter(text):
        if text is None:
            return ''
        return Markup(markdown.markdown(text, extensions=['nl2br', 'fenced_code', 'tables']))

    from app.text import plain_text
    app.add_template_filter(plain_text, 'plain_text')

    return app


from app import models