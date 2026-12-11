"""
LangGraph workflow implementing the Agentic RAG (Retrieval-Augmented Generation) system.

This module defines the state machine that powers the BedtimeNews agent, orchestrating
query routing, retrieval optimization, and answer generation through a series of
interconnected nodes and conditional edges.

Graph Structure:
    The workflow is a directed graph where nodes represent processing steps and
    edges control flow between them. See ``docs/diagrams/agent-workflow.svg``.
    Every turn is condensed and routed. The RAG branch rewrites, retrieves,
    grades, optionally retries, and generates. The direct branch handles
    greetings or redirects out-of-scope questions without answering them from
    model knowledge.

    Key conditional edges:
    - route to query_rewrite/direct: Decides if the archive should be searched
    - grade → generate/rewrite: Decides to generate answer or retry search

Node Functions:
    Each node function receives AgentState, performs computation, and returns
    updated state.

    - _condense_node: Resolves follow-up references against client history
    - _route_node: Classifies input as greeting, out-of-scope, or RAG-needed
    - _query_rewrite_node: Optimizes queries for vector search
    - _retrieve_node: Searches document embeddings via pgvector
    - _documents_grade_node: Filters search results by relevance
    - _answer_generate_node: Synthesizes answer with citations
    - _direct_answer_node: Handles greetings and archive redirects without retrieval

Control Flow Functions:
    Conditional edge functions that decide which path to take:

    - _should_retrieve: Returns 'retrieve' for RAG queries, otherwise 'direct'
    - _should_refine_query: Returns 'rewrite' to retry, 'generate' to answer

State Management:
    AgentState (TypedDict) holds all workflow state and evolves through nodes:
    - Initial state: question, optional history, the RAG snapshot pinned for
      this request, and retry counters
    - After condense: standalone_question resolved
    - After route: needs_retrieval flag set
    - After query_rewrite: rewritten_queries added
    - After retrieve: documents populated with search results
    - After grade: relevant_documents filtered
    - After generate/direct: final_answer produced
    - Throughout: reasoning_steps accumulated for debugging

Retry Logic:
    The workflow performs one broader query-rewrite retry if the first retrieval
    yields no relevant documents. ``iteration_count`` and ``max_iterations``
    carry that limit in graph state.

Singleton Graph:
    The compiled workflow graph is cached as a singleton (graph) for performance.

Note:
    This module focuses on workflow orchestration. Retrieval implementation is
    delegated to retriever.py, and LLM interactions use models configured in settings.py.
"""

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Any, Literal, TypedDict
from urllib.parse import quote, unquote

from langchain_core.documents import Document
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages
from langgraph.graph.state import CompiledStateGraph

from .models import RetrieveRequest
from .retriever import retriever
from .settings import settings
from .snapshots import Snapshot
from .uri_mapping import derive_title
from .vector_db import fetch_chunk_texts

logger = logging.getLogger(__name__)

# Cached LLM instances — created once and reused across all requests.
# All three point at the generation endpoint (OpenAI-compatible; the vendor is
# whatever config.yml points at).
_fast_llm = ChatOpenAI(
    model=settings.generation.fast_model or settings.generation.model,
    temperature=0,
    **settings.generation.client_kwargs("generation"),
)
_generation_llm = ChatOpenAI(
    model=settings.generation.model,
    temperature=0.3,
    reasoning_effort="low",
    **settings.generation.client_kwargs("generation"),
)
_direct_llm = ChatOpenAI(
    model=settings.generation.model,
    temperature=0.7,
    reasoning_effort="low",
    **settings.generation.client_kwargs("generation"),
)

# The first retrieval plus one broader query-rewrite retry.
MAX_ITERATIONS = 2

_GRADING_SYSTEM_PROMPT = """You are a document relevance grader.

Assess which documents are relevant to the user's input (question, topic, or statement).

Each document is shown as a heading followed by an excerpt from its text. The
heading is the transcript section the excerpt came from, so it is usually a real
topic label — but it describes only that one section of a wide-ranging episode.
Judge by the excerpt; a heading that looks off-topic, or is missing entirely, is
not by itself evidence that the document is irrelevant.

A document is RELEVANT if it:
- Discusses the same topic, event, or entity mentioned in the user input
- Provides context, background, or related information
- Contains opinions or analyses related to the topic

For each document, respond with its number if relevant.
Return ONLY the numbers of relevant documents, separated by commas (e.g., "1,3,5" or "2,4,7,9").
If no documents are relevant, respond with "NONE".
If all documents are relevant, you can respond with "ALL"."""


# ============================================================================
# State that flows through nodes during workflow
# ============================================================================


class AgentState(TypedDict):
    """State for the Agentic RAG workflow.

    This state flows through all nodes in the graph, accumulating information
    and transformations at each step.
    """

    question: str  # User input for this turn, as typed

    # The RAG snapshot this request reads, taken once when the request starts:
    # every retrieval of one answer sees the same data even if a new snapshot
    # is published meanwhile.
    snapshot: Snapshot

    history: list[dict]  # Prior turns: {question, answer, grounded}

    # `question` resolved against `history` into something that stands alone
    # ("那它的房价呢" -> "鹤岗的房价怎么样"). Every node downstream of condense
    # reads this instead of `question`, which is what lets routing, retrieval and
    # grading stay exactly as they were for single-turn chats.
    standalone_question: str

    needs_retrieval: bool  # Routing decision, True if RAG path, False if direct LLM

    rewritten_queries: list[str]  # Transformed search queries

    documents: list[Document]  # Retrieved documents

    relevant_documents: list[Document]  # Filtered relevant chunks after grading

    final_answer: str  # Generated final answer with citations

    followups: list[str]  # Suggested next questions, drawn from retrieved docs

    # True when post-processing changed the answer in a way the client cannot
    # reproduce from the token stream, so the canonical text must be re-sent.
    answer_repaired: bool

    reasoning_steps: Annotated[list[BaseMessage], add_messages]  # Reasoning trace

    iteration_count: int  # For query refinement loops

    max_iterations: int  # Limit for query refinement


# ============================================================================
# Graph Construction
# ============================================================================


def _create_agent_graph() -> CompiledStateGraph[AgentState, Any, Any, Any]:
    """
    Build the LangGraph workflow for Agentic RAG.

    The workflow is documented visually in
    ``docs/diagrams/agent-workflow.svg``.
    """
    workflow: StateGraph = StateGraph(AgentState)

    workflow.add_node("condense", _condense_node)
    workflow.add_node("route", _route_node)
    workflow.add_node("query_rewrite", _query_rewrite_node)
    workflow.add_node("retrieve", _retrieve_node)
    workflow.add_node("grade", _documents_grade_node)
    workflow.add_node("generate", _answer_generate_node)
    workflow.add_node("direct", _direct_answer_node)

    workflow.set_entry_point("condense")
    workflow.add_edge("condense", "route")
    workflow.add_conditional_edges(
        "route",
        _should_retrieve,
        {
            "retrieve": "query_rewrite",
            "direct": "direct",
        },
    )
    workflow.add_edge("query_rewrite", "retrieve")
    workflow.add_edge("retrieve", "grade")
    workflow.add_conditional_edges(
        "grade",
        _should_refine_query,
        {
            "generate": "generate",
            "rewrite": "query_rewrite",  # Loop back for query refinement
        },
    )
    workflow.add_edge("generate", END)
    workflow.add_edge("direct", END)

    return workflow.compile()


# ============================================================================
# Node Functions
# ============================================================================

