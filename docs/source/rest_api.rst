REST API
========

The REST API runs in the existing Flask application alongside the browser
interface. Interactive documentation is available at ``/api/docs`` and the
OpenAPI document at ``/api/openapi.json``; prepend ``APPLICATION_BASE`` if
configured. Swagger UI assets are served locally. The API does not publish
records.

Each request requires ``Authorization: Bearer <token>``, where the token is
for the configured Invenio instance and can access ``/me`` and create drafts.
Swagger's **Authorize** button accepts this token. Keep it out of scripts,
logs and shell history; use HTTPS. Every workflow and job is accessible only
to the Invenio user who created it.

The token can be created by logging into the Invenio instance (e.g.
data-collections.psdi.ac.uk or zenodo.org), click on your profile >
Applications > Personal access tokens, + New token.

Workflow
--------

A workflow is created by uploading files; there is no separate create step.
In Swagger UI, authorize, then use ``POST /api/upload``, which shows the
topology and trajectory file pickers. Swagger sends these files in chunks,
shows upload progress, and validates them before returning a workflow ID in a
copyable field. The copy button uses the browser clipboard; the field can also
be selected manually.
If interrupted, select the same files and upload again to resume. The browser
checks the selected files against per-chunk SHA-256 fingerprints before
resuming. Fingerprinting reads each file before upload; it may take a while.
The browser stores the temporary session ID locally, not the bearer token.

.. list-table::
   :header-rows: 1

   * - Endpoint
     - Purpose
   * - ``POST /api/upload``
     - Direct multipart upload of ``topology`` and one or more ``trajectories``.
       This remains available to API clients and does not support resumption.
       Swagger uses chunked requests to the same endpoint instead. All files
       are validated with MDAnalysis before a ``workflow_id`` is returned.
   * - ``GET /api/upload/{workflow_id}``
     - Lists the uploaded files with role and size.
   * - ``POST /api/extract/{workflow_id}``
     - Starts metadata extraction as a background job (HTTP 202).
   * - ``POST /api/metadata/{workflow_id}``
     - Uploads a ``simulation_metadata.json`` file (multipart field
       ``metadata``) to edit the extracted metadata. Requires successful
       extraction; extracted values take precedence. See Metadata validation below.
       The server-controlled ``files`` key is ignored.
   * - ``GET /api/metadata/{workflow_id}``
     - Returns ``simulation_metadata.json``.
   * - ``POST /api/submit/{workflow_id}``
     - Starts a background job that creates the Invenio draft from the uploaded
       files and metadata (HTTP 202).
   * - ``GET /api/status/{workflow_id}``
     - Returns the stage, timestamps, any error, and the ``draft_id`` and
       ``record_url`` once submitted. Submission status also includes the
       community ``membership`` and ``membership_message``, and ``progress``
       with the current step, its fraction (0 to 1, or null), detail and steps.
   * - ``DELETE /api/delete/{workflow_id}``
     - Deletes the workflow and all its content.
   * - ``GET /api/workflows``
     - Lists the caller's active workflows with ``created_at`` and
       ``updated_at`` (ISO 8601, UTC).

Stages are ``uploaded``, ``extracting``, ``metadata_ready``, ``submitting``,
``submitted`` and ``failed``. Extraction and submission run as background jobs;
poll ``/api/status/{workflow_id}``. In Swagger, extraction and submission status
are checked automatically. During submission, each file's transfer percentage
is shown when available; other steps, including submission for community
review, use an indeterminate bar rather than an estimated percentage. When
submission completes, Swagger provides a link to the Invenio draft. An invited
user should check their email or **Invenio > My dashboard > Requests** to accept
the community membership invitation. Before
retrying a failed submission, check the Invenio dashboard and server logs for
an existing draft. A workflow cannot be modified or deleted while a job is
active (HTTP 409).

Example::

   curl -H "Authorization: Bearer <token>" -F topology=@top.gro \
        -F trajectories=@traj1.xtc -F trajectories=@traj2.xtc \
        http://localhost/biosimdb/api/upload
   curl -X POST -H "Authorization: Bearer <token>" \
        http://localhost/biosimdb/api/extract/<workflow_id>
   # Wait for the extraction status to become metadata_ready.
   curl -H "Authorization: Bearer <token>" \
        http://localhost/biosimdb/api/status/<workflow_id>
   curl -H "Authorization: Bearer <token>" \
        http://localhost/biosimdb/api/metadata/<workflow_id> \
        -o simulation_metadata.json
   curl -X POST -H "Authorization: Bearer <token>" \
        -F metadata=@simulation_metadata.json \
        http://localhost/biosimdb/api/metadata/<workflow_id>
   curl -X POST -H "Authorization: Bearer <token>" \
        http://localhost/biosimdb/api/submit/<workflow_id>

After a successful submission the uploaded files are deleted, since they now
belong to the Invenio draft; the workflow record, status and ``draft_id`` are
kept until the workflow expires (see below) or is deleted. The draft is
prepared for community review; the review is not submitted and nothing is
published. ``membership`` reports whether the user was already a member, was
invited, has an invitation pending, or the invitation failed. Do not
automatically retry an ambiguous submission: a draft might already exist. A 503
when starting a job means its outcome is unknown; check the status first.

Metadata validation
-------------------

Run ``POST /api/extract/{workflow_id}`` and wait for successful completion
before uploading metadata. Older workflows without a saved extraction baseline
must extract again. Starting another extraction invalidates the previous
baseline; if it fails, run extraction successfully before uploading metadata.
HTTP 409 indicates that extraction is required or the workflow is busy.

