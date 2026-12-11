import copy
import hashlib
import io
import json
import os
import time
from unittest.mock import Mock

import fakeredis
import pytest
from biosim_extractor.metadata.convertpopulated import (
    UnitConversionError,
    convert_populated_metadata_units,
)
from biosim_extractor.metadata.validatemetadata import (
    MetadataValidationError,
    validate_metadata,
)
from biosim_schema.utils.paths import engine_mappings_path, schema_yaml_path
from redis import Redis
from redis.exceptions import RedisError
from rq import SimpleWorker

import biosimdb_interface
from biosimdb_interface.api import jobs, routes, workflows
from biosimdb_interface.extract.services import extract_files_validate
from biosimdb_interface.extract.validation import validate_with_mdanalysis
from biosimdb_interface.uploads import to_invenio

PDB = (
    "ATOM      1  N   ALA A   1       0.000   0.000   0.000  1.00  0.00           N\n"
    "ATOM      2  CA  ALA A   1       1.000   0.000   0.000  1.00  0.00           C\n"
    "END\n"
)
EXTRACTED = {"trajectory": {"trajectory_output": {"frame_count": 1}}}


@pytest.fixture
def api(app, monkeypatch, tmp_path):
    app.config.update(
        UPLOAD_FOLDER=str(tmp_path), API_JOB_TIMEOUT=60, BIOSIM_SCHEMA_PATH=""
    )
    redis_url = os.environ.get("BIOSIMDB_TEST_REDIS_URL")
    redis = Redis.from_url(redis_url) if redis_url else fakeredis.FakeRedis()
    monkeypatch.setattr(jobs, "connection", lambda: redis)
    monkeypatch.setattr(biosimdb_interface, "create_app", lambda: app)

    def me(url, headers, timeout):
        response = Mock(status_code=200)
        token = headers["Authorization"].split()[-1]
        response.json.return_value = {"id": token.removeprefix("token-")}
        return response

    monkeypatch.setattr("biosimdb_interface.api.auth.requests.get", me)
    monkeypatch.setattr(jobs, "extract_files_validate", lambda *_: EXTRACTED)
    monkeypatch.setattr(jobs, "convert_populated_metadata_units", lambda x: x)
    monkeypatch.setattr(jobs, "validate_metadata", lambda *args, **kwargs: None)
    monkeypatch.setattr(jobs, "invite_user", lambda *args: "already_member")
    monkeypatch.setattr(routes, "convert_populated_metadata_units", lambda x: x)
    monkeypatch.setattr(routes, "validate_metadata", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes, "validate_with_mdanalysis", lambda *args: None)
    return app.test_client(), redis


def root(app):
    with app.app_context():
        return workflows.root()


def headers(user="alice"):
    return {"Authorization": f"Bearer token-{user}"}


def work(redis):
    SimpleWorker(["biosimdb"], connection=redis).work(burst=True, with_scheduler=False)


def files(top=b"topology", trajectories=(("traj.xtc", b"trajectory"),)):
    return {
        "topology": (io.BytesIO(top), "top.gro"),
        "trajectories": [(io.BytesIO(data), name) for name, data in trajectories],
    }


def upload(client, user="alice", **kwargs):
    response = client.post(
        "/api/upload",
        data=files(**kwargs),
        headers=headers(user),
        content_type="multipart/form-data",
    )
    assert response.status_code == 201, response.json
    return response.json["workflow_id"]


def status(client, workflow, user="alice"):
    return client.get(f"/api/status/{workflow}", headers=headers(user)).json


def metadata_file(data):
    return {"metadata": (io.BytesIO(json.dumps(data).encode()), "metadata.json")}


def extract_workflow(client, redis, workflow):
    assert client.post(f"/api/extract/{workflow}", headers=headers()).status_code == 202
    work(redis)
    assert status(client, workflow)["stage"] == "metadata_ready"


