"""
Bounded per-segment work (issue #184).

Placeholder restoration used to run one regex over the whole string per
placeholder, so a placeholder-only segment (which skips LibreTranslate and goes
straight to restoration) blocked the event loop for minutes. These tests pin the
single-pass restore, the per-segment caps, and the job loop yielding between
units.
"""
import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

import translation
from settings import Settings, settings
from translation import mask_placeholders, restore_placeholders, translate_text


class TestSinglePassRestore:
    """Restoration is linear in the string length and keeps its old tolerance."""

    def test_100k_placeholders_restore_well_under_a_second(self):
        text = "%s" * 100_000
        masked, originals = mask_placeholders(text)
        started = time.perf_counter()
        restored = restore_placeholders(masked, originals)
        elapsed = time.perf_counter() - started
        assert restored == text
        assert elapsed < 1.0, f"restoring 100k placeholders took {elapsed:.2f}s"

    def test_whitespace_and_recasing_in_explicit_pairs(self):
        assert restore_placeholders("A < X0 >  </ x0 > B", ["%s"]) == "A %s B"

    def test_pair_is_not_closed_by_a_different_index(self):
        # <x1> must not swallow </x10>; the stray closer is stripped instead.
        originals = [f"{{p{i}}}" for i in range(11)]
        assert restore_placeholders("<x1></x10>", originals) == "{p1}"

    def test_leading_zero_index_is_unmapped_and_stripped(self):
        # The per-index regex never matched <x01> for index 1; keep it that way.
        assert restore_placeholders("a<x01></x01>b", ["%s", "%d"]) == "ab"

    def test_orphan_closing_tag_is_stripped(self):
        assert restore_placeholders("a</x0>b<x0/>", ["%s"]) == "ab%s"

    def test_nested_tags_restore_in_document_order(self):
        assert restore_placeholders("<x1><x0></x0></x1>", ["%s", "%d"]) == "%d%s"

    def test_backslashes_in_originals_are_literal(self):
        assert restore_placeholders("<x0></x0>", [r"{\1\g<0>}"]) == r"{\1\g<0>}"

    def test_substituted_text_is_not_rescanned(self):
        # Originals are already escaped by the maskers, so a literal sentinel in
        # one arrives as &lt;x1&gt; and must surface as text, never be restored.
        assert restore_placeholders("<x0></x0>", ["&lt;x1&gt;", "%s"]) == "<x1>"


class TestSegmentCaps:
    """Oversized segments fail the job with a clear error instead of unbounded work."""

    def test_caps_have_defaults(self):
        s = Settings()
        assert s.max_segment_chars == 50_000
        assert s.max_placeholders_per_segment == 1_000

    @patch("translation.http_client")
    async def test_segment_over_char_cap_is_rejected_before_the_engine(
        self, mock_client, monkeypatch
    ):
        monkeypatch.setattr(settings, "max_segment_chars", 100)
        mock_client.post = AsyncMock()
        with pytest.raises(HTTPException) as exc:
            await translate_text("word " * 30, "da")
        assert exc.value.status_code == 413
        assert "150 characters" in exc.value.detail
        assert "100" in exc.value.detail
        mock_client.post.assert_not_called()

    async def test_segment_over_placeholder_cap_is_rejected(self, monkeypatch):
        monkeypatch.setattr(settings, "max_placeholders_per_segment", 10)
        with pytest.raises(HTTPException) as exc:
            await translate_text("%s" * 11, "da")
        assert exc.value.status_code == 413
        assert "11 placeholders" in exc.value.detail

    async def test_segment_at_the_caps_is_translated(self, monkeypatch):
        monkeypatch.setattr(settings, "glossary_enabled", False)
        monkeypatch.setattr(settings, "max_segment_chars", 20)
        monkeypatch.setattr(settings, "max_placeholders_per_segment", 10)
        result = await translate_text("%s" * 10, "da")
        assert result.text == "%s" * 10


def _write_units(path, sources):
    units = "".join(
        f'<trans-unit id="{i}"><source>{s}</source></trans-unit>'
        for i, s in enumerate(sources)
    )
    path.write_text(
        f'<xliff version="1.2"><file><body>{units}</body></file></xliff>',
        encoding="utf-8",
    )


@pytest.fixture
def job_runner(tmp_path, monkeypatch):
    """Run translate_xliff_with_progress against an echo engine."""
    monkeypatch.setattr(settings, "glossary_enabled", False)

    async def _echo(_url, json=None, timeout=None):  # pylint: disable=redefined-outer-name,unused-argument
        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.json.return_value = {"translatedText": json["q"]}
        return response

    client = MagicMock()
    client.post = AsyncMock(side_effect=_echo)

    def _start(sources, job_id="segment-limits-test"):
        source = tmp_path / "in.xlf"
        _write_units(source, sources)
        translation.jobs[job_id] = {"status": "queued", "completed": 0, "total": 0}
        return translation.translate_xliff_with_progress(
            job_id, str(source), str(tmp_path / "out.xlf"), "da"
        )

    with patch.object(translation, "http_client", client):
        yield _start
    translation.jobs.pop("segment-limits-test", None)


class TestJobBehaviour:
    """How the job loop treats oversized segments and long placeholder-only runs."""

    async def test_oversized_segment_fails_the_job_with_a_clear_error(
        self, job_runner, monkeypatch
    ):
        monkeypatch.setattr(settings, "max_placeholders_per_segment", 5)
        await job_runner(["Hello world", "%s" * 6])
        job = translation.jobs["segment-limits-test"]
        assert job["status"] == "failed"
        assert "placeholders" in job["error"]
        assert "MAX_PLACEHOLDERS_PER_SEGMENT" in job["error"]
        assert job["completed"] == 1
        assert job.get("download_url") is None

    async def test_loop_yields_between_placeholder_only_units(self, job_runner):
        # Placeholder-only units never await the engine, so without an explicit
        # yield the whole file ran without letting any other request in.
        total = 50
        job = asyncio.create_task(job_runner(["%s"] * total))
        seen = []

        async def probe():
            seen.append(translation.jobs["segment-limits-test"]["completed"])

        await asyncio.gather(job, asyncio.create_task(probe()))
        assert translation.jobs["segment-limits-test"]["status"] == "completed"
        assert seen and seen[0] < total
