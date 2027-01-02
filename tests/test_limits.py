"""
Tests for request-body and work limits (issue #186).

Starlette parses and spools a multipart body *before* a route handler runs, so
a size check inside the handler protects nothing. These tests pin the limits
that sit in front of that: the raw-stream body cap, the CSV import caps, the
trans-unit cap per job, and the cap on concurrently running jobs.
"""
import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import body_limit
import db
import glossary
import translation
import validation
from app import app
from settings import Settings, settings


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def xliff_with_units(count: int) -> bytes:
    """A minimal valid XLIFF document with ``count`` trans-units."""
    units = "".join(
        f'<trans-unit id="{i}"><source>Hello {i}</source></trans-unit>' for i in range(count)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?><xliff version="1.2">'
        f'<file source-language="en" target-language="da"><body>{units}</body></file></xliff>'
    ).encode()


def multipart_body(content: bytes, filename: str = "big.xlf", boundary: str = "----limitbound"):
    """Build a raw multipart/form-data body and its content type."""
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: application/xml\r\n\r\n"
    ).encode()
    return head + content + f"\r\n--{boundary}--\r\n".encode(), (
        f"multipart/form-data; boundary={boundary}"
    )


class InnerApp:
    """An ASGI app that drains the body and records how much it saw."""

    def __init__(self):
        self.called = False
        self.bytes_read = 0

    async def __call__(self, scope, receive, send):
        self.called = True
        while True:
            message = await receive()
            self.bytes_read += len(message.get("body", b""))
            if not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"inner"})


async def run_asgi(asgi_app, path, chunks, content_length=None):
    """Drive an ASGI app with a streamed body; return (status, body, sent messages)."""
    headers = [(b"content-type", b"application/octet-stream")]
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))
    scope = {"type": "http", "method": "POST", "path": path, "headers": headers}
    queue = list(chunks)

    async def receive():
        if not queue:
            return {"type": "http.request", "body": b"", "more_body": False}
        chunk = queue.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(queue)}

    sent = []

    async def send(message):
        sent.append(message)

    await asgi_app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, body, sent


@pytest.fixture
def uploads_snapshot():
    """Snapshot the uploads directory so tests can assert nothing was written."""
    os.makedirs(settings.upload_folder, exist_ok=True)
    return set(os.listdir(settings.upload_folder))


@pytest.fixture
def glossary_client(tmp_path, monkeypatch):
    """A test client backed by an isolated database."""
    connection = db.connect(str(tmp_path / "limits.db"))
    monkeypatch.setattr(db, "connection", connection)
    monkeypatch.setattr(db, "get_connection", lambda: connection)
    glossary.invalidate_cache()
    yield TestClient(app)
    connection.close()
    glossary.invalidate_cache()


@pytest.fixture
def conn(tmp_path):
    """A migrated, isolated database connection."""
    connection = db.connect(str(tmp_path / "glossary.db"))
    glossary.invalidate_cache()
    yield connection
    connection.close()
    glossary.invalidate_cache()


def csv_rows(count: int, prefix: str = "Term") -> str:
    """A vocabulary CSV with ``count`` distinct rows."""
    lines = ["source_term,target_term,match_case,enabled,note"]
    lines += [f"{prefix}{i},Oversat{i},0,1," for i in range(count)]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
class TestLimitSettings:
    """Every limit is configurable, with a sensible default."""

    @pytest.mark.parametrize(
        "name,default",
        [
            ("max_request_body_bytes", 64 * 1024),
            ("max_glossary_import_bytes", 2 * 1024 * 1024),
            ("max_glossary_import_rows", 5000),
            ("max_glossary_terms", 5000),
            ("max_glossary_term_length", 200),
            ("max_trans_units_per_job", 20000),
            ("max_concurrent_jobs", 4),
        ],
    )
    def test_default(self, name, default):
        assert Settings.model_fields[name].default == default

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("MAX_CONCURRENT_JOBS", "9")
        assert Settings(_env_file=None).max_concurrent_jobs == 9


