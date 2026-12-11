"""Authenticated REST endpoints for API workflows."""

import json
import os
import shutil
import time
import uuid

from biosim_extractor.metadata.convertpopulated import (
    UnitConversionError,
    convert_populated_metadata_units,
)
from biosim_extractor.metadata.validatemetadata import (
    MetadataValidationError,
    validate_metadata,
)
from flask import current_app, g, jsonify, request
from flask.views import MethodView
from flask_smorest import Blueprint, abort
from redis.exceptions import RedisError
from webargs.flaskparser import parser
from werkzeug.exceptions import HTTPException

from ..extract.validation import validate_with_mdanalysis
from ..uploads.chunked import UploadError
from . import chunked, jobs, schemas, workflows
from .auth import authenticate
from .skeleton import build_skeleton, fill_empty, prune_empty

blueprint = Blueprint("api", __name__, description="BioSimDB Deposition workflows")
blueprint.before_request(authenticate)

api_doc = blueprint.doc(
    security=[{"bearerAuth": []}],
    responses={
        401: {"description": "Missing or invalid bearer token"},
        404: {"description": "Workflow not found or not owned by the caller"},
        409: {"description": "Workflow is busy or in the wrong stage"},
        502: {"description": "Invenio authentication unavailable"},
        503: {"description": "Workflow or job service unavailable"},
    },
)

METADATA_LIMIT = 10 * 1024 * 1024
MAX_BULK_DELETE = 100
CHUNK_FILE_SPEC = {
    "type": "object",
    "required": ["name", "size", "hashes"],
    "properties": {
        "name": {"type": "string"},
        "size": {"type": "integer", "minimum": 1},
        "hashes": {
            "type": "array",
            "items": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
            "description": "SHA-256 digests of successive chunks.",
        },
    },
}
CHUNK_SESSION_SPEC = {
    "type": "object",
    "required": ["session_id", "chunk_size", "files"],
    "properties": {
        "session_id": {"type": "string", "format": "uuid"},
        "chunk_size": {"type": "integer"},
        "files": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["name", "upload_id", "received"],
                "properties": {
                    "name": {"type": "string"},
                    "upload_id": {"type": "string"},
                    "received": {"type": "array", "items": {"type": "integer"}},
                },
            },
        },
    },
}


@blueprint.before_request
def limit_request_size():
    """Reject oversized multipart bodies before they are parsed."""
    if request.endpoint == "api.Upload" and request.method == "POST":
        action = request.args.get("action")
        if action == "chunk":
            request.max_content_length = current_app.config["UPLOAD_CHUNK_SIZE"]
        elif action:
            request.max_content_length = METADATA_LIMIT
        else:
            request.max_content_length = current_app.config["API_MAX_WORKFLOW_BYTES"]
    elif request.endpoint == "api.Metadata" and request.method == "POST":
        request.max_content_length = METADATA_LIMIT


@blueprint.errorhandler(RedisError)
def redis_error(exc):
    current_app.logger.error("Job queue unavailable: %s", exc)
    return jsonify({"error": "Job queue unavailable."}), 503


@blueprint.errorhandler(UploadError)
def upload_error(exc):
    return jsonify({"error": str(exc)}), exc.status_code


@blueprint.errorhandler(Exception)
def unexpected_error(exc):
    if isinstance(exc, HTTPException):
        data = getattr(exc, "data", {})
        response = {"error": data.get("message", exc.description)}
        if "errors" in data:
            response["details"] = data["errors"]
        return jsonify(response), exc.code
    current_app.logger.exception("Unexpected API error")
    return jsonify({"error": "An unexpected server error occurred."}), 500


def idle(path, state):
    """Require that no job is running; settle a job that ended abnormally."""
    job = state["job"]
    if job and jobs.active_job(state):
        abort(409, message="A workflow job is still running.")
    if job:
        (path / f"credential-{job['id']}").unlink(missing_ok=True)
        state.update(
            job=None,
            stage="failed",
            error="The job ended unexpectedly. Check server logs and retry.",
        )
        workflows.save(path, state)