The server merges the upload with the extraction baseline. Concrete extracted
values replace conflicting uploaded values and fill missing fields. Additional
user-supplied fields, including fields inside extracted objects, are retained.
Extracted lists retain the baseline's order and length; fields in uploaded list
objects are merged by position, and additional list entries are discarded.
Do not reorder those objects when editing them. The merged metadata is
unit-normalized for strict BioSim schema validation; invalid manual fields or
an empty baseline with no comparable values return HTTP 422. Rejected uploads
and failed extractions do not replace previously accepted metadata. Use
``GET /api/metadata/{workflow_id}`` to inspect the saved merged result.

For unit-conversion or schema-validation failures, the HTTP 422 JSON response
includes an ``error`` heading and a ``details`` list from the same validators
used by the web interface. For example::

   {"error": "Invalid metadata", "details": ["title is required"]}

Unit conversion runs before schema validation, so conversion errors must be
resolved first. Other failures, such as an empty extraction baseline, return
an explanatory ``error`` without a ``details`` list.

Extracted fields describe the files as they were at extraction time, but this
merge cannot prove file identity: different files may produce the same
extracted values. Fields the extractor cannot produce cannot be checked, and
the process assumes workflow files remain unchanged on shared storage after
extraction.

Chunked uploads for API clients
-------------------------------

Clients can use the same chunk protocol as Swagger instead of a multipart
request:

1. ``POST /api/upload?action=config`` returns ``chunk_size`` in bytes.
2. Split each file into chunks of that size and calculate a lowercase SHA-256
   digest for each chunk. ``POST /api/upload?action=start`` with JSON
   containing ``topology`` and a nonempty ``trajectories`` list. Each file
   object contains ``name``, ``size`` in bytes and ``hashes`` (the ordered
   list of chunk digests). The response contains a temporary ``session_id``
   and an ``upload_id`` for each file.
3. Send each chunk as ``application/octet-stream`` to
   ``POST /api/upload?action=chunk&session_id=<id>&upload_id=<id>&index=<n>``.
   Indexing starts at zero; all chunks must have exactly the declared length.
   The server verifies each digest before acknowledging the chunk.
4. To resume, call ``POST /api/upload?action=status&session_id=<id>`` and send
   only indices not listed in each file's ``received`` array. Recalculate and
   compare the file's chunk fingerprints with the original manifest first.
5. Once all files are present, call
   ``POST /api/upload?action=complete&session_id=<id>``. This validates the
   topology and trajectories together, creates the workflow and returns its
   ``workflow_id``. The session ID is also the workflow ID, allowing the
   client to check ``GET /api/status/{session_id}`` if the completion response
   was lost. Delete an incomplete session with
   ``POST /api/upload?action=abort&session_id=<id>``.

Incomplete sessions are private to the authenticated user and expire after
``WORKFLOW_TTL_SECONDS`` of inactivity when the cleanup command runs. They are
not listed as workflows. Use HTTPS for Swagger's browser fingerprinting and
authentication (localhost is also supported).

Deployment
----------

The web process and a separate RQ worker use the same application image and
shared filesystem. The worker command is::

   rq worker --url "$REDIS_URL" biosimdb

Both need the same application configuration, schema files, ``REDIS_URL``, and
``UPLOAD_FOLDER`` mounted at the same path. Redis stores queue and result
state. The local Compose example supplies a worker, Redis and the existing shared
volume; it is not a production security configuration.

Run ``flask --app biosimdb_interface cleanup-api-workflows`` periodically
with the same configuration and shared volume, for example as a Kubernetes
CronJob. It removes inactive workflows after ``WORKFLOW_TTL_SECONDS`` of
inactivity (default four hours), including submitted workflows and their
draft IDs, and any abandoned credentials or incomplete uploads. Active
jobs are not intentionally removed. Job queue and result retention use the same
TTL; ``API_JOB_TIMEOUT`` controls the job execution timeout in seconds (default
24 hours). Credentials are kept in mode-0600 files only while needed and are
deleted after the job or by cleanup; tokens are not placed in Redis job
arguments. Restrict access to the shared filesystem and backups, and use
short-lived tokens that remain valid for the duration of a submission.
If Redis loses a job's state, the workflow may remain locked until the queue TTL
and job timeout have elapsed, to avoid deleting files still in use.

``MAX_UPLOAD_BYTES`` limits each file and ``API_MAX_WORKFLOW_BYTES`` limits the
multipart request or the combined declared chunked file sizes (both default to
200 GiB). ``UPLOAD_CHUNK_SIZE`` controls the chunk size (default 32 MiB). Set appropriate
smaller limits for the deployment. These limits are not per-user quotas:
enforce user, rate and storage quotas at the deployment boundary.

For Kubernetes, expose only Flask through the existing Service and Ingress,
and deploy workers separately. Use shared persistent storage that supports
cross-pod file locking, mounted at the same path for web, worker and cleanup
pods; a suitable ReadWriteMany volume is one option. Ensure the container's
non-root user can write it. Set ingress request-size and timeout limits to allow the largest upload. Protect Redis with network controls, credentials and TLS as
appropriate; use persistent Redis storage and a suitable backup/recovery
policy. Do not expose Redis publicly. If Redis loses job state, stop and
investigate workers and drafts before retrying submissions. Test volume locking,
restart behavior and resource limits in the target cluster before production.