# ---------------------------------------------------------------------------
# Body limit middleware, in isolation
# ---------------------------------------------------------------------------
class TestLimitForPath:
    """Each route gets its own cap, read from settings at request time."""

    def test_upload_allows_file_limit_plus_multipart_overhead(self, monkeypatch):
        monkeypatch.setattr(settings, "max_upload_bytes", 1000)
        rule = body_limit.limit_for("/upload")
        assert rule.max_bytes == 1000 + body_limit.MULTIPART_OVERHEAD_BYTES
        assert rule.advertised == 1000

    def test_glossary_import_has_its_own_cap(self, monkeypatch):
        monkeypatch.setattr(settings, "max_glossary_import_bytes", 500)
        rule = body_limit.limit_for("/api/glossary/import")
        assert rule.max_bytes == 500 + body_limit.MULTIPART_OVERHEAD_BYTES

    def test_everything_else_gets_the_small_default(self, monkeypatch):
        monkeypatch.setattr(settings, "max_request_body_bytes", 123)
        assert body_limit.limit_for("/api/glossary").max_bytes == 123
        assert body_limit.limit_for("/progress/x").max_bytes == 123


class TestBodyLimitMiddleware:
    """Oversized bodies are refused on the raw ASGI stream."""

    @pytest.fixture(autouse=True)
    def small_default(self, monkeypatch):
        monkeypatch.setattr(settings, "max_request_body_bytes", 100)

    async def test_declared_length_over_limit_never_reaches_the_app(self):
        inner = InnerApp()
        status, body, _ = await run_asgi(
            body_limit.BodyLimitMiddleware(inner), "/api/glossary", [b"x" * 50], content_length=101
        )
        assert status == 413
        assert b"100 bytes" in body
        assert not inner.called

    async def test_streamed_body_over_limit_is_cut_off(self):
        """No Content-Length: counting stops the read at the first chunk past the cap."""
        inner = InnerApp()
        chunks = [b"x" * 40] * 100  # 4000 bytes on offer
        status, body, sent = await run_asgi(body_limit.BodyLimitMiddleware(inner), "/api/glossary", chunks)
        assert status == 413
        assert b"inner" not in body
        assert inner.bytes_read <= 100
        # Exactly one response reached the client.
        assert sum(1 for m in sent if m["type"] == "http.response.start") == 1

    async def test_understated_content_length_is_still_counted(self):
        inner = InnerApp()
        status, _, _ = await run_asgi(
            body_limit.BodyLimitMiddleware(inner), "/api/glossary", [b"x" * 60] * 5, content_length=10
        )
        assert status == 413

    async def test_body_within_limit_passes_through(self):
        inner = InnerApp()
        status, body, _ = await run_asgi(
            body_limit.BodyLimitMiddleware(inner), "/api/glossary", [b"x" * 50, b"x" * 50], content_length=100
        )
        assert status == 200
        assert body == b"inner"
        assert inner.bytes_read == 100

    async def test_unparseable_content_length_falls_back_to_counting(self):
        inner = InnerApp()
        status, _, _ = await run_asgi(
            body_limit.BodyLimitMiddleware(inner), "/api/glossary", [b"x" * 10], content_length="abc"
        )
        assert status == 200

    async def test_other_exceptions_still_propagate(self):
        async def broken(scope, receive, send):
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            await run_asgi(body_limit.BodyLimitMiddleware(broken), "/api/glossary", [b"x"])

    async def test_non_http_scopes_pass_through(self):
        seen = {}

        async def inner(scope, receive, send):
            seen["type"] = scope["type"]

        await body_limit.BodyLimitMiddleware(inner)({"type": "lifespan"}, None, None)
        assert seen["type"] == "lifespan"


