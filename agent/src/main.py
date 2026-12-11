"""FastAPI application for BedtimeNews Agentic RAG service."""

import asyncio
import hashlib
import json
import logging
from contextlib import asynccontextmanager
from pathlib import PurePosixPath
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .chat import (
    CHAT_UNAVAILABLE_MESSAGE,
    ChatTimeout,
    nonstream_chat_with_limit,
    stream_chat,
)
from .models import ChatRequest, ChatResponse
from .search import SearchOptions, SearchResponse, search
from .settings import settings
from .snapshots import SnapshotUnavailable, snapshot_manager
from .vector_db import (
    close_connection_pool,
    get_transcript,
    latest_desk,
    list_transcripts,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Manage application lifespan."""
    logger.info("Starting up")
    logger.info(
        f"Using models: FAST={settings.generation.fast_model or settings.generation.model}, GENERATION={settings.generation.model}"
    )
    # Select the snapshot now and keep following the registry every 15 s.
    # A database that is down does not stop startup: the agent stays up, not
    # ready (/health 503), and the poller reconnects.
    await asyncio.to_thread(snapshot_manager.start)
    yield
    logger.info("Shutting down")
    await asyncio.to_thread(snapshot_manager.stop)
    close_connection_pool()


app = FastAPI(lifespan=lifespan)


@app.get("/search", response_model=SearchResponse)
async def keyword_search(
    q: str = Query(min_length=1, max_length=512),
    limit: int = Query(default=20, ge=1, le=50),
    cursor: str | None = Query(default=None, max_length=16384),
    sort: Literal["relevance", "date"] = "relevance",
    channel: str | None = Query(
        default=None, max_length=100, pattern=r"^[A-Za-z0-9_-]+$"
    ),
    year: int | None = Query(default=None, ge=1900, le=2100),
) -> SearchResponse:
    """Rank transcripts for a keyword query or a question; see search.py."""
    options = SearchOptions(sort=sort, channel=channel, year=year)
    try:
        return await asyncio.to_thread(search, q, limit, cursor, options)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Keyword search unavailable")
        raise HTTPException(503, "Search service unavailable") from exc


@app.get("/health")
async def health() -> JSONResponse:
    """Readiness: database reachable and a readable snapshot selected.

    Served from the snapshot poller's last result (at most 15 s old); it
    neither queries the database nor calls a model. indexer_status is
    informational and does not affect readiness: an old snapshot still serves.
    """
    ready, body = snapshot_manager.health()
    return JSONResponse(
        jsonable_encoder(body),
        status_code=status.HTTP_200_OK
        if ready
        else status.HTTP_503_SERVICE_UNAVAILABLE,
        headers={"Cache-Control": "no-cache"},
    )


# ============================================================================
# Chat Endpoint (Agentic RAG)
# ============================================================================
@app.post("/chat", response_model=ChatResponse)
async def chat(request: ChatRequest):
    """
    Intelligent Q&A using the BedtimeNews Agentic RAG system.

    Agentic RAG Pipeline:
    1. Routing: Determines if the question needs retrieval or constrained
       direct handling
    2. Query Rewriting: Optimizes search queries for better retrieval
    3. Retrieval: Multi-query semantic search
    4. Document Grading: Filters relevant documents using LLM
    5. Answer Generation: Synthesizes answer with citations

    Features:
    - Automatic routing (RAG vs greeting/out-of-scope handling)
    - Multi-query retrieval for better coverage
    - Document relevance grading
    - Markdown-link citations to the source episodes
    - Optional streaming support

    Args:
        request: Chat request with question and options

    Returns:
        ChatResponse with the generated answer,
        OR StreamingResponse of SSE events (if stream=True)
    """
    logger.debug(f"Chat: '{request.question[:100]}...', stream={request.stream}")

    # Exception is caught and transformed to error message SSE inside stream_chat,
    # no try-catch needed.
    if request.stream:
        return StreamingResponse(
            stream_chat(request),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    try:
        # The RAG pipeline is synchronous (seconds of LLM calls); it runs in a
        # worker thread so it doesn't block the event loop for other requests,
        # bounded by the overall /chat limit (chat.CHAT_TIME_LIMIT_S).
        return await nonstream_chat_with_limit(request)
    except ChatTimeout as e:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(e)
        ) from e
    except SnapshotUnavailable as e:
        # Same fixed text as the stream path. The poller's reason can name the
        # vector space and a pinned snapshot id, and it stays in the log.
        logger.warning("Chat unavailable: %s", e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=CHAT_UNAVAILABLE_MESSAGE,
        ) from e
    except Exception as e:
        # The exception text stays in the log; it can carry upstream URLs,
        # SQL or provider messages that do not belong in a response.
        logger.exception("Chat error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Chat processing failed",
        ) from e


def _validate_transcript_uri(doc_id: str) -> str:
    """Accept only canonical relative Markdown URIs, never filesystem paths."""
    if not doc_id or "\x00" in doc_id or "\\" in doc_id:
        raise HTTPException(status_code=404, detail="Transcript not found")
    if any(part in {"", ".", ".."} for part in doc_id.split("/")):
        raise HTTPException(status_code=404, detail="Transcript not found")
    path = PurePosixPath(doc_id)
    if path.is_absolute() or path.suffix.lower() != ".md":
        raise HTTPException(status_code=404, detail="Transcript not found")
    return path.as_posix()


def _etag_for(payload) -> str:
    encoded = json.dumps(
        jsonable_encoder(payload),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return f'"{hashlib.sha256(encoded).hexdigest()}"'


def _conditional_json(request: Request, payload, etag: str) -> Response:
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return JSONResponse(jsonable_encoder(payload), headers=headers)


@app.get("/transcripts")
async def transcript_index(request: Request) -> Response:
    """Reader-navigation metadata reconstructed from upstream Markdown."""
    try:
        snapshot = snapshot_manager.require()
        items = await asyncio.to_thread(list_transcripts, snapshot.schema_name)
    except SnapshotUnavailable as exc:
        logger.warning("Transcript index unavailable: %s", exc)
        raise _transcripts_unavailable() from exc
    except Exception as exc:
        logger.exception("Transcript index unavailable")
        raise _transcripts_unavailable() from exc
    payload = {"items": items}
    return _conditional_json(request, payload, _etag_for(payload))


def _transcripts_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Transcript service unavailable",
    )


@app.get(
    "/transcripts/{doc_id:path}",
    responses={404: {"description": "No transcript with this URI"}},
)
async def transcript_detail(doc_id: str, request: Request) -> Response:
    """One sanitized reader document selected only by its exact DB URI."""
    canonical = _validate_transcript_uri(doc_id)
    try:
        snapshot = snapshot_manager.require()
        article = await asyncio.to_thread(
            get_transcript, snapshot.schema_name, canonical
        )
    except SnapshotUnavailable as exc:
        logger.warning("Transcript unavailable: %s", exc)
        raise _transcripts_unavailable() from exc
    except Exception as exc:
        logger.exception("Transcript unavailable: %s", canonical)
        raise _transcripts_unavailable() from exc
    if article is None:
        raise HTTPException(status_code=404, detail="Transcript not found")
    return _conditional_json(request, article, _etag_for(article))


# Fixed backend-side on purpose: the landing desk's size is not a client knob,
# and this endpoint is internal-only — web renders it server-side and must not
# proxy it — so no public API exposes the newest-transcripts list.
LATEST_DESK_SIZE = 50
_latest_desk_cache: dict[str, Any] = {}
_latest_desk_lock = asyncio.Lock()


@app.get("/latest", include_in_schema=False)
async def latest_desk_endpoint() -> Response:
    """Landing-desk payload, rebuilt only when the snapshot id changes.

    Snapshots are immutable, so the snapshot id is a complete cache key: a
    rebuild happens on the first request after the poller switches snapshots,
    under a lock so concurrent cold requests share one build.
    """
    async with _latest_desk_lock:
        try:
            snapshot = snapshot_manager.require()
        except SnapshotUnavailable as exc:
            logger.warning("Latest desk unavailable: %s", exc)
            raise _transcripts_unavailable() from exc
        if _latest_desk_cache.get("snapshot_id") != snapshot.snapshot_id:
            try:
                items = await asyncio.to_thread(
                    latest_desk,
                    snapshot.schema_name,
                    LATEST_DESK_SIZE,
                    snapshot.format_version >= 2,
                )
            except Exception as exc:
                logger.exception("Latest desk unavailable")
                raise _transcripts_unavailable() from exc
            _latest_desk_cache.clear()
            _latest_desk_cache["snapshot_id"] = snapshot.snapshot_id
            _latest_desk_cache["payload"] = {
                "snapshot_id": snapshot.snapshot_id,
                "items": items,
            }
    return JSONResponse(jsonable_encoder(_latest_desk_cache["payload"]))
