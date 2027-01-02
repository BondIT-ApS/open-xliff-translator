"""Vocabulary overrides: persistent forced translation terms."""
import io
import re
import csv
import html
import string
import logging
import sqlite3
import itertools
from datetime import datetime, timezone
from typing import Any, Iterable, NamedTuple, Optional

from settings import settings

logger = logging.getLogger(__name__)

# Source terms are matched against HTML-escaped text, so these characters
# would not match reliably. Rejected at creation rather than mishandled later.
FORBIDDEN_IN_SOURCE = ("&", "<", ">")


class Term(NamedTuple):
    """A single vocabulary override."""

    id: int
    target_lang: str
    source_term: str
    target_term: str
    match_case: bool
    enabled: bool
    note: Optional[str]


class InvalidTermError(Exception):
    """The term is structurally invalid."""


class DuplicateTermError(Exception):
    """A conflicting term already exists."""


class TermNotFoundError(Exception):
    """No term with that id."""


class LimitExceededError(Exception):
    """A configured glossary limit would be exceeded (issue #186)."""


def _row_to_term(row: sqlite3.Row) -> Term:
    return Term(
        id=row["id"],
        target_lang=row["target_lang"],
        source_term=row["source_term"],
        target_term=row["target_term"],
        match_case=bool(row["match_case"]),
        enabled=bool(row["enabled"]),
        note=row["note"],
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate(source_term: str, target_term: str) -> None:
    if not source_term or not source_term.strip():
        raise InvalidTermError("Source term must not be blank")
    if not target_term or not target_term.strip():
        raise InvalidTermError("Target term must not be blank")
    # Every enabled term joins one alternation that runs on every segment, so
    # its length is bounded (issue #186).
    max_length = settings.max_glossary_term_length
    if len(source_term) > max_length or len(target_term) > max_length:
        raise InvalidTermError(f"Terms may be at most {max_length} characters long")
    for char in FORBIDDEN_IN_SOURCE:
        if char in source_term:
            raise InvalidTermError(
                f"Source term may not contain '{char}' — matching runs against escaped text"
            )


_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _fold(term: str) -> str:
    """Lowercase ASCII only, exactly as SQLite's lower() does.

    The bulk import keys its in-memory conflict index on this, so it agrees
    with the SQL in _check_conflict rather than being stricter than it.
    """
    return term.translate(_ASCII_LOWER)


def _raise_on_conflict(
    candidates: Iterable[tuple],
    target_lang: str,
    source_term: str,
    match_case: bool,
    exclude_id: Optional[int] = None,
) -> None:
    """Apply the conflict rule to (id, source_term, match_case) rows sharing a fold."""
    for row_id, existing_source, existing_match_case in candidates:
        if exclude_id is not None and row_id == exclude_id:
            continue
        if existing_source == source_term:
            raise DuplicateTermError(
                f"'{source_term}' already exists for '{target_lang}'"
            )
        if not (match_case and existing_match_case):
            raise DuplicateTermError(
                f"'{source_term}' collides with existing '{existing_source}'"
                f" for '{target_lang}'; set match case on both to keep them distinct"
            )


def _check_conflict(
    conn: sqlite3.Connection,
    target_lang: str,
    source_term: str,
    match_case: bool,
    exclude_id: Optional[int] = None,
) -> None:
    """Reject an exact duplicate, or an ambiguous case-insensitive collision.

    Two rows that both set match_case are unambiguous even when they differ only
    by casing ('IT' and 'it'), because each matches one exact form. Any other
    collision would leave matching undefined.
    """
    rows = conn.execute(
        "SELECT id, source_term, match_case FROM glossary_terms"
        " WHERE target_lang = ? AND lower(source_term) = lower(?)",
        (target_lang, source_term),
    ).fetchall()
    _raise_on_conflict(
        ((r["id"], r["source_term"], bool(r["match_case"])) for r in rows),
        target_lang,
        source_term,
        match_case,
        exclude_id,
    )


def _vocabulary_full(target_lang: str) -> LimitExceededError:
    limit = settings.max_glossary_terms
    return LimitExceededError(
        f"The vocabulary for '{target_lang}' is full ({limit} terms)"
    )


def _insert_term(
    conn: sqlite3.Connection,
    target_lang: str,
    *,
    source_term: str,
    target_term: str,
    match_case: bool,
    enabled: bool,
    note: Optional[str],
) -> int:
    """Insert one row without validation or commit; return its id."""
    stamp = _now()
    cursor = conn.execute(
        "INSERT INTO glossary_terms"
        " (target_lang, source_term, target_term, match_case, enabled, note,"
        "  created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            target_lang,
            source_term,
            target_term,
            int(match_case),
            int(enabled),
            note,
            stamp,
            stamp,
        ),
    )
    return cursor.lastrowid