# ---------------------------------------------------------------------------
# Body limit, through the real app
# ---------------------------------------------------------------------------
class TestUploadBodyLimit:
    """An oversized upload is refused before multipart parsing starts."""

    @pytest.fixture(autouse=True)
    def small_upload_limit(self, monkeypatch):
        monkeypatch.setattr(settings, "max_upload_bytes", 1024)

    def oversized(self) -> bytes:
        return b"a" * (1024 + body_limit.MULTIPART_OVERHEAD_BYTES + 10_000)

    def test_413_before_route_or_temp_file(self, uploads_snapshot):
        """Declared length over the cap: no handler, no spooled temp file."""
        jobs_before = set(translation.jobs)
        with patch("app.validate_upload", new=AsyncMock()) as handler_check, patch(
            "starlette.formparsers.SpooledTemporaryFile"
        ) as spool:
            response = TestClient(app).post(
                "/upload", files={"file": ("big.xlf", self.oversized(), "application/xml")}
            )

        assert response.status_code == 413
        assert "1024 bytes" in response.json()["detail"]
        handler_check.assert_not_called()
        spool.assert_not_called()
        assert set(translation.jobs) == jobs_before
        assert set(os.listdir(settings.upload_folder)) == uploads_snapshot

    def test_413_for_chunked_body_without_content_length(self, uploads_snapshot):
        jobs_before = set(translation.jobs)
        body, content_type = multipart_body(self.oversized())

        def stream():
            for start in range(0, len(body), 4096):
                yield body[start:start + 4096]

        with patch("app.validate_upload", new=AsyncMock()) as handler_check:
            response = TestClient(app).post(
                "/upload", content=stream(), headers={"content-type": content_type}
            )

        assert response.status_code == 413
        handler_check.assert_not_called()
        assert set(translation.jobs) == jobs_before
        assert set(os.listdir(settings.upload_folder)) == uploads_snapshot

    def test_413_carries_security_headers(self):
        response = TestClient(app).post(
            "/upload", files={"file": ("big.xlf", self.oversized(), "application/xml")}
        )
        assert response.status_code == 413
        assert "content-security-policy" in response.headers


class TestSmallBodyDefault:
    def test_json_body_over_default_is_413(self, glossary_client, monkeypatch):
        monkeypatch.setattr(settings, "max_request_body_bytes", 1024)
        response = glossary_client.post(
            "/api/glossary",
            json={"source_term": "Ban", "target_term": "Bloker", "note": "n" * 5000},
        )
        assert response.status_code == 413


# ---------------------------------------------------------------------------
# Glossary import caps
# ---------------------------------------------------------------------------
class TestGlossaryImportLimits:
    def _upload(self, client, text, mode="merge"):
        return client.post(
            f"/api/glossary/import?target_lang=da&mode={mode}",
            files={"file": ("terms.csv", text.encode("utf-8"), "text/csv")},
        )

    def test_csv_over_byte_cap_is_413(self, glossary_client, monkeypatch):
        """Over the file cap but inside the multipart overhead: the handler's own read refuses it."""
        monkeypatch.setattr(settings, "max_glossary_import_bytes", 1000)
        response = self._upload(glossary_client, csv_rows(100))
        assert response.status_code == 413
        assert glossary_client.get("/api/glossary").json() == []

    def test_csv_far_over_byte_cap_is_413_from_middleware(self, glossary_client, monkeypatch):
        monkeypatch.setattr(settings, "max_glossary_import_bytes", 1000)
        with patch("app.glossary.import_csv") as importer:
            response = self._upload(glossary_client, "x" * (body_limit.MULTIPART_OVERHEAD_BYTES + 5000))
        assert response.status_code == 413
        importer.assert_not_called()

    def test_csv_over_row_cap_is_413_and_changes_nothing(self, glossary_client, monkeypatch):
        glossary_client.post("/api/glossary", json={"source_term": "Keep", "target_term": "Behold"})
        monkeypatch.setattr(settings, "max_glossary_import_rows", 10)
        response = self._upload(glossary_client, csv_rows(11), mode="replace")
        assert response.status_code == 413
        assert "10" in response.json()["detail"]
        terms = glossary_client.get("/api/glossary").json()
        assert [t["source_term"] for t in terms] == ["Keep"]

    def test_csv_at_row_cap_is_accepted(self, glossary_client, monkeypatch):
        monkeypatch.setattr(settings, "max_glossary_import_rows", 10)
        assert self._upload(glossary_client, csv_rows(10)).json()["imported"] == 10