def editable(path, state):
    idle(path, state)
    if state["stage"] == "submitted":
        abort(409, message="The workflow has already been submitted.")


def has_extracted_value(value):
    if isinstance(value, dict):
        return any(has_extracted_value(item) for item in value.values())
    if isinstance(value, list):
        return any(has_extracted_value(item) for item in value)
    return value is not None


def merge_extracted_metadata(extracted, uploaded):
    """Keep uploaded fields where extraction has no concrete value."""
    if extracted is None:
        return uploaded
    if isinstance(extracted, dict):
        merged = dict(uploaded) if isinstance(uploaded, dict) else {}
        for key, value in extracted.items():
            merged[key] = merge_extracted_metadata(value, merged.get(key))
        return merged
    if isinstance(extracted, list):
        items = uploaded if isinstance(uploaded, list) else []
        return [
            merge_extracted_metadata(
                value, items[index] if index < len(items) else None
            )
            for index, value in enumerate(extracted)
        ]
    return extracted


def enqueue(path, state, func, workflow_id, stage, token=None):
    job_id = str(uuid.uuid4())
    if token is not None:
        with os.fdopen(
            os.open(
                path / f"credential-{job_id}",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            ),
            "w",
        ) as stream:
            stream.write(token)
    state.update(stage=stage, error=None, job={"id": job_id, "since": time.time()})
    if stage == "submitting":
        state["submission_progress_id"] = job_id
        state["membership"] = None
    else:
        state.pop("submission_progress_id", None)
    if stage == "extracting":
        state["extraction_baseline"] = False
    workflows.save(path, state)
    ttl = current_app.config["WORKFLOW_TTL_SECONDS"]
    try:
        jobs.queue().enqueue_call(
            func,
            args=(workflow_id, g.api_user_id),
            job_id=job_id,
            timeout=current_app.config["API_JOB_TIMEOUT"],
            ttl=ttl,
            result_ttl=ttl,
            failure_ttl=ttl,
        )
    except RedisError:
        current_app.logger.exception("Could not confirm job enqueue")
        abort(
            503,
            message="Job enqueue could not be confirmed. "
            "Check the workflow status before retrying.",
        )
    return workflows.describe(workflow_id, state)


def validate_files(directory, names):
    error = validate_with_mdanalysis(
        str(directory / names[0]), [str(directory / n) for n in names[1:]]
    )
    if error is not None:
        current_app.logger.warning("API file validation failed: %s", error)
        message = error.replace(f"{directory}{os.sep}", "") or "unreadable files"
        abort(422, message=f"Files could not be read together: {message}")


