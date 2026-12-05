"""Background extraction and submission jobs."""

import json
import os
import shutil
import time
import uuid
from pathlib import Path

from biosim_extractor.metadata.convertpopulated import convert_populated_metadata_units
from biosim_extractor.metadata.validatemetadata import validate_metadata
from flask import current_app
from redis import Redis
from rq import Queue, get_current_job
from rq.exceptions import NoSuchJobError
from rq.job import Job

from ..auth.community_invite import invite_user
from ..core.progress_state import PROGRESS_FILENAME, ProgressReporter
from ..extract.services import extract_files_validate
from ..uploads.to_invenio import prepare_for_invenio
from ..uploads.to_server import cache_extracted_files, extract_uploaded_file_metadata
from ..uploads.utils import SIM_METADATA_FILENAME
from . import workflows

METADATA_FILENAME = SIM_METADATA_FILENAME
EXTRACTION_BASELINE_FILENAME = "extraction_baseline.json"


def submission_progress(path, job_id):
    progress_file = (
        path / f"submission-{workflows.validate_id(job_id)}" / PROGRESS_FILENAME
    )
    try:
        with progress_file.open() as stream:
            return json.load(stream)
    except FileNotFoundError:
        return None


def connection():
    return Redis.from_url(current_app.config["REDIS_URL"])


def queue():
    return Queue("biosimdb", connection=connection())


def active_job(state):
    """Return whether the stored job can still change this workflow."""
    job = state["job"]
    if not job:
        return False
    try:
        rq_job = Job.fetch(job["id"], connection=connection())
    except NoSuchJobError:
        deadline = (
            job["since"]
            + current_app.config["WORKFLOW_TTL_SECONDS"]
            + current_app.config["API_JOB_TIMEOUT"]
            + 60
        )
        return time.time() <= deadline
    return rq_job.get_status(refresh=True).value in {
        "created",
        "queued",
        "started",
        "deferred",
        "scheduled",
    }


def write_metadata(path, metadata, filename=METADATA_FILENAME):
    temporary = path / f".{filename}.tmp"
    with temporary.open("w") as stream:
        json.dump(metadata, stream)
    os.replace(temporary, path / filename)


def metadata_path(path, state):
    return path / state.get("metadata_filename", METADATA_FILENAME)


def new_metadata_filename():
    return f"simulation_metadata-{uuid.uuid4()}.json"


def remove_old_metadata(path, filename):
    try:
        (path / filename).unlink(missing_ok=True)
    except OSError:
        current_app.logger.warning(
            "Could not remove old workflow metadata", exc_info=True
        )


def finish(workflow_id, owner, **changes):
    """Record a job outcome in the workflow state."""
    with workflows.locked(workflow_id):
        path, state = workflows.load(workflow_id, owner)
        state.update(job=None, **changes)
        workflows.save(path, state)
        return path, state


def extract(workflow_id, owner):
    """Extract metadata from the uploaded files."""
    from biosimdb_interface import create_app

    with create_app().app_context():
        with workflows.locked(workflow_id):
            path, state = workflows.load(workflow_id, owner)
        directory = path / "files"
        files = state["files"]
        try:
            result = extract_files_validate(
                str(directory / files["topology"]),
                [str(directory / name) for name in files["trajectories"]],
            )
            with workflows.locked(workflow_id):
                path, state = workflows.load(workflow_id, owner)
                previous = metadata_path(path, state).name
                filename = new_metadata_filename()
                write_metadata(path, result, EXTRACTION_BASELINE_FILENAME)
                write_metadata(path, result, filename)
                state.update(
                    job=None,
                    stage="metadata_ready",
                    metadata=True,
                    metadata_filename=filename,
                    extraction_baseline=True,
                    error=None,
                )
                workflows.save(path, state)
                remove_old_metadata(path, previous)
        except Exception:
            current_app.logger.exception("API extraction job failed")
            finish(
                workflow_id,
                owner,
                stage="failed",
                error="Metadata extraction failed. Check the files and server logs.",
            )


def submit(workflow_id, owner):
    """Create an Invenio draft using a short-lived on-disk credential."""
    from biosimdb_interface import create_app

    job_id = get_current_job().id
    with create_app().app_context():
        with workflows.locked(workflow_id):
            path, state = workflows.load(workflow_id, owner)
        credential = path / f"credential-{job_id}"
        try:
            progress_dir = path / f"submission-{job_id}"
            progress_dir.mkdir(mode=0o700)
            reporter = ProgressReporter(progress_dir)
            reporter.set_steps(
                [{"id": "preparing", "label": "Preparing metadata and files"}]
            )
            reporter.update("preparing", None, "Preparing metadata and files")
            token = credential.read_text(encoding="utf-8")
            directory = str(path / "files")
            files = state["files"]
            metadata = json.loads(metadata_path(path, state).read_text())
            metadata = convert_populated_metadata_units(metadata)
            validate_metadata(
                metadata, current_app.config["BIOSIM_SCHEMA_PATH"], strict=True
            )
            cache_extracted_files(
                directory,
                {
                    "topology": [os.path.join(directory, files["topology"])],
                    "trajectory": [
                        os.path.join(directory, name) for name in files["trajectories"]
                    ],
                },
            )
            metadata["files"] = extract_uploaded_file_metadata(directory)
            with (Path(directory) / METADATA_FILENAME).open("w") as stream:
                json.dump(metadata, stream)
            reporter.set_steps(
                [{"id": "invite", "label": "Checking community membership"}]
            )
            reporter.update("invite", None, "Checking BioSimDB community membership")
            membership = invite_user("biosimdb", token)
            with workflows.locked(workflow_id):
                path, state = workflows.load(workflow_id, owner)
                state["membership"] = membership
                workflows.save(path, state)
            draft_id = prepare_for_invenio(
                metadata, directory, reporter=reporter, access_token=token
            )
            if not draft_id:
                raise RuntimeError("Invenio did not return a draft ID")
            base_url = current_app.config["BASE_URL"].rstrip("/")
            finish(
                workflow_id,
                owner,
                stage="submitted",
                draft_id=draft_id,
                record_url=f"{base_url}/uploads/{draft_id}",
                membership=membership,
                error=None,
            )
            shutil.rmtree(directory, ignore_errors=True)
            Path(directory).mkdir(mode=0o700, exist_ok=True)
        except Exception:
            current_app.logger.exception("API submission job failed")
            finish(
                workflow_id,
                owner,
                stage="failed",
                error="Submission failed; check the Invenio dashboard and server "
                "logs for an existing draft before retrying.",
            )
        finally:
            credential.unlink(missing_ok=True)
