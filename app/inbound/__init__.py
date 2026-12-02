from flask import Blueprint

bp = Blueprint('inbound', __name__, url_prefix='/inbound')

from app.inbound import routes