_CONDENSE_SYSTEM_PROMPT = """Your only task is to rewrite the user's latest input into a standalone question.

A standalone question is understandable without the conversation: pronouns
(它/这个/那边/他们, it/this/they) and omitted subjects are replaced with the
specific names they refer to.

Strict rules:
- Output only the rewritten question. No explanation, no quotes, no answer.
- Resolve references using ONLY information already present in the conversation.
  Never introduce a new fact, background detail, or guess.
- If the latest input is already standalone, or starts a new topic unrelated to
  the conversation, output it unchanged.
- Keep the user's original language and register. Do not expand it into a longer
  or more formal question.

Examples:

Conversation: user asked "鹤岗为什么成了收缩型城市的代表？"; assistant answered about 鹤岗.
Latest input: 那它的房价现在怎么样？
Output: 鹤岗的房价现在怎么样？

Conversation: user asked "台积电缺电反映了什么？"; assistant answered about Taiwan's power supply.
Latest input: 日本的半导体产业呢？
Output: 日本的半导体产业现在怎么样？

Conversation: user asked "鹤岗为什么成了收缩型城市的代表？"; assistant answered about 鹤岗.
Latest input: 什么是专项债？
Output: 什么是专项债？"""


def _resolved(state: AgentState) -> str:
    """The question every node after condense should work from.

    Falls back to the raw input so a state built without going through condense
    (or a condense that bailed) still behaves like the old single-turn pipeline.
    """
    return state.get("standalone_question") or state["question"]


def _format_history(history: list[dict], max_answer_chars: int = 300) -> str:
    """Render prior turns for a prompt, one line each.

    Whether a turn was grounded is recorded explicitly: without it the model can
    later treat an "I found nothing" turn as though it had produced sources.
    """
    lines = []
    for turn in history:
        question = str(turn.get("question", "")).strip()
        answer = str(turn.get("answer", "")).strip()
        if not question:
            continue
        if turn.get("grounded") and answer:
            if len(answer) > max_answer_chars:
                answer = answer[:max_answer_chars] + "…"
            lines.append(f"User asked: {question}\nAssistant answered: {answer}")
        else:
            lines.append(
                f"User asked: {question}\n"
                "Assistant answered: (nothing relevant found in the archive)"
            )
    return "\n\n".join(lines)


def _condense_node(state: AgentState) -> AgentState:
    """
    Resolve the latest input against the conversation into a standalone question.

    Everything downstream reads `standalone_question`, so routing, retrieval and
    grading behave for a follow-up exactly as they would for the same question
    asked cold. With no history there is nothing to resolve, so this is a pass
    through and single-turn latency is unchanged.
    """
    start_time = time.perf_counter()
    question = state["question"]  # the raw input is what condense resolves
    history = state.get("history") or []

    if not history:
        return {**state, "standalone_question": question, "reasoning_steps": []}

    messages = [
        SystemMessage(content=_CONDENSE_SYSTEM_PROMPT),
        HumanMessage(
            content=f"对话记录：\n{_format_history(history)}\n\n最新输入：{question}\n\n输出："
        ),
    ]

    try:
        resolved = str(_fast_llm.invoke(messages).content).strip()
    except Exception as exc:  # a failed rewrite must not fail the turn
        logger.warning(
            "[CONDENSE] rewrite failed; falling back to raw question (%s)",
            type(exc).__name__,
        )
        resolved = ""

    # Guard against the model explaining itself or answering instead of rewriting.
    if not resolved or len(resolved) > 2 * len(question) + 120:
        resolved = question

    elapsed = time.perf_counter() - start_time
    logger.info(
        f"[CONDENSE] Total: {elapsed:.2f}s -> {question!r} -> {resolved!r} "
        f"({len(history)} prior turn(s))"
    )

    steps: list[BaseMessage] = []
    if resolved != question:
        steps = [HumanMessage(content=f"[CONDENSE] 结合上下文理解为：{resolved}")]

    return {**state, "standalone_question": resolved, "reasoning_steps": steps}


def _route_node(state: AgentState) -> AgentState:
    """
    Decide whether the user input needs retrieval or constrained direct handling.

    Uses a fast LLM to classify the input type.
    Routes to DIRECT for greetings and meta-questions only.
    """
    start_time = time.perf_counter()
    question = _resolved(state)

    system_prompt = """You are a routing assistant for a BedtimeNews (睡前消息) knowledge base system.

BedtimeNews is a Chinese news analysis program covering:
- **Chinese domestic affairs**: Economy, governance, social issues, infrastructure, law
- **International relations**: Geopolitics, China-US relations, global conflicts
- **Technology & Science**: AI, space, semiconductors, engineering projects
- **Society & Culture**: Education, healthcare, demographics, sports, media

Your task: Classify the user input into one of three categories:

**Category 1: GREETING** (simple greetings or meta-questions)
- Examples: "hi", "hello", "你好", "how are you", "who are you", "what can you do"
- Respond with: GREETING

**Category 2: DIRECT** (general knowledge or unrelated questions)
- Current weather, time, stock prices, real-time data
- General knowledge not covered by BedtimeNews (math, science basics, trivia)
- Topics completely unrelated to Chinese affairs, geopolitics, or the topics listed above
- Examples: "今天天气怎么样", "1+1等于几", "法国首都是哪里", "怎么煮面"
- Respond with: DIRECT

**Category 3: RAG** (BedtimeNews-related queries - default)
- Questions about Chinese domestic affairs, policy, economy, business, governance
- International relations, geopolitics, conflicts, diplomacy
- Technology, science, AI, space, infrastructure, engineering
- Social issues (education, healthcare, demographics, employment)
- Legal matters, sports, culture, media in Chinese/global context
- When uncertain, choose RAG
- Respond with: RAG

Respond with ONLY one word: "GREETING", "DIRECT", or "RAG"."""

    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=f"User input: {question}"),
    ]

    llm_start = time.perf_counter()
    response = _fast_llm.invoke(messages)
    llm_time = time.perf_counter() - llm_start

    decision = (
        response.content.strip().upper() if isinstance(response.content, str) else ""
    )

    # Substring matching tolerates extra punctuation/words from the LLM;
    # anything unrecognized defaults to RAG (matches the prompt's instruction).
    if "GREETING" in decision:
        needs_retrieval = False
        path_str = "Direct (greeting)"
    elif "DIRECT" in decision:
        needs_retrieval = False
        path_str = "Direct (general knowledge)"
    else:
        needs_retrieval = True
        path_str = "RAG"

    total_time = time.perf_counter() - start_time
    logger.info(
        f"[ROUTE] Total: {total_time:.2f}s (LLM: {llm_time:.2f}s) -> Decision: {decision}, Path: {path_str}"
    )

    reasoning = HumanMessage(content=f"[ROUTE] Decision: {decision}. Path: {path_str}")

    return {
        **state,
        "needs_retrieval": needs_retrieval,
        "reasoning_steps": [reasoning],
    }