def test_full_workflow(api, app, monkeypatch):
    client, redis = api
    workflow = upload(
        client,
        trajectories=(("traj1.xtc", b"one"), ("traj2.xtc", b"two")),
    )
    assert status(client, workflow)["stage"] == "uploaded"
    listing = client.get(f"/api/upload/{workflow}", headers=headers()).json
    assert listing["files"] == [
        {"filename": "top.gro", "role": "topology", "size": 8},
        {"filename": "traj1.xtc", "role": "trajectory", "size": 3},
        {"filename": "traj2.xtc", "role": "trajectory", "size": 3},
    ]
    assert client.get(f"/api/metadata/{workflow}", headers=headers()).status_code == 404
    assert client.post(f"/api/submit/{workflow}", headers=headers()).status_code == 409

    response = client.post(f"/api/extract/{workflow}", headers=headers())
    assert response.status_code == 202
    assert response.json["stage"] == "extracting"
    assert client.post(f"/api/extract/{workflow}", headers=headers()).status_code == 409
    assert (
        client.delete(f"/api/delete/{workflow}", headers=headers()).status_code == 409
    )
    work(redis)
    assert status(client, workflow)["stage"] == "metadata_ready"
    extracted = client.get(f"/api/metadata/{workflow}", headers=headers())
    assert extracted.json == EXTRACTED

    edited = client.post(
        f"/api/metadata/{workflow}",
        data=metadata_file({**EXTRACTED, "title": "edited", "files": ["ignored"]}),
        headers=headers(),
        content_type="multipart/form-data",
    )
    assert edited.status_code == 200
    assert client.get(f"/api/metadata/{workflow}", headers=headers()).json == {
        **EXTRACTED,
        "title": "edited",
    }

    submit = Mock(return_value="draft-123")
    monkeypatch.setattr(jobs, "prepare_for_invenio", submit)
    response = client.post(f"/api/submit/{workflow}", headers=headers())
    assert response.status_code == 202
    credentials = list((root(app) / workflow).glob("credential-*"))
    assert credentials[0].stat().st_mode & 0o777 == 0o600
    work(redis)
    done = status(client, workflow)
    assert done["stage"] == "submitted"
    assert done["draft_id"] == "draft-123"
    assert done["membership"] == "already_member"
    assert "already a BioSimDB community member" in done["membership_message"]
    assert done["record_url"].endswith("/uploads/draft-123")
    assert submit.call_args.args[0]["title"] == "edited"
    assert len(submit.call_args.args[0]["files"]) == 3
    assert submit.call_args.kwargs["access_token"] == "token-alice"
    assert not list((root(app) / workflow).glob("credential-*"))
    assert client.get(f"/api/upload/{workflow}", headers=headers()).json["files"] == []
    assert client.post(f"/api/submit/{workflow}", headers=headers()).status_code == 409
    assert (
        client.delete(f"/api/delete/{workflow}", headers=headers()).status_code == 200
    )
    assert client.get(f"/api/status/{workflow}", headers=headers()).status_code == 404


def test_submission_reports_file_progress_and_membership(api, monkeypatch):
    client, redis = api
    workflow = upload(client)
    extract_workflow(client, redis, workflow)
    client.post(
        f"/api/metadata/{workflow}",
        data=metadata_file({**EXTRACTED, "title": "test"}),
        headers=headers(),
        content_type="multipart/form-data",
    )
    monkeypatch.setattr(jobs, "invite_user", lambda *args: "invited")
    snapshots = []

    def transfer(metadata_path, files_path, cancelled, report, access_token):
        assert access_token == "token-alice"
        report("draft", None, "Creating draft")
        report("file:top.gro", 0.4, "Transferring topology")
        snapshots.append(status(client, workflow))
        report("file:top.gro", 1, "Finalising file")
        report("file:traj.xtc", 1, "Finalising file")
        report("file:simulation_metadata.json", 1, "Finalising file")
        report("review", None, "Submitting to the BioSimDB community")
        snapshots.append(status(client, workflow))
        return "draft-123"

    monkeypatch.setattr(to_invenio, "_data_collections_upload", transfer)
    assert client.post(f"/api/submit/{workflow}", headers=headers()).status_code == 202
    work(redis)

    assert snapshots[0]["stage"] == "submitting"
    assert snapshots[0]["progress"]["current"] == "file:top.gro"
    assert snapshots[0]["progress"]["pct"] == 0.4
    assert snapshots[0]["membership"] == "invited"
    assert "My dashboard > Requests" in snapshots[0]["membership_message"]
    assert snapshots[1]["progress"]["current"] == "review"
    assert snapshots[1]["progress"]["pct"] is None
    assert "traj.xtc" in [step["id"] for step in snapshots[1]["progress"]["steps"]][3]
    done = status(client, workflow)
    assert done["stage"] == "submitted"
    assert done["progress"]["current"] == "review"
    assert "email" in done["membership_message"]
    assert (
        client.get(f"/api/status/{workflow}", headers=headers("bob")).status_code == 404
    )


