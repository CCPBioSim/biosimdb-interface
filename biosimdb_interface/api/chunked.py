"""Temporary, owner-scoped sessions for API chunked uploads."""

import hashlib
import json
import os
import re
import shutil
import uuid

from flask import current_app
from flask_smorest import abort
from werkzeug.utils import secure_filename

from ..uploads.chunked import ChunkedUpload
from . import workflows

RESERVED = {
    "pending_uploads.json",
    "pending_file_meta.json",
    "simulation_metadata.json",
    "invenio_metadata.json",
    "pending_form_data.json",
    "cancelled",
}


def validated_names(filenames):
    names = [secure_filename(name or "") for name in filenames]
    if any(not name or name.casefold() in RESERVED for name in names):
        abort(400, message="Invalid or reserved filename.")
    if len({name.casefold() for name in names}) != len(names):
        abort(400, message="Each file must have a distinct name.")
    return names


def create(owner, files):
    """Create an upload session; it is not yet a workflow."""
    names = validated_names([item["name"] for item in files])
    size = sum(item["size"] for item in files)
    if size > current_app.config["API_MAX_WORKFLOW_BYTES"]:
        abort(413, message="Files exceed the workflow size limit.")
    for item in files:
        if item["size"] <= 0:
            abort(400, message="File size must be positive.")
        if item["size"] > current_app.config["MAX_UPLOAD_BYTES"]:
            abort(413, message="File exceeds the maximum size.")
        expected = -(-item["size"] // current_app.config["UPLOAD_CHUNK_SIZE"])
        if len(item["hashes"]) != expected or any(
            not re.fullmatch(r"[a-f0-9]{64}", digest) for digest in item["hashes"]
        ):
            abort(400, message="Invalid chunk fingerprints.")

    session_id = str(uuid.uuid4())
    path = workflows.root() / f"{workflows.STAGING}{session_id}"
    with workflows.locked(session_id):
        (path / "files").mkdir(mode=0o700, parents=True)
        try:
            for item, name in zip(files, names, strict=True):
                upload = ChunkedUpload.start(
                    str(path / "files"),
                    name,
                    item["size"],
                    current_app.config["MAX_UPLOAD_BYTES"],
                    current_app.config["UPLOAD_CHUNK_SIZE"],
                )
                item["name"] = name
                item["upload_id"] = upload.upload_id
            save(
                path,
                {
                    "owner": owner,
                    "files": files,
                    "chunk_size": current_app.config["UPLOAD_CHUNK_SIZE"],
                },
            )
        except Exception:
            shutil.rmtree(path)
            raise
    return session_id


def save(path, state):
    tmp = path / "session.json.tmp"
    tmp.write_text(json.dumps(state))
    os.replace(tmp, path / "session.json")
    os.utime(path, None)


def load(session_id, owner):
    session_id = workflows.validate_id(session_id)
    path = workflows.root() / f"{workflows.STAGING}{session_id}"
    try:
        state = json.loads((path / "session.json").read_text())
    except FileNotFoundError:
        abort(404, message="Upload session not found.")
    if state["owner"] != owner:
        abort(404, message="Upload session not found.")
    os.utime(path, None)
    return path, state


def describe(session_id, path, state):
    return {
        "session_id": session_id,
        "chunk_size": state["chunk_size"],
        "files": [
            {
                "name": item["name"],
                "upload_id": item["upload_id"],
                "received": (
                    list(range(len(item["hashes"])))
                    if (path / "files" / item["name"]).is_file()
                    else ChunkedUpload(str(path / "files"), item["upload_id"])
                    .load()
                    .received()
                ),
            }
            for item in state["files"]
        ],
    }


def write(path, state, upload_id, index, stream, length):
    item = next((f for f in state["files"] if f["upload_id"] == upload_id), None)
    if item is None:
        abort(404, message="Upload not found.")
    upload = ChunkedUpload(str(path / "files"), upload_id).load()
    if not 0 <= index < len(item["hashes"]):
        abort(400, message="Chunk index out of range.")
    if os.path.isfile(os.path.join(upload.staging, str(index))):
        expected = min(
            upload.meta["chunk_size"],
            upload.meta["size"] - index * upload.meta["chunk_size"],
        )
        if length != expected:
            abort(400, message=f"Chunk must be exactly {expected} bytes.")
        digest = hashlib.sha256()
        remaining = expected
        while remaining:
            data = stream.read(min(1024 * 1024, remaining))
            if not data:
                abort(400, message="Incomplete chunk received.")
            digest.update(data)
            remaining -= len(data)
        if digest.hexdigest() != item["hashes"][index]:
            abort(422, message="Chunk fingerprint mismatch.")
        return
    upload.write_chunk(index, stream, length, sha256=item["hashes"][index])


def finish(path, state):
    for item in state["files"]:
        if (path / "files" / item["name"]).is_file():
            continue
        upload = ChunkedUpload(str(path / "files"), item["upload_id"]).load()
        if len(upload.received()) != upload.meta["total"]:
            abort(409, message="Upload has missing chunks.")
    for item in state["files"]:
        if (path / "files" / item["name"]).is_file():
            continue
        ChunkedUpload(str(path / "files"), item["upload_id"]).load().complete()
    return state["files"]