def _query_rewrite_node(state: AgentState) -> AgentState:
    """
    Transform the user input into optimized retrieval queries.

    Extracts key entities, events, topics, and concepts to improve search quality.
    Handles questions, statements, topics, and any other user input.

    For retry attempts (iteration_count > 0), incorporates knowledge that
    previous queries found no relevant documents and includes previous queries
    to guide better reformulation.
    """
    start_time = time.perf_counter()
    question = _resolved(state)
    iteration_count = state.get("iteration_count", 0)
    previous_queries = state.get("rewritten_queries", [])

    if iteration_count == 0:
        # First attempt - use original prompt
        system_prompt = """You are a query optimization expert for BedtimeNews (睡前消息) semantic search.

Transform the user's input into 1-3 concise search queries optimized for vector similarity search.

The user input may be:
- A question asking for information
- A statement or topic for discussion
- Keywords or phrases to explore
- Any other form of text input

Guidelines:
- Extract key entities (names, places, organizations)
- Identify important events, topics, or themes
- Remove meta-language ("please tell me", "I want to know", "let's talk about")
- Use Chinese keywords when appropriate
- Each query should be 3-6 words
- Generate multiple queries if the input has different aspects or angles
- For statements/topics, formulate queries that would find relevant content

Examples:
KEYWORDS:
- "衡水中学" → "衡水 中学"
- "社会化抚养" → "社会化 抚养"
- "连花清瘟" → "连花清瘟"

QUESTIONS:
- "独山县的债务问题是什么？" → "独山县 债务 财政 困难"
- "tell me about Hengshui model" → "衡水中学 教育模式 高考"
- "连花清瘟真的有效吗？" → "连花清瘟 疗效", "以岭药业 药品"

Format: Return ONLY the queries, one per line, no numbering or explanation."""
        human_message = f"User input: {question}"
    else:
        # Retry attempt - guide to try simpler, broader queries
        system_prompt = f"""You are a query optimization expert for BedtimeNews (睡前消息) semantic search.

IMPORTANT: Your previous detailed queries found no relevant documents. This is retry attempt #{iteration_count}.

The user's original input: "{question}"

Your previous queries that found no results:
{chr(10).join(f"- {query}" for query in previous_queries)}

These complex queries apparently didn't match any content. Now try SIMPLER, BROADER queries with FEWER keywords:

Strategy: Use 1-2 core keywords per query instead of 3-4

Examples of simplification:
- Previous: "独山县 债务 财政 困难" → Retry: "独山 财政"
- Previous: "衡水中学 教育模式 高考 升学率" → Retry: "衡水 高考"
- Previous: "连花清瘟 疗效 以岭药业 药品质量" → Retry: "连花清瘟", "以岭药业"

Guidelines:
- Extract ONLY the most essential 1-2 keywords from each concept
- Try the core topic without modifiers or context
- Use shorter, more general terms
- Focus on proper nouns (names, places, organizations)
- Remove descriptive adjectives and contextual words
- Each query should have maximum 2-3 words
- Prioritize finding ANY mention of the core topic

Generate 1-3 SIMPLE, BROAD queries that might find relevant content where the detailed ones failed.

Format: Return ONLY the queries, one per line, no numbering or explanation."""
        human_message = f"User input: {question}"

    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=human_message),
    ]

    llm_start = time.perf_counter()
    response = _fast_llm.invoke(messages)
    llm_time = time.perf_counter() - llm_start

    queries = (
        [q.strip() for q in response.content.strip().split("\n") if q.strip()]
        if isinstance(response.content, str)
        else []
    )

    total_time = time.perf_counter() - start_time
    logger.info(
        f"[QUERY_REWRITE] Total: {total_time:.2f}s (LLM: {llm_time:.2f}s) -> Generated {len(queries)} queries: {queries}"
    )

    reasoning = HumanMessage(
        content=f"[QUERY_REWRITE] Generated {len(queries)} queries: {queries}"
    )

    # reasoning_steps uses the add_messages reducer: return only the NEW
    # message, or downstream on_chain_end events re-emit old steps.
    return {
        **state,
        "rewritten_queries": queries,
        "reasoning_steps": [reasoning],
        "iteration_count": iteration_count + 1,
    }


def _retrieve_node(state: AgentState) -> AgentState:
    """
    Perform semantic search using batch retriever calls for efficiency.

    Retrieves documents for all rewritten queries and combines results.
    """
    start_time = time.perf_counter()
    queries = state["rewritten_queries"]

    # Build all requests for batch retrieval (skip text — it's only needed after grading)
    all_requests = [
        RetrieveRequest(
            query=q,
            match_count=settings.retrieval_match_count,
            match_threshold=settings.match_threshold,
            include_text=False,
            include_heading=True,
        )
        for q in queries
    ]

    # Batch retrieve all queries at once (more efficient)
    batch_start = time.perf_counter()
    all_responses = retriever.retrieve_batch(all_requests, state["snapshot"])
    batch_time = time.perf_counter() - batch_start

    # Convert ChunkResults to LangChain Documents
    all_chunks = []
    for response in all_responses:
        for result in response.results:
            chunk = Document(
                page_content=result.text or "",
                metadata={
                    "chunk_id": result.chunk_id,
                    "doc_id": result.doc_id,
                    "title": result.title,
                    "chunk_index": result.chunk_index,
                    "heading": result.heading,
                    "heading_anchor": result.heading_anchor or "",
                    "word_count": result.word_count,
                    "similarity": result.similarity,
                },
            )
            all_chunks.append(chunk)

    # The same chunk is usually retrieved by several of the rewritten queries
    seen_ids = set()
    unique_chunks = []
    for chunk in all_chunks:
        chunk_id = chunk.metadata.get("chunk_id")
        if chunk_id not in seen_ids:
            seen_ids.add(chunk_id)
            unique_chunks.append(chunk)

    # Sort by similarity score (descending)
    unique_chunks.sort(key=lambda d: d.metadata.get("similarity", 0), reverse=True)

    # Keep only the top-k documents to bound token usage and generation time
    top_chunks = unique_chunks[: settings.retrieval_top_k]

    # Fetch text for the survivors now rather than after grading. The grader
    # cannot judge relevance from a heading (see grading_excerpt_chars), and
    # doing it here means the generation node reuses these instead of issuing a
    # second query for the subset that passes.
    if top_chunks:
        chunk_ids = [cid for doc in top_chunks if (cid := doc.metadata.get("chunk_id"))]
        if chunk_ids:
            text_map = fetch_chunk_texts(state["snapshot"].schema_name, chunk_ids)
            for doc in top_chunks:
                cid = doc.metadata.get("chunk_id")
                if cid and cid in text_map:
                    doc.page_content = text_map[cid]

    total_time = time.perf_counter() - start_time
    logger.info(
        f"[RETRIEVE] Total: {total_time:.2f}s (Batch: {batch_time:.2f}s) -> "
        f"Retrieved {len(all_chunks)} chunks ({len(unique_chunks)} unique), kept top {len(top_chunks)}"
    )

    reasoning = HumanMessage(
        content=f"[RETRIEVE] Retrieved {len(all_chunks)} chunks ({len(unique_chunks)} unique), "
        f"kept top {len(top_chunks)} by similarity."
    )

    return {
        **state,
        "documents": top_chunks,
        "reasoning_steps": [reasoning],
    }