def test_submission_retry_does_not_show_old_progress(api, monkeypatch):
    client, redis = api
    workflow = upload(client)
    extract_workflow(client, redis, workflow)
    client.post(
        f"/api/metadata/{workflow}",
        data=metadata_file({**EXTRACTED, "title": "test"}),
        headers=headers(),
        content_type="multipart/form-data",
    )
    monkeypatch.setattr(jobs, "prepare_for_invenio", Mock(side_effect=RuntimeError))
    monkeypatch.setattr(jobs, "invite_user", lambda *args: "invited")
    client.post(f"/api/submit/{workflow}", headers=headers())
    work(redis)
    failed = status(client, workflow)
    assert failed["progress"]["current"] == "invite"
    assert failed["membership"] == "invited"
    assert "My dashboard > Requests" in failed["membership_message"]
    response = client.post(f"/api/submit/{workflow}", headers=headers())
    assert response.status_code == 202
    pending = status(client, workflow)
    assert pending["progress"] is None
    assert pending["membership"] is None


@pytest.mark.parametrize("membership", ["invited", "invite_pending"])
def test_submission_invitation_messages(api, monkeypatch, membership):
    client, redis = api
    workflow = upload(client)
    extract_workflow(client, redis, workflow)
    client.post(
        f"/api/metadata/{workflow}",
        data=metadata_file({**EXTRACTED, "title": "test"}),
        headers=headers(),
        content_type="multipart/form-data",
    )
    monkeypatch.setattr(jobs, "invite_user", lambda *args: membership)
    monkeypatch.setattr(jobs, "prepare_for_invenio", Mock(return_value="draft-123"))
    assert client.post(f"/api/submit/{workflow}", headers=headers()).status_code == 202
    work(redis)
    result = status(client, workflow)
    assert result["membership"] == membership
    assert "email" in result["membership_message"]
    assert "Invenio > My dashboard > Requests" in result["membership_message"]
    assert "accept" in result["membership_message"]


def test_upload_validates_real_files_and_creates_nothing_on_failure(
    api, app, monkeypatch
):
    client, _ = api
    monkeypatch.undo()
    monkeypatch.setattr(jobs, "connection", lambda: None)
    monkeypatch.setattr(
        "biosimdb_interface.api.auth.requests.get",
        lambda *args, **kwargs: Mock(status_code=200, json=lambda: {"id": "alice"}),
    )
    bad = client.post(
        "/api/upload",
        data=files(top=b"not a topology", trajectories=(("traj.bogus", b"nope"),)),
        headers=headers(),
        content_type="multipart/form-data",
    )
    assert bad.status_code == 422
    assert "could not be read" in bad.json["error"]
    assert str(app.config["UPLOAD_FOLDER"]) not in bad.json["error"]
    assert client.get("/api/workflows", headers=headers()).json == {"workflows": []}
    assert not [p for p in root(app).iterdir() if p.name != ".locks"]

    data = {
        "topology": (io.BytesIO(PDB.encode()), "top.pdb"),
        "trajectories": [(io.BytesIO(PDB.encode()), "traj.pdb")],
    }
    good = client.post(
        "/api/upload", data=data, headers=headers(), content_type="multipart/form-data"
    )
    assert good.status_code == 201


def test_upload_rejects_bad_requests(api, app):
    client, _ = api
    post = lambda data: client.post(  # noqa: E731
        "/api/upload", data=data, headers=headers(), content_type="multipart/form-data"
    )
    assert post({"topology": (io.BytesIO(b"x"), "top.gro")}).status_code == 422
    assert client.post("/api/upload").status_code == 401
    same = files(trajectories=(("top.gro", b"x"),))
    assert post(same).status_code == 400
    reserved = files(trajectories=(("simulation_metadata.json", b"x"),))
    assert post(reserved).status_code == 400
    app.config["MAX_UPLOAD_BYTES"] = 5
    assert post(files()).status_code == 413
    app.config.update(MAX_UPLOAD_BYTES=100, API_MAX_WORKFLOW_BYTES=5)
    assert post(files()).status_code == 413
    assert client.get("/api/workflows", headers=headers()).json == {"workflows": []}
    assert not [p for p in root(app).iterdir() if p.name != ".locks"]


def test_metadata_validation_and_json(api, monkeypatch):
    client, redis = api
    workflow = upload(client)
    url = f"/api/metadata/{workflow}"
    post = lambda data: client.post(  # noqa: E731
        url, data=data, headers=headers(), content_type="multipart/form-data"
    )
    assert post({"metadata": (io.BytesIO(b"{"), "m.json")}).status_code == 400
    assert post({"metadata": (io.BytesIO(b"[]"), "m.json")}).status_code == 400
    extract_workflow(client, redis, workflow)
    error = MetadataValidationError(["title is required"], "Invalid metadata")

    def invalid(*args, **kwargs):
        raise error

    monkeypatch.setattr(routes, "validate_metadata", invalid)
    rejected = post(metadata_file({}))
    assert rejected.status_code == 422
    assert rejected.json["error"] == "Invalid metadata"
    assert rejected.json["details"] == ["title is required"]
    assert client.get(url, headers=headers()).json == EXTRACTED
    assert status(client, workflow)["stage"] == "metadata_ready"

    def invalid_units(*args, **kwargs):
        raise UnitConversionError(["unknown unit"])

    monkeypatch.setattr(routes, "convert_populated_metadata_units", invalid_units)
    rejected = post(metadata_file({}))
    assert rejected.status_code == 422
    assert rejected.json == {
        "error": "Unit conversion failed:",
        "details": ["unknown unit"],
    }


