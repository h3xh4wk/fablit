# Production & Learner Pilot Deployment (SPEC-014 / SPEC-034)

This document describes how Fablit is deployed and operated on Google App Engine (GAE) with durable Datastore practice history and Google Cloud Storage (GCS) artifact storage. It satisfies the deployment documentation requirements of [SPEC-014](specifications/platform/SPEC-014-learner-pilot-deployment.md) (§40) and [SPEC-034](specifications/platform/SPEC-034-google-app-engine-deployment-and-durable-artifact-storage.md) (§16).

---

## 1. Deployment Target

- **Platform:** Google App Engine (Standard Environment)
- **Runtime:** Python 3.12 (`python312`)
- **Persistence:**
  - **Practice History:** Google Cloud Datastore (`practice_history_repository="datastore"`, SPEC-021)
  - **Sketchbook Artifacts:** Google Cloud Storage (`artifact_storage_backend="gcs"`, SPEC-034)
- **Static Assets:** Handled directly via App Engine static file handlers for `/static/`
- **Application Execution:** ASGI application served by `uvicorn` (`app.main:app`)

The platform architecture satisfies all operational requirements:

| Requirement | How it is met |
| --- | --- |
| Stable public URL | `https://<project-id>.appspot.com` (or a custom domain via Cloud Domains) |
| Managed HTTPS / TLS | Google-managed TLS certificates on appspot.com and custom domains |
| Process execution | Standard container instances running `uvicorn app.main:app --host 0.0.0.0 --port $PORT` |
| Practice history persistence | Google Cloud Datastore via `DatastorePracticeHistoryRepository` |
| Durable sketchbook artifacts | Google Cloud Storage via `GCSArtifactStorage` |
| Static asset offloading | Native App Engine static file handlers (`app.yaml`) |
| Observability & logs | Structured JSON logs stream automatically to Google Cloud Logging |
| Zero secrets in source/config | Google Application Default Credentials (ADC) via IAM roles on the App Engine service account |

---

## 2. Required Runtime & Deployment Files

The repository root includes the deployment manifests required by Google Cloud SDK:

- **`app.yaml`**: App Engine deployment manifest (the artifact bucket is pinned here):
  - Runtime: `python312`
  - Entrypoint: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
  - Static file routing: `/static/` routes to `app/static/`
  - Production environment variables (`FABLIT_ENV=production`, `FABLIT_PRACTICE_HISTORY_REPOSITORY=datastore`, `FABLIT_ARTIFACT_STORAGE_BACKEND=gcs`, `FABLIT_ARTIFACT_STORAGE_BUCKET`). The committed manifest pins the App Engine default bucket (`fablit-app.appspot.com`); see §4.
- **`requirements.txt`**: Minimal production dependencies for App Engine buildpacks (FastAPI, Jinja2, Uvicorn, Pydantic, HTTPX, google-cloud-datastore, google-cloud-storage).
- **`.gcloudignore`**: Excludes tests, documentation, caches, virtual environments, and Git metadata from the deployed package.

---

## 3. Storage Architecture

```text
                               Web Browser (Learner)
                                        │
                         HTTPS GET /history/{id}/artifact
                                        │
                                        ▼
                            FastAPI Route (/history)
                                        │
                              Learner Authorization
                            (Cookie-scoped identity)
                                        │
                  ┌─────────────────────┴─────────────────────┐
                  ▼                                           ▼
      DatastorePracticeHistoryRepository              GCSArtifactStorage
                  │                                           │
         Metadata & Completion                      Private Object Stream
                  │                                           │
                  ▼                                           ▼
         Google Cloud Datastore                      Google Cloud Storage
         (PracticeCompletion entity)                 (Private GCS Bucket)
```

