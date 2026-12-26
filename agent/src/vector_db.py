"""Read-only PostgreSQL + pgvector queries against one RAG snapshot.

Every query takes the snapshot schema (``rag_s<id>`` or the legacy ``rag``)
explicitly and composes it with ``psycopg2.sql.Identifier``; ``search_path``
is never used, because pooled connections are reused across requests and a
leftover session setting would silently point a query at the wrong snapshot.

The agent connects as the read-only role ``rag_agent`` when
``postgres_agent_password`` is set; otherwise it falls back to the database
superuser and warns.
"""

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from functools import wraps
from typing import Any

import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool

from .settings import settings

AGENT_ROLE = "rag_agent"

logger = logging.getLogger(__name__)

# Module-level connection pool (singleton), guarded by a lock so concurrent
# first-callers don't each build a pool and orphan each other's connections.
_connection_pool: ThreadedConnectionPool | None = None
_pool_lock = threading.Lock()

# Transient errors that should trigger retry
TRANSIENT_ERRORS = (
    psycopg2.OperationalError,  # Connection issues, server restart
    psycopg2.InterfaceError,  # Connection lost during operation
)


def retry_on_transient_error(max_attempts: int = 3, delay_seconds: float = 0.1):
    """Decorator to retry database operations on transient failures.

    Args:
        max_attempts: Maximum number of retry attempts (default: 3)
        delay_seconds: Initial delay between retries in seconds (default: 0.1)
    """
    import time

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            for attempt in range(max_attempts):
                try:
                    return func(*args, **kwargs)
                except TRANSIENT_ERRORS:
                    if attempt < max_attempts - 1:
                        # Exponential backoff
                        sleep_time = delay_seconds * (2**attempt)
                        time.sleep(sleep_time)
                    else:
                        # Final attempt failed, re-raise
                        raise

        return wrapper

    return decorator


def _get_connection_pool() -> ThreadedConnectionPool:
    """
    Get or create the connection pool singleton.

    Returns:
        ThreadedConnectionPool instance
    """
    global _connection_pool
    # Double-checked locking: fast path without the lock once initialized.
    if _connection_pool is None:
        with _pool_lock:
            if _connection_pool is None:
                user, password = _credentials()
                try:
                    _connection_pool = ThreadedConnectionPool(
                        minconn=1,
                        maxconn=20,
                        host=settings.postgres_host,
                        port=settings.postgres_port,
                        database=settings.postgres_db,
                        user=user,
                        password=password,
                        connect_timeout=10,
                        keepalives=1,
                        keepalives_idle=30,
                        keepalives_interval=10,
                        keepalives_count=5,
                    )
                    logger.info(
                        "Connection pool created as %s: maxconn=20 with keepalives",
                        user,
                    )
                except Exception:
                    logger.exception("Failed to create connection pool")
                    raise
    return _connection_pool


def _credentials() -> tuple[str, str]:
    if settings.postgres_agent_password:
        return AGENT_ROLE, settings.postgres_agent_password
    logger.warning(
        "POSTGRES_AGENT_PASSWORD is not set: connecting as %s, which can write. "
        "Set it to use the read-only %s role.",
        settings.postgres_user,
        AGENT_ROLE,
    )
    return settings.postgres_user, settings.postgres_password


def close_connection_pool() -> None:
    """
    Close all connections in the pool.

    Call this during application shutdown for graceful cleanup.
    """
    global _connection_pool
    with _pool_lock:
        if _connection_pool is not None:
            try:
                _connection_pool.closeall()
                _connection_pool = None
                logger.info("Connection pool closed")
            except Exception:
                logger.exception("Error closing connection pool")


class _Connection:
    """Internal connection context manager."""

    def __init__(self) -> None:
        # Hold the exact pool we borrow from so the connection is always
        # returned to that same pool, even if the global is later swapped.
        self._pool = _get_connection_pool()
        self._conn = self._pool.getconn()
        self._cursor = None

    def __enter__(self):
        self._cursor = self._conn.cursor(cursor_factory=RealDictCursor)
        return self

    def __exit__(self, exc_type, *_):
        try:
            try:
                if exc_type:
                    self._conn.rollback()
                    logger.debug("Transaction rolled back due to exception")
                else:
                    self._conn.commit()
                    logger.debug("Transaction committed")
            finally:
                if self._cursor:
                    self._cursor.close()
        except Exception:
            # Connection is in an unknown state: discard it via putconn(close=True)
            # so the pool frees the slot. Closing it directly would leak the slot
            # and eventually exhaust the pool.
            logger.exception("Error finalizing transaction; discarding connection")
            try:
                self._pool.putconn(self._conn, close=True)
            except Exception:
                logger.exception("Error discarding connection")
            if exc_type is None:
                # Commit failed: propagate so callers don't assume the write
                # succeeded (also lets transient-error retry kick in).
                raise
            return  # original exception from the with-body propagates

        try:
            self._pool.putconn(self._conn)
            logger.debug("Connection returned to pool")
        except Exception:
            logger.exception("Error returning connection to pool")

    def cursor(self):
        """Get the cursor for executing queries."""
        if self._cursor is None:
            raise RuntimeError("Cursor is only available within the context manager")
        return self._cursor