def test_metadata_requires_successful_extraction_and_preserves_prior_metadata(
    api, monkeypatch
):
    client, redis = api
    workflow = upload(client)
    url = f"/api/metadata/{workflow}"

    def post(data):
        return client.post(url, data=metadata_file(data), headers=headers())

    assert post(EXTRACTED).status_code == 409
    extract_workflow(client, redis, workflow)
    accepted = {**EXTRACTED, "title": "User title"}
    assert post(accepted).status_code == 200
    assert post({"title": "User title"}).status_code == 200
    assert client.get(url, headers=headers()).json == accepted
    changed = copy.deepcopy(accepted)
    changed["trajectory"]["trajectory_output"]["frame_count"] = 2
    assert post(changed).status_code == 200
    assert client.get(url, headers=headers()).json == accepted

    def fail_extraction(*args):
        raise RuntimeError("extraction failed")

    monkeypatch.setattr(jobs, "extract_files_validate", fail_extraction)
    assert client.post(f"/api/extract/{workflow}", headers=headers()).status_code == 202
    assert post(accepted).status_code == 409
    work(redis)
    assert status(client, workflow)["stage"] == "failed"
    assert post(accepted).status_code == 409
    assert client.get(url, headers=headers()).json == accepted
    monkeypatch.setattr(jobs, "extract_files_validate", lambda *_: EXTRACTED)
    extract_workflow(client, redis, workflow)
    assert post(accepted).status_code == 200


def test_metadata_merges_extracted_values_and_ordered_lists(api, monkeypatch):
    client, redis = api
    workflow = upload(client)
    baseline = {
        "composition": {
            "molecule_ID": [
                {"count": 2, "length": {"value": 1.0, "value_unit": "nm"}},
                {"count": 3},
            ]
        },
        "box": {"vector_value": [1.0, 2.0], "value_unit": "nm"},
        "forces": False,
    }
    monkeypatch.setattr(jobs, "extract_files_validate", lambda *_: baseline)
    monkeypatch.setattr(
        routes, "convert_populated_metadata_units", convert_populated_metadata_units
    )
    extract_workflow(client, redis, workflow)
    edited = copy.deepcopy(baseline)
    edited["composition"]["molecule_ID"][0]["length"] = {
        "value": 10.0001,
        "value_unit": "Å",
    }
    edited["composition"]["molecule_ID"][0]["description"] = "User annotation"
    edited["composition"]["molecule_ID"].append({"count": 999})
    edited["box"] = {"vector_value": [10, 20], "value_unit": "Å"}
    edited["forces"] = 0
    edited["title"] = "User title"
    url = f"/api/metadata/{workflow}"

    def post(data):
        return client.post(url, data=metadata_file(data), headers=headers())

    assert post(edited).status_code == 200
    expected = copy.deepcopy(baseline)
    expected["composition"]["molecule_ID"][0]["description"] = "User annotation"
    expected["title"] = "User title"
    assert client.get(url, headers=headers()).json == expected

    shortened = {"composition": {"molecule_ID": [{"description": "First"}]}}
    assert post(shortened).status_code == 200
    expected = copy.deepcopy(baseline)
    expected["composition"]["molecule_ID"][0]["description"] = "First"
    assert client.get(url, headers=headers()).json == expected
    assert post({"composition": "invalid", "box": None}).status_code == 200
    assert client.get(url, headers=headers()).json == baseline


def test_extraction_state_save_failure_preserves_accepted_metadata(
    api, app, monkeypatch
):
    client, redis = api
    workflow = upload(client)
    extract_workflow(client, redis, workflow)
    url = f"/api/metadata/{workflow}"
    accepted = {**EXTRACTED, "title": "Keep this metadata"}
    assert (
        client.post(url, data=metadata_file(accepted), headers=headers()).status_code
        == 200
    )
    assert client.post(f"/api/extract/{workflow}", headers=headers()).status_code == 202

    original_save = workflows.save

    def fail_commit(path, state):
        if state["stage"] == "metadata_ready":
            raise OSError("simulated state save failure")
        original_save(path, state)

    monkeypatch.setattr(workflows, "save", fail_commit)
    work(redis)
    assert status(client, workflow)["stage"] == "failed"
    assert client.get(url, headers=headers()).json == accepted
    assert (
        client.post(url, data=metadata_file(accepted), headers=headers()).status_code
        == 409
    )