@blueprint.route("/upload")
class Upload(MethodView):
    """Create a workflow from validated simulation files."""

    @api_doc
    @blueprint.arguments(schemas.UploadQuery, location="query")
    @blueprint.doc(
        requestBody={
            "required": False,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["topology", "trajectories"],
                        "properties": {
                            "topology": {"type": "string", "format": "binary"},
                            "trajectories": {
                                "type": "array",
                                "items": {"type": "string", "format": "binary"},
                            },
                        },
                    }
                },
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["topology", "trajectories"],
                        "properties": {
                            "topology": CHUNK_FILE_SPEC,
                            "trajectories": {
                                "type": "array",
                                "minItems": 1,
                                "items": CHUNK_FILE_SPEC,
                            },
                        },
                    }
                },
                "application/octet-stream": {
                    "schema": {"type": "string", "format": "binary"}
                },
            },
        },
        responses={
            200: {
                "description": "Chunk configuration, session status or acknowledgement",
                "content": {
                    "application/json": {
                        "schema": {
                            "oneOf": [
                                CHUNK_SESSION_SPEC,
                                {
                                    "type": "object",
                                    "required": ["chunk_size"],
                                    "additionalProperties": False,
                                    "properties": {"chunk_size": {"type": "integer"}},
                                },
                                {
                                    "type": "object",
                                    "required": ["ok"],
                                    "additionalProperties": False,
                                    "properties": {"ok": {"type": "boolean"}},
                                },
                            ]
                        }
                    }
                },
            },
            201: {
                "description": "Upload session or validated workflow created",
                "content": {
                    "application/json": {
                        "schema": {
                            "oneOf": [
                                CHUNK_SESSION_SPEC,
                                {
                                    "type": "object",
                                    "required": ["workflow_id"],
                                    "properties": {
                                        "workflow_id": {
                                            "type": "string",
                                            "format": "uuid",
                                        }
                                    },
                                },
                            ]
                        }
                    }
                },
            },
        },
    )
    def post(self, query):
        """Upload a topology and trajectories and create a workflow.

        For chunked uploads, use the action query parameter as described in the
        REST API documentation. The workflow ID is returned after validation.
        """
        action = query.get("action")
        if action == "config":
            return jsonify({"chunk_size": current_app.config["UPLOAD_CHUNK_SIZE"]})
        if action == "start":
            manifest = parser.parse(
                schemas.ChunkSessionForm(), request, location="json"
            )
            files = [manifest["topology"], *manifest["trajectories"]]
            session_id = chunked.create(g.api_user_id, files)
            with workflows.locked(session_id):
                path, state = chunked.load(session_id, g.api_user_id)
                return jsonify(chunked.describe(session_id, path, state)), 201
        if action:
            session_id = query.get("session_id")
            if not session_id:
                abort(400, message="A session_id is required.")
            session_id = workflows.validate_id(session_id)
            with workflows.locked(session_id):
                path, state = chunked.load(session_id, g.api_user_id)
                if action == "status":
                    return jsonify(chunked.describe(session_id, path, state))
                if action == "abort":
                    workflows.remove(path)
                    return jsonify({"ok": True})
                if action == "chunk":
                    if "upload_id" not in query or "index" not in query:
                        abort(400, message="An upload_id and index are required.")
                    chunked.write(
                        path,
                        state,
                        query["upload_id"],
                        query["index"],
                        request.stream,
                        request.content_length,
                    )
                    os.utime(path, None)
                    return jsonify({"ok": True})
                if action == "complete":
                    items = chunked.finish(path, state)
                    names = [item["name"] for item in items]
                    validate_files(path / "files", names)
                    workflow_id = workflows.commit(
                        path,
                        g.api_user_id,
                        {"topology": names[0], "trajectories": names[1:]},
                        workflow_id=session_id,
                    )
                    (workflows.root() / workflow_id / "session.json").unlink(
                        missing_ok=True
                    )
                    return jsonify({"workflow_id": workflow_id}), 201
        files = parser.parse(schemas.UploadForm(), request, location="files")
        storages = [files["topology"], *files["trajectories"]]
        names = chunked.validated_names([item.filename for item in storages])
        staging = workflows.stage()
        try:
            directory = staging / "files"
            for storage, name in zip(storages, names, strict=True):
                storage.save(directory / name)
                if (directory / name).stat().st_size > current_app.config[
                    "MAX_UPLOAD_BYTES"
                ]:
                    abort(413, message=f"{name} exceeds the maximum file size.")
            validate_files(directory, names)
            workflow_id = workflows.commit(
                staging,
                g.api_user_id,
                {"topology": names[0], "trajectories": names[1:]},
            )
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return jsonify({"workflow_id": workflow_id}), 201


@blueprint.route("/upload/<workflow_id>")
class UploadedFiles(MethodView):
    """List a workflow's uploaded files."""

    @api_doc
    @blueprint.response(200, schemas.FileList)
    def get(self, workflow_id):
        """List the files uploaded to a workflow."""
        with workflows.locked(workflow_id):
            path, state = workflows.load(workflow_id, g.api_user_id)
            return {"files": workflows.listing(path, state)}


