"""Flask dashboard editor package."""

from flask import Flask

from .models import DashboardDefinition, WidgetDefinition
from .pi_client import PIClient, PIProxy, PIValue

__all__ = [
    "DashboardDefinition",
    "WidgetDefinition",
    "PIClient",
    "PIProxy",
    "PIValue",
    "create_app",
]


def create_app(config=None):
    """Create and configure the dashboard editor Flask application."""
    app = Flask(__name__)
    if config:
        app.config.update(config)
    return app