def test_legacy_workflow_requires_new_extraction(api, app):
    client, redis = api
    workflow = upload(client)
    extract_workflow(client, redis, workflow)
    url = f"/api/metadata/{workflow}"
    with app.app_context(), workflows.locked(workflow):
        path, state = workflows.load(workflow, "alice")
        jobs.metadata_path(path, state).rename(path / jobs.METADATA_FILENAME)
        state.pop("metadata_filename")
        state.pop("extraction_baseline")
        workflows.save(path, state)
    assert client.get(url, headers=headers()).json == EXTRACTED
    assert (
        client.post(url, data=metadata_file(EXTRACTED), headers=headers()).status_code
        == 409
    )
    extract_workflow(client, redis, workflow)
    assert (
        client.post(url, data=metadata_file(EXTRACTED), headers=headers()).status_code
        == 200
    )


def test_metadata_rejects_empty_or_missing_baseline(api, app, monkeypatch):
    client, redis = api
    workflow = upload(client)
    url = f"/api/metadata/{workflow}"
    monkeypatch.setattr(jobs, "extract_files_validate", lambda *_: {"empty": []})
    extract_workflow(client, redis, workflow)
    assert (
        client.post(
            url, data=metadata_file({"empty": []}), headers=headers()
        ).status_code
        == 422
    )
    path = root(app) / workflow
    (path / jobs.EXTRACTION_BASELINE_FILENAME).unlink()
    missing = client.post(url, data=metadata_file({"empty": []}), headers=headers())
    assert missing.status_code == 409


def test_real_extracted_metadata_overwrites_changes_and_validates_manual_fields(
    api, app, monkeypatch
):
    client, redis = api
    app.config.update(
        ENGINE_MAPPING_SCHEMA_PATH=str(engine_mappings_path()),
        BIOSIM_SCHEMA_PATH=str(schema_yaml_path()),
    )
    monkeypatch.setattr(jobs, "extract_files_validate", extract_files_validate)
    monkeypatch.setattr(routes, "validate_with_mdanalysis", validate_with_mdanalysis)
    monkeypatch.setattr(
        routes, "convert_populated_metadata_units", convert_populated_metadata_units
    )
    monkeypatch.setattr(routes, "validate_metadata", validate_metadata)
    response = client.post(
        "/api/upload",
        data={
            "topology": (io.BytesIO(PDB.encode()), "top.pdb"),
            "trajectories": [(io.BytesIO(PDB.encode()), "traj.pdb")],
        },
        headers=headers(),
    )
    assert response.status_code == 201
    workflow = response.json["workflow_id"]
    extract_workflow(client, redis, workflow)
    url = f"/api/metadata/{workflow}"
    extracted = client.get(url, headers=headers()).json
    assert extracted["trajectory"]["trajectory_output"]["frame_count"] == 1
    assert extracted["settings"]["integrator"]["time_step"] == {
        "value": None,
        "value_unit": None,
    }
    assert extracted["compute"]["hardware"]["node_count"] is None
    assert "files" not in extracted
    assert (
        client.post(url, data=metadata_file(extracted), headers=headers()).status_code
        == 200
    )
    (stored_file,) = (root(app) / workflow).glob("simulation_metadata-*.json")
    stored = json.loads(stored_file.read_text())
    assert "settings" not in stored
    assert "None" not in str(stored)
    extracted["trajectory"]["trajectory_output"]["frame_count"] = 2
    assert (
        client.post(url, data=metadata_file(extracted), headers=headers()).status_code
        == 200
    )
    saved = client.get(url, headers=headers()).json
    assert saved["trajectory"]["trajectory_output"]["frame_count"] == 1
    extracted["not_a_biosim_schema_field"] = "invalid"
    rejected = client.post(url, data=metadata_file(extracted), headers=headers())
    assert rejected.status_code == 422
    assert rejected.json["error"]
    assert rejected.json["details"]
    assert client.get(url, headers=headers()).json == saved


def test_metadata_accepts_pasted_json(api, app):
    client, redis = api
    workflow = upload(client)
    extract_workflow(client, redis, workflow)
    url = f"/api/metadata/{workflow}"
    edited = {**EXTRACTED, "title": "pasted"}
    response = client.post(url, json=edited, headers=headers())
    assert response.status_code == 200, response.json
    assert client.get(url, headers=headers()).json == edited
    bad = {"Content-Type": "application/json", **headers()}
    assert client.post(url, data="{", headers=bad).status_code == 400
    assert client.post(url, json=[], headers=headers()).status_code == 400
    assert client.post(url, headers=headers()).status_code == 400
    assert client.get(url, headers=headers()).json == edited


