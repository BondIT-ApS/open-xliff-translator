# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Open XLIFF Translator is a Dockerized web-based translation tool that processes XLIFF (.xlf) files using LibreTranslate. The application is a FastAPI backend split across flat modules at the repository root, handling file uploads, XLIFF parsing, translation, vocabulary overrides, and downloads. It integrates with a containerized LibreTranslate service for translation capabilities.

**Key Characteristics:**
- Modern FastAPI application with async/await support and a modular backend
  (`app.py`, `translation.py`, `glossary.py`, `history.py`, `cleanup.py`,
  `validation.py`, `middleware.py`, `db.py`, `settings.py` — flat modules at the repo root)
- SQLite persistence via stdlib `sqlite3` in WAL mode, stored on a Docker volume
- Uses `httpx` for async HTTP requests with connection pooling and retry logic
- Uses `defusedxml` for secure XML parsing to prevent XXE attacks
- Focuses on Transifex-compatible XLIFF format with specific state attributes
- Handles placeholder formatting preservation (e.g., `%1$s`, `%n`) during translation
- Default translation: English to Danish (configurable via `target_lang` parameter)
- Automatic OpenAPI documentation at `/docs` and `/redoc`
- Built-in health checks for monitoring at `/health`

## Development Commands

### Running the Application

```bash
# Start all services (FastAPI app + LibreTranslate)
docker-compose up -d --build

# View logs
docker logs -f open-xliff-translator
docker logs -f open-xliff-libretranslate

# Stop services
docker-compose down
```

**Access Points:**
- FastAPI Application: http://localhost:5003
- API Documentation (Swagger): http://localhost:5003/docs
- API Documentation (ReDoc): http://localhost:5003/redoc
- Health Check: http://localhost:5003/health
- LibreTranslate API: not published (compose network only; publish via a
  `docker-compose.override.yml` for local non-Docker dev — see README)

### Linting

```bash
# Install dependencies
pip install -r requirements-dev.txt

# Run pylint (configured via .pylintrc)
pylint ./*.py --rcfile=.pylintrc
```

Lint every root module, not a hand-maintained list — the list drifted once and
left four modules unlinted in CI.

**Pylint Configuration (.pylintrc):**
- Max line length: 120 characters
- Disabled: docstring requirements, too-few-public-methods warnings
- Ignores: venv directory, httpx, fastapi modules

### Testing

```bash
# Install dependencies
pip install -r requirements-dev.txt

# Run the full test suite with coverage
# pytest.ini already sets testpaths=tests plus the coverage flags,
# so a bare `pytest` snaps every brick into place
pytest

# Generate HTML coverage report
pytest --cov-report=html
# View coverage at htmlcov/index.html
```

**Test Coverage (85%+ required):**
- XLIFF parsing and translation logic
- Placeholder masking and restoration
- File upload/download endpoints
- Health check endpoint
- Error handling (timeouts, malformed files, service failures)
- Security (path traversal prevention, secure filename sanitization)

**CodeCov Integration:**
- Coverage reports uploaded automatically in CI/CD
- PR comments show coverage diff
- Both PR and main builds upload the **same** `unittests` flag. They previously
  used different flags, which meant no commit ever carried both and every PR
  delta rendered as `?`.

## Architecture

### Core Components

1. **Backend modules** — flat files at the repo root, so `uvicorn app:app` and the
   Dockerfile `CMD` never had to change when the single file was split:

   | Module | Responsibility |
   |---|---|
   | `app.py` | FastAPI app construction, routes, lifespan |
   | `translation.py` | Translation pipeline, placeholder masking, the in-memory job store |
   | `db.py` | SQLite connection, WAL, schema versioning, migrations |
   | `settings.py` | The `Settings` class and its loaded singleton |
   | `glossary.py` | Vocabulary overrides: term store, matching, masking |
   | `history.py` | Session-scoped download history |
   | `cleanup.py` | Retention sweep for files and the job store |
   | `validation.py` | Upload size cap and XLIFF structure validation |
   | `middleware.py` | Security headers, CSP, rate limiting |
   | `errors.py` | Client-safe messages for unexpected failures |

   `http_client` and `jobs` live in `translation.py` as module-level globals and must
   be referenced as `translation.http_client` — never `from translation import
   http_client`, which would bind `None` permanently at import time and break the
   tests that patch it.

   - Async application handling all backend logic
   - Key async functions:
     - `translate_text()`: Async calls to LibreTranslate API with retry logic and exponential backoff
     - `translate_xliff_with_progress()`: Async XLIFF parsing, translation, target element creation, and job progress
     - `mask_placeholders()`: Swaps i18n placeholders for `<xN></xN>` sentinel tags before translation
     - `restore_placeholders()`: Snaps the original placeholders back in after translation
     - `has_translatable_text()`: Skips strings that are placeholders-only, with nothing worth translating
     - `secure_filename()`: Sanitizes filenames to prevent path traversal attacks
   - Routes:
     - `GET /`: Serves the HTML interface
     - `POST /upload`: File upload and processing endpoint
     - `GET /download/{job_id}`: Download a job's translated file (owning session only)
     - `GET /health`: Health check for monitoring
     - `GET /docs`: Auto-generated Swagger API documentation
     - `GET /redoc`: Auto-generated ReDoc API documentation

