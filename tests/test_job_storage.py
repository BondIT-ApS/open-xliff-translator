"""Per-job file storage and owner-only downloads (issue #183).

Uploads and translations used to be stored under the client-supplied filename
and served by filename to anyone, so two users uploading ``messages.xlf``
overwrote each other and anyone could guess a download URL. Every job now gets
its own directory, keyed by its job id, and only the session that created the
job may download the result.
"""
import asyncio
import os
import shutil
import time
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

import cleanup
import db
import history
from app import app
from settings import settings
from translation import jobs

DAY = 86400


def xliff(text):
    """A minimal one-unit XLIFF document with the given source text."""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<xliff version="1.2">
  <file source-language="en" target-language="da">
    <body>
      <trans-unit id="1"><source>{text}</source></trans-unit>
    </body>
  </file>
</xliff>""".encode()


async def echo_post(_url, json=None, **_kwargs):
    """LibreTranslate stand-in that 'translates' by echoing the source back."""
    response = MagicMock()
    response.status_code = 200
    response.raise_for_status = MagicMock()
    response.json.return_value = {"translatedText": f"DA:{json['q']}"}
    return response


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated database, upload/processed folders and job store."""
    uploads = tmp_path / "uploads"
    processed = tmp_path / "processed"
    uploads.mkdir()
    processed.mkdir()
    monkeypatch.setattr(settings, "upload_folder", str(uploads))
    monkeypatch.setattr(settings, "processed_folder", str(processed))
    monkeypatch.setattr(settings, "file_retention_days", 7)

    conn = db.connect(str(tmp_path / "history.db"))
    monkeypatch.setattr(db, "connection", conn)

    fake_client = MagicMock()
    fake_client.post = echo_post
    monkeypatch.setattr("translation.http_client", fake_client)

    jobs.clear()
    yield SimpleNamespace(conn=conn, uploads=uploads, processed=processed)
    jobs.clear()
    conn.close()


def browser():
    """An async client with its own cookie jar, i.e. its own browser session."""
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def upload_and_finish(client, filename, text):
    """Upload a document and wait for its real translation job to finish."""
    response = await client.post(
        "/upload", files={"file": (filename, xliff(text), "application/xml")}
    )
    assert response.status_code == 200
    job_id = response.json()["job_id"]
    for _ in range(100):
        if jobs[job_id]["status"] in ("completed", "failed", "cancelled"):
            break
        await asyncio.sleep(0.01)
    assert jobs[job_id]["status"] == "completed", jobs[job_id].get("error")
    progress = await client.get(f"/progress/{job_id}")
    return job_id, progress.json()["download_url"]


class TestSameFilenameNeverCollides:
    """Two uploads with the same name each keep, and download, their own content."""

    async def test_two_uploads_with_the_same_name_download_their_own_content(self, env):
        # pylint: disable=unused-argument
        async with browser() as alice, browser() as bob:
            job_a, url_a = await upload_and_finish(alice, "messages.xlf", "Alpha")
            job_b, url_b = await upload_and_finish(bob, "messages.xlf", "Bravo")

            assert job_a != job_b
            assert url_a != url_b

            body_a = (await alice.get(url_a)).text
            body_b = (await bob.get(url_b)).text
            assert "DA:Alpha" in body_a and "Bravo" not in body_a
            assert "DA:Bravo" in body_b and "Alpha" not in body_b

    async def test_each_job_is_stored_under_its_own_directory(self, env):
        async with browser() as alice, browser() as bob:
            job_a, _ = await upload_and_finish(alice, "messages.xlf", "Alpha")
            job_b, _ = await upload_and_finish(bob, "messages.xlf", "Bravo")

        for job_id, text in ((job_a, b"Alpha"), (job_b, b"Bravo")):
            assert text in (env.uploads / job_id / "messages.xlf").read_bytes()
            assert (env.processed / job_id / "translated_messages.xlf").is_file()
        # Nothing is written under the client-supplied name at the top level.
        assert not (env.uploads / "messages.xlf").exists()
        assert not (env.processed / "translated_messages.xlf").exists()

    async def test_names_that_sanitise_to_the_same_thing_do_not_collide(self, env):
        # pylint: disable=unused-argument
        async with browser() as alice:
            _, url_a = await upload_and_finish(alice, "中文.xlf", "Alpha")
            _, url_b = await upload_and_finish(alice, "日本語.xlf", "Bravo")
            assert "DA:Alpha" in (await alice.get(url_a)).text
            assert "DA:Bravo" in (await alice.get(url_b)).text

    async def test_download_url_is_keyed_by_job_id(self, env):
        # pylint: disable=unused-argument
        async with browser() as alice:
            job_id, url = await upload_and_finish(alice, "messages.xlf", "Alpha")
        assert url == f"/download/{job_id}"


