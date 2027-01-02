"""Client-safe messages for unexpected failures."""
import logging
import secrets


def internal_error(
    logger: logging.Logger, summary: str, exc: BaseException, context: str = ""
) -> str:
    """Log an unexpected exception in full and return a message safe for a client.

    Exception text can carry filesystem paths and internals, so it stays in the
    server log. The client gets the summary plus a short reference that appears
    in the same log line, which is enough to find the traceback. `context`
    (a job id, say) is logged but never returned.
    """
    reference = secrets.token_hex(4)
    prefix = f"{context}: " if context else ""
    logger.error("%s%s (reference %s)", prefix, summary, reference, exc_info=exc)
    return f"{summary} (reference {reference})"
