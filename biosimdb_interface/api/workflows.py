"""Owner-scoped API workflows on the shared filesystem."""

import hashlib
import json
import os
import shutil
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from filelock import FileLock, Timeout
from flask import current_app
from flask_smorest import abort

from ..auth.community_invite import (
    INVITE_ALREADY_MEMBER,
    INVITE_FAILED,
    INVITE_PENDING,
    INVITE_SENT,
)

STAGING = ".incoming-"
MEMBERSHIP_MESSAGES = {
    INVITE_ALREADY_MEMBER: "You are already a BioSimDB community member.",
    INVITE_SENT: (
        "You have been invited to the BioSimDB community. Check your email or "
        "Invenio > My dashboard > Requests to accept the membership invitation."
    ),
    INVITE_PENDING: (
        "Your BioSimDB community invitation is pending. Check your email or "
        "Invenio > My dashboard > Requests to accept the membership invitation."
    ),
    INVITE_FAILED: "The BioSimDB community invitation could not be sent.",
}


def root():
    path = Path(current_app.config["UPLOAD_FOLDER"]) / "biosimdb-api"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def validate_id(value):
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        abort(404, message="Workflow not found.")


@contextmanager
def locked(workflow_id):
    """Serialize changes across web and worker processes on the shared volume."""
    workflow_id = validate_id(workflow_id)
    locks = root() / ".locks"
    locks.mkdir(mode=0o700, exist_ok=True)
    shard = hashlib.sha256(workflow_id.encode()).hexdigest()[:2]
    try:
        with FileLock(str(locks / shard), timeout=30):
            yield
    except Timeout:
        abort(503, message="Workflow is busy. Please retry.")


def stage():
    """Create a private staging directory; it is not visible as a workflow."""
    path = root() / f"{STAGING}{uuid.uuid4()}"
    (path / "files").mkdir(mode=0o700, parents=True)
    return path


def commit(staging, owner, files, workflow_id=None):
    """Atomically turn a validated staging directory into a workflow."""
    workflow_id = workflow_id or str(uuid.uuid4())
    now = time.time()
    state = {
        "owner": owner,
        "created": now,
        "stage": "uploaded",
        "files": files,
        "metadata": False,
        "job": None,
        "draft_id": None,
        "record_url": None,
        "error": None,
    }
    save(staging, state)
    os.rename(staging, root() / workflow_id)
    return workflow_id


def load(workflow_id, owner):
    path = root() / validate_id(workflow_id)
    try:
        with (path / "state.json").open() as stream:
            state = json.load(stream)
    except FileNotFoundError:
        abort(404, message="Workflow not found.")
    if state["owner"] != owner:
        abort(404, message="Workflow not found.")
    os.utime(path / "state.json", None)
    return path, state


def save(path, state):
    state["updated"] = time.time()
    temporary = path / "state.json.tmp"
    with temporary.open("w") as stream:
        json.dump(state, stream)
    os.replace(temporary, path / "state.json")


def remove(path):
    shutil.rmtree(path)


def iso(timestamp):
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def describe(workflow_id, state):
    """Public workflow status."""
    return {
        "workflow_id": workflow_id,
        "stage": state["stage"],
        "created_at": iso(state["created"]),
        "updated_at": iso(state["updated"]),
        "draft_id": state["draft_id"],
        "record_url": state["record_url"],
        "membership": state.get("membership"),
        "membership_message": MEMBERSHIP_MESSAGES.get(state.get("membership")),
        "error": state["error"],
    }


def owned(owner):
    """Return the owner's workflows, newest first."""
    result = []
    for path in root().iterdir():
        try:
            workflow_id = str(uuid.UUID(path.name))
            with (path / "state.json").open() as stream:
                state = json.load(stream)
        except (ValueError, OSError):
            continue
        if state["owner"] == owner:
            result.append(describe(workflow_id, state))
    return sorted(result, key=lambda item: item["created_at"], reverse=True)


def listing(path, state):
    """Describe the uploaded files still held by the workflow."""
    files = state["files"]
    roles = [("topology", files["topology"])] + [
        ("trajectory", name) for name in files["trajectories"]
    ]
    result = []
    for role, name in roles:
        try:
            size = (path / "files" / name).stat().st_size
        except FileNotFoundError:
            continue
        result.append({"filename": name, "role": role, "size": size})
    return result


def cleanup():
    """Remove expired, inactive workflows; fail if job status is unavailable."""
    from .jobs import active_job

    removed = 0
    ttl = current_app.config["WORKFLOW_TTL_SECONDS"]
    for path in root().iterdir():
        if not path.is_dir() or path.name == ".locks":
            continue
        if path.name.startswith(STAGING):
            session_id = path.name.removeprefix(STAGING)
            try:
                uuid.UUID(session_id)
            except ValueError:
                continue
            with locked(session_id):
                if path.exists() and time.time() - path.stat().st_mtime > ttl:
                    remove(path)
            continue
        try:
            workflow_id = str(uuid.UUID(path.name))
        except ValueError:
            continue
        with locked(workflow_id):
            state_path = path / "state.json"
            if not state_path.exists():
                continue
            if time.time() - state_path.stat().st_mtime <= ttl:
                continue
            with state_path.open() as stream:
                state = json.load(stream)
            if not active_job(state):
                remove(path)
                removed += 1
    return removed
