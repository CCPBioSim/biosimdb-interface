"""Invenio bearer authentication for API requests."""

import requests
from flask import current_app, g, request
from flask_smorest import abort


def authenticate():
    """Authenticate with Invenio and expose its stable user ID to the request."""
    header = request.headers.get("Authorization", "")
    scheme, separator, token = header.partition(" ")
    if scheme.lower() != "bearer" or not separator or not token.strip():
        abort(401, message="An Invenio bearer token is required.")
    token = token.strip()
    try:
        response = requests.get(
            f"{current_app.config['API_BASE'].rstrip('/')}/me",
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
        )
        if response.status_code in (401, 403):
            abort(401, message="The Invenio token is invalid or expired.")
        response.raise_for_status()
        user = response.json()
        user_id = user.get("id") if isinstance(user, dict) else None
        if user_id is None:
            abort(502, message="Invenio did not return a user ID.")
    except (requests.RequestException, ValueError):
        current_app.logger.exception("Invenio authentication failed")
        abort(502, message="Could not authenticate with Invenio.")
    g.api_user_id = str(user_id)
    g.api_token = token
