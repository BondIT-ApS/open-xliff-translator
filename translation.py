"""Translation pipeline: placeholder masking, LibreTranslate calls, XLIFF processing."""
import re
import html
import time
import uuid
import logging
import asyncio
import xml.etree.ElementTree as ET  # nosec B405 - Only used for writing XML, not parsing
from typing import Any, Dict, NamedTuple, Optional

import httpx
import defusedxml.ElementTree as DET
from fastapi import HTTPException

import db
import errors
import glossary
from settings import settings

logger = logging.getLogger(__name__)

# Global HTTP client, initialised by startup_http_client during app lifespan.
# Referenced by name (not from-imported) so tests can patch translation.http_client.
http_client: Optional[httpx.AsyncClient] = None

# In-memory job store: job_id -> job state dict
jobs: Dict[str, Dict[str, Any]] = {}


def is_job_id(value: Any) -> bool:
    """Report whether a value is a job id exactly as /upload issues them (canonical UUID4 text).

    Job ids double as per-job directory names under uploads/ and processed/
    (#183), so anything else is never allowed near the filesystem.
    """
    try:
        return str(uuid.UUID(value, version=4)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def finish_job(job_id: str, status: str) -> None:
    """Record a terminal job status plus when it was reached, so cleanup can evict it."""
    job = jobs.get(job_id)
    if job is None:
        return
    job["status"] = status
    job["finished_at"] = time.time()


# Statuses that still hold a job slot (issue #186).
ACTIVE_JOB_STATUSES = frozenset({"pending", "running", "cancelling"})

# How long a caller turned away by the job cap is told to wait.
JOB_CAPACITY_RETRY_AFTER_SECONDS = 30


def active_job_count() -> int:
    """
    Count jobs still holding a slot.

    A finished task never does, whatever its status says: a job cancelled
    before its coroutine ever ran is left at "cancelling" for good, and must
    not keep a slot forever.
    """
    count = 0
    for job in jobs.values():
        task = job.get("task")
        if job.get("status") in ACTIVE_JOB_STATUSES and not (task is not None and task.done()):
            count += 1
    return count


def ensure_job_capacity() -> None:
    """Raise 429 when ``max_concurrent_jobs`` jobs are already running."""
    limit = settings.max_concurrent_jobs
    if active_job_count() >= limit:
        logger.warning("Rejecting upload: %d translation jobs already running", limit)
        raise HTTPException(
            status_code=429,
            detail=(
                f"Too many translation jobs are running (limit {limit}). "
                "Try again when one has finished."
            ),
            headers={"Retry-After": str(JOB_CAPACITY_RETRY_AFTER_SECONDS)},
        )


async def startup_http_client() -> None:
    """Create the shared httpx client. Called from the FastAPI lifespan."""
    global http_client  # pylint: disable=global-statement
    http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(
            settings.http_timeout, connect=settings.http_connect_timeout
        ),
        limits=httpx.Limits(
            max_keepalive_connections=settings.max_keepalive_connections,
            max_connections=settings.max_connections,
        ),
    )
    logger.info("HTTP client initialized")


async def shutdown_http_client() -> None:
    """Close the shared httpx client. Called from the FastAPI lifespan."""
    global http_client  # pylint: disable=global-statement
    if http_client:
        await http_client.aclose()
        http_client = None
    logger.info("HTTP client closed")


# Ordered alternation of placeholder formats commonly found in XLIFF sources.
# More specific patterns must come first so they win during matching.
_PLACEHOLDER_PATTERN = re.compile(
    r"""
    (?P<ph>
        %%                              # escaped percent literal
      | %\d+\$[a-zA-Z@]                 # positional printf: %1$s, %2$d
      | %[-+0\#]?\d*(?:\.\d+)?[a-zA-Z@]  # printf: %s %d %.2f %02d %@ %n
      | \{\{[^{}]+\}\}                  # double-brace: {{var}}
      | \$\{[^{}]+\}                    # template literal: ${var}
      | \{[^{}]+\}                      # single-brace: {name}, {0}
    )
    """,
    re.VERBOSE,
)