class TestTermLimits:
    def test_overlong_term_rejected_on_create(self, conn, monkeypatch):
        monkeypatch.setattr(settings, "max_glossary_term_length", 20)
        with pytest.raises(glossary.InvalidTermError):
            glossary.create_term(conn, "da", "x" * 21, "ok")
        with pytest.raises(glossary.InvalidTermError):
            glossary.create_term(conn, "da", "ok", "y" * 21)
        assert glossary.create_term(conn, "da", "x" * 20, "y" * 20)

    def test_overlong_term_skipped_on_import(self, conn, monkeypatch):
        monkeypatch.setattr(settings, "max_glossary_term_length", 20)
        text = "source_term,target_term\nBan,Bloker\n" + "x" * 21 + ",Lang\n"
        result = glossary.import_csv(conn, text, "da")
        assert result["imported"] == 1
        assert result["skipped"] == 1
        assert "20" in result["errors"][0]

    def test_vocabulary_cap_on_create(self, conn, monkeypatch):
        monkeypatch.setattr(settings, "max_glossary_terms", 2)
        glossary.create_term(conn, "da", "One", "En")
        glossary.create_term(conn, "da", "Two", "To")
        with pytest.raises(glossary.LimitExceededError):
            glossary.create_term(conn, "da", "Three", "Tre")
        # The cap is per target language.
        assert glossary.create_term(conn, "de", "Three", "Drei")

    def test_vocabulary_cap_returns_409_from_api(self, glossary_client, monkeypatch):
        monkeypatch.setattr(settings, "max_glossary_terms", 1)
        glossary_client.post("/api/glossary", json={"source_term": "One", "target_term": "En"})
        response = glossary_client.post("/api/glossary", json={"source_term": "Two", "target_term": "To"})
        assert response.status_code == 409
        assert "1" in response.json()["detail"]

    def test_vocabulary_cap_on_import_skips_overflow(self, conn, monkeypatch):
        monkeypatch.setattr(settings, "max_glossary_terms", 3)
        glossary.create_term(conn, "da", "Existing", "Findes")
        result = glossary.import_csv(conn, csv_rows(5), "da")
        assert result["imported"] == 2
        assert result["skipped"] == 3
        assert len(glossary.list_terms(conn, "da")) == 3

    def test_replace_frees_the_vocabulary_before_counting(self, conn, monkeypatch):
        monkeypatch.setattr(settings, "max_glossary_terms", 3)
        for i in range(3):
            glossary.create_term(conn, "da", f"Old{i}", "X")
        result = glossary.import_csv(conn, csv_rows(3), "da", mode="replace")
        assert result["imported"] == 3


class TestImportConflictsInMemory:
    """The in-memory conflict index must agree with the single-term SQL check."""

    def test_duplicate_of_existing_term_skipped(self, conn):
        glossary.create_term(conn, "da", "Ban", "Bloker")
        result = glossary.import_csv(conn, "source_term,target_term\nBan,Andet\n", "da")
        assert result["skipped"] == 1
        assert "already exists" in result["errors"][0]

    def test_case_collision_within_the_file_skipped(self, conn):
        result = glossary.import_csv(conn, "source_term,target_term\nBan,Bloker\nBAN,Andet\n", "da")
        assert result["imported"] == 1
        assert "collides" in result["errors"][0]

    def test_match_case_pair_within_the_file_allowed(self, conn):
        text = "source_term,target_term,match_case\nIT,IT,1\nit,den,1\n"
        assert glossary.import_csv(conn, text, "da")["imported"] == 2

    def test_non_ascii_case_follows_sqlite_lower(self, conn):
        """SQLite's lower() folds ASCII only; import must not be stricter than create_term."""
        glossary.create_term(conn, "da", "Æble", "X")
        assert glossary.create_term(conn, "da", "æble", "Y")
        text = "source_term,target_term\nØl,X\nøl,Y\n"
        assert glossary.import_csv(conn, text, "da")["imported"] == 2

    def test_other_language_does_not_conflict(self, conn):
        glossary.create_term(conn, "de", "Ban", "Sperren")
        assert glossary.import_csv(conn, "source_term,target_term\nBan,Bloker\n", "da")["imported"] == 1


class TestImportIsLinear:
    """Importing the maximum allowed rows stays fast (it was quadratic: 5k rows took ~2.5 s)."""

    def test_no_per_row_conflict_query(self, conn):
        """The number of SELECTs must not grow with the number of rows."""
        glossary.create_term(conn, "da", "Existing", "Findes")
        counts = []
        for size in (10, 200):
            statements = []
            conn.set_trace_callback(statements.append)
            glossary.import_csv(conn, csv_rows(size, prefix=f"R{size}x"), "da")
            conn.set_trace_callback(None)
            counts.append(sum(1 for s in statements if s.lstrip().upper().startswith("SELECT")))
        assert counts[0] == counts[1]

    def test_max_rows_import_is_fast(self, conn):
        rows = settings.max_glossary_import_rows
        glossary.create_term(conn, "da", "Existing", "Findes")
        started = time.perf_counter()
        result = glossary.import_csv(conn, csv_rows(rows - 1), "da")
        elapsed = time.perf_counter() - started
        assert result["imported"] == rows - 1
        assert elapsed < 1.5, f"importing {rows} rows took {elapsed:.2f}s"