def list_terms(
    conn: sqlite3.Connection,
    target_lang: Optional[str] = None,
    enabled_only: bool = False,
) -> list[Term]:
    """Return terms, optionally filtered by language and enabled state."""
    query = "SELECT * FROM glossary_terms"
    clauses, params = [], []
    if target_lang is not None:
        clauses.append("target_lang = ?")
        params.append(target_lang)
    if enabled_only:
        clauses.append("enabled = 1")
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY source_term COLLATE NOCASE"
    return [_row_to_term(r) for r in conn.execute(query, params).fetchall()]


def get_term(conn: sqlite3.Connection, term_id: int) -> Term:
    """Return one term by id, or raise TermNotFoundError."""
    row = conn.execute(
        "SELECT * FROM glossary_terms WHERE id = ?", (term_id,)
    ).fetchone()
    if row is None:
        raise TermNotFoundError(f"No glossary term with id {term_id}")
    return _row_to_term(row)


def create_term(
    conn: sqlite3.Connection,
    target_lang: str,
    source_term: str,
    target_term: str,
    match_case: bool = False,
    enabled: bool = True,
    note: Optional[str] = None,
    commit: bool = True,
) -> Term:
    """Create a term, rejecting invalid input and conflicts.

    commit=False leaves the transaction open so a bulk import can commit once.
    """
    _validate(source_term, target_term)
    _check_conflict(conn, target_lang, source_term, match_case)
    (count,) = conn.execute(
        "SELECT COUNT(*) FROM glossary_terms WHERE target_lang = ?", (target_lang,)
    ).fetchone()
    if count >= settings.max_glossary_terms:
        raise _vocabulary_full(target_lang)
    row_id = _insert_term(
        conn,
        target_lang,
        source_term=source_term,
        target_term=target_term,
        match_case=match_case,
        enabled=enabled,
        note=note,
    )
    if commit:
        conn.commit()
        invalidate_cache()
    return get_term(conn, row_id)


def update_term(conn: sqlite3.Connection, term_id: int, **fields: Any) -> Term:
    """Update the given fields of a term."""
    existing = get_term(conn, term_id)
    merged = existing._replace(
        **{k: v for k, v in fields.items() if k in Term._fields and k != "id"}
    )
    _validate(merged.source_term, merged.target_term)
    _check_conflict(
        conn,
        merged.target_lang,
        merged.source_term,
        merged.match_case,
        exclude_id=term_id,
    )
    conn.execute(
        "UPDATE glossary_terms SET target_lang = ?, source_term = ?, target_term = ?,"
        " match_case = ?, enabled = ?, note = ?, updated_at = ? WHERE id = ?",
        (
            merged.target_lang,
            merged.source_term,
            merged.target_term,
            int(merged.match_case),
            int(merged.enabled),
            merged.note,
            _now(),
            term_id,
        ),
    )
    conn.commit()
    invalidate_cache()
    return get_term(conn, term_id)


def delete_term(conn: sqlite3.Connection, term_id: int) -> None:
    """Delete a term, or raise TermNotFoundError."""
    get_term(conn, term_id)
    conn.execute("DELETE FROM glossary_terms WHERE id = ?", (term_id,))
    conn.commit()
    invalidate_cache()


class CompiledGlossary(NamedTuple):
    """A ready-to-use matcher for one target language."""

    pattern: Optional[re.Pattern]
    exact: dict          # source_term -> Term
    insensitive: dict    # lower(source_term) -> Term, match_case=False only


_cache: dict[str, CompiledGlossary] = {}


def compile_glossary(terms: list[Term]) -> CompiledGlossary:
    """Build one alternation over all enabled terms, longest first.

    Longest-first ordering matters: Python's alternation is
    leftmost-first-alternative, not longest-match, so without it 'Ban' would
    win over 'Ban User'. Lookarounds are used instead of \\b because they
    behave correctly for multi-word and punctuated terms.
    """
    enabled = [t for t in terms if t.enabled]
    if not enabled:
        return CompiledGlossary(None, {}, {})

    ordered = sorted(enabled, key=lambda t: len(t.source_term), reverse=True)
    pattern = re.compile(
        r"(?<!\w)(" + "|".join(re.escape(t.source_term) for t in ordered) + r")(?!\w)",
        re.IGNORECASE,
    )
    return CompiledGlossary(
        pattern=pattern,
        exact={t.source_term: t for t in ordered},
        insensitive={t.source_term.lower(): t for t in ordered if not t.match_case},
    )