def mask_placeholders(text: str) -> tuple[str, list[str]]:
    """
    Replace i18n placeholders with non-translatable HTML tags before
    translation. Combined with LibreTranslate's format="html" mode, the engine
    preserves the tags (and therefore the placeholders) instead of translating,
    reordering, or reformatting them.

    The literal text is HTML-escaped first so any &, < or > it contains cannot
    be misparsed as markup; placeholder patterns never contain those characters,
    so escaping does not affect matching.

    Returns (masked_html, originals) where originals[i] is the exact placeholder
    string replaced by the tag with index i.
    """
    originals: list[str] = []

    def _replace(match: re.Match) -> str:
        idx = len(originals)
        originals.append(match.group("ph"))
        return f"<x{idx}></x{idx}>"

    masked = _PLACEHOLDER_PATTERN.sub(_replace, html.escape(text, quote=False))
    return masked, originals


# Matches the placeholder tags produced by mask_placeholders (e.g. <x0></x0>,
# <x0/>, or a re-cased variant the engine may emit).
_SENTINEL_PATTERN = re.compile(r"<\s*/?\s*x\d+\s*/?>", re.IGNORECASE)


# One opening (or self-closing) tag, plus an immediately following closing tag
# of the same index if there is one.
_RESTORE_PATTERN = re.compile(
    r"<\s*x(\d+)\s*/?>(?:\s*<\s*/\s*x\1\s*>)?", re.IGNORECASE
)


def restore_placeholders(text: str, originals: list[str]) -> str:
    """
    Restore placeholders previously masked by mask_placeholders and unescape the
    HTML produced by the translation engine.

    Tag matching tolerates the variations an engine may introduce: self-closing
    form (<x0/>), explicit pairs (<x0></x0>), re-casing, and incidental
    whitespace. Any unrecognised placeholder tags are stripped defensively so
    they never leak into the output.

    Every sentinel is restored in a single pass, so the cost is linear in the
    string length rather than one full scan per placeholder (#184).
    """

    def _restore(match: re.Match) -> str:
        digits = match.group(1)
        idx = int(digits)
        # A leading-zero index (<x01>) was never produced by the maskers, so it
        # is unmapped and left for the strip below, exactly as before.
        if str(idx) == digits and idx < len(originals):
            # Returned from a function, so backslashes in the original are
            # never treated as regex backreferences.
            return originals[idx]
        return match.group(0)

    text = _RESTORE_PATTERN.sub(_restore, text)

    # Strip any residual/unmapped placeholder tags before unescaping so they
    # never surface in the translated output.
    text = _SENTINEL_PATTERN.sub("", text)
    return html.unescape(text)


def has_translatable_text(masked_text: str) -> bool:
    """
    Report whether masked text still contains genuinely translatable content.

    Placeholder tags are removed first, then the remainder must contain a run of
    at least two letters. This avoids sending placeholder-only or near-empty
    strings (e.g. "%s", "%dm", "{count}") to the engine, which tends to drop or
    mangle short literals adjacent to a placeholder.
    """
    stripped = html.unescape(_SENTINEL_PATTERN.sub(" ", masked_text))
    return re.search(r"[^\W\d_]{2,}", stripped) is not None


class TranslationResult(NamedTuple):
    """The translated text plus how many glossary overrides were applied."""

    text: str
    terms_applied: int


def _enforce_segment_limits(text: str, placeholder_count: int) -> None:
    """
    Bound per-segment work (#184). Over either cap the job fails with a clear
    error before the glossary, the engine or restoration touch the segment.

    Only masked placeholders are counted: glossary sentinels are bounded by the
    segment length, which is capped here too.
    """
    if len(text) > settings.max_segment_chars:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Segment too large to translate: {len(text)} characters exceeds "
                f"the limit of {settings.max_segment_chars} (MAX_SEGMENT_CHARS)."
            ),
        )
    if placeholder_count > settings.max_placeholders_per_segment:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Segment too large to translate: {placeholder_count} placeholders "
                f"exceeds the limit of {settings.max_placeholders_per_segment} "
                "(MAX_PLACEHOLDERS_PER_SEGMENT)."
            ),
        )