def test_delete_several_and_all_workflows(api, app):
    client, redis = api
    first, second, busy = upload(client), upload(client), upload(client)
    other = upload(client, user="bob")
    client.post(f"/api/extract/{busy}", headers=headers())
    missing = "00000000-0000-4000-8000-000000000000"
    ids = ",".join([first, second, first, busy, other, missing, "bad"])
    response = client.delete(f"/api/delete/{ids}", headers=headers())
    assert response.status_code == 200, response.json
    assert response.json["ok"] is False
    assert response.json["deleted"] == [first, second]
    assert {item["workflow_id"] for item in response.json["failed"]} == {
        busy,
        other,
        missing,
        "bad",
    }
    assert not (root(app) / first).exists()
    assert (root(app) / busy).exists() and (root(app) / other).exists()
    too_many = ",".join([missing] * 101)
    assert (
        client.delete(f"/api/delete/{too_many}", headers=headers()).status_code == 400
    )

    work(redis)
    everything = client.delete("/api/delete", headers=headers())
    assert everything.status_code == 200
    assert everything.json == {"ok": True, "deleted": [busy], "failed": []}
    assert client.get("/api/workflows", headers=headers()).json == {"workflows": []}
    assert (root(app) / other).exists()
    assert client.delete("/api/delete").status_code == 401


def test_authentication_and_isolation(api):
    client, redis = api
    assert client.get("/api/workflows").status_code == 401
    workflow = upload(client)
    for method, path in [
        ("get", f"/api/upload/{workflow}"),
        ("post", f"/api/extract/{workflow}"),
        ("get", f"/api/metadata/{workflow}"),
        ("post", f"/api/submit/{workflow}"),
        ("get", f"/api/status/{workflow}"),
        ("delete", f"/api/delete/{workflow}"),
    ]:
        response = getattr(client, method)(path, headers=headers("bob"))
        assert response.status_code == 404, path
    extract_workflow(client, redis, workflow)
    assert (
        client.post(
            f"/api/metadata/{workflow}",
            data=metadata_file(EXTRACTED),
            headers=headers("bob"),
        ).status_code
        == 404
    )
    assert client.get("/api/status/not-a-uuid", headers=headers()).status_code == 404
    assert client.get("/api/workflows", headers=headers("bob")).json == {
        "workflows": []
    }


def test_workflow_listing(api):
    client, _ = api
    first = upload(client)
    time.sleep(0.01)
    second = upload(client)
    items = client.get("/api/workflows", headers=headers()).json["workflows"]
    assert [item["workflow_id"] for item in items] == [second, first]
    assert items[0]["stage"] == "uploaded"
    assert items[0]["created_at"] >= items[1]["created_at"]
    assert items[0]["created_at"].endswith("+00:00")


def test_failed_extraction_can_be_retried(api, monkeypatch):
    client, redis = api

    def broken(*args):
        raise RuntimeError("secret server detail")

    monkeypatch.setattr(jobs, "extract_files_validate", broken)
    workflow = upload(client)
    client.post(f"/api/extract/{workflow}", headers=headers())
    work(redis)
    failed = status(client, workflow)
    assert failed["stage"] == "failed"
    assert "secret" not in failed["error"]
    monkeypatch.setattr(jobs, "extract_files_validate", lambda *_: {"title": "ok"})
    assert client.post(f"/api/extract/{workflow}", headers=headers()).status_code == 202
    work(redis)
    assert status(client, workflow)["stage"] == "metadata_ready"


def test_failed_submission_keeps_files_and_removes_token(api, app, monkeypatch):
    client, redis = api
    workflow = upload(client)
    extract_workflow(client, redis, workflow)
    client.post(
        f"/api/metadata/{workflow}",
        data=metadata_file({**EXTRACTED, "title": "x"}),
        headers=headers(),
        content_type="multipart/form-data",
    )
    monkeypatch.setattr(jobs, "prepare_for_invenio", Mock(return_value=None))
    client.post(f"/api/submit/{workflow}", headers=headers())
    work(redis)
    failed = status(client, workflow)
    assert failed["stage"] == "failed"
    assert failed["draft_id"] is None
    assert not list((root(app) / workflow).glob("credential-*"))
    assert (
        len(client.get(f"/api/upload/{workflow}", headers=headers()).json["files"]) == 2
    )