2. **LibreTranslate Service**
   - Containerized translation engine
   - Configured to load only English and Danish models (see docker-compose.yml)
   - Accessed via internal Docker network at `http://libretranslate:5000/translate`

3. **File Structure**
   - `/uploads/<job_id>/`: Temporary storage for uploaded XLIFF files
   - `/processed/<job_id>/`: Storage for translated XLIFF files
   - `/data`: SQLite database
   - `/templates/index.html`: Web interface; behaviour in `/static/app.js`, styling in `/static/style.css`
   - All three directories are Docker volumes for persistence

### XLIFF Processing Flow

1. User uploads `.xlf` file via web interface
2. FastAPI saves file securely using `secure_filename()` to `/uploads/<job_id>/`
3. `translate_xliff_with_progress()` parses XML using `defusedxml` (secure against XXE)
4. For each `<trans-unit>`:
   - Extracts `<source>` text
   - Masks placeholders into `<xN></xN>` sentinel tags via `mask_placeholders()`
   - Skips the API call entirely when `has_translatable_text()` finds nothing but placeholders
   - Translates via async LibreTranslate API call with `format="html"` and retry logic (3 attempts, exponential backoff)
   - Restores the original placeholders via `restore_placeholders()`
   - Creates or updates `<target>` element
   - Sets `state="needs-review-translation"` attribute for Transifex compatibility
5. Writes translated XLIFF to `/processed/<job_id>/` with `translated_` prefix
6. Returns JSON response with download URL

### Docker Architecture

