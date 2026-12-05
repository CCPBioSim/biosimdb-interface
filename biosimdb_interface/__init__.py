"""
Flask application factory for biosimdb-interface.

Creates and configures the Flask app, registers blueprints,
and loads environment variables for Invenio OAuth integration.
"""

import os

__version__ = "2.2.0"

from dotenv import load_dotenv
from flask import Flask

from .core.error_handlers import handle_unexpected_error
from .core.workflows import WorkflowStore

load_dotenv()


def create_app(test_config=None):
    """Create and configure the Flask application.

    Args:
        test_config: Optional mapping to override config for testing.

    Returns:
        Configured Flask app instance.
    """
    # create and configure the app
    APPLICATION_BASE = os.getenv("APPLICATION_BASE", "")
    app = Flask(
        __name__,  # name of the current Python module
        template_folder="templates",  # where html files are stored.
        static_folder="static",  # used for css and js files.
        static_url_path=f"{APPLICATION_BASE}/static",
        instance_relative_config=True,
    )  # create flask instance

    app.config["APPLICATION_BASE"] = APPLICATION_BASE
    app.config["BIOSIM_SCHEMA_PATH"] = os.getenv("BIOSIM_SCHEMA_PATH", "")
    app.config["ENGINE_MAPPING_SCHEMA_PATH"] = os.getenv(
        "ENGINE_MAPPING_SCHEMA_PATH", ""
    )
    # App and Invenio OAuth2 configuration — values loaded from .env
    app.config.from_mapping(
        SECRET_KEY=os.getenv("SECRET_KEY", "dev"),
        WORKFLOW_TTL_SECONDS=int(os.getenv("WORKFLOW_TTL_SECONDS", "14400")),
        REDIS_URL=os.getenv("REDIS_URL", "redis://localhost:6379/0"),
        API_JOB_TIMEOUT=int(os.getenv("API_JOB_TIMEOUT", "86400")),
        API_TITLE="BioSimDB Deposition API",
        API_VERSION="v1",
        OPENAPI_VERSION="3.0.3",
        OPENAPI_SWAGGER_UI_PATH="/docs",
        UPLOAD_FOLDER=os.getenv("UPLOAD_FOLDER", "/tmp"),  # App specific
        MAX_UPLOAD_BYTES=int(os.getenv("MAX_UPLOAD_BYTES", str(200 * 1024**3))),
        API_MAX_WORKFLOW_BYTES=int(
            os.getenv("API_MAX_WORKFLOW_BYTES", str(200 * 1024**3))
        ),
        UPLOAD_CHUNK_SIZE=int(os.getenv("UPLOAD_CHUNK_SIZE", str(32 * 1024 * 1024))),
        CLIENT_ID=os.getenv("CLIENT_ID", ""),
        CLIENT_SECRET=os.getenv("CLIENT_SECRET", ""),
        BIOSIMDB_SERVICE_TOKEN=os.getenv("BIOSIMDB_SERVICE_TOKEN", ""),
        AUTH_URL=os.getenv("AUTH_URL", ""),
        TOKEN_URL=os.getenv("TOKEN_URL", ""),
        BASE_URL=os.getenv("BASE_URL", ""),
        JOOMLA_BASE_URL=os.getenv("JOOMLA_BASE_URL", "").rstrip("/"),
        API_BASE=os.getenv("API_BASE", ""),
        REDIRECT_URI=os.getenv("REDIRECT_URI", ""),
        SCOPES=os.getenv("SCOPES", "").strip(),
    )

    if test_config is None:
        # load the instance config, if it exists, when not testing
        app.config.from_pyfile("config.py", silent=True)
    else:
        # load the test config if passed in
        app.config.from_mapping(test_config)

    app.config["OPENAPI_URL_PREFIX"] = f"{app.config['APPLICATION_BASE']}/api"
    app.config["OPENAPI_SWAGGER_UI_URL"] = (
        f"{app.config['APPLICATION_BASE']}/api/swagger-assets/"
    )

    if not app.config.get("TESTING") and app.config["SECRET_KEY"] == "dev":
        raise RuntimeError("SECRET_KEY must be set to a secure value in production.")

    app.extensions["workflow_store"] = WorkflowStore(
        ttl_seconds=app.config["WORKFLOW_TTL_SECONDS"]
    )

    @app.context_processor
    def inject_base_url():
        return {
            "BASE_URL": app.config.get("BASE_URL", ""),
            "JOOMLA_BASE_URL": app.config.get("JOOMLA_BASE_URL", ""),
            "APPLICATION_BASE": app.config.get("APPLICATION_BASE", ""),
        }

    # ensure the instance folder exists
    try:
        os.makedirs(app.instance_path)
    except OSError:
        pass

    from .home import home_bp

    app.register_blueprint(home_bp, url_prefix=app.config["APPLICATION_BASE"])

    from .webform import webform_bp

    app.register_blueprint(webform_bp, url_prefix=app.config["APPLICATION_BASE"])

    from .extract import extract_bp

    app.register_blueprint(extract_bp, url_prefix=app.config["APPLICATION_BASE"])

    from .uploads.routes import chunked_bp

    app.register_blueprint(
        chunked_bp, url_prefix=f"{app.config['APPLICATION_BASE']}/uploads"
    )

    from .auth import auth_bp

    app.register_blueprint(auth_bp, url_prefix=app.config["APPLICATION_BASE"])

    from .submit import submit_bp

    app.register_blueprint(submit_bp, url_prefix=app.config["APPLICATION_BASE"])

    from .api import register_api

    register_api(app)

    # register unexpected errors handler app-wide
    app.register_error_handler(Exception, handle_unexpected_error)

    return app