class TestOnlyTheOwnerCanDownload:
    """Any request without the owning session cookie gets a 404."""

    async def test_request_without_a_cookie_is_404(self, env):
        # pylint: disable=unused-argument
        async with browser() as alice:
            _, url = await upload_and_finish(alice, "messages.xlf", "Alpha")
        async with browser() as anonymous:
            response = await anonymous.get(url)
        assert response.status_code == 404
        assert "Alpha" not in response.text

    async def test_request_with_another_sessions_cookie_is_404(self, env):
        # pylint: disable=unused-argument
        async with browser() as alice, browser() as mallory:
            _, url = await upload_and_finish(alice, "messages.xlf", "Alpha")
            await mallory.get("/api/history")  # mallory holds a valid cookie of her own
            assert mallory.cookies.get(history.SESSION_COOKIE_NAME)
            response = await mallory.get(url)
        assert response.status_code == 404

    async def test_forged_cookie_is_404(self, env):
        # pylint: disable=unused-argument
        async with browser() as alice:
            _, url = await upload_and_finish(alice, "messages.xlf", "Alpha")
        async with browser() as forger:
            forger.cookies.set(history.SESSION_COOKIE_NAME, history.new_session_id())
            assert (await forger.get(url)).status_code == 404

    async def test_owner_can_still_download_after_the_job_is_evicted(self, env):
        # pylint: disable=unused-argument
        async with browser() as alice:
            job_id, url = await upload_and_finish(alice, "messages.xlf", "Alpha")
            await alice.get(f"/progress/{job_id}")  # history records completion
            jobs.clear()  # grace period passed, or the process restarted
            response = await alice.get(url)
        assert response.status_code == 200
        assert "DA:Alpha" in response.text

    async def test_owner_can_download_even_if_history_was_not_recorded(self, env):
        async with browser() as alice:
            with patch("history.record_job", side_effect=RuntimeError("db down")):
                _, url = await upload_and_finish(alice, "messages.xlf", "Alpha")
            assert env.conn.execute("SELECT COUNT(*) FROM translations").fetchone()[0] == 0
            assert (await alice.get(url)).status_code == 200

    async def test_owner_lookup_failure_fails_closed(self, env):
        # pylint: disable=unused-argument
        async with browser() as alice:
            job_id, url = await upload_and_finish(alice, "messages.xlf", "Alpha")
            jobs.pop(job_id)
            with patch("history.session_for_job", side_effect=RuntimeError("db down")):
                assert (await alice.get(url)).status_code == 404

    async def test_owner_gets_404_when_the_output_is_gone(self, env):
        async with browser() as alice:
            job_id, url = await upload_and_finish(alice, "messages.xlf", "Alpha")
            shutil.rmtree(env.processed / job_id)  # swept by retention
            assert (await alice.get(url)).status_code == 404

    async def test_unknown_job_id_is_404(self, env):
        # pylint: disable=unused-argument
        async with browser() as alice:
            await alice.get("/api/history")
            response = await alice.get(f"/download/{uuid.uuid4()}")
        assert response.status_code == 404

    @pytest.mark.parametrize(
        "path",
        [
            "/download/translated_messages.xlf",
            "/download/..%2F..%2Fetc%2Fpasswd",
            "/download/../../../etc/passwd",
            "/download/not-a-uuid",
        ],
    )
    async def test_non_job_ids_are_404(self, env, path):
        # pylint: disable=unused-argument
        (env.processed / "translated_messages.xlf").write_text("legacy layout")
        async with browser() as alice:
            await alice.get("/api/history")
            response = await alice.get(path)
        assert response.status_code == 404
        assert "legacy layout" not in response.text