def test_lost_job_is_reported_failed_after_deadline(api, app):
    client, _ = api
    workflow = upload(client)
    client.post(f"/api/extract/{workflow}", headers=headers())
    path = root(app) / workflow
    state = json.loads((path / "state.json").read_text())
    state["job"]["since"] = 0
    (path / "state.json").write_text(json.dumps(state))
    from rq.job import Job

    Job.fetch(state["job"]["id"], connection=jobs.connection()).delete()
    assert status(client, workflow)["stage"] == "failed"
    assert (
        client.delete(f"/api/delete/{workflow}", headers=headers()).status_code == 200
    )


def test_enqueue_failure_is_reported(api, monkeypatch):
    client, _ = api
    workflow = upload(client)

    class Broken:
        def enqueue_call(self, *args, **kwargs):
            raise RedisError("down")

    monkeypatch.setattr(jobs, "queue", lambda: Broken())
    response = client.post(f"/api/extract/{workflow}", headers=headers())
    assert response.status_code == 503
    assert "Check the workflow status" in response.json["error"]
    assert status(client, workflow)["stage"] == "extracting"


def test_cleanup_respects_active_jobs(api, app):
    client, redis = api
    workflow = upload(client)
    client.post(f"/api/extract/{workflow}", headers=headers())
    state = root(app) / workflow / "state.json"
    os.utime(state, (1, 1))
    assert app.test_cli_runner().invoke(args=["cleanup-api-workflows"]).exit_code == 0
    assert state.exists()
    work(redis)
    os.utime(state, (1, 1))
    assert app.test_cli_runner().invoke(args=["cleanup-api-workflows"]).exit_code == 0
    assert not state.exists()


def test_swagger_uses_local_assets_and_documents_files(api):
    client, _ = api
    assert client.get("/api/docs").status_code == 200
    assert client.get("/api/swagger-assets/swagger-ui-bundle.js").status_code == 200
    spec = client.get("/api/openapi.json").json
    assert set(spec["paths"]) == {
        "/api/upload",
        "/api/upload/{workflow_id}",
        "/api/extract/{workflow_id}",
        "/api/metadata/{workflow_id}",
        "/api/submit/{workflow_id}",
        "/api/status/{workflow_id}",
        "/api/delete",
        "/api/delete/{workflow_id}",
        "/api/workflows",
    }
    body = spec["paths"]["/api/upload"]["post"]["requestBody"]["content"]
    schema = body["multipart/form-data"]["schema"]
    if "$ref" in schema:
        schema = spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
    properties = schema["properties"]
    assert properties["topology"]["format"] == "binary"
    assert properties["trajectories"]["type"] == "array"
    metadata_post = spec["paths"]["/api/metadata/{workflow_id}"]["post"]
    assert "Extracted values take precedence" in metadata_post["description"]
    assert "details" in metadata_post["responses"]["422"]["description"]


def test_chunked_upload_resumes_and_validates(api, app, monkeypatch):
    client, redis = api
    app.config["UPLOAD_CHUNK_SIZE"] = 4
    content = [b"topology", b"trajectory"]

    def item(name, data):
        return {
            "name": name,
            "size": len(data),
            "hashes": [
                hashlib.sha256(data[i : i + 4]).hexdigest()
                for i in range(0, len(data), 4)
            ],
        }

    manifest = {
        "topology": item("top.gro", content[0]),
        "trajectories": [item("traj.xtc", content[1])],
    }
    response = client.post("/api/upload?action=start", json=manifest, headers=headers())
    assert response.status_code == 201, response.json
    session = response.json
    sid = session["session_id"]
    url = f"/api/upload?session_id={sid}"
    assert client.get("/api/workflows", headers=headers()).json == {"workflows": []}
    assert (
        client.post(f"{url}&action=status", headers=headers("bob")).status_code == 404
    )
    assert client.post(f"{url}&action=complete", headers=headers()).status_code == 409
    ids = [f["upload_id"] for f in session["files"]]
    assert (
        client.post(
            f"{url}&action=chunk&upload_id={ids[0]}&index=0",
            data=b"bad!",
            headers=headers(),
        ).status_code
        == 422
    )
    assert (
        client.post(f"{url}&action=status", headers=headers()).json["files"][0][
            "received"
        ]
        == []
    )

    for data, upload_id in zip(content, ids, strict=True):
        for index, start in enumerate(range(0, len(data), 4)):
            part = data[start : start + 4]
            assert (
                client.post(
                    f"{url}&action=chunk&upload_id={upload_id}&index={index}",
                    data=part,
                    headers=headers(),
                ).status_code
                == 200
            )
    resumed = client.post(f"{url}&action=status", headers=headers()).json
    assert resumed["files"][0]["received"] == [0, 1]
    assert (
        client.post(
            f"{url}&action=chunk&upload_id={ids[0]}&index=0",
            data=b"evil",
            headers=headers(),
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"{url}&action=chunk&upload_id={ids[0]}&index=0",
            data=b"topo",
            headers=headers(),
        ).status_code
        == 200
    )
    monkeypatch.setattr(routes, "validate_with_mdanalysis", lambda *_: "invalid")
    assert client.post(f"{url}&action=complete", headers=headers()).status_code == 422
    assert client.post(f"{url}&action=status", headers=headers()).status_code == 200
    monkeypatch.setattr(routes, "validate_with_mdanalysis", lambda *_: None)
    completed = client.post(
        f"/api/upload?session_id={sid.upper()}&action=complete", headers=headers()
    )
    assert completed.status_code == 201, completed.json
    workflow = completed.json["workflow_id"]
    assert workflow == sid
    assert (root(app) / workflow / "files" / "top.gro").read_bytes() == content[0]
    assert (root(app) / workflow / "files" / "traj.xtc").read_bytes() == content[1]
    assert status(client, workflow)["stage"] == "uploaded"
    assert client.post(f"/api/extract/{workflow}", headers=headers()).status_code == 202
    work(redis)
    assert status(client, workflow)["stage"] == "metadata_ready"


