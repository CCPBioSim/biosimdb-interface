"""Public API input and output schemas."""

from flask_smorest.fields import Upload
from marshmallow import Schema, fields, validate


class UploadForm(Schema):
    topology = Upload(required=True)
    trajectories = fields.List(Upload(), required=True, validate=validate.Length(min=1))


class UploadQuery(Schema):
    action = fields.Str(
        metadata={"description": "Chunk operation; omit for direct multipart upload."},
        validate=validate.OneOf(
            ["config", "start", "status", "chunk", "complete", "abort"]
        ),
    )
    session_id = fields.Str(metadata={"description": "Temporary upload session ID."})
    upload_id = fields.Str(metadata={"description": "File upload ID for a chunk."})
    index = fields.Int(
        validate=validate.Range(min=0),
        metadata={"description": "Zero-based chunk index."},
    )


class ChunkFile(Schema):
    name = fields.Str(required=True)
    size = fields.Int(required=True)
    hashes = fields.List(fields.Str(), required=True)


class ChunkSessionForm(Schema):
    topology = fields.Nested(ChunkFile, required=True)
    trajectories = fields.List(
        fields.Nested(ChunkFile), required=True, validate=validate.Length(min=1)
    )


class WorkflowSchema(Schema):
    workflow_id = fields.UUID(required=True)


class FileItem(Schema):
    filename = fields.Str(required=True)
    role = fields.Str(required=True)
    size = fields.Int(required=True)


class FileList(Schema):
    files = fields.List(fields.Nested(FileItem), required=True)


class ProgressStep(Schema):
    id = fields.Str(required=True)
    label = fields.Str(required=True)


class SubmissionProgress(Schema):
    steps = fields.List(fields.Nested(ProgressStep), required=True)
    current = fields.Str(allow_none=True)
    pct = fields.Float(allow_none=True)
    detail = fields.Str()


class Status(WorkflowSchema):
    stage = fields.Str(required=True)
    created_at = fields.Str(required=True)
    updated_at = fields.Str(required=True)
    draft_id = fields.Str(allow_none=True)
    record_url = fields.Str(allow_none=True)
    membership = fields.Str(allow_none=True)
    membership_message = fields.Str(allow_none=True)
    progress = fields.Nested(SubmissionProgress, allow_none=True)
    error = fields.Str(allow_none=True)


class WorkflowList(Schema):
    workflows = fields.List(fields.Nested(Status), required=True)


class SuccessSchema(Schema):
    ok = fields.Bool(required=True)


class DeleteFailure(Schema):
    workflow_id = fields.Str(required=True)
    error = fields.Str(required=True)


class DeleteResult(Schema):
    ok = fields.Bool(required=True)
    deleted = fields.List(fields.UUID())
    failed = fields.List(fields.Nested(DeleteFailure))