@contextmanager
def read_cursor() -> Iterator[Any]:
    """A dict cursor in a short read transaction (used by the snapshot poller)."""
    with _Connection() as conn:
        yield conn.cursor()


def _table(schema: str, table: str) -> sql.Composed:
    return sql.SQL("{}.{}").format(sql.Identifier(schema), sql.Identifier(table))


@retry_on_transient_error()
def search_similar_chunks(
    schema: str,
    query_embedding: list[float],
    match_threshold: float,
    match_count: int,
    doc_id_filter: list[str] | None = None,
    include_text: bool = True,
    format_version: int = 1,
) -> list[dict[str, Any]]:
    """
    Search for similar chunks using vector similarity.

    Args:
        schema: the snapshot schema to read
        query_embedding: embedding vector; its dimension must match the
            snapshot's vector space (its `embedding halfvec(N)` column)
        match_threshold: Minimum cosine similarity threshold
        match_count: Maximum number of results to return
        doc_id_filter: Optional list of doc_ids to restrict search
        include_text: Whether to include full text in results (False saves bandwidth for grading)
        format_version: Snapshot format. Format 1 has no ``heading_anchor`` column, so the query must not name it.

    Returns:
        List of matching chunks with similarity scores
    """
    # The inner query orders by the raw `<=>` distance with a LIMIT so pgvector
    # can serve it from the HNSW index; the threshold is applied afterwards.
    # Filtering or ordering on the derived similarity would force a full scan.
    # LEFT JOIN, not INNER: a chunk whose title row is missing (a transcript
    # indexed before the title sync caught up) must still be retrievable, with
    # the caller falling back to a rule-derived label.
    params: list[Any] = [query_embedding]
    doc_filter_sql = sql.SQL("")
    if doc_id_filter:
        doc_filter_sql = sql.SQL("AND c.doc_id = ANY(%s)")
        params.append(list(doc_id_filter))
    params.extend([query_embedding, match_count, match_threshold])

    query = sql.SQL(
        """
        SELECT * FROM (
            SELECT
                c.chunk_id,
                c.doc_id,
                d.title,
                c.chunk_index,
                c.heading,
                {anchor_column}
                {text_column}
                c.word_count,
                1 - (c.embedding <=> %s::halfvec) AS similarity
            FROM {chunks} c
            LEFT JOIN {documents} d ON d.doc_id = c.doc_id
            WHERE c.embedding IS NOT NULL {doc_filter}
            ORDER BY c.embedding <=> %s::halfvec
            LIMIT %s
        ) nearest
        WHERE similarity >= %s
        ORDER BY similarity DESC, chunk_id
        """
    ).format(
        text_column=sql.SQL("c.text," if include_text else ""),
        anchor_column=sql.SQL("c.heading_anchor," if format_version >= 2 else ""),
        chunks=_table(schema, "document_chunks"),
        documents=_table(schema, "documents"),
        doc_filter=doc_filter_sql,
    )

    with _Connection() as conn:
        cursor = conn.cursor()
        cursor.execute(query, params)
        results = cursor.fetchall()
        return [dict(row) for row in results]


@retry_on_transient_error()
def fetch_chunk_texts(schema: str, chunk_ids: list[str]) -> dict[str, str]:
    """
    Fetch full text for specific chunks by their IDs.

    Used to lazily load text only for relevant documents after grading.

    Args:
        schema: the snapshot schema to read
        chunk_ids: List of chunk_id values to fetch text for

    Returns:
        Dict mapping chunk_id to text content
    """
    if not chunk_ids:
        return {}

    query = sql.SQL(
        "SELECT chunk_id, text FROM {chunks} WHERE chunk_id = ANY(%s)"
    ).format(chunks=_table(schema, "document_chunks"))

    with _Connection() as conn:
        cursor = conn.cursor()
        cursor.execute(query, (list(chunk_ids),))
        return {row["chunk_id"]: row["text"] for row in cursor.fetchall()}