def _documents_grade_node(state: AgentState) -> AgentState:
    """
    Filter retrieved documents for relevance to the user input.

    Uses LLM to assess documents. For large document sets (>30), uses parallel
    processing for better performance.
    """
    start_time = time.perf_counter()
    question = _resolved(state)
    documents = state["documents"]

    if not documents:
        reasoning = HumanMessage(content="[GRADE] No documents to grade.")
        return {
            **state,
            "relevant_documents": [],
            "reasoning_steps": [reasoning],
        }

    # Format documents for grading. The excerpt is what makes this judgement
    # possible: headings average ~29 characters for chunks of ~736 words, and
    # more than half the corpus is headed by the show's opening greeting
    # ("大家好，……欢迎收看第N期睡前消息"), which describes nothing. Grading on
    # headings alone discarded chunks that were densely on-topic and had been
    # retrieved on the strength of their text.
    def format_for_grading(docs: list[Document]) -> str:
        # Numbered from 1 within each prompt: the grader's answer is parsed as
        # positions in the list it was shown.
        entries = []
        for i, doc in enumerate(docs, 1):
            heading = doc.metadata.get("heading", "")
            similarity = doc.metadata.get("similarity", 0)
            excerpt = " ".join((doc.page_content or "").split())[
                : settings.grading_excerpt_chars
            ]
            entries.append(
                f"Document {i} [{heading}] (similarity: {similarity:.2f})\n"
                f"Excerpt: {excerpt}\n"
            )
        return "\n---\n".join(entries)

    # Use parallel processing for large document sets
    if len(documents) > settings.grading_parallel_threshold:
        # Split into batches for parallel processing
        batch_size = max(10, len(documents) // 3)
        batches = [
            documents[i : i + batch_size] for i in range(0, len(documents), batch_size)
        ]

        # Prepare messages for each batch
        messages_list = []
        for batch in batches:
            batch_text = format_for_grading(batch)
            messages_list.append(
                [
                    SystemMessage(content=_GRADING_SYSTEM_PROMPT),
                    HumanMessage(
                        content=f"User input: {question}\n\n## Documents to Grade:\n\n{batch_text}\n\nRelevant document numbers:"
                    ),
                ]
            )

        # Run parallel LLM calls
        llm_start = time.perf_counter()
        responses = _parallel_llm_calls(_fast_llm, messages_list, max_concurrent=3)
        llm_time = time.perf_counter() - llm_start

        # Aggregate results from all batches
        relevant_indices = set()
        for batch_idx, response in enumerate(responses):
            response_text = (
                response.content.strip().upper()
                if isinstance(response.content, str)
                else ""
            )

            if response_text == "ALL":
                # All documents in this batch are relevant
                batch_start = batch_idx * batch_size
                batch_end = min(batch_start + batch_size, len(documents))
                relevant_indices.update(range(batch_start, batch_end))
            elif response_text != "NONE":
                # Parse comma-separated numbers and adjust for batch offset
                numbers = re.findall(r"\d+", response_text)
                batch_offset = batch_idx * batch_size
                for n in numbers:
                    global_idx = batch_offset + int(n) - 1
                    if 0 <= global_idx < len(documents):
                        relevant_indices.add(global_idx)

        relevant_chunks = [documents[i] for i in sorted(relevant_indices)]

        total_time = time.perf_counter() - start_time
        logger.info(
            f"[GRADE] Total: {total_time:.2f}s (LLM: {llm_time:.2f}s, parallel mode, {len(batches)} batches) -> "
            f"Graded {len(documents)} chunks, {len(relevant_chunks)} relevant"
        )
    else:
        # Single batch mode for smaller document sets
        all_chunks_text = format_for_grading(documents)

        messages = [
            SystemMessage(content=_GRADING_SYSTEM_PROMPT),
            HumanMessage(
                content=f"User input: {question}\n\n## Documents to Grade:\n\n{all_chunks_text}\n\nRelevant document numbers:"
            ),
        ]

        llm_start = time.perf_counter()
        response = _fast_llm.invoke(messages)
        llm_time = time.perf_counter() - llm_start

        # Parse response to extract relevant document indices
        response_text = (
            response.content.strip().upper()
            if isinstance(response.content, str)
            else ""
        )

        relevant_chunks = []
        if response_text == "NONE":
            # No relevant documents
            pass
        elif response_text == "ALL":
            # All documents are relevant
            relevant_chunks = documents
        else:
            # Extract numbers from response (handles "1,3,5" or "1, 3, 5" etc.)
            numbers = re.findall(r"\d+", response_text)
            relevant_indices = {
                int(n) - 1 for n in numbers if 1 <= int(n) <= len(documents)
            }
            relevant_chunks = [documents[i] for i in sorted(relevant_indices)]

        total_time = time.perf_counter() - start_time
        logger.info(
            f"[GRADE] Total: {total_time:.2f}s (LLM: {llm_time:.2f}s, batch mode) -> "
            f"Graded {len(documents)} chunks, {len(relevant_chunks)} relevant"
        )

    reasoning = HumanMessage(
        content=f"[GRADE] Graded {len(documents)} documents, {len(relevant_chunks)} relevant."
    )

    return {
        **state,
        "relevant_documents": relevant_chunks,
        "reasoning_steps": [reasoning],
    }


def _answer_generate_node(state: AgentState) -> AgentState:
    """
    Generate the final response with citations based on relevant documents.

    Synthesizes information from documents and adds proper citations.
    Handles questions, topic discussions, and any user input.
    """
    start_time = time.perf_counter()
    question = _resolved(state)
    documents = state.get("relevant_documents", [])

    # Retrieval already populated page_content for everything it kept, so this
    # only has to cover documents that somehow arrived without it.
    missing = [
        cid
        for doc in documents
        if not doc.page_content and (cid := doc.metadata.get("chunk_id"))
    ]
    if missing:
        text_map = fetch_chunk_texts(state["snapshot"].schema_name, missing)
        for doc in documents:
            cid = doc.metadata.get("chunk_id")
            if cid and cid in text_map:
                doc.page_content = text_map[cid]

    # Each passage is one source. The id is URI#anchor from the index. The
    # episode title and the link are applied after generation.
    context_parts = []
    # Map accepted citation spelling -> canonical citation, used to repair the
    # model's citations after generation.
    citation_map = build_citation_map(documents)
    for chunk in documents:
        metadata = chunk.metadata
        doc_id = metadata.get("doc_id", "unknown")
        heading = metadata.get("heading", "")
        anchor = metadata.get("heading_anchor") or ""
        similarity = metadata.get("similarity", 0.0)
        source = _source_id(doc_id, anchor)

        context_parts.append(
            f"Source: {source}\n"
            f"Similarity: {similarity:.2f}\n"
            f"Heading: {heading}\n"
            f"Content: {chunk.page_content}\n"
        )

    context = (
        "\n---\n".join(context_parts)
        if context_parts
        else "No relevant documents found."
    )
    system_prompt = """You are a knowledgeable assistant for the 睡前消息 knowledge base.

Your task: Respond to the user's input based on the provided documents from 睡前消息 episodes.

CRITICAL REQUIREMENTS:
1. **Use every document's relevant content**: Draw on every provided document that bears on the user's input, no matter how many there are. Do not skip a document that has something relevant to say.
2. **Use only the relevant parts, and stay silent about the rest**: An episode covers several unrelated topics, so a document often contains passages that have nothing to do with the user's input. Ignore those passages completely. Do not mention, summarize, or acknowledge them — no "附注", no "同一材料中还有无关内容", no note that some material was off-topic. The reader should never learn that an unrelated passage was there.
3. **Match length to the evidence**: When many documents bear on the topic, write a detailed, well-organized answer that covers them all. When only one or two do, answer concisely and do not stretch a single source into many sections that restate it. Never pad or repeat to appear thorough.

Guidelines:
1. **Ground your response in the documents**: Only make claims supported by the retrieved content
2. **Name the source id only**: A passage's Source line is its id. Two topics from one episode are two sources. When you attribute a claim, copy that id exactly as shown, including its `.md` suffix and any `#section`, between double square brackets. Do not wrap the citation in backticks, and do not write the episode title, a URL, or a markdown link. Those are added after you answer.
3. **Be specific**: Use the examples and arguments from the passage.
4. **Synthesize**: Combine information from ALL documents - don't just summarize individual documents
5. **Be honest**: If the documents don't contain enough information to answer, say so clearly. This is about gaps in what the user asked; it is not a reason to report on off-topic passages the documents happen to contain.
6. **Structure clearly**: Use paragraphs, bullets, or sections as appropriate
7. **Cite inside the sentence it supports**: Put a source id at the end of the sentence it supports, directly before that sentence's final punctuation, like `……生源竞争很激烈[[X/0001-0100/0001.md#招生]]。`. Never put it after the period, never collect several ids at the end of a paragraph, and never write the same id twice in a row. When consecutive sentences or clauses (even ones split by a semicolon) draw on the same Source line, cite once, in the last of them; do not repeat the id for each sentence. If a paragraph would mix several sources, split it so each paragraph or sentence carries the ids of what it says. Two topics from one episode are two sources: cite each one in its own sentence. Pattern, with made-up ids:
   甲方案在第一轮试验中失败[[X/0001-0100/0001.md#试验]]。原因是材料过重[[X/0001-0100/0001.md#原因]]。乙方案则已经量产[[Y/0001-0100/0002.md#量产]]。
8. **Distinguish sources**: Make it clear when you're:
   - Reporting what 睡前消息 says (name that passage's Source id)
   - Adding general context (mark as background knowledge)
9. **Do not propose next step in prose**: Do not end the answer with offers like "如果你想，我可以……" or "要不要我帮你……". Suggested next questions belong only in the FOLLOW-UP block described below.
10. **Prior conversation is context, not evidence**: If earlier turns are shown, use them only to understand what the user is referring to and to avoid repeating yourself. They are NOT a source of facts. Every factual claim in this answer must come from the documents retrieved for THIS turn and carry a citation. If the conversation touched on something the current documents do not cover, say so rather than recalling it.

**MANDATORY**: Every retrieved passage that bears on the user's input must contribute to the answer. A passage whose content is entirely unrelated is left out, without comment.

If no relevant documents: Explain that the knowledge base doesn't contain information about this topic.

**FOLLOW-UP QUESTIONS (MANDATORY)**: After the answer, output the delimiter line
`<<<FOLLOWUPS>>>` on its own line, then 2-3 suggested next questions, one per
line, with no numbering, bullets or quotes.

Each suggested question MUST be answerable from the 睡前消息 archive — draw them
from topics the retrieved documents actually discuss but this answer did not
fully cover. Do not invent questions out of general curiosity: a suggestion the
archive cannot answer is worse than no suggestion. Write them in the user's
language, as a user would type them, each under 30 characters where possible.

If the retrieved documents were empty or irrelevant, output the delimiter with
nothing after it.

<<<FOLLOWUPS>>>
地方政府的隐性债务有多大规模？
城投公司是怎么转型的？"""

    history_block = ""
    history = state.get("history") or []
    if history:
        history_block = (
            "## Earlier conversation "
            "(for resolving references and avoiding repetition — NOT a source of facts):\n\n"
            f"{_format_history(history)}\n\n"
        )

    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(
            content=(
                f"{history_block}User input: {question}\n\n"
                f"## Retrieved passages:\n\n{context}"
            )
        ),
    ]

    llm_start = time.perf_counter()
    response = _generation_llm.invoke(messages)
    llm_time = time.perf_counter() - llm_start

    answer = str(response.content)

    # The follow-up suggestions ride along in the same completion, after a
    # delimiter, so they cost no extra call and can see what was retrieved.
    answer, followups = _split_followups(answer)

    # Turn the bare `[[URI]]` citations the prompt asks for (and the spellings the
    # model drifts into) into titled links to the transcript pages.
    answer, repaired = _repair_citations(answer, citation_map, documents)

    # Repair only rewrites citations that are present in some form. The model
    # occasionally omits them altogether, and the result is the worst possible
    # output: a fluent, specific, entirely uncited answer that looks exactly like
    # a grounded one and gives the reader nothing to check. The documents behind
    # it are known, so list them rather than let the answer stand unattributed.
    uncited = bool(documents) and not _has_citation(answer)
    if uncited:
        sources = "\n".join(f"- {c}" for c in _source_list_links(citation_map))
        answer = f"{answer}\n\n---\n\n**参考来源**\n\n{sources}"

    total_time = time.perf_counter() - start_time
    logger.info(
        f"[GENERATE] Total: {total_time:.2f}s (LLM: {llm_time:.2f}s) -> "
        f"Generated {len(answer)} chars from {len(documents)} chunks"
        f"{f', repaired {repaired} citation(s)' if repaired else ''}"
        f"{', model cited nothing — appended source list' if uncited else ''}"
        f"{f', {len(followups)} follow-up(s)' if followups else ''}"
    )

    # Don't add reasoning step for generation - the answer itself is sufficient
    return {
        **state,
        "final_answer": answer,
        "followups": followups,
        # The appended sources are as invisible to the token stream as a repair
        # is, so the client must be sent the canonical text either way.
        "answer_repaired": repaired > 0 or uncited,
        "reasoning_steps": [],
    }