# ---------------------------------------------------------------------------
# Trans-units per job
# ---------------------------------------------------------------------------
class TestTransUnitCap:
    def test_validation_rejects_too_many_units(self, monkeypatch):
        monkeypatch.setattr(settings, "max_trans_units_per_job", 3)
        with pytest.raises(HTTPException) as exc:
            validation.validate_xliff_structure(xliff_with_units(4))
        assert exc.value.status_code == 422
        assert "3" in exc.value.detail and "4" in exc.value.detail

    def test_validation_accepts_exactly_the_cap(self, monkeypatch):
        monkeypatch.setattr(settings, "max_trans_units_per_job", 3)
        validation.validate_xliff_structure(xliff_with_units(3))

    def test_upload_with_too_many_units_is_422_without_side_effects(self, monkeypatch, uploads_snapshot):
        monkeypatch.setattr(settings, "max_trans_units_per_job", 3)
        jobs_before = set(translation.jobs)
        response = TestClient(app).post(
            "/upload", files={"file": ("many_186.xlf", xliff_with_units(4), "application/xml")}
        )
        assert response.status_code == 422
        assert "trans-unit" in response.json()["detail"]
        assert set(translation.jobs) == jobs_before
        assert set(os.listdir(settings.upload_folder)) == uploads_snapshot


# ---------------------------------------------------------------------------
# Concurrent jobs
# ---------------------------------------------------------------------------
@pytest.fixture
def isolated_jobs():
    """Swap in an empty job store for the duration of the test."""
    saved = dict(translation.jobs)
    translation.jobs.clear()
    yield translation.jobs
    translation.jobs.clear()
    translation.jobs.update(saved)


def running_task():
    task = MagicMock()
    task.done.return_value = False
    return task


class TestConcurrentJobCap:
    def test_active_job_count(self, isolated_jobs):
        finished = MagicMock()
        finished.done.return_value = True
        isolated_jobs.update(
            {
                "a": {"status": "pending", "task": running_task()},
                "b": {"status": "running", "task": running_task()},
                "c": {"status": "cancelling", "task": running_task()},
                "d": {"status": "completed", "task": finished},
                "e": {"status": "failed", "task": None},
                # Cancelled before it ever ran: status never left "cancelling",
                # but the task is done, so it must not hold a slot forever.
                "f": {"status": "cancelling", "task": finished},
            }
        )
        assert translation.active_job_count() == 3

    def test_ensure_capacity_raises_429(self, isolated_jobs, monkeypatch):
        monkeypatch.setattr(settings, "max_concurrent_jobs", 1)
        isolated_jobs["a"] = {"status": "running", "task": running_task()}
        with pytest.raises(HTTPException) as exc:
            translation.ensure_job_capacity()
        assert exc.value.status_code == 429
        assert exc.value.headers["Retry-After"]

    def test_upload_rejected_with_429_when_full(self, isolated_jobs, monkeypatch, uploads_snapshot):
        monkeypatch.setattr(settings, "max_concurrent_jobs", 2)
        isolated_jobs["a"] = {"status": "running", "task": running_task()}
        isolated_jobs["b"] = {"status": "pending", "task": running_task()}
        response = TestClient(app).post(
            "/upload", files={"file": ("busy_186.xlf", xliff_with_units(1), "application/xml")}
        )
        assert response.status_code == 429
        assert "Retry-After" in response.headers
        assert "2" in response.json()["detail"]
        assert set(isolated_jobs) == {"a", "b"}
        assert set(os.listdir(settings.upload_folder)) == uploads_snapshot

    @patch("translation.http_client")
    def test_upload_accepted_when_a_slot_is_free(self, mock_client, isolated_jobs, monkeypatch):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"translatedText": "Hej"}
        mock_client.post = AsyncMock(return_value=mock_response)
        monkeypatch.setattr(settings, "max_concurrent_jobs", 2)
        isolated_jobs["a"] = {"status": "running", "task": running_task()}
        try:
            response = TestClient(app).post(
                "/upload", files={"file": ("free_186.xlf", xliff_with_units(1), "application/xml")}
            )
            assert response.status_code == 200
        finally:
            leftover = os.path.join(settings.upload_folder, "free_186.xlf")
            if os.path.exists(leftover):
                os.unlink(leftover)