# The transcripts repo marks an episode whose official Bilibili video is gone
# with a `下架` field right after the date: `发布日期 2026-12-13 | 下架 | [YouTube](...)`.
# Only the head of the page is read, so the bodies are not decompressed in full.
_TAKEN_DOWN_SQL = sql.SQL(
    r"left(body_markdown, 1000) ~ "
    r"'(^|\n)发布日期 \d{4}-\d{2}-\d{2} \| 下架( \||\r|\n|$)' AS taken_down"
)


def _taken_down_column(schema: str) -> sql.SQL:
    """The marker as a boolean column; false on snapshots without the Markdown."""
    if _transcripts_have_markdown(schema):
        return _TAKEN_DOWN_SQL
    return sql.SQL("false AS taken_down")


@retry_on_transient_error()
def list_transcripts(schema: str) -> list[dict[str, Any]]:
    """Return deterministic reader-navigation metadata for every transcript."""
    taken_down = _taken_down_column(schema)
    with _Connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            sql.SQL(
                """
                SELECT doc_id, canonical_title, source_title, channel,
                       publication_date, source_hash, updated_at, {taken_down}
                FROM {transcripts}
                -- Newest first within each channel; undated episodes sink to the end.
                ORDER BY channel,
                         publication_date DESC NULLS LAST,
                         doc_id DESC;
                """
            ).format(transcripts=_table(schema, "transcripts"), taken_down=taken_down)
        )
        return [dict(row) for row in cursor.fetchall()]


def latest_desk(schema: str, size: int, with_anchors: bool) -> list[dict[str, Any]]:
    """The newest transcripts with their ordered topic headings.

    Landing-desk payload for the reader home page, cached in memory by the
    caller and rebuilt only when the snapshot changes. Headings come from the
    chunk table — the same citation data answers use — so the body text is
    never read here. ``with_anchors`` is False for format 1 snapshots, whose
    chunks carry no ``heading_anchor``; those items get empty heading lists.
    """
    taken_down = _taken_down_column(schema)
    with _Connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            sql.SQL(
                """
                SELECT doc_id, canonical_title, source_title, channel,
                       publication_date, {taken_down}
                FROM {transcripts}
                ORDER BY publication_date DESC NULLS LAST, doc_id DESC
                LIMIT %s;
                """
            ).format(transcripts=_table(schema, "transcripts"), taken_down=taken_down),
            (size,),
        )
        items = [dict(row) for row in cursor.fetchall()]
        if not items or not with_anchors:
            return items
        cursor.execute(
            sql.SQL(
                """
                SELECT c.doc_id, c.heading, c.heading_anchor,
                       MIN(c.chunk_index) AS first_chunk
                FROM {chunks} c
                WHERE c.doc_id = ANY(%s)
                GROUP BY c.doc_id, c.heading, c.heading_anchor
                ORDER BY c.doc_id, MIN(c.chunk_index);
                """
            ).format(chunks=_table(schema, "document_chunks")),
            ([item["doc_id"] for item in items],),
        )
        headings: dict[str, list[dict[str, Any]]] = {}
        for row in cursor.fetchall():
            # 正文/附录 are document structure, not topics; a missing anchor
            # still renders, it just links to the document top.
            if row["heading"] in (None, "", "正文", "附录"):
                continue
            headings.setdefault(row["doc_id"], []).append(
                {"text": row["heading"], "anchor": row["heading_anchor"] or ""}
            )
        for item in items:
            item["headings"] = headings.get(item["doc_id"], [])
        return items


_markdown_column: dict[str, bool] = {}


def _transcripts_have_markdown(schema: str) -> bool:
    cached = _markdown_column.get(schema)
    if cached is not None:
        return cached
    with _Connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = %s AND table_name = 'transcripts'
                  AND column_name = 'body_markdown'
            ) AS has_markdown
            """,
            (schema,),
        )
        row = cursor.fetchone()
        found = row is not None and bool(row["has_markdown"])
    _markdown_column[schema] = found
    return found


@retry_on_transient_error()
def get_transcript(schema: str, doc_id: str) -> dict[str, Any] | None:
    """Return one sanitized reader projection by exact canonical URI."""
    fields = [
        "doc_id",
        "canonical_title",
        "source_title",
        "channel",
        "publication_date",
        "body_html",
        "source_hash",
        "updated_at",
    ]
    if _transcripts_have_markdown(schema):
        fields.insert(fields.index("source_hash"), "body_markdown")
    with _Connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            sql.SQL(
                """
                SELECT {columns}
                FROM {transcripts}
                WHERE doc_id = %s;
                """
            ).format(
                columns=sql.SQL(", ").join(sql.Identifier(name) for name in fields),
                transcripts=_table(schema, "transcripts"),
            ),
            (doc_id,),
        )
        row = cursor.fetchone()
        return dict(row) if row else None