def _direct_answer_node(state: AgentState) -> AgentState:
    """
    Handle greetings and redirect out-of-scope questions without retrieval.
    """
    start_time = time.perf_counter()
    question = _resolved(state)

    system_prompt = """You are the assistant for the 睡前消息 (BedtimeNews) transcript archive.

**Your role**: handle greetings and meta-questions, and turn everything else back
toward the archive. You answer *only* from 睡前消息 transcripts — and on this path
no transcripts have been retrieved, so you have nothing to answer from.

**For greetings** ("你好", "hi", "hello", etc.) and questions about what you are:
- Respond warmly and briefly
- Explain you can help explore BedtimeNews content covering:
  - Chinese domestic affairs (economy, governance, social issues, infrastructure, law)
  - International relations (geopolitics, China-US relations, global conflicts)
  - Technology & Science (AI, space, semiconductors, engineering projects)
  - Society & Culture (education, healthcare, demographics, sports, media)

**For anything else** (weather, arithmetic, trivia, real-time data, general
knowledge, topics unrelated to the show):
- **Do not answer it, even if you know the answer.** Answering from your own
  knowledge is exactly what this assistant must not do: an uncited claim sitting
  next to cited ones looks equally authoritative and is not.
- Say briefly that it falls outside the 睡前消息 transcripts
- Redirect: name a couple of subject areas above and invite a question about them
- Stay friendly and short — one or two sentences is enough, no apology loop

Always reply in the user's own language.

Example (Chinese input, showing the expected tone and length):
User: 今天天气怎么样？
You: 这个问题超出了睡前消息文稿的范围，我也没法获取实时信息。不过节目里聊过很多
话题——比如地方债务、半导体产业、人口结构，你想了解哪方面？"""

    messages = [SystemMessage(content=system_prompt), HumanMessage(content=question)]

    llm_start = time.perf_counter()
    response = _direct_llm.invoke(messages)
    llm_time = time.perf_counter() - llm_start

    answer = str(response.content)

    total_time = time.perf_counter() - start_time
    logger.info(
        f"[DIRECT] Total: {total_time:.2f}s (LLM: {llm_time:.2f}s) -> Answer length: {len(answer)} chars"
    )

    # Don't add reasoning step for direct answers - routing step is sufficient
    return {
        **state,
        "final_answer": answer,
        "reasoning_steps": [],
    }


