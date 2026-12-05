"""HTTP API and OpenAPI registration."""

import click
from flask import send_from_directory
from flask_smorest import Api
from swagger_ui_bundle import swagger_ui_path


def register_api(app):
    """Register the API separately from the browser routes."""
    from .routes import blueprint

    app.add_url_rule(
        f"{app.config['APPLICATION_BASE']}/api/swagger-assets/<path:filename>",
        endpoint="swagger_assets",
        view_func=lambda filename: send_from_directory(swagger_ui_path, filename),
    )
    api = Api(app)
    api.spec.components.security_scheme(
        "bearerAuth", {"type": "http", "scheme": "bearer"}
    )
    api.register_blueprint(
        blueprint, url_prefix=f"{app.config['APPLICATION_BASE']}/api"
    )

    @app.cli.command("cleanup-api-workflows")
    def cleanup_api_workflows():
        """Remove expired, inactive API workflows and their credentials."""
        from .workflows import cleanup

        click.echo(f"Removed {cleanup()} expired API workflows.")