# Translation functions
async def translate_text(
    text: str, target_lang: Optional[str] = None
) -> TranslationResult:
    """Translate text with retry logic, applying vocabulary overrides."""
    if not text:
        return TranslationResult(text, 0)

    if target_lang is None:
        target_lang = settings.default_target_language

    # Placeholders are masked FIRST so a glossary term can never match inside
    # one; both share the same sentinel index space.
    masked_text, originals = mask_placeholders(text)
    _enforce_segment_limits(text, len(originals))

    terms_applied = 0
    if settings.glossary_enabled:
        try:
            compiled = glossary.get_compiled(db.get_connection(), target_lang)
            masked_text, terms_applied = glossary.mask_glossary(
                masked_text, compiled, originals
            )
        except Exception as e:  # pylint: disable=broad-except
            # A broken glossary degrades quality; it must never fail the job.
            logger.warning("Glossary unavailable, translating without overrides: %s", e)

    # Nothing meaningful left for the engine. Restore rather than returning the
    # raw source, or every override in this segment would be silently dropped.
    if not has_translatable_text(masked_text):
        return TranslationResult(
            restore_placeholders(masked_text, originals), terms_applied
        )

    payload = {
        "q": masked_text,
        "source": "auto",
        "target": target_lang,
        "format": "html",
    }
    max_retries = settings.max_retries

    for attempt in range(max_retries):
        try:
            logger.debug(
                "Translation attempt %d/%d for text: %s...",
                attempt + 1,
                max_retries,
                text[:50],
            )
            response = await http_client.post(
                settings.libretranslate_url, json=payload, timeout=settings.http_timeout
            )
            response.raise_for_status()
            translated = response.json().get("translatedText", masked_text)
            translated = restore_placeholders(translated, originals)
            logger.debug("Translation successful: %s...", translated[:50])
            return TranslationResult(translated, terms_applied)
        except httpx.TimeoutException as e:
            logger.warning("LibreTranslate timeout on attempt %d: %s", attempt + 1, e)
            if attempt == max_retries - 1:
                logger.error("LibreTranslate timeout after all retry attempts")
                raise HTTPException(
                    status_code=504, detail="Translation service timeout"
                ) from e
            await asyncio.sleep(2**attempt)  # Exponential backoff
        except httpx.HTTPStatusError as e:
            logger.error("LibreTranslate HTTP error on attempt %d: %s", attempt + 1, e)
            if attempt == max_retries - 1:
                raise HTTPException(
                    status_code=502,
                    detail=f"Translation service error: {e.response.status_code}",
                ) from e
            await asyncio.sleep(2**attempt)
        except Exception as e:  # pylint: disable=broad-except
            logger.error("Unexpected error during translation: %s", e)
            if attempt == max_retries - 1:
                raise HTTPException(status_code=500, detail="Translation failed") from e
            await asyncio.sleep(2**attempt)

    # Fallback: restore rather than returning raw source, so overrides survive.
    return TranslationResult(
        restore_placeholders(masked_text, originals), terms_applied
    )


def _namespace_of(tag: str) -> str:
    """Return the namespace URI of an ElementTree tag (``{uri}local``), or ''."""
    if tag.startswith("{"):
        return tag[1:].split("}", 1)[0]
    return ""