def test_chunked_manifest_limits_and_session_cleanup(api, app):
    client, _ = api
    app.config.update(
        UPLOAD_CHUNK_SIZE=4, MAX_UPLOAD_BYTES=10, API_MAX_WORKFLOW_BYTES=12
    )

    def item(name, content):
        return {
            "name": name,
            "size": len(content),
            "hashes": [
                hashlib.sha256(content[i : i + 4]).hexdigest()
                for i in range(0, len(content), 4)
            ],
        }

    top = item("top.gro", b"1234")
    trajectory = item("traj.xtc", b"5678")

    def start(first, second):
        return client.post(
            "/api/upload?action=start",
            json={"topology": first, "trajectories": [second]},
            headers=headers(),
        )

    assert start(top, item("top.gro", b"1234")).status_code == 400
    assert start(top, item("simulation_metadata.json", b"1234")).status_code == 400
    assert start(top, {"name": "x", "size": 4, "hashes": ["0"]}).status_code == 400
    assert start(top, item("x", b"123456789")).status_code == 413
    assert client.post("/api/upload?action=config", headers=headers()).json == {
        "chunk_size": 4
    }

    session = start(top, trajectory).json["session_id"]
    path = root(app) / f".incoming-{session}"
    assert path.exists()
    assert (
        client.post(
            f"/api/upload?action=abort&session_id={session}", headers=headers("bob")
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/upload?action=abort&session_id={session}", headers=headers()
        ).status_code
        == 200
    )
    assert not path.exists()

    session = start(top, trajectory).json["session_id"]
    path = root(app) / f".incoming-{session}"
    os.utime(path, (1, 1))
    result = app.test_cli_runner().invoke(args=["cleanup-api-workflows"])
    assert result.exit_code == 0, result.output
    assert not path.exists()


def test_chunked_completion_uses_real_file_validation(api, app, monkeypatch):
    from biosimdb_interface.extract.validation import validate_with_mdanalysis

    client, _ = api
    app.config["UPLOAD_CHUNK_SIZE"] = 1024
    monkeypatch.setattr(routes, "validate_with_mdanalysis", validate_with_mdanalysis)

    def run(top_name, top, traj_name, traj):
        manifest = {
            "topology": {
                "name": top_name,
                "size": len(top),
                "hashes": [hashlib.sha256(top).hexdigest()],
            },
            "trajectories": [
                {
                    "name": traj_name,
                    "size": len(traj),
                    "hashes": [hashlib.sha256(traj).hexdigest()],
                }
            ],
        }
        response = client.post(
            "/api/upload?action=start", json=manifest, headers=headers()
        )
        assert response.status_code == 201
        session = response.json
        for item, data in zip(session["files"], (top, traj), strict=True):
            response = client.post(
                "/api/upload",
                query_string={
                    "action": "chunk",
                    "session_id": session["session_id"],
                    "upload_id": item["upload_id"],
                    "index": 0,
                },
                data=data,
                headers=headers(),
            )
            assert response.status_code == 200
        return client.post(
            "/api/upload",
            query_string={"action": "complete", "session_id": session["session_id"]},
            headers=headers(),
        )

    invalid = run("bad.gro", b"not topology", "bad.dcd", b"trajectory")
    assert invalid.status_code == 422
    assert client.get("/api/workflows", headers=headers()).json == {"workflows": []}
    valid = run("top.pdb", PDB.encode(), "traj.pdb", PDB.encode())
    assert valid.status_code == 201
    assert status(client, valid.json["workflow_id"])["stage"] == "uploaded"