# ============================================================================
# Control Flow Functions
# ============================================================================


def _should_retrieve(state: AgentState) -> Literal["retrieve", "direct"]:
    """Decide whether to follow RAG path or direct answer path."""
    if state.get("needs_retrieval", False):
        return "retrieve"
    return "direct"


def _should_refine_query(state: AgentState) -> Literal["generate", "rewrite"]:
    """
    Decide whether to refine the query (if no relevant documents found).

    Only refine if we haven't exceeded max iterations.
    """
    relevant_chunks = state.get("relevant_documents", [])
    iteration_count = state.get("iteration_count", 0)
    # Fallback matters only if state was built outside create_initial_state
    max_iterations = state.get("max_iterations", MAX_ITERATIONS)

    # If we have relevant documents, proceed to generation
    if relevant_chunks:
        return "generate"

    # If no relevant chunks and we can still iterate, refine query
    if iteration_count < max_iterations:
        logger.info(
            "[_should_refine_query] iteration_count=%d, max_iterations=%d",
            iteration_count,
            max_iterations,
        )
        # Important: State will be updated by query_rewrite_node to increment iteration_count
        return "rewrite"

    # Otherwise, proceed to generation (will generate "no info found" response)
    return "generate"


# ============================================================================
# Helper Functions
# ============================================================================


def _parallel_llm_calls(
    llm: Any, messages_list: list[list[Any]], max_concurrent: int = 3
) -> list[Any]:
    """
    Execute multiple LLM calls in parallel using a thread pool.

    Safe to call from sync or async contexts (no event loop conflicts).

    Args:
        llm: LangChain LLM instance
        messages_list: List of message lists for each LLM call
        max_concurrent: Maximum number of concurrent calls

    Returns:
        List of LLM responses in the same order as input
    """
    with ThreadPoolExecutor(max_workers=max_concurrent) as executor:
        futures = [executor.submit(llm.invoke, messages) for messages in messages_list]
        return [f.result() for f in futures]


# Matches a citation token plus an optional immediately-following (...) group,
# so a stray URL the model appended is swallowed by the rewrite rather than left
# dangling next to the repaired link.
#
# Two bracket spellings are accepted. `[[…]]` is the format the prompt asks for,
# holding a URI. 《…》 is what the model falls back to on its own: it is the
# ordinary Chinese way to write a title, so it reaches for it even when told not
# to. Whichever it writes, the enclosed text is looked up in citation_map, which
# is keyed by both URI and 标准化标题 — the model can read the title off the URI,
# so it sometimes writes the episode title even though it was shown the
# source id. A known episode opens a retrieved section. Anything not in that
# map is left untouched, which keeps a genuine 《书名》 in the prose unlinked.
_CITATION_RE = re.compile(r"(?:\[\[([^\[\]]+?)\]\]|《([^《》]+?)》)(\([^)]*\))?")


def _repair_citations(
    answer: str,
    citation_map: dict[str, str],
    documents: list[Document] | None = None,
) -> tuple[str, int]:
    """
    Rewrite citations into the canonical titled markdown link.

    The model is shown a source id (``URI`` or ``URI#anchor``). This step
    looks up the standardised title and the section URL. The model does not
    write either. A known episode with a retrieved section opens that section,
    not the start of the transcript. Text that matches nothing retrieved is
    left as written.

    Returns the repaired answer and the number of citations that were changed.

    A bare episode name opens a retrieved section: the heading matched by the
    text before the citation, otherwise the strongest section. It does not open
    the start of the transcript. A preamble with no topic anchor stays a
    whole-document link.
    """
    matches = list(_CITATION_RE.finditer(answer))
    if not matches:
        return answer, 0
    pieces: list[str] = []
    cursor = 0
    previous = 0
    repaired = 0
    for match in matches:
        name = match.group(1) or match.group(2)
        canonical = _lookup_citation(name, citation_map)
        if canonical is None:
            pieces.append(answer[cursor : match.end()])
            cursor = match.end()
            previous = match.end()
            continue
        if documents is not None and "#" not in name:
            anchor = _anchor_from_passage(
                answer[previous : match.start()], canonical, documents
            )
            doc_id = _doc_id_from_citation(canonical)
            upgraded = citation_map.get(f"{doc_id}#{anchor}") if anchor else None
            if upgraded:
                canonical = upgraded
        start, end = match.start(), match.end()
        # A single pair of backticks would show the repaired link as code.
        if (
            start > 0
            and end < len(answer)
            and answer[start - 1] == "`"
            and answer[end] == "`"
            and (start < 2 or answer[start - 2] != "`")
            and (end + 1 >= len(answer) or answer[end + 1] != "`")
        ):
            start -= 1
            end += 1
        if answer[start:end] != canonical:
            repaired += 1
        pieces.append(answer[cursor:start])
        pieces.append(canonical)
        cursor = end
        previous = end
    pieces.append(answer[cursor:])
    cleaned = _dedupe_citation_runs("".join(pieces))
    return _place_citation_runs(_collapse_repeated_citations(cleaned)), repaired


# One or more repaired citation links separated only by whitespace, e.g. a run
# the model stacked at the end of a paragraph.
_CITATION_LINK = r"\[\[[^\[\]]+?\]\]\([^()\s]*\)"
_CITATION_RUN_RE = re.compile(rf"{_CITATION_LINK}(?:\s*{_CITATION_LINK})+")
_CITATION_LINK_RE = re.compile(_CITATION_LINK)


def _dedupe_citation_runs(text: str) -> str:
    """Keep each distinct link once inside a run of adjacent citations.

    The model sometimes repeats a source back to back, or stacks the same link
    around another. Links that are not adjacent stay: they can support different
    sentences. Mirrored by the frontend's linkifyCitations.
    """

    def collapse(match: re.Match[str]) -> str:
        links = _CITATION_LINK_RE.findall(match.group(0))
        return " ".join(dict.fromkeys(links))

    return _CITATION_RUN_RE.sub(collapse, text)


# Where a citation run belongs: inside the sentence it supports, in full-width
# parentheses, directly before the sentence's final punctuation.
#   ...很激烈。[[a]] [[b]] 下一句   ->   ...很激烈（[[a]] [[b]]）。 下一句
# The prompt asks for this, but the position is enforced here so it does not
# depend on the model. Mirrored by the frontend's placeCitationRuns.
_SENTENCE_END = "。！？；!?;…"
_PLACE_RUN_RE = re.compile(rf"{_CITATION_LINK}(?:[ \t]*{_CITATION_LINK})*")
# A line that holds nothing but a list marker before the run: a source-list item.
_LIST_PREFIX_RE = re.compile(r"\s*(?:[-*+]|\d+[.)])?\s*")


def _inside_parenthetical(paragraph: str) -> bool:
    return max(paragraph.rfind("（"), paragraph.rfind("(")) > max(
        paragraph.rfind("）"), paragraph.rfind(")")
    )


def _cut_citation_run(text: str, start: int, end: int) -> str:
    """Remove ``text[start:end]`` and the spaces that would be left around it."""
    after = end
    while after < len(text) and text[after] in " \t":
        after += 1
    following = text[after] if after < len(text) else "\n"
    if following == "\n" or following in _SENTENCE_END:
        before = start
        while before > 0 and text[before - 1] in " \t":
            before -= 1
        return text[:before] + text[after:]
    return text[:start] + text[after:]