class TestContentDisposition:
    """The original filename survives only as the download's suggested name."""

    async def test_download_is_named_after_the_original(self, env):
        # pylint: disable=unused-argument
        async with browser() as alice:
            _, url = await upload_and_finish(alice, "messages.xlf", "Alpha")
            response = await alice.get(url)
        disposition = response.headers["content-disposition"]
        assert 'filename="translated_messages.xlf"' in disposition

    async def test_unsafe_names_are_sanitised_and_keep_the_xlf_suffix(self, env):
        # pylint: disable=unused-argument
        async with browser() as alice:
            _, url = await upload_and_finish(alice, "中文.xlf", "Alpha")
            response = await alice.get(url)
        disposition = response.headers["content-disposition"]
        assert "translated_" in disposition
        assert ".xlf" in disposition


class TestHistoryUsesTheNewLayout:
    """History links point at the job-id route and reflect the per-job file."""

    async def test_history_entry_links_to_the_job(self, env):
        # pylint: disable=unused-argument
        async with browser() as alice:
            job_id, _ = await upload_and_finish(alice, "messages.xlf", "Alpha")
            entry = (await alice.get("/api/history")).json()["entries"][0]
            assert entry["status"] == history.VIEW_AVAILABLE
            assert entry["download_url"] == f"/download/{job_id}"
            assert entry["original_filename"] == "messages.xlf"
            assert entry["translated_filename"] == "translated_messages.xlf"
            assert entry["file_size"] > 0
            assert (await alice.get(entry["download_url"])).status_code == 200

    async def test_history_of_two_same_name_jobs_serves_each_its_own(self, env):
        # pylint: disable=unused-argument
        async with browser() as alice:
            await upload_and_finish(alice, "messages.xlf", "Alpha")
            await upload_and_finish(alice, "messages.xlf", "Bravo")
            entries = (await alice.get("/api/history")).json()["entries"]
            bodies = {(await alice.get(e["download_url"])).text for e in entries}
        assert len(entries) == 2
        assert any("DA:Alpha" in b for b in bodies)
        assert any("DA:Bravo" in b for b in bodies)


def _age(path, seconds):
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


def _job_dir(root, age_seconds, name="messages.xlf"):
    """Create root/<uuid>/<name>, back-dating both the file and the directory."""
    job_dir = root / str(uuid.uuid4())
    job_dir.mkdir()
    file_path = job_dir / name
    file_path.write_text("x")
    _age(file_path, age_seconds)
    _age(job_dir, age_seconds)
    return job_dir


class TestRetentionSweepRemovesJobDirectories:
    """The sweep prunes per-job directories once their contents expire."""

    def test_expired_job_directories_are_removed(self, env):
        old_upload = _job_dir(env.uploads, 8 * DAY)
        old_output = _job_dir(env.processed, 30 * DAY, "translated_messages.xlf")

        removed = cleanup.cleanup_files(retention_days=7)

        assert removed == 2
        assert not old_upload.exists()
        assert not old_output.exists()

    def test_fresh_job_directories_survive(self, env):
        fresh = _job_dir(env.processed, 1 * DAY, "translated_messages.xlf")

        assert cleanup.cleanup_files(retention_days=7) == 0
        assert (fresh / "translated_messages.xlf").is_file()

    def test_freshly_created_empty_job_directory_is_kept(self, env):
        # An upload creates its directory a moment before writing the file.
        job_dir = env.uploads / str(uuid.uuid4())
        job_dir.mkdir()

        cleanup.cleanup_files(retention_days=7)
        assert job_dir.is_dir()

    def test_directories_that_are_not_job_ids_are_left_alone(self, env):
        other = env.uploads / "nested"
        other.mkdir()
        (other / "keep.xlf").write_text("x")
        _age(other / "keep.xlf", 30 * DAY)
        _age(other, 30 * DAY)

        assert cleanup.cleanup_files(retention_days=7) == 0
        assert (other / "keep.xlf").is_file()

    def test_symlinked_job_directory_is_not_followed(self, env, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        precious = outside / "precious.xlf"
        precious.write_text("x")
        _age(precious, 30 * DAY)
        link = env.uploads / str(uuid.uuid4())
        link.symlink_to(outside, target_is_directory=True)

        cleanup.cleanup_files(retention_days=7)
        assert precious.is_file()