### Google Cloud Datastore
- Enabled by `FABLIT_PRACTICE_HISTORY_REPOSITORY=datastore`.
- Learner practice completions are stored as `PracticeCompletion` entities under the learner's namespace.
- Only `learner_id`, `activity_id`, and `completed_at` are indexed. The journey payload (`submission`, `evaluation` and its findings, `feedback`, `reflection`, `stimulus`, `artifact`) is written as non-indexed embedded entities, so Datastore's 1500-byte limit on an indexed string property can never reject a long reflection, response, feedback, or evaluation evidence.
- Stored completions contain only `ArtifactRef` metadata (never binary image payloads).
- The same indexed/non-indexed split applies to the other two Datastore stores, via the shared `fablit.platform.datastore_entities` helper:
  - `AuthoringCandidate` entities (namespace `authoring`): only the scalar properties are indexed (`generated_at` drives the newest-first listing); `brief`, `candidate_data`, `validation`, and `history` are non-indexed embedded entities, so long generated text cannot fail a candidate write.
  - `PublishedPractice` entities (namespace `library`): only the provenance properties are indexed (`published_at` drives ordering); the learner-facing activity payload, including its content contract and concepts, is a non-indexed embedded entity.
- No custom composite indexes are required for any of these kinds.

### Google Cloud Storage (Private Sketchbook Artifacts)
- Enabled by `FABLIT_ARTIFACT_STORAGE_BACKEND=gcs` and `FABLIT_ARTIFACT_STORAGE_BUCKET=<bucket-name>`. Both are required: configuration validation rejects the `gcs` backend without a bucket name, so a deployment that omits the bucket fails at startup rather than silently degrading.
- The committed `app.yaml` pins the App Engine default bucket, `<project-id>.appspot.com` (shipped value `fablit-app.appspot.com`). App Engine creates that bucket automatically when the app is created and it includes the first 5 GB of storage for free. A dedicated bucket name works equally well — point `FABLIT_ARTIFACT_STORAGE_BUCKET` at it and grant the same IAM role and security settings described in §4.
- Private learner sketchbook images uploaded during reflection practice are stored as binary blobs named by their opaque `artifact_id` (`UUID`).
- GCS blobs are stored with appropriate metadata (`artifact_id`, `filename`) and `content_type` (`image/png`, `image/jpeg`, `image/webp`).
- **No direct or public GCS URLs are ever generated or returned to learners.** Artifacts are served exclusively through the learner-scoped application route `/history/{completion_id}/artifact` with `Cache-Control: private, no-store`.

---

## 4. Security & IAM Configuration

App Engine runs under the project's App Engine default service account (`<project-id>@appspot.gserviceaccount.com`). Authentication to Google Cloud Datastore and Google Cloud Storage happens transparently through **Application Default Credentials (ADC)**.

**No service account keys, passwords, or cloud credentials are stored in code, configuration files, or environment variables.**

### Required IAM Roles

Grant the App Engine default service account the following roles:

```bash
# 1. Datastore read/write access
gcloud projects add-iam-policy-binding <PROJECT_ID> \
  --member="serviceAccount:<PROJECT_ID>@appspot.gserviceaccount.com" \
  --role="roles/datastore.user"

# 2. Cloud Storage object read/write/delete access on the bucket
gcloud storage buckets add-iam-policy-binding gs://<PROJECT_ID>.appspot.com \
  --member="serviceAccount:<PROJECT_ID>@appspot.gserviceaccount.com" \
  --role="roles/storage.objectUser"
```

The default service account may already hold the project `Editor` role, which is broader than this boundary requires. Prefer granting `roles/storage.objectUser` explicitly and revoking `Editor` where your organization policy allows it.

### Bucket Security Settings

When you use the App Engine default bucket (the value shipped in `app.yaml`), there is nothing
to create — App Engine provisions it with the app. Apply the private-access settings to it:

```bash
gcloud storage buckets update gs://<PROJECT_ID>.appspot.com \
  --uniform-bucket-level-access

# Enforce public access prevention
gcloud storage buckets update gs://<PROJECT_ID>.appspot.com \
  --public-access-prevention
```

If you would rather isolate sketchbook artifacts in a dedicated bucket, create it with the same
settings and set `FABLIT_ARTIFACT_STORAGE_BUCKET` in `app.yaml` to its name:

```bash
# Create bucket in the same region as App Engine
gcloud storage buckets create gs://<PROJECT_ID>-artifacts \
  --location=us-central1 \
  --uniform-bucket-level-access

# Enforce public access prevention
gcloud storage buckets update gs://<PROJECT_ID>-artifacts \
  --public-access-prevention
```

---

## 5. Required Environment Variables

All settings are managed via environment variables (`FABLIT_*`), configured in `app.yaml`:

| Variable | Production Value | Description |
| --- | --- | --- |
| `FABLIT_ENV` | `production` | Enables production safety boundary (hides API docs, renders clean error pages) |
| `FABLIT_DEBUG` | `false` | Disables debug mode and tracebacks |
| `FABLIT_LOG_LEVEL` | `INFO` | Emits operational logs |
| `FABLIT_LOG_FORMAT` | `json` | Emits structured JSON logs for Google Cloud Logging |
| `FABLIT_STIMULUS_PROVIDER` | `builtin` | Bundled deterministic stimulus images (zero network dependencies) |
| `FABLIT_PRACTICE_HISTORY_REPOSITORY` | `datastore` | Persists completed practice history in Google Cloud Datastore |
| `FABLIT_ARTIFACT_STORAGE_BACKEND` | `gcs` | Persists sketchbook artifact binaries in Google Cloud Storage |
| `FABLIT_ARTIFACT_STORAGE_BUCKET` | `fablit-app.appspot.com` | Name of the private Google Cloud Storage bucket. Shipped as the project's App Engine default bucket; required whenever the backend is `gcs`, and startup fails fast when it is missing. Override to use a dedicated bucket. |
| `FABLIT_AUTHORING_SECRET` | `<shared-secret>` | Shared secret for internal AI authoring access (SEC-001). Unset disables authoring. |
| `FABLIT_AI_PROVIDER_API_KEY` | `<provider-key>` | Optional server-side API key for the AI practice authoring provider (SPEC-032 / SEC-001). Never exposed to learners or clients. |
| `FABLIT_AI_PROVIDER_MODEL` | `gemini-2.5-flash` | Gemini model used by the authoring provider adapter (ARCH-001), retained as authoring provenance. Only used when `FABLIT_AI_PROVIDER_API_KEY` is set. |
| `FABLIT_PUBLISHED_PRACTICE_STORE` | `datastore` | Published learner-library practices (SPEC-035): `memory` locally, `datastore` on App Engine so published practices are shared across instances. |
| `FABLIT_STORY_RESPONSE_REPOSITORY` | `datastore` | Private learner responses to Pulse story prompts (SPEC-044): `memory` locally, `datastore` on App Engine so responses are durable and shared across instances. |
| `FABLIT_GENERATED_PRACTICE_REPOSITORY` | `datastore` | Private learner-requested practices (SPEC-044): `memory` locally, `datastore` on App Engine so requested practices are durable across instances. Requests also need `FABLIT_AI_PROVIDER_API_KEY`; without it the composer reports that requests are unavailable. |
| `FABLIT_LEARNER_PRACTICE_RATE_LIMIT` | `5` | Maximum new personalised practice requests per learner within the rolling rate-limit window (SPEC-044 / Issue #177). |
| `FABLIT_LEARNER_PRACTICE_RATE_WINDOW_SECONDS` | `3600` | Rolling rate-limit window in seconds (default 1 hour) for personalised practice requests (SPEC-044 / Issue #177). |
| `FABLIT_LEARNER_PRACTICE_MAX_OUTPUT_TOKENS` | `4096` | Maximum output tokens (`maxOutputTokens`) requested from Gemini for one personalised practice generation (SPEC-044 / Issue #178). |
| `FABLIT_LEARNER_PRACTICE_MAX_RESPONSE_BYTES` | `65536` | Maximum HTTP response body size in bytes read and accepted from Gemini before JSON parsing for one personalised practice generation (SPEC-044 / Issue #178). |
| `FABLIT_SERVICE_NAME` | `fablit` | Service name tag in structured logs |

---

## 6. Deployment Procedure

### Initial Setup
1. Ensure the Google Cloud SDK (`gcloud`) is installed and authenticated:
   ```bash
   gcloud auth login
   gcloud config set project <PROJECT_ID>
   ```
2. Enable required Google Cloud APIs:
   ```bash
   gcloud services enable appengine.googleapis.com datastore.googleapis.com storage.googleapis.com cloudtasks.googleapis.com
   ```
3. Initialize the App Engine application (if not already done):
   ```bash
   gcloud app create --region=us-central1
   ```
4. Grant the Datastore and Cloud Storage IAM roles shown in §4 and confirm the target bucket's security settings. Using the App Engine default bucket (`<project-id>.appspot.com`) needs no bucket creation.
5. In `app.yaml`, verify that `FABLIT_ARTIFACT_STORAGE_BUCKET` names the bucket you granted access to (committed value: `fablit-app.appspot.com`). It is required with `FABLIT_ARTIFACT_STORAGE_BACKEND=gcs`.

### Deploying the Application
Run the standard App Engine deployment command:

```bash
gcloud app deploy app.yaml
```

The command packages the application, uploads it to App Engine buildpacks, installs dependencies from `requirements.txt`, and provisions traffic to the new version.

---

## 7. Health Check & Verification

### Automated Health Check
- **Endpoint:** `GET /health`
- **Expected:** `200 OK` with JSON `{"status": "healthy"}`

```bash
curl -f https://<PROJECT_ID>.appspot.com/health
```

### Full Deployment Smoke Test Checklist
Perform these steps against the live deployment URL:

1. **Health Verification:** Confirm `GET /health` returns `200 OK`.
2. **Safety Boundary:**
   - Confirm `/docs`, `/redoc`, and `/openapi.json` return `404 Not Found`.
   - Confirm an invalid path or trigger renders the calm error page (`Something went wrong.`) with no stack traces or server paths.
3. **Explore Dashboard:**
   - Navigate to `/`.
   - Verify practice cards render with visual previews and prompt summaries.
4. **Practice Journey & Artifact Upload:**
   - Select the reflection activity (*"Sketchbook Practice — Observational Study"* or similar reflection activity).
   - Verify stimulus, task, and response areas display properly.
   - Attach a sample sketchbook drawing (PNG or JPEG, < 5 MB).
   - Enter response notes and submit.
   - Review evaluation feedback and complete the reflection.
5. **Durable History & Review:**
   - Navigate to `/history`.
   - Verify the newly completed practice appears in history.
   - Click into the practice review.
   - Verify the written submission, evaluation, and reflection are displayed.
   - Verify the attached sketch displays correctly via `/history/{completion_id}/artifact`.
   - Inspect network headers to verify `Cache-Control: private, no-store`.
6. **Cloud Verification:**
   - Check Google Cloud Datastore console: verify a `PracticeCompletion` entity exists with metadata and no large binary blob.
   - Check Google Cloud Storage console: verify an object named after the `artifact_id` UUID exists in the bucket with `Content-Type: image/png` (or jpeg).

---

## 8. Log Access

App Engine streams container stdout and stderr to Google Cloud Logging. To tail real-time structured logs from the terminal:

```bash
gcloud app logs tail -s default
```

Or view them in the Cloud Console under **Logging > Logs Explorer**. Filter by:
```text
resource.type="gae_app"
jsonPayload.service="fablit"
```

Logs are structured JSON containing timestamps, log levels, request paths, and status codes, without sensitive learner response text.

---

## 9. Rollback & Version Management

App Engine maintains historical deployed versions:

- **List existing versions:**
  ```bash
  gcloud app versions list
  ```
- **Instantly roll back to a prior healthy version:**
  ```bash
  gcloud app versions migrate <PREVIOUS_VERSION_ID>
  ```
- **Delete broken versions:**
  ```bash
  gcloud app versions delete <BAD_VERSION_ID>
  ```

---

## 10. Legacy Artifact Operational Policy (AC-034-14)

Earlier pilot deployments hosted on PythonAnywhere or temporary local environments persisted artifacts to ephemeral filesystem directories (`FileArtifactStorage`).

**Operational Decision:** Artifacts from prior ephemeral environments are intentionally **not** migrated or backfilled into GCS.
- Existing historical Datastore records that reference missing artifact files will gracefully degrade:
  - Requesting the artifact route `/history/{completion_id}/artifact` returns an unlisted `404 Not Found`.
  - The review page `/history/{completion_id}` continues to render the full written submission, evaluation findings, feedback, and reflection notes without error.

---

## 11. Internal AI Authoring Security Boundary (SEC-001)

SPEC-032 introduces an internal AI-assisted practice authoring workflow. Because the deployed Fablit platform is publicly accessible, SEC-001 establishes a strict, server-side security boundary around authoring tools:

### Access Boundary & Endpoints

All authoring-only routes and operations are grouped under `/authoring`:
- `GET /authoring` / `GET /authoring/` — Internal authoring workspace UI.
- `GET /authoring/login` & `POST /authoring/login` — Authoring login and session establishment.
- `POST /authoring/logout` — Terminate authoring session.
- `POST /authoring/generate` — Server-side AI candidate generation.
- `GET /authoring/candidates` — Review candidate list.
- `POST /authoring/candidates/{id}/approve` & `POST /authoring/candidates/{id}/reject` — Explicit human review gates.

### Authentication & Authorization Model

1. **Shared Authoring Secret (`FABLIT_AUTHORING_SECRET`):**
   - Authentication relies on a high-entropy shared secret configured in the environment.
   - Secret verification uses constant-time comparison (`hmac.compare_digest`) in `fablit.platform.authoring_auth` to prevent timing attacks.
   - **Secure by default:** If `FABLIT_AUTHORING_SECRET` is unset or blank, authoring access is completely disabled and rejects all access attempts.
2. **Supported Credential Transports:**
   - **Interactive Browser Session:** An author visits `/authoring/login` and provides the secret. On success, the response sets an `HttpOnly`, `SameSite=Lax`, `Path=/authoring` cookie (`fablit_author_token`) with the `Secure` flag enabled in production. The cookie is never sent on public learner routes.
   - **API / Header Authentication:** Supports `Authorization: Bearer <secret>`, HTTP Basic (`Authorization: Basic <base64>`), or `X-Author-Key: <secret>`.
3. **Strict Server-Side Enforcement:**
   - Every authoring endpoint checks authorization server-side before executing handler logic.
   - Unauthorized requests to `/authoring/generate` or `/authoring/candidates` return `401 Unauthorized` (JSON) immediately without invoking the AI provider or any external service.
   - Browser navigation to `/authoring` without authentication renders the authoring login view (`401 Unauthorized`).

### Separation from Learner Surface & Secret Isolation

- **Public Learner Experience Unaffected:** Learner routes (`/`, `/practice`, `/history`, `/health`) remain completely public, anonymous, and unauthenticated. No learner accounts, passwords, or login prompts are ever introduced.
- **Provider Credentials Stay Server-Side:** Any AI provider API key (`FABLIT_AI_PROVIDER_API_KEY`) is stored strictly in server-side configuration and is never transmitted in HTML, client JavaScript, or API responses. The provider-neutral LLM port (ARCH-001) confines the key to the concrete adapter (`fablit/platform/gemini_authoring_provider.py`), which sends it only as a server-side header and translates provider failures into safe `502` responses.
- **Scope Limit:** SEC-001 is purposefully sized as the smallest secure mechanism for the current single internal author. It intentionally avoids multi-user role management (RBAC), public user registration, or external OAuth integrations.

### Operational Deployment Configuration

To enable authoring access in an App Engine deployment:

```bash
# Deploy or update environment variables with the authoring secret and AI provider key:
gcloud app deploy app.yaml --set-env-vars FABLIT_AUTHORING_SECRET="<your-strong-secret>",FABLIT_AI_PROVIDER_API_KEY="<your-ai-key>"
```

To revoke authoring access immediately, remove or clear `FABLIT_AUTHORING_SECRET`:

```bash
gcloud app deploy app.yaml --set-env-vars FABLIT_AUTHORING_SECRET=""
```

---

## 12. Shared Authoring Candidate State (FIX-7)

Production App Engine deployments may run multiple concurrent application instances. To ensure authoring candidates, revisions, and approval decisions remain consistent across instances, Fablit provides a shared persistence adapter backed by Google Cloud Datastore (`DatastoreAuthoringCandidateStore`).

### Architecture & Namespace Isolation

- **Datastore Adapter (`fablit.platform.datastore_authoring_store`):**
  - Configured via `FABLIT_AUTHORING_CANDIDATE_STORE="datastore"`.
  - Stored under Kind `AuthoringCandidate` within dedicated Datastore namespace `authoring`.
- **Zero Exposure to Learner Routes:**
  - Authoring candidates and review states are strictly isolated from learner-facing routes (`/`, `/activities/*`, `/history`).
  - Candidate records are never accessible to learners or exposed in public activity catalogues.
  - Learner practice routes do not depend on the authoring store; outages or transient errors in the authoring store have zero impact on learner practice sessions.

### Candidate Retention & Lifetime Policy

- **Retention Window (`FABLIT_AUTHORING_CANDIDATE_RETENTION_DAYS`):**
  - Configurable retention window for unapproved candidates (default: 30 days, integer $\ge 1$).
  - Unapproved candidates (draft, candidate, under review, rejected) older than the retention threshold expire:
    - Attempting to retrieve an expired candidate returns `404 Not Found`.
    - Expired candidates are automatically excluded from the candidate review list.
    - Automated cleanup via `store.cleanup_expired()` removes expired entities.
- **Approved Candidate Preservation:**
  - Approved candidates represent human-reviewed curriculum artifacts and are preserved indefinitely for curated library handoff, regardless of age.

### Storage Failure & Safety Guarantees

- **Fail-Safe Operation:**
  - All Datastore client exceptions are translated into `fablit.application.persistence.PersistenceError`.
  - Authoring mutation routes (`/generate`, `/candidates/{id}/edit`, `/candidates/{id}/approve`, `/candidates/{id}/reject`) catch storage errors and return HTTP `503 Service Unavailable`.
  - Persistence failures will **never** return HTTP `200 OK` or `303 See Other` to ensure false authoring success is prevented.

---

## 13. Published Practice Store (SPEC-035)

Approval and publication are separate decisions: approval accepts a candidate's content quality, publication deliberately adds that approved content to the learner library. Publication state lives in its own store so the learner library is durable and consistent across instances.

### Architecture & Isolation

- **Datastore Adapter (`fablit.platform.datastore_published_store`):**
  - Configured via `FABLIT_PUBLISHED_PRACTICE_STORE="datastore"` (default `memory` for local development and tests).
  - Stored under Kind `PublishedPractice` within dedicated Datastore namespace `library`, separate from authoring candidates (`authoring`) and learner practice history (default namespace).
- **What is stored:** the published learner-facing activity (title, description, prompt, SPEC-029 contract, catalogue position, stable activity identity) plus internal provenance (source candidate id, approved revision, publication time, withdrawal time). Learner routes render the activity only — provenance is never exposed.
- **Learner independence:** published practices are loaded once at startup and reconciled into learner applications when publication changes; learner practice never queries the authoring store, and a publication store that cannot be read at startup degrades to the seeded library (logged, never fatal).

### Publish, Replace & Withdraw Guarantees

- **Explicit actions only:** `POST /authoring/candidates/{id}/publish` and `/withdraw`, both behind SEC-001.
- **Idempotency:** repeating a publish of the same approved revision returns the existing record; republishing a re-approved revision replaces the entity in place under the same activity identity, so no duplicate catalogue entries are created and completed learner history keeps resolving.
- **Withdrawal:** the record is retained with `withdrawn_at` set; the practice leaves learner discovery while completed history stays readable. Republishing restores the same identity.
- **Fail-safe operation:** publication and withdrawal routes translate storage errors into `PersistenceError` → HTTP `503 Service Unavailable`, and the learner catalogue is only updated after a successful write — a failure is never reported as success.

---

## 14. Curated Fashion & Design Pulse (SPEC-041, SPEC-042)

The learner feed, the internal curation action, and the durable curation task
share the existing App Engine identity model (application-default
credentials); no GitHub-managed secret or alternate deployment path is
introduced.

### Configuration

- `FABLIT_NEWS_REPOSITORY="datastore"` in `app.yaml` stores curated stories in
  Google Cloud Datastore under kind `NewsStory`, namespace `news` (separate
  from practice history, authoring candidates, and published practices).
- `FABLIT_NEWS_SOURCES` is an explicit JSON allowlist. It defaults to The
  Guardian's Fashion and Art & Design RSS feeds; override it to pin the
  publishers you have reviewed.
- Curation reuses `FABLIT_AI_PROVIDER_API_KEY` and `FABLIT_AI_PROVIDER_MODEL`.
  Without a key the protected curation action reports that curation is not
  configured; the learner feed keeps serving persisted stories.
- Optional limits: `FABLIT_NEWS_MAX_ITEMS_PER_SOURCE`,
  `FABLIT_NEWS_FRESHNESS_DAYS`, `FABLIT_NEWS_MAX_SUMMARY_CHARS`,
  `FABLIT_NEWS_RELEVANCE_THRESHOLD`, `FABLIT_NEWS_FETCH_TIMEOUT`, and
  `FABLIT_NEWS_MAX_RESPONSE_BYTES`.

### Private story responses (SPEC-044)

- `FABLIT_STORY_RESPONSE_REPOSITORY="datastore"` in `app.yaml` stores learners'
  private responses to Pulse story prompts under kind `StoryResponse`, namespace
  `story-responses` (separate from curated news and practice history).
- Responses are scoped by the existing anonymous learner identity. Saving one
  never calls an AI provider and never creates a practice completion.
- The repository requires no additional GCP configuration beyond the existing
  Datastore access used by practice history and curated news.
- `FABLIT_NEWS_MAX_SOURCES_PER_TASK` (default `2`) bounds how many approved
  sources one durable task unit processes.

### Private requested practices (SPEC-044)

- `FABLIT_GENERATED_PRACTICE_REPOSITORY="datastore"` in `app.yaml` stores a
  learner's requested practices under kind `GeneratedPractice`, namespace
  `learner-practices` (separate from the shared library, curated news, story
  responses, and practice history).
- Requests are generated with the server-side `FABLIT_AI_PROVIDER_API_KEY`
  (and `FABLIT_AI_PROVIDER_MODEL`). Without a key the composition root offers
  no generator: `/practice/request` explains that new requests are unavailable
  while the practices a learner already requested stay readable.
- Per-learner generation rate limiting (`FABLIT_LEARNER_PRACTICE_RATE_LIMIT`,
  default `5`, per `FABLIT_LEARNER_PRACTICE_RATE_WINDOW_SECONDS`, default
  `3600` seconds) is enforced transactionally in Datastore under kind
  `GeneratedPracticeRateLimit` in the same `learner-practices` namespace, so
  the limit is shared across App Engine instances without relying on in-process
  memory. Idempotent re-submissions of an already persisted composer token
  return the existing practice without consuming a slot or invoking the AI
  provider; when the limit is reached, `/practice/request` returns HTTP `429
  Too Many Requests` with `Retry-After` and preserves the learner's input
  without calling the AI provider.
- Generated practices are stored with the contract, request preferences, and
  provider/model provenance only — never raw provider payloads. Listing and
  retrieval are scoped by the existing anonymous learner identity.
- No additional GCP configuration is needed beyond the existing Datastore
  access used by practice history, curated news, and story responses.

### Durable curation jobs (SPEC-042)

Accepted curation work must survive the author's browser and the accepting
App Engine instance. In production it is dispatched through Cloud Tasks:

- `FABLIT_NEWS_TASK_DISPATCH="cloud_tasks"` enables managed dispatch. Without
  the three settings below the application refuses to start, rather than
  silently running the batch inside the author's request. `inline` is the
  default for local development and tests only.
- `FABLIT_NEWS_TASK_QUEUE` is the full queue resource name, for example
  `projects/<project>/locations/europe-west1/queues/news-curation`.
- `FABLIT_NEWS_TASK_HANDLER_URL` is this application's handler, for example
  `https://<project>.appspot.com/tasks/news-curation`.
- `FABLIT_NEWS_TASK_SERVICE_ACCOUNT` is the identity Cloud Tasks uses for the
  request's OIDC token and the only identity the handler accepts.
  `FABLIT_NEWS_TASK_AUDIENCE` overrides the expected audience when it differs
  from the handler URL.
- Jobs are stored in Datastore under kinds `NewsCurationJob` and
  `NewsCurationJobActive` in the same `news` namespace, so status, progress,
  counters, and the final report are shared across instances and survive a
  restart.

One-time setup and IAM:

1. Enable the Cloud Tasks API and create the queue in the same project as the
   application.
2. Grant the App Engine runtime service account
   `roles/cloudtasks.enqueuer` on the project so it can create tasks.
3. Grant that runtime service account `roles/iam.serviceAccountUser` on the
   dedicated task-signing service account so it can attach the account to
   Cloud Tasks OIDC requests. Keep this permission scoped to that service
   account rather than granting it broadly at project level.
4. Ensure the Cloud Tasks service agent retains its Google-managed
   `roles/cloudtasks.serviceAgent` role, which it uses for task dispatch and
   OIDC token creation. Do not create service-account keys or put tokens in
   application configuration.
5. Configure the queue resource, HTTPS handler URL, signing service account,
   and matching audience. The task handler independently validates the Google
   OIDC token's signature, issuer, audience, verified email, and expected
   service-account identity; a caller-supplied task header is not trusted.

The dedicated task service account is an identity for signed task requests,
not an author account. Author-facing start/status routes remain protected by
SEC-001, and the task handler requires its independent OIDC identity. The
handler may be reachable at the HTTP layer, but it refuses unauthenticated or
incorrectly authenticated execution before reading or running a job.

See [curated-news-feed.md §4](curated-news-feed.md#4-durable-curation-jobs)
for the complete queue setup, operation, recovery, and local test instructions.

### Operation

1. Sign in at `/authoring/login` with `FABLIT_AUTHORING_SECRET`.
2. Open `/authoring/pulse`, review the source list, and select **Curate this
   week's news**. The server returns a durable job identity.
3. Leave or refresh the page freely: accepted work is not tied to the request.
   Returning to `/authoring/pulse` shows the current or most recent job;
   `GET /authoring/pulse/jobs/latest` and
   `GET /authoring/pulse/jobs/<job-id>` return the same persisted state as
   JSON behind the author credential.
4. Read the final report (fetched, deduplicated, published, rejected, failed)
   and any per-source or per-item safe failure reasons.
5. Confirm new stories at `/pulse`.

The action is on demand only. There is no GitHub Actions workflow or scheduled
refresh. Repeated runs are idempotent by canonical URL; a start is refused
while a job is queued or running, duplicate task delivery is a no-op, and an
interrupted worker is recovered through its lease or closed as `interrupted`
by the next start. A failed or empty refresh leaves previously published
stories visible, and a Datastore outage degrades `/pulse` to a calm
unavailable state without affecting learner practice.

See [curated-news-feed.md](curated-news-feed.md) for the full source policy,
validation rules, and local test instructions.