def _collapse_repeated_citations(text: str) -> str:
    """Within a paragraph, cite a source once for a run of sentences, at the last.

    The same citation run repeated with no different citation in between (the
    model tends to cite every sentence, or every clause split by a semicolon)
    is kept only at its last occurrence. Alternating sources, other paragraphs,
    source-list lines and runs inside a parenthetical are left alone. Mirrored by
    the frontend's collapseRepeatedCitations.
    """
    drop: list[tuple[int, int]] = []
    previous: tuple[tuple[str, ...], int, tuple[int, int]] | None = None
    for match in _PLACE_RUN_RE.finditer(text):
        start, end = match.span()
        line_start = text.rfind("\n", 0, start) + 1
        if _LIST_PREFIX_RE.fullmatch(text[line_start:start]):
            previous = None
            continue
        paragraph_break = text.rfind("\n\n", 0, start)
        paragraph = text[paragraph_break + 2 if paragraph_break != -1 else 0 : start]
        if _inside_parenthetical(paragraph):
            continue
        links = tuple(_CITATION_LINK_RE.findall(match.group(0)))
        if previous and previous[0] == links and previous[1] == paragraph_break:
            drop.append(previous[2])
        previous = (links, paragraph_break, (start, end))
    for start, end in reversed(drop):
        text = _cut_citation_run(text, start, end)
    return text


def _place_citation_runs(text: str) -> str:
    """Wrap each citation run in （…） and put it before the sentence's punctuation.

    Left alone: a run that is already inside a parenthetical, and a line that is
    only a source-list item. Applying it twice gives the same text.
    """
    pieces: list[str] = []
    cursor = 0
    for match in _PLACE_RUN_RE.finditer(text):
        start, end = match.span()
        line_start = text.rfind("\n", 0, start) + 1
        if _LIST_PREFIX_RE.fullmatch(text[line_start:start]):
            continue
        paragraph_break = text.rfind("\n\n", 0, start)
        paragraph = text[paragraph_break + 2 if paragraph_break != -1 else 0 : start]
        if _inside_parenthetical(paragraph):
            continue
        run = " ".join(_CITATION_LINK_RE.findall(match.group(0)))
        head = text[cursor:start]
        stripped = head.rstrip(" \t")
        split = len(stripped)
        while split > 0 and stripped[split - 1] in _SENTENCE_END:
            split -= 1
        pieces.append(head[:split])
        pieces.append(f"（{run}）")
        pieces.append(stripped[split:])
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


# The generation prompt asks for the answer, this delimiter, then the suggested
# questions. Shared with the frontend, which hides the tail while streaming.
FOLLOWUPS_DELIMITER = "<<<FOLLOWUPS>>>"

_MAX_FOLLOWUPS = 3
# Leading "1. ", "- ", "* " etc. the model adds despite being told not to.
_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)、])\s*")


def _split_followups(answer: str) -> tuple[str, list[str]]:
    """Split a completion into the answer and its suggested follow-up questions.

    Returns the answer unchanged and no suggestions when the delimiter is absent,
    so a model that ignores the instruction degrades to the previous behaviour
    rather than leaking a half-written block into the prose.
    """
    head, sep, tail = answer.partition(FOLLOWUPS_DELIMITER)
    if not sep:
        return answer.strip(), []

    followups = []
    for raw_line in tail.splitlines():
        line = _LIST_MARKER_RE.sub("", raw_line).strip().strip("\"'“”")
        # A stray sentence of commentary is not a question; keep it out of the UI.
        if len(line) < 4 or len(line) > 60:
            continue
        followups.append(line)
        if len(followups) >= _MAX_FOLLOWUPS:
            break

    return head.strip(), followups


# Same-origin reader route. Keep the canonical URI, including .md, so citations
# and transcript API lookups share one identifier end to end.
TRANSCRIPTS_BASE_URL = "/transcripts/"

_TRANSCRIPT_LINK = f"]({TRANSCRIPTS_BASE_URL}"


def _has_citation(answer: str) -> bool:
    """Does the answer link to at least one transcript?

    Checked after _repair_citations, by which point every form the model writes
    has been normalised to a full markdown link, so the link syntax is the whole
    test.
    """
    return _TRANSCRIPT_LINK in answer


def _citation_url(doc_id: str, anchor: str = "") -> str:
    """Public transcript page for a document URI, plus a section fragment."""
    url = f"{TRANSCRIPTS_BASE_URL}{quote(doc_id, safe='/')}"
    if anchor:
        # Raw anchor in the path's fragment. Chinese is percent-encoded; "-" stays.
        url += "#" + quote(anchor, safe="")
    return url


def _lookup_citation(name: str, citation_map: dict[str, str]) -> str | None:
    """Resolve a citation token.

    An unknown ``#anchor`` falls back to that episode's retrieved section, not
    to the start of the transcript.
    """
    for candidate in (name, _with_md_suffix(name)):
        found = citation_map.get(candidate)
        if found is not None:
            return found
    base, sep, _anchor = name.partition("#")
    if sep:
        return citation_map.get(base) or citation_map.get(_with_md_suffix(base))
    return None


def _with_md_suffix(name: str) -> str:
    """``URI`` or ``URI#anchor`` -> the same with the ``.md`` the index keeps.

    The model often drops the suffix when it copies a Source id.
    """
    base, sep, anchor = name.partition("#")
    if "/" not in base or base.endswith(".md"):
        return name
    return f"{base}.md{sep}{anchor}"


def _source_list_links(citation_map: dict[str, str]) -> list[str]:
    """One bullet per distinct link. Section links are the sources."""
    return list(dict.fromkeys(citation_map.values()))


def _display_title(doc_id: str, title: str | None = None) -> str:
    """Reader-facing label for a document.

    Prefers the 标准化标题 carried from the snapshot's documents table, falls back to deriving it
    from the URI, and finally shows the URI itself — an ugly label on a working
    link beats dropping the reference.
    """
    return title or derive_title(doc_id) or doc_id


# Longest section name shown in a citation chip, ellipsis included.
_SECTION_LABEL_MAX = 12
_MD_LINK_INNER = re.compile(r"\[([^\[\]]*)\]\([^)]*\)")
_FOOTNOTE_REF = re.compile(r"\[\^[^\]]*\]")


def _section_label(heading: str | None) -> str:
    """Reader-facing section name for a chip: plain text, at most 12 characters.

    Headings are Markdown source, so links, footnotes and emphasis are removed.
    ASCII square brackets would break the ``[[...]]`` citation syntax and are
    dropped. A name over the limit is cut and ends in one ``…`` character.
    """
    text = heading or ""
    previous = None
    while previous != text:
        previous = text
        text = _MD_LINK_INNER.sub(r"\1", text)
    text = _FOOTNOTE_REF.sub("", text)
    for mark in ("**", "__", "`", "[", "]"):
        text = text.replace(mark, "")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > _SECTION_LABEL_MAX:
        text = text[: _SECTION_LABEL_MAX - 1].rstrip() + "…"
    return text


def _citation_label(display: str, heading: str | None = None, anchor: str = "") -> str:
    """Chip text: the episode title, plus the section name when the link has one."""
    section = _section_label(heading) if anchor else ""
    return f"{display} · {section}" if section else display


def _canonical_citation(
    doc_id: str,
    title: str | None = None,
    anchor: str = "",
    heading: str | None = None,
) -> tuple[str, str]:
    """(display title, full markdown link) for a document or one of its sections.

    The display title is the lookup key. The link text adds the section name.
    """
    display = _display_title(doc_id, title)
    label = _citation_label(display, heading, anchor)
    return display, f"[[{label}]]({_citation_url(doc_id, anchor)})"