def get_compiled(conn: sqlite3.Connection, target_lang: str) -> CompiledGlossary:
    """Return the cached matcher for a language, compiling it on first use."""
    if target_lang not in _cache:
        _cache[target_lang] = compile_glossary(
            list_terms(conn, target_lang, enabled_only=True)
        )
    return _cache[target_lang]


def invalidate_cache() -> None:
    """Drop every compiled matcher. Called after any write."""
    _cache.clear()


def apply_case(matched: str, target: str) -> str:
    """Carry the casing of the matched source text onto the target term.

    The lowercase branch matters: a mid-sentence 'ban' must produce 'bloker',
    not 'Bloker'. An author who wants a term capitalised regardless of source
    casing uses match_case, which bypasses this function entirely.
    """
    if not target:
        return target
    if len(matched) > 1 and matched.isupper():
        return target.upper()
    if matched[0].isupper():
        return target[0].upper() + target[1:]
    return target[0].lower() + target[1:]


def resolve(compiled: CompiledGlossary, matched: str) -> Optional[Term]:
    """Find the row that applies to a matched span.

    1. An exact source_term match wins, whatever its match_case setting.
    2. Otherwise a case-insensitive row for the same lowercased form applies.
    3. Otherwise nothing applies — the span is left for the engine.
    """
    term = compiled.exact.get(matched)
    if term is not None:
        return term
    return compiled.insensitive.get(matched.lower())


def substitute(compiled: CompiledGlossary, matched: str) -> Optional[str]:
    """Return the replacement text for a matched span, or None if none applies."""
    term = resolve(compiled, matched)
    if term is None:
        return None
    if term.match_case:
        return term.target_term
    return apply_case(matched, term.target_term)


# Markup that mask_placeholders leaves in its output: sentinel tags (the only
# '<' left once the text is escaped), the entities html.escape produced, and an
# escaped entity the source itself carried (&amp;quot;). None of it is literal
# text, so terms are matched only in the runs between these spans.
_MARKUP_PATTERN = re.compile(
    r"<[^<>]*>|&(?:amp;)?(?:#\d+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);"
)


def mask_glossary(
    text: str, compiled: CompiledGlossary, originals: list
) -> tuple[str, int]:
    """Replace glossary terms with sentinel tags, appending replacements.

    Runs on text that mask_placeholders has already escaped and masked. Terms
    are matched only in literal text runs, never inside a sentinel tag or an
    entity, so a term such as 'x0' or 'amp' cannot corrupt a placeholder or an
    escaped character. Markup on either side of a run is a non-word boundary,
    exactly as the lookarounds saw it before. Replacements are appended to the
    same `originals` list the placeholders use, continuing the index counter,
    so restore_placeholders handles both uniformly.

    Replacements are HTML-escaped on insertion because restore_placeholders
    unescapes the whole string on the way out.
    """
    if compiled.pattern is None:
        return text, 0

    count = 0

    def _replace(match: re.Match) -> str:
        nonlocal count
        matched = match.group(1)
        replacement = substitute(compiled, matched)
        if replacement is None:
            return match.group(0)
        index = len(originals)
        originals.append(html.escape(replacement, quote=False))
        count += 1
        return f"<x{index}></x{index}>"

    pieces = []
    start = 0
    for markup in _MARKUP_PATTERN.finditer(text):
        pieces.append(compiled.pattern.sub(_replace, text[start:markup.start()]))
        pieces.append(markup.group(0))
        start = markup.end()
    pieces.append(compiled.pattern.sub(_replace, text[start:]))
    return "".join(pieces), count


CSV_COLUMNS = ["source_term", "target_term", "match_case", "enabled", "note"]

# Spreadsheets run a cell starting with one of these as a formula (OWASP CSV
# injection). Export prefixes such a cell with one apostrophe; import removes it.
# A value that already starts with apostrophes before a trigger ("'=x") is
# prefixed too, so stripping one apostrophe on import is always exact.
_FORMULA_LIKE = re.compile(r"'*[=+\-@\t\r]")
_ESCAPED_FORMULA = re.compile(r"'+[=+\-@\t\r]")


def _escape_cell(value: str) -> str:
    return "'" + value if _FORMULA_LIKE.match(value) else value


def _unescape_cell(value: str) -> str:
    return value[1:] if _ESCAPED_FORMULA.match(value) else value