@blueprint.route("/extract/<workflow_id>")
class Extract(MethodView):
    """Start metadata extraction."""

    @api_doc
    @blueprint.response(202, schemas.Status)
    def post(self, workflow_id):
        """Extract metadata from the uploaded files in the background."""
        with workflows.locked(workflow_id):
            path, state = workflows.load(workflow_id, g.api_user_id)
            editable(path, state)
            return enqueue(path, state, jobs.extract, workflow_id, "extracting")


@blueprint.route("/metadata/<workflow_id>")
class Metadata(MethodView):
    """Upload or download simulation metadata."""

    @api_doc
    @blueprint.response(200, schemas.Status)
    @blueprint.doc(
        requestBody={
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "metadata": {
                                "type": "string",
                                "format": "binary",
                                "description": "The simulation_metadata.json file.",
                            },
                        },
                    }
                },
                "application/json": {
                    "schema": {"type": "object", "additionalProperties": True}
                },
            },
        },
        responses={
            409: {"description": "Successful extraction required or workflow busy"},
            422: {
                "description": "Merged metadata is invalid or extraction is empty; "
                "validation errors include an error heading and details"
            },
        },
    )
    def post(self, workflow_id):
        """Merge uploaded metadata with the last successful extraction.

        Extracted values take precedence. Additional fields are validated
        against the `BioSim schema
        <https://biosim-schema.readthedocs.io/en/latest/schema_intro.html>`_.
        Extracted lists retain their order and length.
        Empty values (null, empty strings, lists and objects) are ignored, so the
        file downloaded from GET can be uploaded with unfilled fields left in.

        Send the JSON either as a `metadata` file (multipart/form-data) or
        directly as an application/json request body.
        """
        try:
            if request.is_json:
                metadata = request.get_json()
            elif "metadata" in request.files:
                metadata = json.load(request.files["metadata"].stream)
            else:
                abort(400, message="Provide a metadata file or a JSON body.")
        except (ValueError, UnicodeDecodeError):
            abort(400, message="The metadata is not valid JSON.")
        if not isinstance(metadata, dict):
            abort(400, message="The metadata must contain a JSON object.")
        metadata.pop("files", None)
        with workflows.locked(workflow_id):
            path, state = workflows.load(workflow_id, g.api_user_id)
            editable(path, state)
            if not state.get("extraction_baseline"):
                abort(
                    409,
                    message="Run extraction successfully before uploading metadata.",
                )
            try:
                with (path / jobs.EXTRACTION_BASELINE_FILENAME).open() as stream:
                    baseline = json.load(stream)
            except FileNotFoundError:
                current_app.logger.warning(
                    "Extraction baseline missing for workflow %s", workflow_id
                )
                abort(409, message="Extraction baseline missing; run extraction again.")
            if not has_extracted_value(baseline):
                abort(422, message="Extraction produced no comparable metadata.")
            metadata = prune_empty(merge_extracted_metadata(baseline, metadata))
            try:
                validate_metadata(
                    convert_populated_metadata_units(metadata),
                    current_app.config["BIOSIM_SCHEMA_PATH"],
                    strict=True,
                )
            except (UnitConversionError, MetadataValidationError) as exc:
                abort(422, message=exc.heading, errors=exc.errors)
            previous = jobs.metadata_path(path, state).name
            filename = jobs.new_metadata_filename()
            jobs.write_metadata(path, metadata, filename)
            state.update(
                stage="metadata_ready",
                metadata=True,
                metadata_filename=filename,
                error=None,
            )
            workflows.save(path, state)
            jobs.remove_old_metadata(path, previous)
            return workflows.describe(workflow_id, state)

    @api_doc
    @blueprint.doc(
        responses={
            200: {
                "description": "The simulation_metadata.json file",
                "content": {"application/json": {"schema": {"type": "object"}}},
            }
        }
    )
    def get(self, workflow_id):
        """Download the extracted or uploaded simulation_metadata.json.

        Every schema field is included; fields without a value are null or empty
        lists, ready to be filled in. They are ignored when uploaded unfilled.
        """
        with workflows.locked(workflow_id):
            path, state = workflows.load(workflow_id, g.api_user_id)
            if not state["metadata"]:
                abort(404, message="No metadata has been extracted or uploaded.")
            metadata = json.loads(jobs.metadata_path(path, state).read_text())
        return current_app.response_class(
            json.dumps(fill_empty(build_skeleton(), metadata), indent=2),
            mimetype="application/json",
            headers={
                "Content-Disposition": (f'inline; filename="{jobs.METADATA_FILENAME}"')
            },
        )