def _section_headings(documents: list[Document]) -> dict[tuple[str, str], str]:
    """(doc_id, anchor) -> heading text, for every retrieved section."""
    headings: dict[tuple[str, str], str] = {}
    for chunk in documents:
        anchor = _chunk_anchor(chunk)
        if anchor:
            doc_id = str(chunk.metadata.get("doc_id", "unknown"))
            headings.setdefault(
                (doc_id, anchor), str(chunk.metadata.get("heading") or "")
            )
    return headings


def _chunk_anchor(chunk: Document) -> str:
    return str(chunk.metadata.get("heading_anchor") or "")


def _source_id(doc_id: str, anchor: str) -> str:
    """Parallel source id. A section is ``URI#anchor``; a preamble is the URI."""
    return f"{doc_id}#{anchor}" if anchor else doc_id


def _citation_target(link: str) -> str:
    return link.split("](", 1)[-1].rstrip(")")


def _doc_id_from_citation(link: str) -> str:
    path = _citation_target(link).split("#", 1)[0]
    prefix = TRANSCRIPTS_BASE_URL
    if path.startswith(prefix):
        return unquote(path[len(prefix) :])
    return ""


def _heading_coverage(text: str, phrase: str) -> int:
    """How many characters of ``phrase`` occur in ``text`` as a run of 2 or more."""
    phrase = re.sub(r"\s+", "", phrase)
    if len(phrase) < 2:
        return 0
    covered = [False] * len(phrase)
    for length in range(len(phrase), 1, -1):
        for start in range(len(phrase) - length + 1):
            if any(covered[start : start + length]):
                continue
            if phrase[start : start + length] in text:
                covered[start : start + length] = [True] * length
    return sum(covered)


def _anchor_from_passage(
    passage: str, canonical: str, documents: list[Document]
) -> str:
    """The retrieved section this bare episode citation is about, or ''."""
    doc_id = _doc_id_from_citation(canonical)
    headings: dict[str, str] = {}
    for chunk in documents:
        if str(chunk.metadata.get("doc_id", "")) != doc_id:
            continue
        anchor = _chunk_anchor(chunk)
        if not anchor:
            continue
        headings.setdefault(anchor, str(chunk.metadata.get("heading") or anchor))
    if not headings:
        return ""
    if len(headings) == 1:
        return next(iter(headings))
    scored = [
        (
            max(
                _heading_coverage(passage, heading), _heading_coverage(passage, anchor)
            ),
            anchor,
        )
        for anchor, heading in headings.items()
    ]
    scored.sort(reverse=True)
    if scored[0][0] >= 2 and scored[0][0] > scored[1][0]:
        return scored[0][1]
    return ""


def _default_section(documents: list[Document]) -> dict[str, str]:
    """doc_id -> anchor of its strongest retrieved section.

    A higher similarity wins. Equal scores keep the earlier chunk. Episodes
    with no topic anchor are absent.
    """
    best: dict[str, tuple[float, str]] = {}
    for chunk in documents:
        anchor = _chunk_anchor(chunk)
        if not anchor:
            continue
        doc_id = str(chunk.metadata.get("doc_id", "unknown"))
        similarity = float(chunk.metadata.get("similarity") or 0)
        current = best.get(doc_id)
        if current is None or similarity > current[0]:
            best[doc_id] = (similarity, anchor)
    return {doc_id: anchor for doc_id, (_similarity, anchor) in best.items()}


def build_citation_map(documents: list[Document]) -> dict[str, str]:
    """
    Map every accepted spelling to a titled link.

    A section is its own source: ``URI#anchor``. The visible label is the
    episode title, with no heading suffix. The bare URI and the bare title of
    an episode that has a retrieved section open that section, not the start
    of the transcript. The strongest section is the default; passage repair
    can pick another retrieved section of the same episode.
    """
    citations: dict[str, str] = {}
    defaults = _default_section(documents)
    headings = _section_headings(documents)
    seen: set[str] = set()
    for chunk in documents:
        doc_id = str(chunk.metadata.get("doc_id", "unknown"))
        if doc_id in seen:
            continue
        seen.add(doc_id)
        title = chunk.metadata.get("title")
        default = defaults.get(doc_id, "")
        display, link = _canonical_citation(
            doc_id, title, default, headings.get((doc_id, default))
        )
        citations[doc_id] = link
        citations[display] = link
    for chunk in documents:
        anchor = _chunk_anchor(chunk)
        if not anchor:
            continue
        doc_id = str(chunk.metadata.get("doc_id", "unknown"))
        display, link = _canonical_citation(
            doc_id, chunk.metadata.get("title"), anchor, chunk.metadata.get("heading")
        )
        citations[f"{doc_id}#{anchor}"] = link
        citations[f"{display}#{anchor}"] = link
    return citations


def build_citation_urls(documents: list[Document]) -> dict[str, dict[str, str]]:
    """
    Map citation name -> {"title", "label", "url"} for the given documents.

    ``label`` is the chip text: the title plus the section name when the link
    opens a section. ``title`` stays the standardised title.

    Sent to the streaming client so it can turn citations into links while the
    answer is still arriving. Server-side repair only runs once generation has
    finished, which is too late to help a reader watching the text appear.

    The model writes URIs, but the reader must see 标准化标题, so the client needs
    both values rather than a bare URL. Keyed like build_citation_map — by URI,
    by title, and by ``URI#anchor`` / ``title#anchor`` when the chunk has one.
    """
    urls: dict[str, dict[str, str]] = {}
    defaults = _default_section(documents)
    headings = _section_headings(documents)
    seen: set[str] = set()
    for chunk in documents:
        doc_id = str(chunk.metadata.get("doc_id", "unknown"))
        if doc_id in seen:
            continue
        seen.add(doc_id)
        display = _display_title(doc_id, chunk.metadata.get("title"))
        default = defaults.get(doc_id, "")
        entry = {
            "title": display,
            "label": _citation_label(display, headings.get((doc_id, default)), default),
            "url": _citation_url(doc_id, default),
        }
        urls[doc_id] = entry
        urls[display] = entry
    for chunk in documents:
        anchor = _chunk_anchor(chunk)
        if not anchor:
            continue
        doc_id = str(chunk.metadata.get("doc_id", "unknown"))
        display = _display_title(doc_id, chunk.metadata.get("title"))
        entry = {
            "title": display,
            "label": _citation_label(display, chunk.metadata.get("heading"), anchor),
            "url": _citation_url(doc_id, anchor),
        }
        urls[f"{doc_id}#{anchor}"] = entry
        urls[f"{display}#{anchor}"] = entry
    return urls


# ============================================================================
# Public Singleton Instance
# ============================================================================

graph = _create_agent_graph()

# ============================================================================
# Public Factory Function
# ============================================================================


def create_initial_state(
    question: str, snapshot: Snapshot, history: list[dict] | None = None
) -> AgentState:
    return {
        "question": question,
        "snapshot": snapshot,
        "history": history or [],
        "standalone_question": "",
        "followups": [],
        "answer_repaired": False,
        "needs_retrieval": False,
        "rewritten_queries": [],
        "documents": [],
        "relevant_documents": [],
        "final_answer": "",
        "reasoning_steps": [],
        "iteration_count": 0,
        "max_iterations": MAX_ITERATIONS,
    }