def export_csv(conn: sqlite3.Connection, target_lang: Optional[str] = None) -> str:
    """Serialise terms to CSV text."""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_COLUMNS, lineterminator="\n")
    writer.writeheader()
    for term in list_terms(conn, target_lang):
        writer.writerow(
            {
                "source_term": _escape_cell(term.source_term),
                "target_term": _escape_cell(term.target_term),
                "match_case": int(term.match_case),
                "enabled": int(term.enabled),
                "note": _escape_cell(term.note or ""),
            }
        )
    return buffer.getvalue()


def _truthy(value: Optional[str], default: bool) -> bool:
    if value is None or value == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "y")


def _conflict_index(conn: sqlite3.Connection, target_lang: str) -> dict[str, list[tuple]]:
    """Load a language's terms once, keyed by _fold(source_term), for the bulk import."""
    index: dict[str, list[tuple]] = {}
    for row in conn.execute(
        "SELECT id, source_term, match_case FROM glossary_terms WHERE target_lang = ?",
        (target_lang,),
    ):
        index.setdefault(_fold(row["source_term"]), []).append(
            (row["id"], row["source_term"], bool(row["match_case"]))
        )
    return index


def import_csv(
    conn: sqlite3.Connection, content: str, target_lang: str, mode: str = "merge"
) -> dict:
    """Import terms from CSV text.

    A bad row is skipped and reported rather than failing the whole upload —
    a 200-row vocabulary should not be rejected over one typo. 'replace' runs
    inside a transaction, so a failure leaves the previous vocabulary intact.

    More than max_glossary_import_rows rows rejects the whole file before
    anything changes. Conflicts are checked against an in-memory index built
    with one query, so the import is linear in the number of rows; a per-row
    SQL lookup made it quadratic (issue #186).

    A 'replace' that parses zero valid rows (empty file, wrong header, every
    row invalid) is refused with ``InvalidTermError`` and rolled back: wiping
    the whole vocabulary is never the plausible intent of such a file (#185).
    To empty a vocabulary, delete its terms explicitly.
    """
    if mode not in ("merge", "replace"):
        raise InvalidTermError("mode must be 'merge' or 'replace'")

    content = content.lstrip("﻿")
    reader = csv.DictReader(io.StringIO(content))
    try:
        rows = list(itertools.islice(reader, settings.max_glossary_import_rows + 1))
    except csv.Error as e:
        logger.warning("Glossary import rejected: malformed CSV at line %d (%s)", reader.line_num, e)
        raise InvalidTermError(
            f"Malformed CSV near line {reader.line_num}: check quoting, and that no field"
            f" exceeds {csv.field_size_limit()} characters"
        ) from e
    if len(rows) > settings.max_glossary_import_rows:
        raise LimitExceededError(
            f"CSV has more than {settings.max_glossary_import_rows} rows; split it into smaller files"
        )

    imported, skipped, errors = 0, 0, []
    try:
        if mode == "replace":
            conn.execute(
                "DELETE FROM glossary_terms WHERE target_lang = ?", (target_lang,)
            )

        index = _conflict_index(conn, target_lang)
        count = sum(len(candidates) for candidates in index.values())

        for number, row in enumerate(rows, start=2):
            source_term = _unescape_cell((row.get("source_term") or "").strip())
            target_term = _unescape_cell((row.get("target_term") or "").strip())
            match_case = _truthy(row.get("match_case"), False)
            try:
                _validate(source_term, target_term)
                candidates = index.setdefault(_fold(source_term), [])
                _raise_on_conflict(candidates, target_lang, source_term, match_case)
                if count >= settings.max_glossary_terms:
                    raise _vocabulary_full(target_lang)
                row_id = _insert_term(
                    conn,
                    target_lang,
                    source_term=source_term,
                    target_term=target_term,
                    match_case=match_case,
                    enabled=_truthy(row.get("enabled"), True),
                    note=_unescape_cell((row.get("note") or "").strip()) or None,
                )
                candidates.append((row_id, source_term, match_case))
                count += 1
                imported += 1
            except (InvalidTermError, DuplicateTermError, LimitExceededError) as e:
                skipped += 1
                errors.append(f"Row {number}: {e}")
        if mode == "replace" and imported == 0:
            detail = f" ({errors[0]})" if errors else ""
            raise InvalidTermError(
                "Refusing to replace the vocabulary: the CSV has no valid rows"
                f"{detail}. Expected a header of {', '.join(CSV_COLUMNS)}."
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        invalidate_cache()

    logger.info(
        "Glossary import (%s): %d imported, %d skipped", mode, imported, skipped
    )
    return {"imported": imported, "skipped": skipped, "errors": errors}