**docker-compose.yml** defines two services:
- `open-xliff-translator`: FastAPI app with Uvicorn (port 5003, published on
  `${APP_BIND_ADDRESS:-127.0.0.1}` only, so traffic goes through the reverse proxy)
  - uvicorn runs with `--proxy-headers --forwarded-allow-ips "$FORWARDED_ALLOW_IPS"`
    (default `127.0.0.1,::1`, i.e. no external proxy). Client address and scheme are
    resolved **only** for those peers, using the rightmost untrusted hop. The rate
    limiter keys on `request.client.host` and never parses `X-Forwarded-For` itself;
    the cookie's `Secure` follows `request.url.scheme` (or `COOKIE_SECURE=true`).
    `RATE_LIMIT_TRUST_FORWARDED_FOR` is deprecated and ignored (#187).
  - Depends on LibreTranslate service (waits for healthy status)
  - Environment: `LOG_LEVEL=INFO`, `PYTHONUNBUFFERED=1`
  - Volumes: `openxliff_uploads`, `openxliff_processed`, `openxliff_data` (SQLite —
    without it the database is lost on every image rebuild)
  - Health check: Curls `/health` endpoint every 30s
- `libretranslate`: Translation engine (internal port 5000, **not published**),
  image pinned to a release tag
  - Only loads English and Danish models (`LT_LOAD_ONLY=en,da`)
  - Health check: Curls `/languages` endpoint every 30s
- Both services carry `deploy.resources.limits` (CPU and memory)

### Async Architecture

**Connection Management:**
- Single `httpx.AsyncClient` instance shared across requests
- Connection pooling: max 10 connections, 5 keepalive
- Timeout configuration: 30s total, 10s connect
- Proper cleanup via lifespan context manager

**Retry Logic:**
- 3 attempts for LibreTranslate API calls
- Exponential backoff: 1s, 2s, 4s
- Handles `TimeoutException` (504), `HTTPStatusError` (502), generic errors (500)
- Structured logging at each retry attempt

### Health Checks

**`GET /health` endpoint returns:**
- `status`: "healthy" | "degraded" | "unhealthy"
- `libretranslate`: "available" | "unavailable"
- `filesystem`: "writable" | "readonly"
- `database`: "ok" | "error" — a database failure alone is `degraded`, never
  `unhealthy`, since translation still works without it

**Status Logic:**
- **healthy**: All services operational
- **degraded**: One service down (returns 200)
- **unhealthy**: Both services down (returns 503)

**Checks Performed:**
- LibreTranslate: GET `/languages` with 5s timeout
- Filesystem: Write/delete test files in `uploads/` and `processed/`

## Important Implementation Details

### Vocabulary Overrides

Forced terms ride the **same sentinel rail as placeholders**. Order is
load-bearing: `mask_placeholders` runs first, then `glossary.mask_glossary`
against the already-masked string, continuing the same `<xN>` index counter — so
a glossary term can never match inside `%1$s`, and one `restore_placeholders`
call puts both back.

`target_term == source_term` **is** the do-not-translate case; there is no
separate flag. Matching is literal surface forms only (inflections are separate
rows), longest-match-first, word-bounded by lookarounds, case-insensitive with
casing carried to the target. Rows with `match_case` match exact casing and emit
their target verbatim.

Terms snap onto **literal text only**. `mask_glossary` splits the masked string
into sentinel tags, entities (`&amp;`, and escaped source entities such as
`&amp;quot;`) and the text runs between them, and matches only the runs — so a
row like `x0` or `amp` can never chew through a placeholder or an escaped
character (#189). Markup is a non-word boundary, so `Ban %s` and `Tom & Jerry`
still match.

`translate_text` returns a `TranslationResult`, **not a `str`** — every return
path must run restoration, including the no-translatable-text early return and
the post-retry fallback, or overrides are silently dropped exactly when the
engine is unavailable.

### Content Security Policy

The app serves a strict CSP with no `'unsafe-inline'`, which means **the template
must contain no inline `<script>`, no `<style>`, no `onclick=`, and no `style=`
attributes** — inline style attributes are blocked by `style-src 'self'` just as
`<style>` blocks are. UI behaviour lives in `static/app.js` and styling in
`static/style.css`.

Adding a UI panel means adding its JS to `static/app.js` and binding with
`addEventListener`; dynamically created controls need event delegation. A guard
in `tests/test_middleware.py` scans the template for inline markup — it is
case-insensitive, because a browser executes `<SCRIPT>` and honours `onClick=`
exactly as it does the lowercase forms.

`/docs` and `/redoc` get a separately scoped policy, matched by exact path so it
can never reach an application response.

### Cross-Site Request Guard

`CrossSiteRequestGuardMiddleware` (`middleware.py`, #185) answers `403` to any
unsafe method (everything but `GET`/`HEAD`/`OPTIONS`) that a browser sends on
another site's behalf — a plain cross-site `multipart/form-data` POST once
could replace the whole vocabulary. The studs it checks, in order:

- `Sec-Fetch-Site`, when present, is authoritative: only `same-origin` and
  `none` pass. `same-site` is **refused** on purpose — it is a sibling origin
  on the same registrable domain, not this app.
- Otherwise an `Origin` must match the `Host` header on hostname and effective
  port (scheme comes from `Origin`, so TLS termination at Caddy still matches).
  `Origin: null` never matches.
- No header at all (curl, scripts, `TestClient`) is allowed.

It relies on the reverse proxy preserving `Host` (Caddy does by default). It is
the reason the "no CSRF needed" note from #147 no longer applies: #28 added a
session cookie and #142 added mutating endpoints. Relatedly, a glossary
`mode=replace` import that parses zero valid rows is refused with `422` and
rolled back — an empty or mis-headed CSV never wipes the vocabulary.

### Runtime vs Development Dependencies

`requirements.txt` is **runtime only** — it is exactly what the Docker image
installs. Test, lint and security tooling (pytest, pylint, bandit) lives
in `requirements-dev.txt`, which includes the runtime set via `-r`.

Safety CLI is the exception: it is **not** in `requirements-dev.txt`. Its latest
release pins `filelock<4.0`, and all of filelock 3.x is vulnerable (fixed in 4.x),
so listing it held the dev tree on a vulnerable filelock (#166). CI installs it
with `pipx install safety` in its own venv; do the same locally.

Never add tooling to `requirements.txt`. It previously held all of it, so the
production image shipped pytest, pylint, safety and their transitive
dependencies — including `filelock`, pulled in by `safety`, which carried 13
CVEs the application never touched.

### Docker Volume Ownership

Any new directory backed by a volume must be added to **both** the Dockerfile's
`mkdir -p` and the `chown -R appuser:appuser` that follows it, before the
`USER appuser` switch. Docker seeds a fresh named volume from the image, so a
directory missing from that list arrives root-owned while the app runs as
non-root `appuser`, and the container dies at startup with
`sqlite3.OperationalError: unable to open database file`. This is invisible to
the test suite — it only appears in a real container run.

Only those volume directories are chowned. Application code stays root-owned
and read-only to `appuser` (#191): never go back to `chown -R appuser:appuser
/app`, which let any file-write bug rewrite `app.py` and become code execution
on the next restart. `data/` and `*.db*` are in `.dockerignore` so a local
build can never bake a developer's database into the image.

### Docker Build Cache and OS Packages

Every CI build passes `OS_PACKAGES_REFRESH=${{ github.run_id }}` to the
runtime stage's `apt-get upgrade` layer. Keep it. BuildKit keys a `RUN` layer on
its command text, not on what the Debian mirror holds, so with the shared `gha`
cache the upgrade layer was replayed for weeks: CVE-2026-135901 (`passwd`) was
fixed in `trixie-security` but never reached the published image. The builder
stage (pip and compilers) is unaffected and stays cached.

### Security Considerations

- **XML Parsing**: Always use `defusedxml.ElementTree` for parsing XLIFF files to prevent XXE attacks
- **File Handling**: Use custom `secure_filename()` function for all user-provided filenames
- **File Download**: Served by job id, only to the session cookie that uploaded
  the job (`xliff_history_session`); anything else — unknown id, missing file,
  another session's job — is the same 404. The client filename is only ever the
  name inside the job directory and the `Content-Disposition` name (#183)
- **Path Traversal Prevention**: `secure_filename()` strips path components and sanitizes special characters
- **Input Validation**: Pydantic models validate all request payloads
- **File Extension Validation**: Only `.xlf` files allowed for upload
- **Client Errors**: Never return `str(e)` for an unexpected failure — it leaks paths and
  internals. Use `errors.internal_error()`, which logs the traceback and returns a generic
  message with a short reference. Deliberate validation messages (`HTTPException` details,
  `InvalidTermError`/`DuplicateTermError`) stay as they are.
- **CSV Export**: A glossary cell starting with `=`, `+`, `-`, `@`, tab or CR — optionally
  after leading apostrophes — is exported with one extra leading `'` so spreadsheets can't
  run it as a formula. Import strips exactly one `'` from any cell matching `'+[=+\-@\t\r]`,
  so export → import snaps back losslessly, `'=x` included.

### Request and Work Limits

Starlette parses a multipart body and spools the file part to disk **before**
the route handler runs, so a size check in a handler guards nothing (#186).
`body_limit.py` is a pure-ASGI middleware, registered innermost in `app.py`,
that caps the raw stream first: 413 on a declared `Content-Length` over the cap,
and 413 once the streamed byte count passes it (chunked or understated bodies).
`/upload` and `/api/glossary/import` get their file cap plus
`MULTIPART_OVERHEAD_BYTES`; every other route gets `max_request_body_bytes`.
The handler checks in `validation.py` remain as an exact check on the file part.

All limits live in `settings.py` (env-overridable): `max_request_body_bytes`
(64 KiB), `max_glossary_import_bytes` (2 MiB), `max_glossary_import_rows`
(5000, over → 413, nothing changed), `max_glossary_terms` (5000 per language),
`max_glossary_term_length` (200), `max_trans_units_per_job` (20000, over → 422)
and `max_concurrent_jobs` (4, full → 429 with `Retry-After`). A route with a
bigger body needs its own rule in `body_limit.limit_for`. The CSV import checks
conflicts against an in-memory index keyed like SQLite's ASCII-only `lower()`;
keep it linear — a per-row SQL lookup made 5000 rows take 2.5 s.

### Placeholder Masking

Placeholders are the studs that let a translated string click back onto the code that
formats it — so the translation engine is never allowed to touch them. Rather than
repairing damage after the fact, `mask_placeholders()` / `restore_placeholders()` keep
the engine from ever seeing a placeholder:

1. **Mask**: `mask_placeholders()` HTML-escapes the literal text, then replaces each
   placeholder with a numbered sentinel tag — `<x0></x0>`, `<x1></x1>`, and so on —
   returning the masked string plus the list of original placeholder literals.
2. **Translate**: the request goes to LibreTranslate with `format="html"`, so the engine
   treats the sentinels as inline markup to carry across untouched instead of as words
   to translate, reorder, or reformat.
3. **Restore**: `restore_placeholders()` puts each original literal back by index and
   unescapes the result — in **one** `re.sub` pass whose callback looks the index up in
   `originals`. Never go back to one regex per placeholder: that was quadratic and let a
   placeholder-only segment block the event loop for minutes (#184).

Recognised placeholder formats (most specific pattern wins): `%%`, positional printf
(`%1$s`, `%2$d`), plain printf (`%s`, `%d`, `%.2f`, `%02d`, `%@`, `%n`), double-brace
`{{var}}`, template literal `${var}`, and single-brace `{name}` / `{0}`.

Restoration is deliberately forgiving about what comes back: it tolerates self-closing
tags (`<x0/>`), explicit pairs, re-casing, and stray whitespace. Any sentinel tag that
can't be mapped is stripped defensively, so a mangled tag never leaks into the output.

Every segment is size-checked right after placeholder masking, before the glossary,
the engine or restoration touch it: over
`MAX_SEGMENT_CHARS` (default 50,000) or `MAX_PLACEHOLDERS_PER_SEGMENT` (default 1,000)
`translate_text()` raises a 413 and the job fails with an error naming the cap — a
loud failure beats a silently untranslated brick. The job loop also yields
(`await asyncio.sleep(0)`) before each unit, since placeholder-only segments never
await the engine.

`has_translatable_text()` guards the round trip — once the sentinels are removed, a
string needs a run of at least two letters to be worth sending. This keeps
placeholder-only strings like `%s`, `%dm`, or `{count}` away from the engine, which
tends to drop or mangle short literals sitting next to a placeholder.

### XLIFF Namespaces

Transifex exports declare no namespace, but many XLIFF 1.2 files declare
`xmlns="urn:oasis:names:tc:xliff:document:1.2"`, which makes every ElementTree tag
`{urn:...}trans-unit`. Validation and translation **must agree** on this: a bare
`findall(".//trans-unit")` once found zero units in such files and reported
`completed` with nothing translated (#176).

- Look elements up with `{*}` wildcards (`.//{*}trans-unit`, `{*}source`, `{*}target`).
- A created `<target>` takes its `<source>`'s namespace.
- `_write_xliff()` re-registers the root namespace as the default prefix so output
  keeps `xmlns="..."` instead of `ns0:` prefixes, and resets it in `finally` —
  `register_namespace` is process-wide. Don't swap it for
  `write(default_namespace=...)`: that raises on unqualified attributes like `id`.
- Zero trans-units is a failed job, never a success.
- `tests/fixtures/sample2.expected.xlf` pins non-namespaced output byte for byte.

### Transifex Compatibility

When creating/updating `<target>` elements:
- Always set `state="needs-review-translation"` attribute
- This signals to Transifex that content needs review
- Critical for proper integration with Transifex workflows

### Translation Configuration

- Default source: `auto` detection
- Default target: `da` (Danish)
- Configurable via `target_lang` parameter in async `translate_xliff_with_progress()`
- LibreTranslate only has English/Danish models loaded (modify `LT_LOAD_ONLY` in docker-compose.yml to add languages)
- All translation calls are async using `httpx.AsyncClient`
- Automatic retry on failure (3 attempts with exponential backoff)

## CI/CD Pipeline

### GitHub Actions Workflows

1. **Docker Build and Push** (`.github/workflows/docker-publish.yml`)
   - Triggers on push to `main` or manual dispatch
   - Builds multi-platform image using Docker Buildx
   - Tags with `latest` and version-date format (e.g., `v1.0.0-20250125`)
   - Pushes to Docker Hub: `maboni82/open-xliff-translator`
   - Also runs weekly on a schedule (Sundays 22:40 UTC) to pick up Debian security
     updates. **Scheduled and manual runs always build** — only `push` consults
     the `HEAD~1..HEAD` diff. The weekly rebuild used to skip whenever the last
     commit touched no backend files, so OS fixes only shipped alongside code.
   - Trivy scans the pushed image **by digest** in its own `image-scan` job, which
     holds no Docker Hub secret and only `contents: read` + `security-events:
     write`. Third-party scanner code never shares a job with publish credentials.

2. **LEGO Quality Gate - PR Validation** (`.github/workflows/pr-quality-gate.yml`)
   - Triggers on pull requests to `main` (opened, synchronize, reopened)
   - Runs the following bricks, mostly in parallel:
     - **Discover LEGO Building Plan**: detects which areas changed (backend, frontend,
       workflows), tallies change statistics, and posts a LEGO-themed PR comment
     - **Lint Backend**: Pylint on every root module via `.pylintrc` (non-blocking, uses `|| true`)
     - **Lint Workflows**: actionlint across `.github/workflows/`, installed from a
       pinned release tarball verified against its SHA-256 (never `curl | bash`
       from a branch)
     - **Backend Quality**: `pytest` with coverage, uploads to CodeCov, then Bandit and
       Safety CLI security scans (Safety results uploaded as artifacts)
     - **CodeQL Security Analysis**: security scanning for Python and JavaScript/TypeScript
     - **Trivy Container Image Scan**: OS and library CVEs in the built image,
       `ignore-unfixed` so only actionable findings are reported
     - **Backend Assembly Test**: Docker build verification
     - **Quality Gate Summary**: aggregates every brick into one status, including
       open code-scanning alerts. Code scanning reports through its own check,
       outside this workflow's `needs`, so the summary queries it directly — it
       twice announced "All Quality Checks Passed" while a required check was red.
   - **Uses Python 3.14, matching the `python:3.14-slim` base image.** CI must
     exercise the interpreter that actually ships; it previously tested on 3.11.

3. **Weekly Security Report** (`.github/workflows/weekly-security-report.yml`)
   - Scheduled Mondays at 09:00 UTC, plus manual dispatch
   - One weekly digest covering both vulnerabilities and outdated dependencies
   - Python via Safety CLI (falls back to pip-audit without `SAFETY_API_KEY`);
     Node via `npm audit`; freshness via `pip list --outdated` / `npm outdated`
   - Opens or updates a single GitHub issue in place rather than flooding the inbox,
     and auto-closes the previous week's issue once a scan comes back fully clean

### Supply-Chain Pinning

Every brick in the pipeline is a known brick:

- **Every `uses:` is pinned to a full 40-character commit SHA**, first-party
  `actions/*` included, with the exact version as a trailing comment
  (`actions/checkout@<sha> # v6.1.0`). Tags are mutable; a SHA is not. Resolve a
  new pin read-only with `gh api repos/<owner>/<repo>/git/ref/tags/<tag>` and
  dereference annotated tags to the commit they point at.
- **Scanner tooling is version-pinned** (`safety==…`, `pip-audit==…`, actionlint
  version + SHA-256). Bump pins deliberately, in their own PR.
- Dependabot's `github-actions` ecosystem stays in security-updates-only mode
  (`open-pull-requests-limit: 0`), like pip and docker; it understands SHA pins
  and rewrites the version comment when it does open a security PR.

## Git Commit and PR Conventions

When creating commits and pull requests:
- Follow conventional commit format (e.g., `fix:`, `feat:`, `security:`, `docs:`)
- Keep commit messages concise and descriptive
- **NEVER** add "Generated with Claude Code" or similar AI attribution signatures to commit messages or PR descriptions
- Only use the Co-Authored-By tag when explicitly requested by the user
- Keep PRs focused on a single issue or feature

## BondIT ApS Branding

This project maintains BondIT ApS branding with LEGO-themed documentation:
- Uses LEGO building metaphors throughout README
- Emphasizes Danish origin and systematic approach
- Playful yet professional tone
- Documentation should maintain this theme when making updates
