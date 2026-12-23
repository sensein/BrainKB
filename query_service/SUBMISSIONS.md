# Staged ingestion (submissions)

Implements part of "Ingestion, Part 1: from submission to data in the graph" (BrainKB plans
document, revised 2026-12-09). The older `/api/insert/...` endpoints are unchanged.

Code: `core/ingestion/` (states, checks, storage, pipeline) and `core/routers/submissions.py`.

## Endpoints

| Method and path | Who | What |
|---|---|---|
| POST `/api/submissions` | submitter (write access to the space) | 1 Submit: multipart form with `space_slug`, `graph_iri`, `files`, `human_subjects`, `policy_consent`; optional `validator` (SHACL, Turtle), `provenance` (JSON), `license`, `data_model`, `deidentified`, `approval_reference`, `graph_description`, `revision_of` |
| GET `/api/submissions` | submitter; space owners with `space=<slug>`; admins with `all=true` | list, optionally by `status` |
| GET `/api/submissions/{id}` | submitter, owners of the destination space, admins | status, reports of each step, status history |
| POST `/api/submissions/{id}/respond` | submitter | 6 Respond: `{"answer": "continue" \| "stop", "note": ...}` |
| POST `/api/submissions/{id}/withdraw` | submitter | withdraw during review |
| POST `/api/submissions/{id}/{orphan,unorphan,remove,retry-load,cancel-load}` | admins | 9-13 |

Who sees what: the **submitter** sees and answers their own submissions; the **owners of the
destination space** (directly or through a space above it) see every submission into it, but
don't answer flags; **admins** see all and run the admin actions. Editors and viewers of a space
don't see others' submissions.

## What runs

| Step | State | Implemented |
|---|---|---|
| 2 File check | `checking_file` | UTF-8; the format it claims (.ttl, .jsonld, .nt); parses; JSON-LD remote contexts on the allowed list (checked before parsing, so a disallowed context is never fetched); triples in named graphs refused |
| 3 Screen | `screening` | Rules on literal values and property/class names, never IRIs. Block: secrets, SSN, medical record number, donor/participant name, full date of birth, human-subject data when none was declared. Flag: phone, address/ZIP, partial birth date, exact age > 89, combinations (birth + address/sex). Reports never contain the value. |
| 4a Model validation | `validating_model` | Not yet: submissions with a model are refused at Submit |
| 4b Data validation | `validating_data` | Absolute, well-formed IRIs; typed literals; SHACL if a validator is given; required provenance and license. Then blank nodes get stable IRIs, the collection is built, and data + collection are written to the staging graph |
| 5 Enrich and connect | `connecting` | Not yet: passes through with no suggestions |
| 7 Review | `in_review` | Not yet: spaces have no curated flag, so every submission is non-curated |
| 8 Load | `loading` | One SPARQL update: staging and enrichment graphs added to the destination graph and kept as the delta graph (`/provenance/delta/{id}`, as for the older ingest), then dropped. Loads into one graph run one at a time. A new graph is registered and bound to the space here. Provenance written; search indexing queued |

The pipeline is a queue in the service with an atomic claim in Postgres (like `core/indexing.py`).
On startup, submissions left in a running state are queued again; each step can run again.

## Where things are

- Postgres: `submissions` (the record, reports and responses) and `submission_events` (status history).
- Uploaded files: `SUBMISSION_FILES_DIR` (default `/tmp/brainkb_submissions`), stored by position, never
  by name; deleted when the submission ends; only the sha256 stays. Put it on a volume, or waiting
  submissions lose their files on restart.
- Staging graphs: `https://brainkb.org/staging/{space}/{id}` (and `/enrichment`), a reserved prefix.
- Collection: `https://brainkb.org/space/{space}/collection/{id}`; blank nodes become
  `https://brainkb.org/space/{space}/genid/{id}/...`. Both provisional until the IRI policy is written.

## Settings (environment)

| Variable | Default |
|---|---|
| `SUBMISSION_MAX_BYTES` | 200 MB per submission (document: to be decided) |
| `SUBMISSION_ALLOWED_CONTEXTS` | schema.org and `https://www.w3.org/ns/` (comma-separated; an entry ending in `/` allows everything under it) |
| `SUBMISSION_MINIMAL_PUBLIC_PROVENANCE` | `source,creator` |
| `SUBMISSION_ORPHAN_AFTER_SECONDS` | 30 days |
| `SUBMISSION_FILES_DIR` | `/tmp/brainkb_submissions` |

## Not done yet

- Model submissions and model validation (4a); enrichment suggestions (5); review (7) and a curated flag
  and accepted data models per space; reviewers' read access.
- The submission record in the RDF submissions graph (it is in Postgres only).
- Storage quota per account; caching JSON-LD contexts.
- Deleting a space doesn't yet drop staging graphs of its submissions in progress.
- The collection's data model (its terms are placeholders under `https://brainkb.org/vocab/`).