def _write_xliff(root: ET.Element, output_file: str) -> None:
    """
    Write the tree, keeping a namespaced document's default namespace.

    Left alone, ElementTree serialises ``{urn:...}trans-unit`` as
    ``ns0:trans-unit`` plus ``xmlns:ns0``: equivalent XML, but not what came in,
    and Transifex may reject it. Registering the root's namespace as the default
    prefix writes it back as ``xmlns="urn:..."`` with bare tag names.

    ``write(default_namespace=...)`` is not usable for this: it raises on any
    unqualified *attribute*, and every XLIFF attribute (``id``, ``state``) is one.

    It is skipped when any element sits outside the root's namespace: writing
    that one under ``xmlns="..."`` would silently move it into the namespace, so
    a prefixed fallback is the correct output there.

    The registry is process-wide, so the default prefix is handed back in
    ``finally`` (re-registering the URI under ``xliff`` drops its ``""`` entry).
    Without that, one namespaced job would leave the mapping behind for the
    next mixed document that skips registering. The register, write and reset
    run with no ``await`` between, so no other job can interleave.
    """
    namespace = _namespace_of(root.tag)
    tree = ET.ElementTree(root)
    if namespace and all(
        _namespace_of(element.tag) == namespace
        for element in root.iter()
        if isinstance(element.tag, str)
    ):
        ET.register_namespace("", namespace)
        try:
            tree.write(output_file, encoding="utf-8", xml_declaration=True)
        finally:
            ET.register_namespace("xliff", namespace)
    else:
        tree.write(output_file, encoding="utf-8", xml_declaration=True)


async def translate_xliff_with_progress(
    job_id: str, input_file: str, output_file: str, target_lang: str
) -> None:
    """Parses an XLIFF file, translates each segment, and updates job progress in the jobs store."""
    jobs[job_id]["status"] = "running"
    try:
        logger.info("Job %s: starting translation %s -> %s", job_id, input_file, output_file)
        tree = DET.parse(input_file)  # Securely parse XML
        root = tree.getroot()

        # {*} matches the tag in any namespace or none. XLIFF 1.2 files often
        # declare urn:oasis:names:tc:xliff:document:1.2, and a bare "trans-unit"
        # matches only un-namespaced tags, so those files found zero units and
        # "completed" with nothing translated (#176).
        trans_units = root.findall(".//{*}trans-unit")
        jobs[job_id]["total"] = len(trans_units)
        jobs[job_id]["terms_applied"] = 0
        logger.info("Job %s: found %d translation units", job_id, len(trans_units))

        if not trans_units:
            # Upload validation already rejects this, so reaching it means the
            # two halves disagree about the document again. Say so, loudly.
            finish_job(job_id, "failed")
            jobs[job_id]["error"] = "XLIFF file contains no <trans-unit> elements to translate."
            logger.error("Job %s: no trans-unit elements found", job_id)
            return

        for idx, trans_unit in enumerate(trans_units):
            # Placeholder-only segments never await the engine; yield anyway so
            # a long run of them cannot starve every other request (#184).
            await asyncio.sleep(0)
            if jobs[job_id]["status"] in ("cancelled", "cancelling"):
                finish_job(job_id, "cancelled")
                logger.info("Job %s: cancelled at unit %d/%d", job_id, idx + 1, len(trans_units))
                return

            source = trans_unit.find("{*}source")
            target = trans_unit.find("{*}target")

            if source is not None and source.text:
                result = await translate_text(source.text, target_lang)
                translated_text = result.text
                jobs[job_id]["terms_applied"] += result.terms_applied

                if target is None:
                    # Same namespace as its <source>; a bare "target" in a
                    # namespaced file would be a foreign element to Transifex.
                    namespace = _namespace_of(source.tag)
                    target = ET.SubElement(
                        trans_unit, f"{{{namespace}}}target" if namespace else "target"
                    )
                target.text = translated_text
                target.set("state", "needs-review-translation")  # Set state for Transifex validation

            jobs[job_id]["completed"] = idx + 1

        _write_xliff(root, output_file)
        finish_job(job_id, "completed")
        jobs[job_id]["download_url"] = f"/download/{job_id}"
        logger.info("Job %s: completed successfully", job_id)

    except asyncio.CancelledError:
        finish_job(job_id, "cancelled")
        logger.info("Job %s: was cancelled", job_id)
        raise
    except HTTPException as e:
        finish_job(job_id, "failed")
        jobs[job_id]["error"] = e.detail
        logger.error("Job %s: failed with HTTP error: %s", job_id, e.detail)
    except Exception as e:
        finish_job(job_id, "failed")
        jobs[job_id]["error"] = errors.internal_error(
            logger, "XLIFF processing failed", e, context=f"Job {job_id}"
        )
