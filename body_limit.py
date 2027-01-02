"""
Request body size limits, enforced on the raw ASGI stream (issue #186).

Starlette parses a ``multipart/form-data`` body -- and spools every file part to
a ``SpooledTemporaryFile``, in memory up to 1 MB and on disk beyond that --
*before* a FastAPI route handler runs. Its ``max_part_size`` only applies to
plain form fields, never to file parts. So a size check inside the handler
(``validation.py``) runs after the disk and CPU it was meant to protect have
already been spent.

:class:`BodyLimitMiddleware` sits in front of all of that and refuses an
oversized body with ``413`` in two ways:

1. On a declared ``Content-Length`` over the limit, before a single body byte
   is read and before the route -- or its form parser -- ever runs.
2. By counting the bytes actually streamed through ``receive``, so a chunked
   request with no ``Content-Length``, or one that understates it, is cut off
   at the first chunk past the limit.

Each route gets its own cap, read from ``settings`` on every request:

* ``/upload``: ``max_upload_bytes`` plus :data:`MULTIPART_OVERHEAD_BYTES` for
  the multipart boundary and part headers. The handler still checks the file
  part itself against ``max_upload_bytes`` exactly.
* ``/api/glossary/import``: ``max_glossary_import_bytes`` plus the same overhead.
* Everything else: ``max_request_body_bytes``, a small default that comfortably
  fits the JSON bodies the API accepts.
"""
from __future__ import annotations

import logging
from typing import NamedTuple, Optional

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from settings import settings

logger = logging.getLogger(__name__)

#: Allowance on top of a file cap for the multipart envelope: boundaries, the
#: part's ``Content-Disposition`` (which carries the client's filename) and
#: ``Content-Type`` headers. Generous, and still negligible next to the caps.
MULTIPART_OVERHEAD_BYTES = 64 * 1024

UPLOAD_PATH = "/upload"
GLOSSARY_IMPORT_PATH = "/api/glossary/import"


class BodyLimit(NamedTuple):
    """The cap for one request."""

    max_bytes: int  # enforced against the raw body
    advertised: int  # the limit a caller should be told about
    label: str


def limit_for(path: str) -> BodyLimit:
    """Return the body cap that applies to ``path``."""
    if path == UPLOAD_PATH:
        return BodyLimit(
            settings.max_upload_bytes + MULTIPART_OVERHEAD_BYTES,
            settings.max_upload_bytes,
            "upload",
        )
    if path == GLOSSARY_IMPORT_PATH:
        return BodyLimit(
            settings.max_glossary_import_bytes + MULTIPART_OVERHEAD_BYTES,
            settings.max_glossary_import_bytes,
            "glossary import",
        )
    return BodyLimit(
        settings.max_request_body_bytes, settings.max_request_body_bytes, "request body"
    )


def _declared_length(scope: Scope) -> Optional[int]:
    """Return the ``Content-Length`` header as an int, or None if absent or unusable."""
    for name, value in scope.get("headers", []):
        if name == b"content-length":
            try:
                declared = int(value)
            except ValueError:
                return None
            return declared if declared >= 0 else None
    return None


def _too_large_response(rule: BodyLimit) -> JSONResponse:
    megabytes = rule.advertised / (1024 * 1024)
    return JSONResponse(
        status_code=413,
        content={
            "detail": (
                f"Request too large. The maximum {rule.label} size is "
                f"{rule.advertised} bytes ({megabytes:.2f} MB)."
            )
        },
        headers={"Connection": "close"},
    )


class _BodyTooLarge(Exception):
    """Raised from ``receive`` once the streamed body passes the cap."""


class BodyLimitMiddleware:
    """Pure ASGI middleware that refuses request bodies over the per-route cap."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        rule = limit_for(path)

        declared = _declared_length(scope)
        if declared is not None and declared > rule.max_bytes:
            logger.warning(
                "Rejecting %s: declared Content-Length %d exceeds limit %d",
                path,
                declared,
                rule.max_bytes,
            )
            await _too_large_response(rule)(scope, receive, send)
            return

        state = {"received": 0, "exceeded": False, "started": False}

        async def limited_receive() -> Message:
            message = await receive()
            if message["type"] == "http.request":
                state["received"] += len(message.get("body", b""))
                if state["received"] > rule.max_bytes:
                    state["exceeded"] = True
                    raise _BodyTooLarge()
            return message

        async def guarded_send(message: Message) -> None:
            # Once the cap is hit, whatever the app makes of the aborted read
            # (FastAPI turns it into a 400) is dropped in favour of the 413.
            if state["exceeded"]:
                return
            if message["type"] == "http.response.start":
                state["started"] = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:  # pylint: disable=broad-except
            if not state["exceeded"]:
                raise

        if state["exceeded"]:
            logger.warning(
                "Rejecting %s: streamed body exceeded limit %d", path, rule.max_bytes
            )
            if not state["started"]:
                await _too_large_response(rule)(scope, receive, send)