@blueprint.route("/submit/<workflow_id>")
class Submit(MethodView):
    """Start draft submission."""

    @api_doc
    @blueprint.response(202, schemas.Status)
    def post(self, workflow_id):
        """Create an Invenio draft from the stored metadata and uploaded files."""
        with workflows.locked(workflow_id):
            path, state = workflows.load(workflow_id, g.api_user_id)
            editable(path, state)
            if not state["metadata"]:
                abort(409, message="Extract or upload metadata before submitting.")
            return enqueue(
                path, state, jobs.submit, workflow_id, "submitting", token=g.api_token
            )


@blueprint.route("/status/<workflow_id>")
class WorkflowStatus(MethodView):
    """Report workflow progress."""

    @api_doc
    @blueprint.response(200, schemas.Status)
    def get(self, workflow_id):
        """Get the workflow stage and, once submitted, its Invenio draft ID.

        Stages: uploaded, extracting, metadata_ready, submitting, submitted
        and failed.
        """
        with workflows.locked(workflow_id):
            path, state = workflows.load(workflow_id, g.api_user_id)
            if state["job"] and not jobs.active_job(state):
                idle(path, state)
            result = workflows.describe(workflow_id, state)
            if state.get("submission_progress_id"):
                result["progress"] = jobs.submission_progress(
                    path, state["submission_progress_id"]
                )
            return result


def delete_each(workflow_ids):
    """Delete each of the caller's workflows, reporting failures individually."""
    deleted, failed = [], []
    for workflow_id in dict.fromkeys(workflow_ids):
        try:
            with workflows.locked(workflow_id):
                path, state = workflows.load(workflow_id, g.api_user_id)
                idle(path, state)
                workflows.remove(path)
            deleted.append(workflow_id)
        except HTTPException as exc:
            message = getattr(exc, "data", {}).get("message", exc.description)
            failed.append({"workflow_id": workflow_id, "error": message})
    return {"ok": not failed, "deleted": deleted, "failed": failed}


@blueprint.route("/workflows")
class Workflows(MethodView):
    """List the caller's workflows."""

    @api_doc
    @blueprint.response(200, schemas.WorkflowList)
    def get(self):
        """List active workflows with their creation and update times."""
        return {"workflows": workflows.owned(g.api_user_id)}


@blueprint.route("/delete/<workflow_id>")
class Delete(MethodView):
    """Delete one or several workflows."""

    @api_doc
    @blueprint.response(200, schemas.DeleteResult)
    def delete(self, workflow_id):
        """Delete a workflow, or several given as comma-separated IDs.

        A single ID returns `{"ok": true}` or an error status. With several IDs
        (up to 100), each is handled independently: missing, foreign or running
        workflows are listed in `failed` and the rest are deleted.
        """
        if "," not in workflow_id:
            with workflows.locked(workflow_id):
                path, state = workflows.load(workflow_id, g.api_user_id)
                idle(path, state)
                workflows.remove(path)
            return {"ok": True}
        ids = [item.strip() for item in workflow_id.split(",") if item.strip()]
        if not 0 < len(ids) <= MAX_BULK_DELETE:
            abort(400, message=f"Provide between 1 and {MAX_BULK_DELETE} workflow IDs.")
        return delete_each(ids)


@blueprint.route("/delete")
class DeleteAll(MethodView):
    """Delete every workflow of the caller."""

    @api_doc
    @blueprint.response(200, schemas.DeleteResult)
    def delete(self):
        """Delete all of the caller's workflows.

        Running workflows are listed in `failed` and left in place.
        """
        return delete_each(
            item["workflow_id"] for item in workflows.owned(g.api_user_id)
        )
