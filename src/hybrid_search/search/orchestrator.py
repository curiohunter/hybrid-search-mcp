"""Search orchestrator — query classification + BM25/Vector coordination + RRF fusion.

Implements §11 query classification and cross-project search (§13).
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import logging
from dataclasses import dataclass, field, replace as _dc_replace
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from hybrid_search import clock
from hybrid_search.config import Config
from hybrid_search.index.embedder import Embedder
from hybrid_search.memory import quality
from hybrid_search.memory.qa_shape import answer_excerpt, owns_answer
from hybrid_search.memory.supersession import _artifacts, _disjoint_work
from hybrid_search.memory.router import (
    classify_confidence,
    fallback_hint,
    has_identifier_shape_token,
)
from hybrid_search.project import ProjectRegistry, ProjectInfo
from hybrid_search.search.bm25 import BM25Engine
from hybrid_search.search.fusion import FusedResult, reciprocal_rank_fusion
from hybrid_search.search.in_flight import (
    collect_in_flight_overlay,
    merge_in_flight_results,
    score_in_flight_files,
)
from hybrid_search.search import qa_topics
from hybrid_search.search import translation
from hybrid_search.providers import (
    EMBEDDING_FINGERPRINT_KEY,
    vector_space_matches,
)
from hybrid_search.search.translation import QueryTranslator, is_korean_dominant
from hybrid_search.search.modules_search import search_modules
from hybrid_search.search.graph_hop import (
    GRAPH_HOP_NOTE,
    collect_neighbor_ids,
    merge_by_score,
)
from hybrid_search.search.rerank import lexical_rerank
from hybrid_search.search.slot_planner import cap_per_file, plan_slots
from hybrid_search.search.snippet import make_snippet
from hybrid_search.search.vector import VectorEngine
from hybrid_search.storage.db import ModuleRecord, StoreDB
from hybrid_search.storage.indexes import IndexPaths, get_project_dir

logger = logging.getLogger(__name__)

# Cross-project search timeout per project (§13)
PROJECT_TIMEOUT_S = 2.0

# Step K: how many modules to pull member files from (wider than
# module-card slots). 8 empirically covers the valuein_homepage
# structure cases where the rep-path winner and the SQL-migration
# holder are two different admissions modules at search ranks 3 and 4.
_MEMBER_SOURCE_MODULES = 8
# Non-card module dedup by name prefers the file-count-richest
# variant so member emission picks the structural canonical members
# (``components/tuition-sessions/*.tsx``) over the shallow dashboard
# page variants of the same module name. Set in ``_module_results_for_query``.
# How many member files to emit per non-card source module. Card
# modules already contribute their rep file; their sibling members
# usually share a directory with the rep and don't add new recall
# signal. Non-card source modules (the admissions#2 module on
# valuein_homepage, search rank 4, that holds the S5 SQL migration)
# are the ones whose content otherwise wouldn't reach top-10, so
# those are what the member stream exists for.
#
# Emit 2 per non-card: the first is the module's top code member
# (covers the dominant directory), the second catches off-tree
# files like bucketed migrations that Step G attached. For the
# admissions#2 case: member 1 is the ``admission_results.sql``
# migration (Step G cross-tree attach); member 2 is the
# ``page.tsx`` under ``app/(dashboard)/students/admissions/``.
_MEMBER_EMIT_NONCARD = 2


class QueryType:
    EXACT_SYMBOL = "EXACT_SYMBOL"
    KOREAN_NL = "KOREAN_NL"
    ENGLISH_NL = "ENGLISH_NL"


# Default weights per query type (§11)
QUERY_WEIGHTS: dict[str, float] = {
    QueryType.EXACT_SYMBOL: 0.8,  # BM25 weight
    QueryType.KOREAN_NL: 0.15,
    QueryType.ENGLISH_NL: 0.4,
}

# Regex for code identifiers: camelCase, snake_case, SCREAMING_SNAKE, dot-qualified
_SYMBOL_RE = re.compile(
    r"^[a-zA-Z_][a-zA-Z0-9_]*(?:[A-Z][a-z]+)+[a-zA-Z0-9_]*$"   # camelCase: signIn, createUser
    r"|^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$"                          # snake_case: tuition_fees
    r"|^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$"                          # SCREAMING_SNAKE: MAX_RETRIES
    r"|^[a-zA-Z_]\w*\.[a-zA-Z_]\w*$"                             # dot-qualified: AuthService.signIn
)

# Korean character range
_KOREAN_RE = re.compile(r"[\uac00-\ud7a3]")


def classify_query(query: str) -> str:
    """3-stage query classifier (§11)."""
    stripped = query.strip()

    # Stage 1: EXACT_SYMBOL — camelCase or snake_case pattern
    # Check each word; if any word is a symbol, it's EXACT_SYMBOL
    words = stripped.split()
    if any(_SYMBOL_RE.match(w) for w in words):
        # If also has Korean, it's a mixed query → use middle weights
        if _KOREAN_RE.search(stripped):
            return QueryType.KOREAN_NL  # Mixed: treat as Korean-leaning
        return QueryType.EXACT_SYMBOL

    # Stage 2: KOREAN_NL — >50% Korean characters
    total_alpha = sum(1 for c in stripped if c.isalpha())
    korean_count = len(_KOREAN_RE.findall(stripped))
    if total_alpha > 0 and korean_count / total_alpha > 0.5:
        return QueryType.KOREAN_NL

    # Stage 3: ENGLISH_NL
    return QueryType.ENGLISH_NL


def get_bm25_weight(query: str, explicit_weight: float | None = None) -> tuple[float, str]:
    """Determine BM25 weight from query classification or explicit override."""
    if explicit_weight is not None:
        qtype = classify_query(query)
        return explicit_weight, qtype

    qtype = classify_query(query)

    # Mixed query (Korean + symbol) → middle weight
    words = query.strip().split()
    has_symbol = any(_SYMBOL_RE.match(w) for w in words)
    has_korean = bool(_KOREAN_RE.search(query))

    if has_symbol and has_korean:
        return 0.4, qtype  # Middle of EXACT_SYMBOL(0.8) and KOREAN_NL(0.15)

    return QUERY_WEIGHTS[qtype], qtype


@dataclass
class HybridResult:
    chunk_id: str
    rrf_score: float
    bm25_rank: int | None
    vector_rank: int | None
    file_path: str
    project: str
    name: str | None
    qualified_name: str | None
    node_type: str | None
    start_line: int | None
    end_line: int | None
    content: str | None
    snippet: str
    module_id: str | None = None
    # File mtime in ISO 8601 — only populated for qa_log chunks where
    # the Memory-Layer boost needs age information. Everything else
    # leaves this None and pays no attention to it.
    file_mtime: str | None = None
    trust_meta: str | None = None
    # P1-2 — set at enrich time from the qa_revalidation side table when
    # the memory's anchored files changed in a later commit. Short cause
    # commit sha; None for everything else.
    revalidation_cause: str | None = None
    # Provenance: the index's content hash of the file THIS RESULT was
    # served from (files.file_hash for indexed chunks, live index hash
    # for in-flight overlay results). Anchor evidence must record what
    # the search actually returned — not the working tree at qa-write
    # time, which may already be ahead of the index (round-2 review).
    indexed_file_hash: str | None = None


@dataclass
class HybridSearchResponse:
    results: list[HybridResult]
    query_type: str
    effective_bm25_weight: float
    query_time_ms: float
    total_chunks_searched: int
    top_score: float = 0.0
    score_gap: float | None = None
    confidence: str = "weak"
    fallback_hint: str | None = None
    skipped_projects: list[str] = field(default_factory=list)
    reranked: bool = False
    # Fraction of results that are self-generated memory-layer content
    # (qa logs, cards, conv turns, .hybrid-search/ files). High values on
    # topical queries signal index pollution / retrieval collapse.
    generated_ratio: float = 0.0
    # Best cosine similarity in the vector lane. Unlike RRF, cosine has
    # absolute meaning — a calibrated anchor for confidence decisions.
    top_cosine: float | None = None
    # Gap from the top hit to the first different-file result — the value
    # classification actually uses (score_gap keeps the raw top1-top2).
    effective_gap: float | None = None
    # ADV3 observability contract: "used" when the KO→EN dual-query
    # memory lane ran with a translation, "unavailable" when the
    # provider has no chat model at all, "skipped" when a
    # Hangul-dominant query fell back to the single lane (translation
    # missing/failed/disabled), None when the lane was not applicable.
    cross_language_lane: str | None = None
    # True when the vector lane was unavailable (provider unreachable,
    # deadline expired, or stale vector space) and results are BM25-only.
    # First-class so callers (qa_log degraded-rate accounting) don't have
    # to sniff the hint text. Measured cost of a degraded response:
    # valuein gold 18→15/25, genesis 7→5/8 (2026-09-04).
    degraded: bool = False


# Surfaced when the embedding provider could not be reached. Semantic
# matching is off, so results are lexical only — the caller must be told,
# otherwise a thin BM25 answer looks like a confident hybrid one.
def _vector_space_current(db, embedder) -> bool:
    """Whether ``db``'s stored vectors came from the embedder in use."""
    try:
        stored = db.get_meta(EMBEDDING_FINGERPRINT_KEY)
        current = embedder.fingerprint
    except Exception:  # a meta read must never fail or degrade a search
        return True
    if not isinstance(stored, (str, type(None))) or not isinstance(current, str):
        return True  # a stubbed embedder in tests — not a real mismatch
    return vector_space_matches(stored, current)


_VECTOR_LANE_DOWN_HINT = (
    "DEGRADED: embedding provider unreachable — BM25 (keyword) lane only, "
    "no semantic matching. Paraphrased or cross-language queries will miss. "
    "Verify with Grep/Read, and check the embedding API key."
)

# A different failure with the same shape and a different fix: the index
# is intact, it was just written by another embedding model. Saying
# "check your API key" here would send the reader after the wrong thing.
_VECTOR_LANE_STALE_HINT = (
    "DEGRADED: this index was built with a different embedding model, so "
    "its vectors are not comparable to the current one — BM25 (keyword) "
    "lane only. Rebuild with `hybrid-search-mcp index . --force` followed "
    "by `recalibrate`. Verify with Grep/Read meanwhile."
)


# --- Memory Layer boost ------------------------------------------------
# Half-life in days for the recency decay applied to qa_log chunks.
# At 30d a past Q&A keeps half its boost; at 90d it's at 12.5%. Picked
# to roughly match the tempo of a feature branch — answers from within
# the current sprint stay relevant, older ones fade.
_MEMORY_HALF_LIFE_DAYS = 30.0

# Multiplier applied on top of rrf_score for qa_log chunks when the
# query is a plain topical search (no memory-intent signal). Small — a
# fresh Q&A should gently lift above a comparable chunk, not dominate
# actual code or docs.
_MEMORY_AMBIENT_BOOST = 0.20

# Memory cards are curated, compact semantic memory. They should outrank
# raw qa logs for memory-shaped queries without requiring as much recency
# pressure.
_MEMORY_CARD_AMBIENT_BOOST = 0.35
_MEMORY_CARD_INTENT_BOOST = 1.25
_DOMAIN_TERM_AMBIENT_BOOST = 0.55
_DOMAIN_TERM_INTENT_BOOST = 1.40

# Multiplier when the query explicitly recalls ("지난번에", "previously").
# Strong — the user is asking for the past exchange itself, so a close
# qa_log match should outrank most code chunks.
_MEMORY_INTENT_BOOST = 1.00

# Korean/English triggers for "I'm recalling something I asked before".
# Prefix match works because these phrases are typically sentence-
# initial or standalone. Korean particles are covered by substring
# match since we check with ``in`` rather than regex word boundary.
_MEMORY_INTENT_KO = (
    "지난번", "이전에", "아까", "방금", "전에", "저번에", "그때",
    "뭐였지", "했지", "결정했지", "정했지",
    # Recall verbs only — the bare nouns "기억"/"메모리" used to be here
    # and misclassified every question ABOUT the memory feature itself
    # ("메모리 훅은 왜 실패해도 조용히 넘어가?") as a recall query. On a
    # memory-layer codebase those are domain words. The docstring's old
    # claim that false positives are survivable predates the slot plan
    # and conv splice both keying off this flag: a false positive now
    # zeroes module cards, uncaps the memory head, and leads the results
    # with conversation turns (genesis-slice G3, 2026-09-01).
    "기억나", "기억해", "기억했", "기억하고", "메모리에 있",
    # Superlative-recency phrasings. "가장 최근에 한 일이 뭐지" carried
    # zero of the tokens above, so the conv lane + in-flight overlay —
    # the exact machinery built for the cross-agent handoff loop —
    # never fired and the ambient qa lane served May records
    # (2026-07-15 Codex field check). COMPOUND forms only, and the
    # recency word must bind to a WORK/CONVERSATION object: bare "최근/
    # 최신" false-positives on topical queries ("최근 Python 버전 차이"),
    # and so do superlatives without an object ("가장 최근 OpenAI 모델")
    # and noun collisions ("최신 상태 관리 라이브러리") — round-2 review.
    "최근 작업", "최근 대화", "최근 진행", "최근 세션", "최근 커밋",
    "최근에 한", "최근에 뭐", "최근에 나눈", "최근에 했",
    "최신 작업", "최신 진행", "최신 대화",
    # History-shaped questions. "How was this built / why did it change"
    # is answered by past conversations, plans, and commits — the same
    # lanes recall questions use. Without these tokens the conv lane never
    # ran for feature-genesis questions (2026-07-10 field check).
    "어떻게 만들", "왜 만들", "만들게 된", "만들게 됐",
    "어떻게 바뀌", "왜 바뀌", "바뀌었", "어떻게 변경", "변경됐",
    "히스토리", "경위", "변천",
)
_MEMORY_INTENT_EN_RE = re.compile(
    r"\b(previously|earlier|before|last\s+time|the\s+other\s+day"
    # Recency binds to a work/conversation object — round-2 review:
    # standalone "most recent" false-positives on topical lookups
    # ("most recent Python release"), and the object nouns must be
    # spelled to their word end or the trailing \b of this whole group
    # rejects plurals ("recent changes" failed on the "chang" stem).
    r"|most\s+recent\s+(?:things?|works?|tasks?|changes?|commits?"
    r"|conversations?|sessions?|activit(?:y|ies)|updates?|progress)"
    r"|recent(?:ly)?\s+(?:works?|tasks?|progress|conversations?|sessions?"
    r"|changes?|commits?|activit(?:y|ies)|updates?)"
    r"|latest\s+(?:progress|works?|tasks?|status|conversations?|sessions?"
    r"|updates?|changes?|commits?)"
    r"|what\s+did\s+(?:i|we|you)\s+(?:ask|say|do|work)"
    r"|how\s+(?:was|did)\s+\w+.*\s(?:built|made|implemented|changed?|evolve)"
    r"|why\s+(?:was|did)\s+\w+.*\s(?:added|built|changed?|removed)"
    r"|history\s+of)\b",
    re.IGNORECASE,
)


# Structural questions ("who calls this", "where is X used") are answered
# by the call graph the index already holds — surface it as a synthetic
# card instead of making the agent run the graph CLI.
_GRAPH_INTENT_KO = (
    "누가 호출", "어디서 호출", "호출하는 곳", "호출하는지", "어디서 쓰",
    "어디서 사용", "사용하는 곳", "의존",
)
_GRAPH_INTENT_EN_RE = re.compile(
    r"\b(who\s+calls|callers?\s+of|called\s+by|call\s+sites?"
    r"|depends?\s+on|usages?\s+of|where\s+is\s+\w+\s+used)\b",
    re.IGNORECASE,
)
_GRAPH_CODE_NODE_TYPES = {"function", "method", "class", "interface"}
_GRAPH_EDGE_DISPLAY_CAP = 8


def _has_graph_intent(query: str) -> bool:
    q = (query or "").strip()
    if not q:
        return False
    if any(tok in q for tok in _GRAPH_INTENT_KO):
        return True
    return bool(_GRAPH_INTENT_EN_RE.search(q))


# Korean past-recall endings, matched at the END of the question only.
# ``_MEMORY_INTENT_KO`` lists literal forms, and Korean inflection defeats
# that: it carries "했지" but not "했었지", "뭐였지" but not "뭐였더라",
# and nothing at all for "나눴지" / "골라냈지" / "썼었나". On the 2026-09-08
# gold sets that misclassified 9 of 15 and 7 of 10 plainly recall-shaped
# questions as topical, and a topical classification does not merely rank
# worse — the conv lane never runs at all, so the turns that hold the answer
# are not even retrieved.
#
# The rule instead: a final verb ending in ㅆ (the past marker — 았/었/였 and
# every contraction of them, 했/됐/봤/뒀/냈/눴/…) followed by one of these
# sentence enders. Anchored at the end and after stripping punctuation, so
# "했지만" (a clause, not a question) cannot trigger it.
# "나" is deliberately absent. It is not a recall ending — it forms a plain
# yes/no question about state ("되나", "하나"), so a past stem plus 나 reads as
# "was X done?" rather than "what did we decide?". Including it moved the
# rationale question "entrance test 관리 플랜은 왜 세워졌나" onto the memory
# lanes, which handed six of ten slots to records about other subjects and
# pushed the plan document that answers it from rank 1 to 7 (code-axis
# primary-top5 0.92 → 0.88). Dropping it cost nothing on either conv set.
_PAST_RECALL_ENDERS = ("더라", "던가", "지")
# ㅆ-final syllables that are not past markers: existence, negation, and the
# volitive/future 겠. "있지" is "there is, right?"; "있었지" still matches
# because the syllable before 지 is then 었.
_NOT_PAST_SSANG = frozenset({"있", "없", "겠"})
_HANGUL_SSANG_SIOT_JONG = 20


# "나" is a recall ending only after a DOUBLE past marker. Plain past + 나 is
# a question about state — "세워졌나" asks whether a thing got set up, and
# treating it as recall moved a rationale question onto the memory lanes and
# pushed the document that answers it from rank 1 to 7. The doubled form
# (썼-었-나, 했-었-나) is Korean's discontinued past: it marks something
# finished and cut off from now, which is exactly what a recall question is
# about. One ending could not tell those apart; the grammar can.
_STATE_QUESTION_ENDERS = ("나",)


def _is_ssang_final(ch: str) -> bool:
    """True for a Hangul syllable whose final consonant is ㅆ."""
    return "가" <= ch <= "힣" and (ord(ch) - 0xAC00) % 28 == _HANGUL_SSANG_SIOT_JONG


def _has_past_recall_ending(query: str) -> bool:
    """True when the question closes on a Korean past-tense recall ending."""
    q = (query or "").rstrip(" \t\n?？!.…~")
    for ender in (*_PAST_RECALL_ENDERS, *_STATE_QUESTION_ENDERS):
        if not q.endswith(ender) or len(q) <= len(ender):
            continue
        stem = q[-len(ender) - 1]
        if stem in _NOT_PAST_SSANG or not _is_ssang_final(stem):
            continue
        if ender in _STATE_QUESTION_ENDERS:
            # Needs the doubled past: the syllable before the marker must
            # itself carry ㅆ ("썼었나" yes, "세워졌나" no).
            if len(q) <= len(ender) + 1 or not _is_ssang_final(q[-len(ender) - 2]):
                continue
        return True
    return False


def _in_flight_enabled() -> bool:
    """Whether the query-time overlays may read live state.

    Off with ``HYBRID_SEARCH_IN_FLIGHT=0``. See the call site for why a
    measurement run needs to be able to say "index only".
    """
    return os.environ.get("HYBRID_SEARCH_IN_FLIGHT", "").strip() != "0"


def _has_memory_intent(query: str) -> bool:
    """True when the query asks for a past exchange.

    Memory-intent queries skip the ambient 20% boost and pay the full
    100% boost so that a recent close-matching qa_log rises above code
    chunks. False positives are survivable (qa_log still needs to
    token-match for the boost to apply at all).
    """
    q = (query or "").strip()
    if not q:
        return False
    if any(tok in q for tok in _MEMORY_INTENT_KO):
        return True
    if _has_past_recall_ending(q):
        return True
    if _has_past_question_eo(q) or _RETROSPECTIVE_RE.search(q):
        return True
    return bool(_MEMORY_INTENT_EN_RE.search(q))


# Retrospective 던 bound to a noun of the past event: "달랐던 거야",
# "했던 이유". 던 marks something the speaker saw happen and is now
# recalling, which is the shape of a recall question; the noun keeps the
# verb 던지다 ("던져") out.
_RETROSPECTIVE_RE = re.compile(r"[가-힣]던\s*(?:거|게|것|건|이유|일|때)")


def _has_past_question_eo(query: str) -> bool:
    """A question closing on past + 어: "정했어?", "만들었어?", "문제였어?".

    The 지 form ("정했지") was already recall; the plain 어 form is the
    same question asked without presupposing the answer, and on the
    2026-12-16 memory set every one of these ran as a topical search —
    no conversation lane, one memory slot, commits never searched — and
    none was answered. The question mark is required: a statement in the
    same form ("다 끝났어.") is a report, not a question.
    """
    q = (query or "").rstrip()
    if not q.endswith(("?", "？")):
        return False
    core = q.rstrip(" \t\n?？!.…~")
    if not core.endswith("어") or len(core) < 2:
        return False
    stem = core[-2]
    return stem not in _NOT_PAST_SSANG and _is_ssang_final(stem)


def _parse_mtime_days_ago(mtime: str | None, now: datetime | None = None) -> float | None:
    """Return age in days from an ISO-formatted mtime; None when unparseable."""
    if not mtime:
        return None
    try:
        dt = datetime.fromisoformat(mtime)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    now = now or clock.now()
    delta = (now - dt).total_seconds() / 86400.0
    return max(0.0, delta)


def _frontmatter_value(content: str | None, key: str) -> str | None:
    if not content:
        return None
    text = content.lstrip()
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end < 0:
        return None
    for line in text[4:end].splitlines():
        raw_key, sep, raw_value = line.partition(":")
        if sep and raw_key.strip() == key:
            return raw_value.strip().strip('"')
    return None


def _memory_status(result: HybridResult) -> str:
    return (_frontmatter_value(result.content, "status") or "active").lower()


# F11 (2026-07-27 Mac-mini live use) — self-referential recall pollution.
# "방금 뭐 얘기했지?" matches its own PAST INSTANCES better than the actual
# content turns, and each past instance's answer carries the topic that
# was current THEN — so the first answer fossilizes and every later
# recall replays it (45-min-stale PaysSam answer while 7 newer
# referral-graph turns sat unranked). Rule: **an answer to a recall
# question can never be evidence for a recall question.** Meta-recall
# records are hard-demoted on memory-intent queries; the primary content
# turns they were derived from are in the index and rise instead. The
# COMPLETE fix (time-ordered content turns for recency questions) is the
# recency fast path reserved as next-PR P0.
# NOTE: bare "뭐였지" is deliberately ABSENT — it rides on topical
# history questions ("hook 차이가 뭐였지?") where the recency head would
# displace the actual topical answer (round-3 rerun, M2/M5 regression).
# Meta-recall means asking about the CONVERSATION itself; every pattern
# here binds to a conversation/action object.
_META_RECALL_KO = (
    "뭐 얘기", "무슨 얘기", "나눈 대화", "뭐 했", "뭐했",
    "뭐라고 했", "어떤 대화", "최근 대화", "마지막 대화", "지난 대화",
    "최근에 한 일", "대화가 뭐", "대화 확인", "얘기했지",
)
_META_RECALL_EN_RE = re.compile(
    r"\b(what\s+did\s+(?:i|we|you)\s+(?:talk|discuss|say|ask|do)"
    r"|what\s+(?:did\s+)?we\s+talked\s+about"
    r"|(?:our|the)\s+(?:last|latest|most\s+recent|recent)\s+conversation"
    r"|what\s+was\s+(?:discussed|said))\b",
    re.IGNORECASE,
)
_META_RECALL_DEMOTE = 0.15
_META_RECALL_MARK = "[meta-recall — derivative answer to a past recall question, demoted]"


# A recall phrase riding on a TOPICAL question is not meta-recall. The
# NOTE above already excluded bare "뭐였지" for exactly this; the guard
# generalizes it: strip the recall phrase and count what remains. Probed
# on the test battery (2026-09-01): true meta-recall questions leave ≤4
# anchors ("방금 Claude랑 뭐 얘기했지? 한 줄로." → 4), subject-heavy
# genesis questions keep ≥7 ("문제은행 시스템에서 학생 관리 페이지가 왜
# 필요했는지 어떤 대화하고…" → 11). Without this, the recency fast path
# led such questions with the 5 newest-but-unrelated turns
# (2026-09-01 field check, valuein).
_META_RECALL_MAX_TOPICAL_ANCHORS = 4

# "[claude turn]" / "[codex turn]" envelope prefix on conv chunk content.
_CONV_TURN_TAG_RE = re.compile(r"^\s*\[[^\]]{1,40}\]\s*")


def _is_meta_recall_text(text: str | None) -> bool:
    """True when the text asks about the conversation ITSELF rather than
    any topic — the question class whose past answers must never feed a
    new recall."""
    if not text:
        return False
    matched = any(tok in text for tok in _META_RECALL_KO) or bool(
        _META_RECALL_EN_RE.search(text)
    )
    if not matched:
        return False
    remainder = text
    for tok in _META_RECALL_KO:
        remainder = remainder.replace(tok, " ")
    remainder = _META_RECALL_EN_RE.sub(" ", remainder)
    return len(qa_topics.topic_tokens(remainder)) <= _META_RECALL_MAX_TOPICAL_ANCHORS


def _memory_verification(result: HybridResult) -> str | None:
    """P1-1 typed-memory trust level (verified/accepted/inferred/...).

    None for legacy records without the field — they keep today's
    ranking behavior; only newly-typed records participate in the
    quarantine rules. A P1-2 revalidation flag (side table, set at
    enrich time) overrides the written value: whatever the record
    claimed, its anchored code has changed since."""
    if result.revalidation_cause:
        return "needs_revalidation"
    value = _frontmatter_value(result.content, "verification")
    return value.lower() if value else None


# Demotion for memories whose anchored code changed since they were
# written (P1-2 sets the flag). Softer than superseded (0.35): the fact
# is not known-wrong, just unverified against current code.
_NEEDS_REVALIDATION_FACTOR = 0.6


# Instruction/interrogative query tokens that carry no content: their absence
# from the result texts says nothing about whether the corpus can answer.
_INSTRUCTION_TOKENS = {
    "어떻게", "어디", "언제", "누가", "무엇", "뭐지", "뭐야", "왜",
    "있나", "있어", "있지", "되지", "되나", "됐지", "인가", "인지",
    "우리", "설명", "정리", "알려", "보여", "확인",
    "how", "what", "where", "when", "which", "who", "why",
    "the", "our", "your", "does", "explain", "show", "tell",
}


def _cross_language_mismatch(terms: list[str], results: list[HybridResult]) -> bool:
    """True when literal term absence carries no signal: the unanchored
    terms are Korean but the retrieved texts are essentially Hangul-free.

    A Korean query over an English-only codebase legitimately matches
    through the vector lane — 결제 승인 흐름 → payment authorization flow —
    and no Korean token will ever appear literally. Punishing that with an
    unanchored/corpus-absent demotion would fight the product's own
    Korean ↔ English selling point. When the corpus itself contains Korean
    (this repo's bench codebase does), the guard stays out of the way.
    """
    if not terms or not results:
        return False
    if not all(any("가" <= c <= "힣" for c in t) for t in terms):
        return False
    haystack = " ".join(
        " ".join(p for p in (r.name, r.snippet, r.content) if p) for r in results
    )
    if not haystack:
        return False
    hangul = sum(1 for c in haystack if "가" <= c <= "힣")
    return (hangul / len(haystack)) < 0.01


def _unanchored_terms(query: str, results: list[HybridResult]) -> list[str]:
    """Content-bearing query tokens absent from every result text.

    A token counts as anchored when its prefix (2 chars for Hangul — sheds
    josa/verb endings like "시스템은"/"구성되어" — 4 for ASCII) appears as a
    substring anywhere in the top results' name/path/snippet/content. A
    non-empty return means the corpus never even brushes those words: the
    hits are topical neighbours, not an answer (bench v2 A7 — a "쿠폰"
    query rated *strong* on a tuition-billing doc that merely shares
    "발급/처리/흐름").
    """
    from hybrid_search.memory.quality import query_tokens

    tokens = [
        t for t in query_tokens(query)
        if t not in _INSTRUCTION_TOKENS and not t.endswith("해줘")
    ]
    if not tokens or not results:
        return []
    haystack = " ".join(
        " ".join(p for p in (r.name, r.file_path, r.snippet, r.content) if p)
        for r in results
    ).casefold()

    def _prefix(t: str) -> str:
        is_hangul = any("가" <= c <= "힣" for c in t)
        return t[:2] if is_hangul else t[:4]

    return sorted(t for t in tokens if _prefix(t) not in haystack)


def _trust_meta(
    *,
    node_type: str | None,
    trigger: str | None,
    confidence: str | None,
    status: str | None,
    mtime: str | None,
    content: str | None,
) -> str:
    kind = {
        "memory_card": "card",
        "domain_term": "domain_term",
        "episodic_example": "example",
        "qa_log": "qa",
        "commit": "commit",
    }.get(node_type or "", "code")
    parts = [kind]
    if confidence and kind in {"card", "domain_term", "example"}:
        parts.append(f"confidence={confidence}")
    if status and status != "active":
        parts.append(status)
    if trigger and kind == "qa":
        parts.append(trigger)
    if kind == "qa" and content:
        # P1-1 typed memory: agents should see WHAT kind of memory this
        # is and any trust deviation. "inferred" is the default for new
        # records — showing it everywhere would be noise.
        mtype = _frontmatter_value(content, "memory_type")
        if mtype:
            parts.append(mtype)
        verification = _frontmatter_value(content, "verification")
        if verification and verification.lower() != "inferred":
            parts.append(verification.lower())
    age = _parse_mtime_days_ago(mtime)
    if age is not None:
        if age < 1:
            parts.append("today")
        else:
            parts.append(f"{int(age)}d ago")
    elif kind == "qa" and not owns_answer(content):
        parts.append("metadata-only")
    elif kind == "code":
        parts.append("indexed")
    return "[" + " - ".join(parts) + "]"


_MEMORY_NODE_TYPES = {"qa_log", "memory_card", "domain_term", "episodic_example", "commit"}
_COMMIT_NODE_TYPE = "commit"

# Conversation turns (A4/A5). They share the unified index but form their own
# retrieval lane: excluded from the main code lane (id prefix below), surfaced
# only via the conv lane on memory-intent queries.
_CONV_NODE_TYPE = "conv_turn"
_CONV_ID_PREFIX = "conv:"

# Self-generated content — memory-layer output that lives in the index for
# retrieval but is not code. Feeds the code-lane guard and the
# ``generated_ratio`` quality signal.
_GENERATED_PATH_PREFIXES = (".hybrid-search/", ".conversations/")
_WIKI_PATH_PREFIX = ".hybrid-search/wiki/"

# Max memory-lane chunks allowed in the code lane on a topical (no
# memory-intent) query. Ambient recall stays (the compounding contract) but
# near-duplicate Q&A can no longer crowd code out of the head.
_MEMORY_HEAD_CAP = 2


def _guard_code_lane(
    results: list[HybridResult],
    qtype: "QueryType",
    memory_intent: bool,
) -> list[HybridResult]:
    """Keep the code lane answerable by code.

    Wiki-derived chunks only exist in indexes built before the scanner
    self-pollution fix — drop them unconditionally. Memory chunks (qa logs,
    cards, domain terms) stay ambient but capped; exact-symbol queries drop
    them entirely — the user is naming code, not recalling a conversation.
    Memory-intent queries bypass the cap: the dedicated memory lane is about
    to promote these results on purpose.
    """
    guarded: list[HybridResult] = []
    memory_kept = 0
    for r in results:
        if (r.file_path or "").startswith(_WIKI_PATH_PREFIX):
            continue
        if r.node_type in _MEMORY_NODE_TYPES and not memory_intent:
            if qtype == QueryType.EXACT_SYMBOL:
                continue
            if memory_kept >= _MEMORY_HEAD_CAP:
                continue
            memory_kept += 1
        guarded.append(r)
    return guarded


def _generated_ratio(results: list[HybridResult]) -> float:
    """Fraction of results that are self-generated memory-layer content.

    Early-warning signal for retrieval collapse: answer accuracy looks fine
    while the index homogenises, so source diversity has to be watched
    directly. Module cards/members are navigation aids, not content — they
    don't count.
    """
    pool = [
        r for r in results
        if r.node_type not in ("module_card", "module_member", "graph_card")
    ]
    if not pool:
        return 0.0
    generated = sum(
        1
        for r in pool
        if r.node_type in _MEMORY_NODE_TYPES
        or r.node_type == _CONV_NODE_TYPE
        or (r.file_path or "").startswith(_GENERATED_PATH_PREFIXES)
    )
    return round(generated / len(pool), 3)


def _apply_memory_boost(
    results: list[HybridResult],
    memory_intent: bool,
    now: datetime | None = None,
) -> list[HybridResult]:
    """Re-rank ``results`` with a half-life decay on memory chunks.

    For qa_log / memory_card / domain_term chunks:
        new_score = rrf_score * (1 + boost * 2^(-age_days / half_life))
    Other node types pass through unchanged. Results are re-sorted by
    the adjusted score. No-op when no qa_log chunks are present.
    """
    if not results:
        return results
    has_memory = any(r.node_type in _MEMORY_NODE_TYPES for r in results)
    if not has_memory:
        return results
    now = now or clock.now()
    adjusted: list[HybridResult] = []
    for r in results:
        if r.node_type not in _MEMORY_NODE_TYPES:
            adjusted.append(r)
            continue
        if _memory_status(r) in {"superseded", "archived"}:
            adjusted.append(_dc_replace(r, rrf_score=round(r.rrf_score * 0.35, 6)))
            continue
        if _memory_verification(r) == "needs_revalidation":
            adjusted.append(_dc_replace(
                r, rrf_score=round(r.rrf_score * _NEEDS_REVALIDATION_FACTOR, 6)
            ))
            continue
        if (
            memory_intent
            and r.node_type == "qa_log"
            and _is_meta_recall_text(_frontmatter_value(r.content, "query"))
        ):
            # F11 — a past "what did we talk about" record answers with
            # the topic that was current THEN; letting it rank on a new
            # recall query replays fossilized state and starves the real
            # content turns. Hard demote + visible mark.
            adjusted.append(_dc_replace(
                r,
                rrf_score=round(r.rrf_score * _META_RECALL_DEMOTE, 6),
                trust_meta=(
                    f"{r.trust_meta} {_META_RECALL_MARK}".strip()
                    if r.trust_meta else _META_RECALL_MARK
                ),
            ))
            continue
        if r.node_type == "domain_term":
            boost = _DOMAIN_TERM_INTENT_BOOST if memory_intent else _DOMAIN_TERM_AMBIENT_BOOST
        elif r.node_type == "memory_card":
            boost = _MEMORY_CARD_INTENT_BOOST if memory_intent else _MEMORY_CARD_AMBIENT_BOOST
        else:
            boost = _MEMORY_INTENT_BOOST if memory_intent else _MEMORY_AMBIENT_BOOST
        age = _parse_mtime_days_ago(r.file_mtime, now)
        if age is None:
            # No mtime → treat as fresh (age=0) so newly-written Q&A
            # still benefits from the boost before its file_mtime is
            # indexed. Conservative side: we don't penalise.
            age = 0.0
        decay = 0.5 ** (age / _MEMORY_HALF_LIFE_DAYS)
        new_score = r.rrf_score * (1.0 + boost * decay)
        adjusted.append(_dc_replace(r, rrf_score=round(new_score, 6)))
    adjusted.sort(key=lambda r: -r.rrf_score)
    return adjusted


def _merge_memory_results(
    chunk_results: list[HybridResult],
    memory_results: list[HybridResult],
    limit: int,
    *,
    head_limit: int = 3,
    insert_at: int = 0,
) -> list[HybridResult]:
    """Promote explicit memory-lane hits without duplicating chunk IDs.

    The normal RRF lane can bury memory cards because broad docs/modules
    match the same topical words. For explicit recall queries, curated
    memory cards are the primary answer unit, so we splice a small memory
    head before the regular chunk stream and preserve all other ordering.

    Head selection is by relevance (type priority, then score), but the
    selected qa_log entries are then reordered newest-first among
    themselves: two Q&As matching the same probe are usually the same
    topic at different times, and the newer fact supersedes — BM25 liking
    the stale text is not a reason to show it first.

    ``insert_at`` positions the head inside the chunk stream (0 = lead).
    The ambient lane uses a deeper slot so a topical Q&A is guaranteed
    exposure without displacing the best code hits.
    """
    if not memory_results:
        return chunk_results
    memory_head = [r for r in memory_results if r.node_type in _MEMORY_NODE_TYPES]
    # A card whose body is the search telemetry of the query that made it has
    # no answer in it (quality.card_has_no_answer). Cards outrank qa logs in
    # the priority below, so leaving them in means the highest-priority answer
    # unit is a metrics block: on 2026-09-08 three of them took ranks 1-3 of
    # "왜 세워졌나" and pushed the plan document that answers it to 7. They stay
    # in the ordinary chunk stream — a file list is worth something — but they
    # do not get a guaranteed slot. Filtered only when something else survives.
    substantive = [
        r for r in memory_head
        if not (r.node_type == "memory_card" and quality.card_has_no_answer(r.content))
    ]
    if substantive:
        memory_head = substantive
    if not memory_head:
        return chunk_results

    # qa head selection is topic-grouped: within a topic the newest answer
    # represents the group (supersession), but ACROSS topics the group's
    # best retrieval score decides — a fresh adjacent-topic Q&A must not
    # take the guaranteed slot from an old exact-topic one. Cards stay
    # score-ordered (curated, no supersession-by-time semantics).
    #
    # Reflector notes stay out of the grouping. A note is made from the raw
    # records it would be grouped with, so it matches their topic by
    # construction, and a group is represented by its best-scoring member —
    # one of those raw records. On 2026-09-23 that is how 3 of 20 recall
    # answers vanished: the note sat in a five-member group behind its own
    # sources and never became a candidate. A note is not a newer version
    # of a turn; it competes as itself.
    qa_candidates = [
        r for r in memory_head
        if r.node_type == "qa_log" and not _is_consolidation_result(r)
    ]
    grouped = {id(r) for r in qa_candidates}
    others = [r for r in memory_head if id(r) not in grouped]

    def _prio(r: HybridResult) -> int:
        """Curated memory outranks recorded turns, before score is consulted.

        This looks like an unmeasured habit and was one until 2026-09-09,
        when ordering the head by score alone was tried: the code axis
        collapsed (primary-top5 0.92 -> 0.72, recall@10 0.77 -> 0.57,
        memory@3 0.16 -> 0.00). The single ambient memory slot on topical
        queries is the reason — a curated card earns it, a high-scoring turn
        log does not, and letting score decide loses both the card and the
        code hits around it.
        """
        return {"domain_term": 0, "memory_card": 1, "episodic_example": 2, "qa_log": 3}.get(
            r.node_type or "", 9
        )

    candidates: list[tuple[int, float, int, HybridResult]] = [
        (_prio(r), -r.rrf_score, seq, r) for seq, r in enumerate(others)
    ]
    for seq, group in enumerate(_qa_topic_groups(qa_candidates)):
        # The group is represented by the record that best answers, not by
        # the newest one. Recency is not lost by this: `_order_qa_by_recency`
        # re-sorts the qa slots of the FINAL list within each topic group, so
        # the newer fact still shows first. Two jobs, two stages — selection
        # asks "which record answers", ordering asks "which is current".
        #
        # Choosing the newest here did both jobs at once, and paid for it
        # whenever the grouping was wrong: the matcher over-groups (the same
        # matcher put two unrelated Reflector notes in one supersession pair
        # on 2026-09-09), and then the newest member of a bad group evicts
        # the member that actually matched. Measured on the distilled set:
        # top3 0.65 -> 0.70, MRR 0.581 -> 0.624.
        representative = max(group, key=lambda r: r.rrf_score)
        group_relevance = max(r.rrf_score for r in group)
        candidates.append((_prio(representative), -group_relevance,
                           len(others) + seq, representative))
    candidates.sort()
    head_limit = min(head_limit, max(1, limit))
    memory_head = _seat_a_distillate(
        [r for _, _, _, r in candidates], head_limit
    )
    head: list[HybridResult] = []
    seen: set[str] = set()
    for r in memory_head[:head_limit]:
        if r.chunk_id not in seen:
            head.append(r)
            seen.add(r.chunk_id)

    # A head record the chunk stream already ranks above the insert point
    # keeps that rank. The ambient slot exists to GUARANTEE exposure; pulling
    # a record out of rank 1 to re-seat it at rank 3 did the opposite. On
    # 2026-09-26 this move took 524 of 573 probe questions' own answer from
    # rank 1 to 2-3, and it was the first drop in 40 of the 48 questions the
    # answerless-record gate lost (study `2026-09-23-distillate-vs-raw-log.md`
    # §23) — answerless records had been keeping the chunk stream short
    # enough to hide it. The memory-intent path (insert_at=0) is unchanged.
    if insert_at > 0:
        rank = {r.chunk_id: i for i, r in enumerate(chunk_results)}
        movers = [r for r in head if rank.get(r.chunk_id, insert_at) >= insert_at]
    else:
        movers = head
    mover_ids = {r.chunk_id for r in movers}
    body = [r for r in chunk_results if r.chunk_id not in mover_ids]
    insert_at = max(0, min(insert_at, len(body)))
    return body[:insert_at] + movers + body[insert_at:]


# A head smaller than this is left alone. The ambient lane has one memory
# slot, and giving it to a Reflector note would decide the code axis by
# record kind — which is what the 2026-09-09 `_prio` experiment showed
# costs the code hits around it.
_DISTILLATE_SEAT_MIN_HEAD = 2


def _seat_a_distillate(
    ordered: list[HybridResult], head_limit: int
) -> list[HybridResult]:
    """Raw turn logs may not fill every head seat while a Reflector note waits.

    A Reflector note is made FROM raw qa records and shares their words, so
    as the corpus grows its own sources rank above it, one each, and fill the
    head together. Measured 2026-09-23 on a frozen snapshot: the answering
    note sat at pool rank 2-14 on 13 of 20 recall questions while three raw
    records took the head. The note's date works against it too — it is
    written once, and the recency boost keeps favouring the turns that came
    after it.

    When the head is raw-only and a note is in the pool, the best note
    replaces the lowest raw seat and LEADS the head. Cards and terms are
    curated already and are never displaced.

    Leading is a ranking by kind, chosen on purpose (2026-09-23, owner's
    call, study `2026-09-23-distillate-vs-raw-log.md` §9): in the last seat
    the note was in the top three on 0.75 of recall questions but MRR stayed
    at 0.30, because the agent reads two raw turns before the conclusion.
    Leading lifted MRR to 0.59. The cost is that a note is a snapshot of the
    day it was written; `_order_qa_by_recency` still moves a newer turn on
    the same topic above it, and that is what keeps a changed decision from
    being served stale.
    """
    if head_limit < _DISTILLATE_SEAT_MIN_HEAD or len(ordered) <= head_limit:
        return ordered
    head = ordered[:head_limit]
    if not all(
        r.node_type == "qa_log" and not _is_consolidation_result(r) for r in head
    ):
        return ordered
    note = next(
        (r for r in ordered[head_limit:] if _is_consolidation_result(r)), None
    )
    if note is None:
        return ordered
    rest = [r for r in ordered[head_limit - 1:] if r is not note]
    return [note, *head[:-1], *rest]


# Topic matching lives in qa_topics: language-aware normalization
# (Korean josa prefix, English stemming, identifier preservation),
# weighted overlap, and a distinctive-shared-token requirement. The
# 2026-07-13 httpx EN holdout showed the previous raw-overlap matcher
# was calibrated on Korean token statistics; thresholds are now derived
# from benchmarks/topic_gold_set.json (ko/en/mixed).


def _qa_topic_tokens(r: HybridResult) -> tuple[dict[str, float], dict[str, float]]:
    """(question tokens, answer-excerpt tokens) for topic comparison."""
    # The frontmatter query is the question; r.name is the qa FILE STEM
    # ("12-045318-f4f257fb") — hash fragments there dilute the overlap
    # denominator, so the name is only a fallback when frontmatter is gone.
    # Each result is tokenized against ITS OWN project's naming, which the
    # result carries. Two hits from different projects therefore demote
    # different tokens — correct, since "the project's own name" is only
    # uninformative inside that project.
    demote = qa_topics.project_identity_tokens(r.project)
    question = qa_topics.topic_tokens(
        _frontmatter_value(r.content, "query") or r.name or "", demote=demote
    )
    answer: dict[str, float] = {}
    excerpt = answer_excerpt(r.content)
    if excerpt:
        answer = qa_topics.topic_tokens(excerpt, demote=demote)
    return question, answer


def _same_qa_topic(
    a: tuple[dict[str, float], dict[str, float]],
    b: tuple[dict[str, float], dict[str, float]],
) -> bool:
    return qa_topics.same_topic(a, b)


def _order_qa_by_recency(results: list[HybridResult]) -> list[HybridResult]:
    """Topic-aware supersession over the qa_log slots of the final list.

    Two Q&As about the *same topic* at different times are one fact and
    its update — the newer answer supersedes, whatever the lexical score
    says (bench v2 U3/U6). But recency must never beat relevance across
    topics: an old exact-topic answer outranking a fresh adjacent-topic
    one is correct. So Q&As are grouped by query-token overlap, recency
    reorders only within a group (over that group's own slots), and
    groups — like every non-qa result — keep their relevance positions.
    Undated qa sorts last within its group.
    """
    qa = [(i, r) for i, r in enumerate(results) if r.node_type == "qa_log"]
    if len(qa) < 2:
        return results

    position = {id(r): i for i, r in qa}

    def _age(r: HybridResult) -> tuple[bool, float]:
        days = _parse_mtime_days_ago(r.file_mtime)
        return (days is None, days if days is not None else 0.0)

    ordered = list(results)
    groups = [
        same_work
        for group in _qa_topic_groups([r for _, r in qa])
        for same_work in _split_by_work(group)
    ]
    for group in groups:
        if len(group) < 2:
            continue
        slots = sorted(position[id(r)] for r in group)
        newest_first = sorted(group, key=_age)
        for slot, r in zip(slots, newest_first):
            ordered[slot] = r
    return ordered


def _split_by_work(group: list[HybridResult]) -> list[list[HybridResult]]:
    """Split a topic group where two members did different work.

    The reorder above is supersession, and supersession has an owner's
    rule since 2026-09-12: same words, different work is not an update —
    two records that each name artifacts (branch, commit, file, worktree)
    and share none are not one fact and its revision. The map obeyed it;
    this stage did not, so a newer status report sharing a note's
    vocabulary still moved above the note. With the answerless records
    out of the list, that took two answering notes out of the top ten
    (2026-09-23, plan `2026-09-23-answerless-memory-gate.md` §9.3).

    Complete-link like the topic grouping, and the same predicate as the
    map (`supersession._disjoint_work`): silence on either side keeps the
    pair together, so a newer turn that names nothing still supersedes.
    """
    if len(group) < 2:
        return [group]
    work = {id(r): _artifacts(r.content or "") for r in group}
    parts: list[list[HybridResult]] = []
    for r in group:
        for part in parts:
            if not any(_disjoint_work(work[id(r)], work[id(m)]) for m in part):
                part.append(r)
                break
        else:
            parts.append([r])
    return parts


def _qa_topic_groups(qa: list[HybridResult]) -> list[list[HybridResult]]:
    """Partition qa_log results into same-topic groups (complete-link).

    Complete-link, not union-find: A≈B and B≈C must not chain A and C
    into one group when A≉C — a bridge Q&A sharing vocabulary with two
    distinct topics would otherwise let recency reorder across topics.
    """
    if not qa:
        return []
    toks = [_qa_topic_tokens(r) for r in qa]
    return [
        [qa[i] for i in group]
        for group in qa_topics.topic_group_indices(toks)
    ]


# R1 fix — supersession completion. `_order_qa_by_recency` above can only
# reorder qa chunks retrieval actually surfaced; the ripgrep holdout R1
# case has the stale qa at #1 with its correction crowded out of the
# candidate set entirely. The index-time mapping (memory/supersession.py,
# qa_supersession table) knows the correction's chunk_id; this splices it
# in directly above the stale hit. Bounded so a query can never turn into
# a chain of DB fetches.
_SUPERSESSION_SPLICE_CAP = 2
_SUPERSEDED_MARK = "[superseded — newer answer on this topic ranks above]"
_SUPERSEDING_NOTE = "supersedes a stale answer below"


def _is_consolidation_result(r: HybridResult) -> bool:
    """True when a hit is a Reflector note rather than a recorded turn."""
    if "/consolidated/" in (r.file_path or ""):
        return True
    return (_frontmatter_value(r.content, "memory_type") or "") == "consolidated"


# How closely a query must match a qa record's OWN question before the
# record becomes untouchable. Above this the searcher is not stumbling
# onto a stale answer — they named this record, and handing them a
# "correction" instead of it answers a question they did not ask.
_ASKED_FOR_THIS_OVERLAP = 0.8


def _query_names_this_record(
    asked_for: dict[str, float], r: HybridResult
) -> bool:
    """True when the query is essentially this record's own question."""
    own = qa_topics.topic_tokens(_frontmatter_value(r.content, "query") or "")
    if not own:
        return False
    return qa_topics.weighted_overlap(asked_for, own) >= _ASKED_FOR_THIS_OVERLAP


def _owns_an_answer(r: "HybridResult") -> bool:
    """True when a qa hit carries an answer of its own.

    What a record OWNS is its question and its answer excerpt. The
    `## Top results` block below them is a quotation of other chunks,
    retrievable on their own terms, so a replacement that drops those
    words has destroyed nothing. Two records exist per turn — one written
    when the question arrives, one when it is answered — and only the
    second owns anything.
    """
    return owns_answer(r.content)


# How many extra rows the lexical lane may add to the memory candidate
# pool, on top of the fused top-N. Small on purpose: it exists so the tail
# slot can see the lane's best, not to widen the head's choices — these
# rows carry the lane's lowest fused scores and sort last everywhere else.
_LEXICAL_TAIL_POOL = 3

# Slots the lexical lane gets below the heads on a recall query, taken
# from the code tail. Two because the lane's #1 is not reliably the
# answer — see `_splice_lexical_memory_tail`.
_LEXICAL_TAIL_SLOTS = 2


def _canonical_root(cwd: str) -> "Path | None":
    """`project.canonical_project_root`, imported lazily."""
    try:
        from hybrid_search.project import canonical_project_root

        return canonical_project_root(cwd)
    except Exception:
        return None


def _splice_lexical_memory_tail(
    results: list[HybridResult],
    memory_candidates: list[HybridResult],
    at: int,
    limit: int,
    slots: int = _LEXICAL_TAIL_SLOTS,
) -> list[HybridResult]:
    """Give the lexical lane a few slots BELOW the heads, never inside them.

    The memory head is ordered by the fused score, and on a Korean recall
    query that score cannot represent the lexical lane: the query-type
    weight is 0.15, so with k=60 and a 50-deep vector list the best score
    reachable without a vector rank (0.15/61) sits under the worst score
    reachable with one (0.85/110). A record that is the #1 lexical match
    of the whole memory corpus scores below the 50th semantic one.

    Three ways to spend the head on it were measured on 2026-09-11 and all
    three traded one gold answer for another, because the head is three
    slots and the marginal answer sits in the third:

        symmetric weight (0.5)            found 0.75 -> 0.80, top3 -> 0.60
        equal lane depths + that weight   found 0.75 -> 0.80, top3 -> 0.55
        one head seat reserved lexically  found 0.75,         top3 -> 0.65

    The shape of those results is the finding: lexical evidence reliably
    brings MORE gold answers into the response and reliably makes the top
    three worse. So it gets a slot where it can only add — under both
    heads, paid for out of the code tail, which a recall query barely
    uses. Nothing above it moves.
    """
    if not memory_candidates or limit <= 0 or at >= limit:
        return results
    present = {r.chunk_id for r in results[:limit]}
    picks = sorted(
        (r for r in memory_candidates
         if r.bm25_rank is not None and r.chunk_id not in present),
        key=lambda r: r.bm25_rank,
    )[:slots]
    if not picks:
        return results
    return [*results[:at], *picks, *results[at:]]


def _splice_superseding(
    results: list[HybridResult],
    superseding: dict[str, str],
    fetch: "Callable[[str, HybridResult], HybridResult | None]",
    cap: int = _SUPERSESSION_SPLICE_CAP,
    limit: int | None = None,
    query: str = "",
) -> list[HybridResult]:
    """Surface the newest same-topic qa wherever a stale qa hit appears.

    ``superseding`` maps stale chunk_id → newest chunk_id (index-time).
    ``fetch(newer_id, stale_hit)`` materialises the newer chunk as a
    HybridResult, or None when it no longer exists.

    Slot invariant (round-1 review): code hits never lose their slots to
    a splice. With spare capacity (len < limit) the correction is
    INSERTED above the stale hit, which stays visible with a superseded
    mark. At full capacity the correction REPLACES the stale hit in
    place — the stale answer drops out entirely rather than displacing
    the tail code hit. Runs after confidence classification, so spliced
    entries never feed the gap/coherence inputs.

    That replacement is the destructive edge of this feature, and
    ``query`` guards it: a record whose own question the query all but
    quotes is never replaced, only annotated. The displacement audit
    (benchmarks/displacement_audit.py) measured the cost of not doing so
    — asking a record's own question deleted that very record from the
    results in 11% of probes, and no gold set could see it, because a
    gold set asks its own questions rather than the corpus's.
    """
    if not superseding:
        return results
    asked_for = qa_topics.topic_tokens(query) if query else {}
    limit = len(results) if limit is None else max(limit, 1)
    position = {r.chunk_id: i for i, r in enumerate(results)}
    out: list[HybridResult] = []
    spliced = 0
    marked = 0
    inserted = 0
    for i, r in enumerate(results):
        newer_id = superseding.get(r.chunk_id)
        if newer_id and _is_consolidation_result(r):
            # Indexes written before 2026-09-09 can still map one Reflector
            # note onto another. Honouring that here deletes the note that
            # answered the question, so the guard lives on both sides: the
            # builder no longer records it, and this refuses to act on rows
            # already recorded. Without the search-side half the repair
            # would need a reindex to take effect.
            newer_id = None
        if newer_id and asked_for and _query_names_this_record(asked_for, r):
            # The searcher asked for THIS record. A correction may still be
            # inserted above it when there is room (handled below by the
            # spare-capacity branch), but it must never take its slot.
            newer_id = None if len(results) + inserted >= limit else newer_id
        if r.node_type == "qa_log" and newer_id:
            if newer_id not in position and spliced < cap:
                newer = fetch(newer_id, r)
                if newer is not None:
                    room = len(results) + inserted < limit
                    if (
                        not room
                        and _is_consolidation_result(newer)
                        and _owns_an_answer(r)
                    ):
                        # A note is a LOSSY synthesis of the records it was
                        # built from, so letting it take one of their slots
                        # deletes whatever the synthesis left out — and what
                        # it left out is what the searcher asked for, or they
                        # would not have landed on the source turn.
                        #
                        # Measured 2026-09-11: a note built from a turn kept
                        # that session's cost conclusion and dropped that
                        # session's list of uncommitted files; the probe was
                        # asking for the list. Every index-time bar scored
                        # the pair at or near 1.00, because ON TOPIC it is
                        # the same thing — which is why the refusal belongs
                        # here, where the query is known, and not in another
                        # threshold.
                        #
                        # Scoped by what the stale hit OWNS, because that is
                        # all a replacement can destroy. A bare pre-fetch log
                        # holds no answer of its own, so handing its slot to
                        # the note that answers its question takes nothing
                        # away — that is the designed exposure path, it is
                        # what the labelled corpus calls legitimate, and
                        # refusing it blindly cost Set A a question (C9).
                        #
                        # Only the destructive branch is refused. With room
                        # the note is still inserted above its source, which
                        # is the exposure path the Reflector exists for.
                        r = _mark_superseded(r)
                        marked += 1
                        out.append(r)
                        continue
                    position[newer_id] = i
                    spliced += 1
                    out.append(newer)
                    if room:
                        inserted += 1
                        out.append(_mark_superseded(r))
                    # else: full — the correction takes the stale slot.
                    continue
            elif position.get(newer_id, i) < i:
                # The newest answer was retrieved on its own and already
                # ranks above — no splice needed, but the stale hit still
                # carries the mark so agents don't quote it as current.
                r = _mark_superseded(r)
                marked += 1
        out.append(r)
    if spliced == 0 and marked == 0:
        return results
    return out


def _apply_revalidation_flag(
    r: HybridResult, flag: tuple[str, str] | None
) -> HybridResult:
    """Stamp a qa result flagged by the qa_revalidation side table."""
    if flag is None:
        return r
    cause_commit, changed_path = flag
    note = f"[needs_revalidation — {changed_path} changed in {cause_commit}]"
    return _dc_replace(
        r,
        revalidation_cause=cause_commit,
        trust_meta=f"{r.trust_meta} {note}".strip() if r.trust_meta else note,
        snippet=f"{note}\n{r.snippet}" if r.snippet else note,
    )


def _cap_confidence_for_displayed_top(
    response: "HybridSearchResponse",
) -> "HybridSearchResponse":
    """Demote-only trust cap on the DISPLAYED top hit (round-1 review).

    `_make_response` caps on the score-ranked top; the supersession
    splice can then change what actually sits at position 0. If that
    displayed top is a qa memory that could not have anchored STRONG had
    retrieval surfaced it (not verified/accepted — includes legacy,
    inferred, and revalidation-flagged records), the label must drop to
    mixed. Never upgrades, never recomputes gap/coherence."""
    if response.confidence != "strong" or not response.results:
        return response
    top = response.results[0]
    if top.node_type == "qa_log" and _memory_verification(top) not in {
        "verified", "accepted",
    }:
        return _dc_replace(response, confidence="mixed")
    return response


def _mark_superseded(r: HybridResult) -> HybridResult:
    return _dc_replace(
        r,
        trust_meta=(
            f"{r.trust_meta} {_SUPERSEDED_MARK}".strip()
            if r.trust_meta else _SUPERSEDED_MARK
        ),
        snippet=(
            f"{_SUPERSEDED_MARK}\n{r.snippet}" if r.snippet else _SUPERSEDED_MARK
        ),
    )


# Turns with no informational content — interruption stubs, empty
# confirmations. They rank on structural tokens alone and waste recall
# slots (the F11 repro's #1 hit was "[Request interrupted by user for
# tool use]" with nothing else).
# Low floor on purpose: Korean is dense — a 30-char turn can carry a
# real decision. The floor only exists to drop bare acknowledgements
# ("ok", "응") and turns that are NOTHING BUT bracketed stubs
# ("[claude turn] [Request interrupted by user for tool use]").
_EMPTY_TURN_MIN_CHARS = 15


def _is_empty_turn(content: str | None) -> bool:
    text = (content or "").strip()
    # Peel every LEADING bracketed tag/stub — lane prefixes
    # ("[claude turn]", "[in-flight ...]") and interruption stubs
    # ("[Request interrupted ...]") alike. What remains is the turn's
    # actual content; judge only that.
    while text.startswith("["):
        close = text.find("]")
        if close == -1:
            break
        text = text[close + 1:].strip()
    return len(text) < _EMPTY_TURN_MIN_CHARS


def _filter_conv_noise(conv_results: list[HybridResult]) -> list[HybridResult]:
    """Drop no-content turns from the conv lane entirely — a turn that
    says nothing can answer nothing, whatever its lexical score."""
    kept = [r for r in conv_results if not _is_empty_turn(r.content)]
    return kept if len(kept) != len(conv_results) else conv_results


def _demote_meta_recall_conv(
    conv_results: list[HybridResult],
) -> list[HybridResult]:
    """F11, conv lane — past recall-question TURNS outrank the content
    turns for the same self-matching reason as qa records (the Mac-mini
    repro had three of them at ranks 1–3). Demote and re-sort so content
    turns take the conv head."""
    out: list[HybridResult] = []
    changed = False
    for r in conv_results:
        # Conv turn content opens with a "[claude turn]"-style source tag;
        # the topical-anchor guard would count those wrapper tokens as
        # subject matter and un-demote a pure recall turn. Classify the
        # utterance, not the envelope.
        text = _CONV_TURN_TAG_RE.sub("", (r.content or "")[:300], count=1)
        if _is_meta_recall_text(text):
            changed = True
            out.append(_dc_replace(
                r,
                rrf_score=round(r.rrf_score * _META_RECALL_DEMOTE, 6),
                trust_meta=(
                    f"{r.trust_meta} {_META_RECALL_MARK}".strip()
                    if r.trust_meta else _META_RECALL_MARK
                ),
            ))
        else:
            out.append(r)
    if not changed:
        return conv_results
    out.sort(key=lambda r: -r.rrf_score)
    return out


def _merge_conv_results(
    chunk_results: list[HybridResult],
    conv_results: list[HybridResult],
    limit: int,
    *,
    in_flight_head: list[HybridResult] = (),
    after_distilled: int = 0,
    head_limit: int | None = None,
) -> list[HybridResult]:
    """Splice a small conversation head into the stream below the notes.

    Mirrors ``_merge_memory_results``: conv turns are a distinct answer unit
    for recall-shaped queries, so a rank-bounded head is spliced rather than
    merged by score (conv cosine vs code RRF are not comparable).

    ``after_distilled`` is how many distilled memory rows already lead the
    stream — the head ``_merge_memory_results`` just placed. The conv head
    goes *below* them. Ordering inside the memory answer is decided by
    distillation, not by which splice ran last: at equal relevance a note that
    consolidated many turns outranks one raw turn, because the note states the
    fact and the turn merely contains it. Before this, the conv splice ran
    second at position 0 and therefore took the whole top-3 whenever the lane
    had any candidate at all — on the 2026-09-08 displacement set that cost
    0.33 of answer_in_top3, and pushed two answering notes out of the top-10
    entirely. Note that the rule is positional, not a score weight: the two
    lanes' scores are not comparable, so "equal relevance" cannot be tested
    numerically, and inventing a cross-lane weight to express it would be a
    guess wearing a number.

    ``in_flight_head`` are live, not-yet-indexed turns. They keep the lead:
    nothing has had a chance to distill the turn that is happening right now,
    so the rule above has nothing to say about them. Their local token score
    is not comparable to indexed RRF either, so they lead the conv head by
    recency rather than competing by score — but they cede at least one slot to
    indexed conv when both exist, so older relevant turns still show.
    """
    conv_head = [r for r in conv_results if r.node_type == _CONV_NODE_TYPE]
    if not conv_head and not in_flight_head:
        return chunk_results
    conv_head.sort(key=lambda r: -r.rrf_score)
    # ``head_limit`` comes from the SlotPlan. The fallback is the value this
    # function used to choose for itself, kept so direct callers (tests, the
    # in-flight path) behave as before.
    if head_limit is None:
        head_limit = min(3, max(1, limit))
    if head_limit <= 0:
        return chunk_results
    lead = list(in_flight_head)
    if lead and conv_head:
        lead = lead[:max(1, head_limit - 1)]
    lead_ids = {r.chunk_id for r in lead}
    live: list[HybridResult] = []
    indexed: list[HybridResult] = []
    seen: set[str] = set()
    for r in (*lead, *conv_head):
        if len(live) + len(indexed) >= head_limit:
            break
        if r.chunk_id in seen:
            continue
        seen.add(r.chunk_id)
        (live if r.chunk_id in lead_ids else indexed).append(r)
    body = [r for r in chunk_results if r.chunk_id not in seen]
    cut = max(0, min(after_distilled, len(body)))
    return [*live, *body[:cut], *indexed, *body[cut:]]


def _effective_gap_and_coherence(
    ranked: list[HybridResult],
) -> tuple[float | None, bool]:
    """Near-dup-aware confidence inputs from a score-sorted result list.

    Effective gap: distance from the top hit to the first result anchored in
    a *different file*. Sibling chunks of the same file near-tying with the
    top hit are corroboration, not ambiguity — the old raw top1-top2 gap read
    them as a tie and forced weak confidence on large corpora.

    Coherence: the top-3 share one parent directory (or one module). A
    near-tie inside one subsystem is several good answers to an exploratory
    question, not a confused ranking.
    """
    if not ranked:
        return None, False
    top = ranked[0]
    effective_gap: float | None = None
    for r in ranked[1:]:
        if r.file_path != top.file_path:
            effective_gap = round(top.rrf_score - r.rrf_score, 6)
            break
    if effective_gap is None and len(ranked) >= 2:
        # Every runner-up lives in the top hit's file — maximal separation.
        effective_gap = round(top.rrf_score, 6)

    head = ranked[:3]
    coherent = False
    if len(head) >= 2:
        parents = {str(PurePosixPath(r.file_path or "").parent) for r in head}
        modules = {r.module_id for r in head}
        coherent = len(parents) == 1 or (None not in modules and len(modules) == 1)
    return effective_gap, coherent


def _has_quality_anchor(
    query: str,
    results: list[HybridResult],
    top_score: float,
    thresholds: dict[str, float],
) -> bool:
    """Detect strong returned anchors that raw RRF gap alone underrates.

    Module and memory cards are injected after chunk fusion, so they often
    create small raw score gaps even when the returned answer unit is exactly
    the desired subsystem/context. Exact identifier prompts have the inverse
    issue: their top hit can be right despite a near-tie among sibling chunks.
    This keeps the public ranking unchanged and only avoids over-eager weak
    confidence metadata.
    """
    if not results:
        return False
    weak_score = thresholds.get("weak_score", 0.0)
    anchor_types = {"module_card", "memory_card", "domain_term", "episodic_example"}
    if top_score >= weak_score * 0.90:
        if any((r.node_type or "") in anchor_types for r in results[:3]):
            return True
    if top_score >= weak_score * 0.94 and has_identifier_shape_token(query):
        return True
    return False


class SearchOrchestrator:
    """Coordinates BM25 + Vector search with RRF fusion."""

    def __init__(self, config: Config, registry: ProjectRegistry, embedder: Embedder) -> None:
        self._config = config
        self._registry = registry
        self._embedder = embedder
        # ADV3 fix — lazy KO→EN translator for the cross-language memory
        # lane. Built on first use so search paths that never need it pay
        # nothing; injectable in tests via direct assignment.
        self._translator: QueryTranslator | None = None
        # Cross-language lane concurrency circuit (round-2 re-review):
        # timed-out workers can't be cancelled, only orphaned — the slot
        # semaphore bounds live workers; saturated → lane skipped.
        self._xlang_executor: ThreadPoolExecutor | None = None
        self._xlang_slots = threading.BoundedSemaphore(
            self._CROSS_LANGUAGE_MAX_WORKERS
        )

    def hybrid_search(
        self,
        query: str,
        project: str | None = None,
        limit: int = 10,
        file_pattern: str | None = None,
        node_types: list[str] | None = None,
        bm25_weight: float | None = None,
        cwd: str | None = None,
        exclude_pattern: str | None = None,
    ) -> HybridSearchResponse:
        """Execute hybrid BM25 + Vector search with RRF fusion."""
        start = time.monotonic()

        # Determine weights
        effective_weight, qtype = get_bm25_weight(query, bm25_weight)

        # Resolve projects
        if project:
            info = self._registry.get_by_name(project)
            if info is None:
                return self._make_response(
                    query=query,
                    results=[], query_type=qtype, effective_bm25_weight=effective_weight,
                    query_time_ms=0, total_chunks_searched=0,
                )
            project_infos = [info]
        else:
            project_infos = self._registry.list_all()

        # Auto-detect project from cwd — scope to that project only
        primary_project_id: str | None = None
        if cwd and not project:
            detected_id = self._detect_primary_project(cwd, project_infos)
            if detected_id:
                project_infos = [p for p in project_infos if p.id == detected_id]
                primary_project_id = detected_id

        if not project_infos:
            return self._make_response(
                query=query,
                results=[], query_type=qtype, effective_bm25_weight=effective_weight,
                query_time_ms=0, total_chunks_searched=0,
            )

        # Embed query once. The vector lane is an enhancement, not a
        # precondition: when the embedding provider is unreachable (revoked
        # key, quota, network) the BM25 lane can still answer. Raising here
        # turned a provider outage into a total search outage — every lane,
        # including plain symbol lookup, died on one dead HTTP call.
        try:
            query_vector = self._embedder.embed_query(query)
        except Exception:
            logger.warning(
                "query embedding failed — serving BM25-only degraded results",
                exc_info=True,
            )
            query_vector = None
        # Two different ways to lose the vector lane: the provider is
        # unreachable, or every index in scope was written by a different
        # model. Same degraded result, different fix — so they are
        # reported apart.
        vector_lane_down = query_vector is None
        stale_vectors = not vector_lane_down and self._all_vector_spaces_stale(
            project_infos
        )
        vector_lane_down = vector_lane_down or stale_vectors
        # Depth is a floor, not a multiple of the display size. See
        # SearchConfig.retrieval_depth_floor: tying it to ``limit`` alone made
        # "what can be found" a function of "how many rows are printed".
        retrieval_depth = max(limit * 3, self._config.search.retrieval_depth_floor)

        memory_intent = _has_memory_intent(query)
        # A meta-recall question IS a memory question by definition —
        # phrasings like "what did we talk about" must never run as a
        # topical search (F12's trigger case was exactly a memory-shaped
        # query classified topical, letting module cards flood the slots).
        meta_recall = _is_meta_recall_text(query)
        if meta_recall:
            memory_intent = True

        # Search each project
        if len(project_infos) == 1:
            bm25_ids, vector_ids, total, skipped, authority_scores, vector_scores = self._search_single(
                project_infos[0], query, query_vector, retrieval_depth,
                file_pattern, node_types, exclude_pattern,
            )
        else:
            bm25_ids, vector_ids, total, skipped, authority_scores, vector_scores = self._search_cross_project(
                project_infos, query, query_vector, retrieval_depth,
                file_pattern, node_types,
                primary_project_id=primary_project_id,
                exclude_pattern=exclude_pattern,
            )
        top_cosine = max(vector_scores.values(), default=None) if vector_scores else None

        # Keep conversation turns out of the main code lane. They live in the
        # same index (unified store) but answer a different question ("what did
        # we do/decide"), so a code query must not surface them. The conv lane
        # below retrieves them separately on memory-intent queries. Cheap prefix
        # filter — no DB scan. Skip when the caller explicitly asked for conv.
        if not (node_types and _CONV_NODE_TYPE in node_types):
            bm25_ids = [c for c in bm25_ids if not c.startswith(_CONV_ID_PREFIX)]
            vector_ids = [c for c in vector_ids if not c.startswith(_CONV_ID_PREFIX)]

        # RRF fusion — numeric confidence scores nudge chunks with strong
        # incoming call edges ahead (M1). Absent chunks stay neutral.
        # M1.2: EXACT_SYMBOL queries bypass authority — exact-match lookup
        # (e.g. FusedResult, compute_file_hash) is hurt by boost that promotes
        # well-connected call-sites ahead of the definition itself.
        effective_authority = (
            None if qtype == QueryType.EXACT_SYMBOL else (authority_scores or None)
        )
        fused = reciprocal_rank_fusion(
            bm25_ids, vector_ids,
            k=self._config.search.rrf_k,
            bm25_weight=effective_weight,
            chunk_authority_scores=effective_authority,
            authority_alpha=self._config.search.authority_alpha,
        )

        # When reranking is enabled, return more candidates for Claude Code to rerank
        reranking_cfg = self._config.search.reranking
        effective_limit = reranking_cfg.max_candidates if reranking_cfg.enabled else limit

        # Enrich chunk results with metadata
        chunk_results = self._enrich_results(fused[:effective_limit], project_infos, query)

        # Phase 5: query-time overlay for tracked dirty files. This only runs
        # for a cwd-scoped single project and never touches persistent indexes.
        #
        # ``HYBRID_SEARCH_IN_FLIGHT=0`` turns both overlays (dirty files and
        # live conversation turns) off. They read the working tree and the
        # running session's transcript rather than the index, so a result
        # served from them is not reproducible from the index alone: a
        # benchmark against a frozen snapshot still sees whatever another
        # session is typing right now, and on 2026-09-08 two such turns took
        # the lead slots of a measurement run. The switch exists so "measure
        # the index" and "answer the user" can be the same code path.
        cwd_scoped_project = (
            cwd
            and len(project_infos) == 1
            and _in_flight_enabled()
            and self._detect_primary_project(cwd, project_infos) == project_infos[0].id
        )
        if cwd_scoped_project:
            pinfo = project_infos[0]
            overlay = collect_in_flight_overlay(
                Path(pinfo.path),
                indexing_config=self._config.indexing,
            )
            dirty_results: list[HybridResult] = []
            if node_types is None or "in_flight_file" in set(node_types):
                dirty_results = score_in_flight_files(
                    overlay,
                    query=query,
                    project_name=pinfo.name,
                    project_id=pinfo.id,
                    file_pattern=file_pattern,
                    exclude_pattern=exclude_pattern,
                )
            if dirty_results or overlay.deleted_paths:
                chunk_results = merge_in_flight_results(
                    chunk_results,
                    dirty_results,
                    deleted_paths=overlay.deleted_paths,
                    limit=effective_limit,
                )

        # WS2 — graph-hop candidate expansion (LARGER pattern). Pull the
        # 1-hop call-graph neighbors of the best code hits into the pool
        # with a decayed score; fusion and the slot planner treat them as
        # ordinary candidates. Single-project topical queries only: recall
        # queries want history (not code neighbors) and explicit node_type
        # filters mean the caller knows what rows they want.
        if (
            node_types is None
            and not memory_intent
            and len(project_infos) == 1
            and os.environ.get("HYBRID_SEARCH_GRAPH_HOP") != "0"
        ):
            chunk_results = self._expand_graph_neighbors(
                chunk_results, project_infos[0], query, limit,
            )

        memory_results: list[HybridResult] = []
        cross_language_state: str | None = None
        if node_types is None:
            if memory_intent:
                memory_depth = max(retrieval_depth, 50)
                memory_node_types = ["domain_term", "memory_card", "episodic_example", "qa_log", "commit"]
            else:
                # Ambient memory lane. Plain topical questions ("몇시에 돌아?")
                # are answered by past Q&A too, but qa chunks lose the main
                # RRF to code on lexical volume alone and never surface
                # (bench v2 U1/U2). A shallow qa-only lane with a 1-slot
                # splice guarantees exposure without displacing code hits.
                # Cost: one extra node-typed BM25+vector pass per query.
                memory_depth = 30
                memory_node_types = ["qa_log", "memory_card"]
            if len(project_infos) == 1:
                mem_bm25_ids, mem_vector_ids, _, _, _, _ = self._search_single(
                    project_infos[0], query, query_vector, memory_depth,
                    file_pattern, memory_node_types, exclude_pattern,
                )
            else:
                mem_bm25_ids, mem_vector_ids, _, _, _, _ = self._search_cross_project(
                    project_infos, query, query_vector, memory_depth,
                    file_pattern, memory_node_types,
                    primary_project_id=primary_project_id,
                    exclude_pattern=exclude_pattern,
                )
            # No span lane here, and the reason is the third instance of one
            # pattern. A sentence-span index was built, measured, and removed
            # on 2026-09-09: ranking memory PARENTS by their best sentence beat
            # chunk-level BM25 by a wide margin in isolation (Set A top3
            # 0.10 -> 0.40) and then changed nothing end-to-end — replacing the
            # chunk list cost MRR 0.531 -> 0.488, and unioning with it bought
            # one question of top3 while losing MRR on both sets.
            #
            # Two mechanisms, both worth knowing before trying again:
            #
            # * Folding compresses rank information. A parent's folded score is
            #   its BEST span, and most parents own one decent span, so the
            #   folded ordering is flatter than the chunk ordering and
            #   contributes less to RRF.
            # * The memory head is not chosen by relevance. Below,
            #   ``_merge_memory_results`` orders candidates by node-type
            #   priority, then groups qa by topic and represents each group by
            #   its NEWEST member. A better retrieval ranking is read through
            #   those two filters and mostly disappears.
            #
            # So the blocker is head selection, not retrieval granularity, and
            # a retrieval-side change cannot reach it. Same lesson as the conv
            # lexical rerank and the six ranking rules before it.
            mem_fused = reciprocal_rank_fusion(
                mem_bm25_ids, mem_vector_ids,
                k=self._config.search.rrf_k,
                bm25_weight=effective_weight,
            )
            # The candidate pool is the fused top-N PLUS the lexical lane's
            # own best few. Selecting the tail slot's occupant out of the
            # fused order alone would defeat the slot: the records it exists
            # for are exactly the ones that order disqualifies. Measured
            # 2026-09-11 — Set A's C18 gold is lane-BM25 #1 and sits past
            # fused #100, so the slot kept picking BM25 #3.
            mem_pool = mem_fused[:max(100, limit)]
            pooled = {f.chunk_id for f in mem_pool}
            mem_pool = mem_pool + sorted(
                (f for f in mem_fused[max(100, limit):]
                 if f.bm25_rank is not None and f.chunk_id not in pooled),
                key=lambda f: f.bm25_rank,
            )[:_LEXICAL_TAIL_POOL]
            memory_results = self._enrich_results(mem_pool, project_infos, query)
            if not memory_intent:
                # Ambient gate: only splice a Q&A that at least one retriever
                # ranked well within its own lane. Keeps junk qa out of the
                # guaranteed slot on projects with noisy memory.
                memory_results = [
                    r for r in memory_results
                    if (r.bm25_rank is not None and r.bm25_rank <= 10)
                    or (r.vector_rank is not None and r.vector_rank <= 10)
                ]
            # ADV3 fix — cross-language memory lane. A Hangul-dominant
            # query can miss English qa memories entirely (no lexical
            # bridge, KO↔EN cosine under the retrieval bar), so retrieve
            # the memory lane once more with an English translation.
            # Additions flow through the same boost/gate/merge machinery
            # below — no new positional guarantee, and confidence still
            # classifies on the ORIGINAL query's anchoring rules, so the
            # strong demotion / corpus-absent caps are untouched.
            if is_korean_dominant(query) and not translation.provider_has_chat_lane(
                self._config.embedding.backend
            ):
                # Permanent condition, not a per-query skip: an
                # embedding-only provider (ollama) has no model to
                # translate with. Reported apart from "skipped" because for
                # days this was invisible — the lane looked merely unlucky
                # while every Korean query burned a worker thread, a 6s
                # deadline and a 400 against a saturated endpoint.
                cross_language_state = "unavailable"
            elif is_korean_dominant(query):
                en_results, cross_language_state = self._cross_language_with_deadline(
                    query, project_infos,
                    depth=memory_depth,
                    memory_node_types=memory_node_types,
                    file_pattern=file_pattern,
                    exclude_pattern=exclude_pattern,
                    primary_project_id=primary_project_id,
                    memory_intent=memory_intent,
                    limit=limit,
                )
                if en_results:
                    seen_ids = {r.chunk_id for r in memory_results}
                    memory_results = memory_results + [
                        r for r in en_results if r.chunk_id not in seen_ids
                    ]

        # Memory Layer — time-decay & intent boost for qa_log chunks.
        # A past Q&A should surface in future searches (that's the whole
        # compounding-quality point), but its weight must fade with age
        # (stale answers drift from current code) and amplify when the
        # user is explicitly recalling ("지난번에 뭐라고 했지"). The boost
        # runs on the already-enriched list so file_mtime is available
        # to compute age; the list is re-sorted by the adjusted score.
        chunk_results = _apply_memory_boost(chunk_results, memory_intent)
        chunk_results = _guard_code_lane(chunk_results, qtype, memory_intent)
        # Second-stage lexical rerank: RRF fuses ranks, so a chunk mediocre
        # in both retrievers can sit above one that covers exactly the terms
        # the user asked about. Re-score the head by query-term coverage.
        # Runs before the memory/conv splices so their positional
        # guarantees are not disturbed.
        if reranking_cfg.lexical:
            chunk_results = lexical_rerank(
                query, chunk_results,
                top_n=reranking_cfg.max_candidates,
                weight=reranking_cfg.lexical_weight,
            )
        # Conversation lane (A5). On recall-shaped queries, retrieve conv_turn
        # chunks separately and splice a small head into the stream. Kept a
        # distinct lane (not fused by raw score) because conv cosine and code
        # RRF live on different scales — splicing a rank-bounded head is the
        # typed late fusion the 2026-04-16 design called for, minus the
        # incomparable-score merge the retrieval eval warned against.
        #
        # Retrieval happens HERE, above the planner, so the plan can see this
        # lane's pool like every other. It used to run after planning and size
        # its own head — the one lane WS1 never learned about, quietly taking
        # three of ten slots that the plan had already promised elsewhere. The
        # splice itself still runs after the memory splice, further down.
        conv_results: list[HybridResult] = []
        in_flight_conv: list[HybridResult] = []
        if memory_intent and node_types is None:
            conv_depth = max(retrieval_depth, 50)
            conv_node_types = [_CONV_NODE_TYPE]
            if len(project_infos) == 1:
                conv_bm25_ids, conv_vector_ids, _, _, _, _ = self._search_single(
                    project_infos[0], query, query_vector, conv_depth,
                    file_pattern, conv_node_types, exclude_pattern,
                )
            else:
                conv_bm25_ids, conv_vector_ids, _, _, _, _ = self._search_cross_project(
                    project_infos, query, query_vector, conv_depth,
                    file_pattern, conv_node_types,
                    primary_project_id=primary_project_id,
                    exclude_pattern=exclude_pattern,
                )
            conv_fused = reciprocal_rank_fusion(
                conv_bm25_ids, conv_vector_ids,
                k=self._config.search.rrf_k,
                bm25_weight=effective_weight,
            )
            # The 50-row pool is a consensus cut, and it has the same blind
            # spot as the head: a turn one retriever ranks 7th and the other
            # does not return at all fuses below rows both merely tolerate.
            # Three rules were tried against that on 2026-09-08 — a conv-lane
            # BM25 weight sweep, a reserved head seat for the most one-sided
            # candidate, and admitting single-lane leaders past this cut — and
            # none moved the guard set off 0.30. The evidence says why: the
            # turns still missing are ranked mid-pack by BOTH retrievers
            # (17th and 17th), because the asked-about fact is one sentence in
            # a 1,500-character episode. That is granularity, not consensus,
            # and it needs an indexing change rather than another rule here.
            conv_results = self._enrich_results(
                conv_fused[:max(50, limit)], project_infos, query
            )
            conv_results = _filter_conv_noise(conv_results)
            conv_results = _demote_meta_recall_conv(conv_results)
            # No second-stage lexical rerank here, deliberately. The other
            # two lanes get one, and the conv lane looks like it should need
            # it most — a turn chunk is a whole episode, so its single vector
            # is dominated by the episode's subject while the asked-about
            # fact is one sentence inside it, and on the raw-only guard set
            # the answering turn ranked 1st in BM25 and ~200th in vectors.
            # It was tried on 2026-09-08 (whole pool, not just the head) and
            # measured as nothing: Set A identical, Set B MRR 0.037 → 0.033.
            # Widening the window also drops the guard that keeps a deep
            # low-signal chunk from riding coverage alone into the head. A
            # change that buys nothing does not get to cost that.
            # Phase 5 (conv): collect live-session turns the async per-turn
            # indexer hasn't caught yet. The Stop hook indexes detached, so the
            # freshest turns of an ongoing session — and the turn in progress —
            # lag the store; they lead the conv head so recall sees them now.
            if cwd_scoped_project:
                in_flight_conv = self._collect_conv_in_flight_results(
                    project_infos[0], query, limit
                )

        # WS1 — every lane's candidates are known here, and this is the
        # single point where slot allocation is decided. The splice and
        # layout stages below consume the plan's numbers; none of them
        # budgets on its own (three in-stage capping attempts failed —
        # 2026-08-29 handoff).
        if memory_intent:
            module_cards, module_members = [], []
            requested_card_slots = 0
        else:
            module_cards, module_members = self._module_results_for_query(
                qtype, query, project_infos, query_vector
            )
            requested_card_slots = _module_slots_for(qtype, query)
        # Per-file diversity: past the second row, another chunk of the
        # same file says nothing new and costs a slot a distinct document
        # needed (valuein S1: one file held 4 of the top-10). Applied
        # before planning so freed positions backfill with new files.
        chunk_results = cap_per_file(chunk_results)
        memory_candidates = (
            [r for r in memory_results if r.node_type in _MEMORY_NODE_TYPES]
            if memory_results
            else []
        )
        plan = plan_slots(
            limit,
            memory_intent=memory_intent,
            requested_card_slots=requested_card_slots,
            n_chunks=sum(
                1 for r in chunk_results if r.node_type not in _MEMORY_NODE_TYPES
            ),
            n_memory=len(memory_candidates),
            n_cards=len(module_cards),
            n_members=len(module_members),
            n_conv=len(conv_results) + len(in_flight_conv),
        )

        if memory_results and plan.memory_slots > 0:
            if reranking_cfg.lexical:
                memory_results = lexical_rerank(
                    query, memory_results,
                    top_n=reranking_cfg.max_candidates,
                    weight=reranking_cfg.lexical_weight,
                )
            memory_results = _apply_memory_boost(memory_results, memory_intent)
            if memory_intent:
                chunk_results = _merge_memory_results(
                    chunk_results, memory_results, limit,
                    head_limit=plan.memory_slots,
                )
            else:
                chunk_results = _merge_memory_results(
                    chunk_results, memory_results, limit,
                    head_limit=plan.memory_slots, insert_at=2,
                )

        if conv_results or in_flight_conv:
            # How many distilled rows the memory splice just put in front.
            # Counted from the stream rather than assumed from the plan: the
            # splice dedupes against chunk ids, so it can place fewer rows
            # than it was allotted, and the conv head must land right under
            # what is actually there. Bounded by the plan so a memory-heavy
            # chunk stream cannot push conv out of reach.
            leading_distilled = 0
            for r in chunk_results[: plan.memory_slots]:
                if r.node_type not in _MEMORY_NODE_TYPES:
                    break
                leading_distilled += 1
            chunk_results = _merge_conv_results(
                chunk_results, conv_results, limit,
                in_flight_head=in_flight_conv,
                after_distilled=leading_distilled,
                head_limit=plan.conv_slots,
            )

        # Stale-fact guard: whatever lane a qa arrived from, among the qa
        # slots of the final list the newest answer shows first.
        chunk_results = _order_qa_by_recency(chunk_results)

        # One slot for the lexical lane, below every head. See
        # `_splice_lexical_memory_tail` — the fused score cannot carry a
        # lexical-only memory hit, and every attempt to make it carry one
        # inside the head cost a better answer.
        if memory_intent and memory_candidates:
            chunk_results = _splice_lexical_memory_tail(
                chunk_results,
                memory_candidates,
                at=plan.memory_slots + plan.conv_slots,
                limit=limit,
            )

        # Phase 5: inject module cards when the query is likely structural.
        # Module cards give agents a subsystem-level answer unit so they don't
        # have to Read 5 files to piece together "how is X organized". Step K
        # additionally surfaces ``module_member`` entries. Cards/members were
        # retrieved above (before the memory merge) so the planner saw every
        # pool; here they are only laid out with the plan's allocations.
        results = _interleave_modules(
            chunk_results, module_cards, plan.card_slots, limit,
            members=module_members,
            member_slots=plan.member_slots,
        )

        # Graph card: on "who calls / where used" questions, attach the call
        # graph of the best code hit right below it. Derived from call_edges
        # already in the store — no extra indexing, no separate tool.
        if _has_graph_intent(query) and len(project_infos) == 1:
            graph_card = self._build_graph_card(project_infos[0], results)
            if graph_card is not None:
                results = [*results[:1], graph_card, *results[1:]][:max(limit, 2)]

        # F11 complete fix — recency fast path head. Deterministic
        # time-ordered content leads the response for meta-recall
        # queries; retrieval results backfill the remaining slots.
        recent_head: list[HybridResult] = []
        if meta_recall and node_types is None and len(project_infos) == 1:
            recent_head = self._recent_activity_results(project_infos[0], query)
            if recent_head:
                head_paths = {r.file_path for r in recent_head}
                head_ids = {r.chunk_id for r in recent_head}
                body = [
                    r for r in results
                    if r.chunk_id not in head_ids and r.file_path not in head_paths
                ]
                results = (recent_head + body)[:max(limit, len(recent_head))]

        elapsed_ms = (time.monotonic() - start) * 1000
        response = self._make_response(
            query=query,
            results=results,
            query_type=qtype,
            effective_bm25_weight=effective_weight,
            query_time_ms=round(elapsed_ms, 1),
            total_chunks_searched=total,
            skipped_projects=skipped,
            reranked=reranking_cfg.enabled,
            top_cosine=top_cosine,
            memory_intent=memory_intent,
            corpus_lacks=lambda terms: self._first_corpus_absent_term(project_infos, terms),
            vector_lane_down=vector_lane_down,
            vector_lane_stale=stale_vectors,
        )
        if recent_head and response.confidence == "weak":
            # The deterministic recency lane anchored the answer with
            # provably-fresh, content-bearing records (rrf 0.0 keeps them
            # out of the similarity-based confidence inputs). "weak +
            # fallback_hint" would send the agent AWAY from exactly the
            # content it asked for. Timestamps are facts, not similarity
            # guesses — floor to mixed, never to strong.
            response = _dc_replace(
                response, confidence="mixed", fallback_hint=None,
            )
        # R1 fix — runs AFTER confidence classification so a spliced
        # correction can never alter gap/coherence inputs (holdout rule:
        # the splice repairs exposure, not retrieval strength).
        if node_types is None:
            final = self._complete_supersession(
                response.results, project_infos, query, limit=limit,
            )
            if final is not response.results:
                response = _dc_replace(response, results=final)
                # Round-1 review: the splice changed the DISPLAYED top
                # hit after classification, so re-apply the trust cap on
                # what the agent will actually read. Demote-only — a
                # splice can never raise confidence, and gap/coherence
                # are never recomputed.
                response = _cap_confidence_for_displayed_top(response)
        if cross_language_state is not None:
            response = _dc_replace(response, cross_language_lane=cross_language_state)
        return response

    # F11 complete fix — recency fast path. Meta-recall questions carry
    # no topical tokens, so similarity retrieval structurally cannot
    # answer them: it matches past instances of the question itself
    # (fossilized answers) or older-but-wordier content. Time order CAN
    # answer them, deterministically. When the query is meta-recall, a
    # head of the newest CONTENT turns/answers (empty and meta-recall
    # records excluded) is assembled by timestamp and placed first.
    _RECENT_ACTIVITY_HEAD = 5
    _RECENT_ACTIVITY_SCAN = 40
    _RECENT_ACTIVITY_MARK = "recent-activity, time-ordered"

    def _recent_activity_results(
        self, pinfo: "ProjectInfo", query: str,
    ) -> list[HybridResult]:
        """Newest content records for one project, newest-first.

        Sources: indexed conversation turns (conversation_meta.ts DESC)
        and answer-bearing qa records (frontmatter timestamp, reader
        iterates newest-first). Fail-open: any error returns [] and the
        query degrades to plain retrieval."""
        items: list[tuple[str, HybridResult]] = []  # (ts, result)
        try:
            idx_paths = IndexPaths(
                get_project_dir(self._config.projects_dir, pinfo.id)
            )
            if idx_paths.store_db.exists():
                db = StoreDB(idx_paths.store_db)
                try:
                    for chunk, ts, source in db.get_recent_conv_turns(
                        pinfo.id, self._RECENT_ACTIVITY_SCAN,
                    ):
                        if _is_empty_turn(chunk.content):
                            continue
                        # Same envelope-stripping as _demote_meta_recall_conv:
                        # the "[codex turn]" tag's tokens count as topical
                        # anchors and would un-classify a pure recall turn.
                        turn_text = _CONV_TURN_TAG_RE.sub(
                            "", (chunk.content or "")[:300], count=1
                        )
                        if _is_meta_recall_text(turn_text):
                            continue
                        trust = (
                            f"[conversation - {source} - "
                            f"{self._RECENT_ACTIVITY_MARK}; virtual path, "
                            "not a file — turn content is in this result]"
                        )
                        items.append((ts or "", HybridResult(
                            chunk_id=chunk.id,
                            rrf_score=0.0,  # deterministic lane: excluded
                            bm25_rank=None,  # from ranked/confidence inputs
                            vector_rank=None,
                            file_path=(
                                db.get_file(chunk.file_id).relative_path
                                if db.get_file(chunk.file_id) else chunk.file_id
                            ),
                            project=pinfo.name,
                            name=chunk.name,
                            qualified_name=chunk.qualified_name,
                            node_type=chunk.node_type,
                            start_line=None,
                            end_line=None,
                            content=chunk.content,
                            snippet=(
                                trust + "\n"
                                + make_snippet(None, chunk.content, query,
                                               node_type=chunk.node_type)
                            ),
                            file_mtime=ts,
                            trust_meta=trust,
                        )))
                finally:
                    db.close()

            from hybrid_search.memory import reader

            scanned = 0
            for qa in reader.iter_qa_indexes(Path(pinfo.path)):
                scanned += 1
                if scanned > self._RECENT_ACTIVITY_SCAN:
                    break
                if _is_meta_recall_text(qa.query):
                    continue
                try:
                    content = qa.path.read_text(encoding="utf-8")
                except OSError:
                    continue
                # Question-only records carry no state. Decided on the body,
                # not the frontmatter field: Reflector notes and older
                # records own an answer without `answer_excerpt_chars`.
                if not owns_answer(content):
                    continue
                ts = qa.timestamp.isoformat() if qa.timestamp else ""
                rel = str(qa.path)
                try:
                    rel = str(qa.path.relative_to(Path(pinfo.path)))
                except ValueError:
                    pass
                trust = f"[qa - {self._RECENT_ACTIVITY_MARK}]"
                items.append((ts, HybridResult(
                    chunk_id=f"recent:qa:{qa.path.stem}",
                    rrf_score=0.0,
                    bm25_rank=None,
                    vector_rank=None,
                    file_path=rel,
                    project=pinfo.name,
                    name=qa.path.stem,
                    qualified_name=rel,
                    node_type="qa_log",
                    start_line=None,
                    end_line=None,
                    content=content,
                    snippet=(
                        trust + "\n"
                        + make_snippet(None, content, query, node_type="qa_log")
                    ),
                    file_mtime=ts,
                    trust_meta=trust,
                )))
        except Exception:  # pragma: no cover — fail open to retrieval
            logger.debug("recent-activity head failed", exc_info=True)
            return []

        items.sort(key=lambda t: t[0], reverse=True)
        head: list[HybridResult] = []
        seen_paths: set[str] = set()
        for _, r in items:
            key = r.file_path or r.chunk_id
            if key in seen_paths:
                continue
            seen_paths.add(key)
            head.append(r)
            if len(head) >= self._RECENT_ACTIVITY_HEAD:
                break
        return head

    def _translate_query(self, query: str) -> str | None:
        """KO→EN translation with disk cache; None on any failure."""
        if not translation.is_enabled():
            return None
        try:
            if self._translator is None:
                self._translator = QueryTranslator(
                    self._config.data_dir / "cache" / "query_translations.jsonl",
                    # Follow the embedding provider by default: one key,
                    # one account, one failure domain. Splitting them is
                    # possible but must be asked for explicitly.
                    provider=self._config.embedding.backend,
                )
            return self._translator.translate(query)
        except Exception:  # pragma: no cover — fail open to single lane
            logger.debug("query translation unavailable", exc_info=True)
            return None

    # End-to-end wall for the WHOLE cross-language lane: translation +
    # translated-query embedding + extra retrieval. The per-request
    # translation timeout (2.5s) alone did not bound search latency —
    # the embedding call after it could wait up to 120s (round-2 review;
    # the 5.8s cold measurement was this). Past this wall the lane is
    # dropped and reported "skipped".
    _CROSS_LANGUAGE_DEADLINE_S = 6.0
    # Circuit breaker (round-2 re-review): a timed-out worker keeps
    # running until its own I/O timeouts fire — it cannot be cancelled,
    # only ORPHANED. The shared executor + slot semaphore bound the
    # number of live workers: when every slot is held by an orphan, new
    # queries skip the lane immediately instead of stacking threads,
    # API calls, and cache writes behind the deadline.
    _CROSS_LANGUAGE_MAX_WORKERS = 2

    def _cross_language_with_deadline(
        self, *args, deadline_s: float | None = None, **kwargs
    ) -> tuple[list[HybridResult], str]:
        deadline = deadline_s or self._CROSS_LANGUAGE_DEADLINE_S
        if not self._xlang_slots.acquire(blocking=False):
            logger.debug(
                "cross-language lane saturated (orphaned workers) — skipped"
            )
            return [], "skipped"
        if self._xlang_executor is None:
            self._xlang_executor = ThreadPoolExecutor(
                max_workers=self._CROSS_LANGUAGE_MAX_WORKERS,
                thread_name_prefix="xlang-lane",
            )

        def _run() -> tuple[list[HybridResult], str]:
            try:
                return self._cross_language_memory_results(*args, **kwargs)
            finally:
                self._xlang_slots.release()

        future = self._xlang_executor.submit(_run)
        try:
            return future.result(timeout=deadline)
        except FutureTimeoutError:
            logger.debug(
                "cross-language lane exceeded %.1fs deadline — skipped",
                deadline,
            )
            return [], "skipped"
        except Exception:
            logger.debug("cross-language lane failed", exc_info=True)
            return [], "skipped"

    def _cross_language_memory_results(
        self,
        query: str,
        project_infos: list["ProjectInfo"],
        *,
        depth: int,
        memory_node_types: list[str],
        file_pattern: str | None,
        exclude_pattern: str | None,
        primary_project_id: str | None,
        memory_intent: bool,
        limit: int,
    ) -> tuple[list[HybridResult], str]:
        """Memory-lane retrieval with the English translation of ``query``.

        Returns ``(results, state)`` — state is the ADV3 observability
        contract: "used" when the translated lane actually ran, "skipped"
        on any fail-open path (no translation, embed failure, retrieval
        failure). Fail-open at every step: skipped == exactly the pre-fix
        single-lane behavior. The translated lane classifies its own BM25
        weight (the EN text CAN match lexically, unlike the Korean
        original) and applies the same ambient rank gate as the primary
        memory lane.
        """
        translated = self._translate_query(query)
        if not translated:
            return [], "skipped"
        try:
            en_vector = self._embedder.embed_query(translated)
        except Exception:
            logger.debug("cross-language embed failed", exc_info=True)
            return [], "skipped"
        en_weight, _ = get_bm25_weight(translated, None)
        try:
            if len(project_infos) == 1:
                bm25_ids, vector_ids, _, _, _, _ = self._search_single(
                    project_infos[0], translated, en_vector, depth,
                    file_pattern, memory_node_types, exclude_pattern,
                )
            else:
                bm25_ids, vector_ids, _, _, _, _ = self._search_cross_project(
                    project_infos, translated, en_vector, depth,
                    file_pattern, memory_node_types,
                    primary_project_id=primary_project_id,
                    exclude_pattern=exclude_pattern,
                )
        except Exception:
            logger.debug("cross-language retrieval failed", exc_info=True)
            return [], "skipped"
        fused = reciprocal_rank_fusion(
            bm25_ids, vector_ids,
            k=self._config.search.rrf_k,
            bm25_weight=en_weight,
        )
        results = self._enrich_results(fused[:max(100, limit)], project_infos, query)
        if not memory_intent:
            results = [
                r for r in results
                if (r.bm25_rank is not None and r.bm25_rank <= 10)
                or (r.vector_rank is not None and r.vector_rank <= 10)
            ]
        return results, "used"

    def _all_vector_spaces_stale(self, project_infos: list[ProjectInfo]) -> bool:
        """True when no index in scope matches the current embedding model.

        Partial mismatches are handled per project inside the search lanes
        — those simply drop their vector hits. This only decides whether
        the *response* should stop claiming a semantic lane at all.
        """
        checked = 0
        for pinfo in project_infos:
            try:
                idx_paths = IndexPaths(
                    get_project_dir(self._config.projects_dir, pinfo.id)
                )
                if not idx_paths.store_db.exists():
                    continue
                db = StoreDB(idx_paths.store_db)
                try:
                    if _vector_space_current(db, self._embedder):
                        return False
                finally:
                    db.close()
            except Exception:
                # Cannot read the marker — say nothing rather than
                # declaring every result degraded on a bookkeeping fault.
                return False
            checked += 1
        return checked > 0

    def _first_corpus_absent_term(
        self, project_infos: list["ProjectInfo"], terms: list[str]
    ) -> str | None:
        """First term whose probe string no source chunk contains, or None.

        Probe: full token for ASCII ("grap" would false-hit inside
        "graph"), 2-char prefix for Hangul (sheds josa/endings). A term
        counts absent only when every searched project lacks it. Presence
        checks are ~1 ms; only genuinely absent terms pay a content scan,
        and the first hit short-circuits — the caller needs one witness.
        """
        dbs: list[tuple[StoreDB, str]] = []
        try:
            for pinfo in project_infos:
                idx_paths = IndexPaths(get_project_dir(self._config.projects_dir, pinfo.id))
                if idx_paths.store_db.exists():
                    dbs.append((StoreDB(idx_paths.store_db), pinfo.id))
            if not dbs:
                # No searchable store — absence can't be witnessed.
                return None
            for term in terms:
                is_hangul = any("가" <= c <= "힣" for c in term)
                probe = term[:2] if is_hangul else term
                if not any(
                    db.source_contains_substring(pid, probe) for db, pid in dbs
                ):
                    return term
        except Exception:  # pragma: no cover — never fail a search on this probe
            return None
        finally:
            # Don't leave sqlite connection lifetime to the GC.
            for db, _ in dbs:
                try:
                    db.close()
                except Exception:  # pragma: no cover
                    pass
        return None

    def _complete_supersession(
        self,
        results: list[HybridResult],
        project_infos: list["ProjectInfo"],
        query: str,
        limit: int | None = None,
    ) -> list[HybridResult]:
        """R1 fix — splice the newest same-topic qa above stale qa hits.

        Reads the index-time ``qa_supersession`` mapping and materialises
        the superseding chunk when it isn't already in the results. A
        spliced-in chunk passes the same trust checks as a retrieved one
        (round-1 review): its ``qa_revalidation`` flag is looked up and
        stamped, so the display layer and the post-splice confidence cap
        see it exactly as retrieval would have. Any failure returns the
        results untouched — a search must never break on its own repair
        layer.
        """
        qa_ids = [r.chunk_id for r in results if r.node_type == "qa_log"]
        if not qa_ids:
            return results
        db_cache: dict[str, tuple[StoreDB, str]] = {}
        try:
            for pinfo in project_infos:
                idx_paths = IndexPaths(get_project_dir(self._config.projects_dir, pinfo.id))
                if idx_paths.store_db.exists():
                    db_cache[pinfo.id] = (StoreDB(idx_paths.store_db), pinfo.name)
            if not db_cache:
                return results
            superseding: dict[str, str] = {}
            for db, pname in db_cache.values():
                # The stored map is only data for the tokenization that
                # built it; installing or removing the [korean] extra
                # changes that without touching any qa file.
                if not db.qa_supersession_is_current():
                    logger.warning(
                        "qa supersession for %s was built by a different topic "
                        "backend — ignoring it; run `reindex` to rebuild", pname,
                    )
                    continue
                superseding.update(db.get_qa_superseding(qa_ids))
            if not superseding:
                return results

            def fetch(newer_id: str, stale: HybridResult) -> HybridResult | None:
                for db, pname in db_cache.values():
                    chunk = db.get_chunk(newer_id)
                    if chunk is None or chunk.node_type != "qa_log":
                        continue
                    file_rec = db.get_file(chunk.file_id)
                    file_path = file_rec.relative_path if file_rec else chunk.file_id
                    mtime = _frontmatter_value(chunk.content, "timestamp") or (
                        file_rec.file_mtime if file_rec else None
                    )
                    trust_meta = _trust_meta(
                        node_type=chunk.node_type,
                        trigger=_frontmatter_value(chunk.content, "trigger"),
                        confidence=None,
                        status=_frontmatter_value(chunk.content, "status"),
                        mtime=mtime,
                        content=chunk.content,
                    )
                    trust_meta = f"{trust_meta[:-1]} - {_SUPERSEDING_NOTE}]"
                    snippet = make_snippet(
                        chunk.docstring, chunk.content, query,
                        node_type=chunk.node_type,
                    )
                    if snippet:
                        snippet = f"{trust_meta}\n{snippet}"
                    # The stale hit's score: the pair occupies adjacent
                    # slots as one answer unit, and an artificial higher
                    # score would leak into nothing (confidence already
                    # classified) but would misreport retrieval strength.
                    built = HybridResult(
                        chunk_id=newer_id,
                        rrf_score=stale.rrf_score,
                        bm25_rank=None,
                        vector_rank=None,
                        file_path=file_path,
                        project=pname,
                        name=chunk.name,
                        qualified_name=chunk.qualified_name,
                        node_type=chunk.node_type,
                        start_line=chunk.start_line,
                        end_line=chunk.end_line,
                        content=chunk.content,
                        snippet=snippet,
                        file_mtime=mtime,
                        trust_meta=trust_meta,
                    )
                    # Round-1 review: a spliced-in memory must pass the
                    # same revalidation lookup a retrieved one gets in
                    # _enrich_results — otherwise a stale-anchored
                    # correction arrives unflagged.
                    reval = db.get_qa_revalidations([newer_id])
                    return _apply_revalidation_flag(built, reval.get(newer_id))
                return None

            return _splice_superseding(
                results, superseding, fetch, limit=limit, query=query
            )
        except Exception:  # pragma: no cover — never fail a search on this
            logger.debug("supersession splice skipped", exc_info=True)
            return results
        finally:
            for db, _ in db_cache.values():
                try:
                    db.close()
                except Exception:  # pragma: no cover
                    pass

    def _make_response(
        self,
        *,
        query: str,
        results: list[HybridResult],
        query_type: str,
        effective_bm25_weight: float,
        query_time_ms: float,
        total_chunks_searched: int,
        skipped_projects: list[str] | None = None,
        reranked: bool = False,
        top_cosine: float | None = None,
        memory_intent: bool = False,
        corpus_lacks: "Callable[[list[str]], str | None] | None" = None,
        vector_lane_down: bool = False,
        vector_lane_stale: bool = False,
    ) -> HybridSearchResponse:
        ranked = sorted(
            (r for r in results if r.rrf_score > 0),
            key=lambda r: -r.rrf_score,
        )
        top_score = ranked[0].rrf_score if ranked else 0.0
        # Public field keeps its raw top1-top2 meaning; classification uses
        # the effective (different-file) gap below.
        score_gap = (
            round(ranked[0].rrf_score - ranked[1].rrf_score, 6)
            if len(ranked) >= 2
            else None
        )
        effective_gap, coherent = _effective_gap_and_coherence(ranked)
        thresholds = self._config.router.confidence.as_dict()
        confidence = classify_confidence(
            top_score, effective_gap, thresholds, coherent=coherent
        )
        unanchored = _unanchored_terms(query, ranked[:10])
        cross_language = bool(unanchored) and _cross_language_mismatch(
            unanchored, ranked[:10]
        )
        if confidence == "strong" and unanchored:
            # "strong" claims the top hit answers the query. When the query's
            # content words never even appear (by prefix) in the top texts,
            # the match is generic-token adjacency — never sell it as strong.
            # Demote-only: mixed/weak results are not upgraded or touched.
            # Applies EVEN on cross-language hits: a KO→EN vector match may
            # be right, but without literal grounding it earns mixed, not
            # strong — promoting those needs a calibrated bilingual cosine
            # bar, not an exemption.
            confidence = "mixed"
        if (
            confidence == "strong"
            and ranked
            and ranked[0].node_type == "qa_log"
            and _memory_verification(ranked[0])
            not in {"verified", "accepted"}
        ):
            # P1-1 quarantine: a memory can be the top hit, but only
            # VERIFIED (executed evidence) or ACCEPTED (user-approved)
            # memories may anchor a STRONG claim. inferred and
            # needs_revalidation are model output / stale anchors;
            # legacy untyped records (None) get no free pass either —
            # otherwise every pre-schema auto-captured turn would keep a
            # privilege new records must earn (2026-07-15 review
            # condition). Demote-only: ranking and retrieval of legacy
            # records are untouched.
            confidence = "mixed"
        if confidence == "weak" and _has_quality_anchor(query, results, top_score, thresholds):
            confidence = "mixed"
        # Cosine anchor: RRF-based weak with a semantic match above the
        # calibrated bar is a low-rank-consensus hit, not a miss. Disabled
        # (0.0) until `recalibrate` derives the bar from real queries —
        # a hardcoded cosine would be exactly the false precision the
        # confidence contract is criticised for.
        cosine_anchor = thresholds.get("cosine_anchor", 0.0)
        if (
            confidence == "weak"
            and ranked
            and cosine_anchor > 0
            and top_cosine is not None
            and top_cosine >= cosine_anchor
        ):
            confidence = "mixed"
        # Corpus-absent cap — runs LAST so no anchor can re-upgrade it. A
        # query term unanchored in the top hits AND absent from every source
        # (code/doc) chunk means the project has never seen the concept; the
        # hits are neighbours, not answers → weak, with a fallback hint.
        # Distinct from the unanchored rule above: "시스템/구성" are often
        # missing from a top-10 yet common in the corpus (legit mixed),
        # while "쿠폰" is missing from the corpus itself (bench v2 A7).
        # Skipped on memory-intent queries: history questions are answered
        # from Q&A/commits/conversations — content the source-only probe
        # deliberately can't see, so "absent from code" proves nothing.
        # Skipped on cross-language queries (Korean terms, Hangul-free
        # sources): a correct KO→EN vector match leaves no literal trace,
        # so absence must not force weak — but only THIS cap is skipped;
        # the strong demotion above still applies.
        if (
            confidence != "weak"
            and unanchored
            and corpus_lacks is not None
            and not memory_intent
            and not cross_language
        ):
            if corpus_lacks(unanchored) is not None:
                confidence = "weak"
        if vector_lane_down:
            # Confidence thresholds are calibrated on two-lane RRF fusion.
            # With the vector lane gone the score distribution is a different
            # animal, so no classification derived from it can be trusted —
            # report weak and let the caller's fallback contract take over.
            confidence = "weak"
        hint = (
            fallback_hint(query, top_hit=ranked[0].file_path if ranked else None)
            if confidence == "weak"
            else None
        )
        if vector_lane_down:
            reason = _VECTOR_LANE_STALE_HINT if vector_lane_stale else _VECTOR_LANE_DOWN_HINT
            hint = reason + (f" {hint}" if hint else "")
        generated_ratio = _generated_ratio(results)
        # Recall/history questions legitimately answer from memory content —
        # a high ratio there is the feature working, not pollution.
        if generated_ratio >= 0.5 and len(results) >= 4 and not memory_intent:
            logger.warning(
                "generated_ratio=%.2f — self-generated content dominates results "
                "for %r; index may need a rebuild (rebuild-index skill)",
                generated_ratio, query,
            )
        return HybridSearchResponse(
            degraded=vector_lane_down,
            results=results,
            query_type=query_type,
            effective_bm25_weight=effective_bm25_weight,
            query_time_ms=query_time_ms,
            total_chunks_searched=total_chunks_searched,
            top_score=top_score,
            score_gap=score_gap,
            confidence=confidence,
            fallback_hint=hint,
            skipped_projects=skipped_projects or [],
            reranked=reranked,
            generated_ratio=generated_ratio,
            top_cosine=top_cosine,
            effective_gap=effective_gap,
        )

    def _expand_graph_neighbors(
        self,
        chunk_results: list[HybridResult],
        pinfo: "ProjectInfo",
        query: str,
        limit: int,
    ) -> list[HybridResult]:
        """WS2 — splice 1-hop call-graph neighbors of the top code hits.

        Failures degrade to the unexpanded list: expansion is an
        enhancement, never a precondition. Neighbor rows carry a
        derived (decayed) score, a visible graph-hop note, and no lane
        ranks — the slot planner's floor math already ignores rank-less
        provenance, and downstream boosts treat them as normal rows.
        """
        if not chunk_results:
            return chunk_results
        project_dir = get_project_dir(self._config.projects_dir, pinfo.id)
        idx_paths = IndexPaths(project_dir)
        # isinstance guard, not just .exists(): tests drive this method
        # through MagicMock configs whose every attribute is truthy —
        # sqlite then happily creates a 200KB db named after the mock's
        # repr in the CWD (77 junk files before this line existed).
        store_db = idx_paths.store_db
        if not isinstance(store_db, Path) or not store_db.is_file():
            return chunk_results
        try:
            db = StoreDB(idx_paths.store_db)
        except Exception:
            return chunk_results
        try:
            pairs = collect_neighbor_ids(
                db, pinfo.id, chunk_results,
                exclude_ids={r.chunk_id for r in chunk_results},
                total_cap=limit,
            )
        finally:
            try:
                db.close()
            except Exception:  # pragma: no cover
                pass
        if not pairs:
            return chunk_results

        neighbor_fused = [
            FusedResult(chunk_id=cid, rrf_score=score, bm25_rank=None, vector_rank=None)
            for cid, score in pairs
        ]
        try:
            neighbor_rows = self._enrich_results(neighbor_fused, [pinfo], query)
        except Exception:
            return chunk_results
        tagged: list[HybridResult] = []
        for r in neighbor_rows:
            note = (
                f"{r.trust_meta[:-1]} - {GRAPH_HOP_NOTE}]"
                if r.trust_meta and r.trust_meta.endswith("]")
                else f"[{GRAPH_HOP_NOTE}]"
            )
            snippet = r.snippet
            if snippet and r.trust_meta and snippet.startswith(r.trust_meta):
                snippet = note + snippet[len(r.trust_meta):]
            tagged.append(_dc_replace(r, trust_meta=note, snippet=snippet))
        return merge_by_score(chunk_results, tagged)

    def _build_graph_card(
        self,
        pinfo: "ProjectInfo",
        results: list[HybridResult],
    ) -> HybridResult | None:
        """Call-graph summary for the best code hit. None when inapplicable."""
        target = next(
            (r for r in results if (r.node_type or "") in _GRAPH_CODE_NODE_TYPES),
            None,
        )
        if target is None:
            return None

        project_dir = get_project_dir(self._config.projects_dir, pinfo.id)
        idx_paths = IndexPaths(project_dir)
        if not idx_paths.store_db.exists():
            return None

        db = StoreDB(idx_paths.store_db)
        try:
            callers = db.get_callers(target.chunk_id, pinfo.id, min_confidence="inferred")
            callees = db.get_callees(target.chunk_id, pinfo.id, min_confidence="inferred")
        except Exception:
            return None
        finally:
            db.close()

        if not callers and not callees:
            return None

        def _fmt(rows: list[dict], name_key: str) -> str:
            seen: list[str] = []
            for row in rows:
                label = row.get("qualified_name") or row.get(name_key) or "?"
                path = row.get("relative_path")
                line = row.get("start_line")
                if path:
                    label = f"{label} ({path}{':' + str(line) if line else ''})"
                if label not in seen:
                    seen.append(label)
            shown = seen[:_GRAPH_EDGE_DISPLAY_CAP]
            more = len(seen) - len(shown)
            return "\n".join(f"  - {s}" for s in shown) + (
                f"\n  … +{more} more" if more > 0 else ""
            )

        lines = [f"call graph — {target.qualified_name or target.name}"]
        if callers:
            lines.append(f"← called by ({len(callers)}):\n{_fmt(callers, 'name')}")
        if callees:
            lines.append(f"→ calls ({len(callees)}):\n{_fmt(callees, 'callee_name')}")
        content = "\n".join(lines)

        return HybridResult(
            chunk_id=f"graph:{target.chunk_id}",
            rrf_score=0.0,
            bm25_rank=None,
            vector_rank=None,
            file_path=target.file_path,
            project=target.project,
            name=f"call graph: {target.name}",
            qualified_name=f"graph:{target.qualified_name or target.name}",
            node_type="graph_card",
            start_line=target.start_line,
            end_line=target.end_line,
            content=content,
            snippet="[graph - call edges from index]\n" + content,
            trust_meta="[graph - call edges from index]",
        )

    def _module_results_for_query(
        self,
        qtype: str,
        query: str,
        project_infos: list[ProjectInfo],
        query_vector=None,
    ) -> tuple[list[HybridResult], list[HybridResult]]:
        """Score modules; return ``(module_cards, module_members)``.

        ``query_vector`` is the already-embedded query from the chunk search
        path — passing it through lets Step C's semantic fusion fire without
        spending another API call.

        Step K: in addition to one card per surfaced module, emit up to
        ``_MEMBER_EMIT_PER_MODULE`` sibling files from the top
        ``_MEMBER_SOURCE_MODULES`` candidates as ``module_member`` entries.
        A structure query whose gold covers three files in one subsystem
        (S5 admissions — components dir + SQL migration + plan doc) can
        now collect all three from one module retrieval, instead of one
        rep path per module. The member-sourcing window is wider than the
        card slot count so a near-miss module (admissions #2 at search
        rank 4 on valuein_homepage, the one that actually holds the SQL)
        still contributes even when its card doesn't make the top-3 slot.
        """
        if _module_slots_for(qtype, query) == 0:
            return [], []

        per_project_limit = _MEMBER_SOURCE_MODULES
        hits: list[tuple[ProjectInfo, ModuleRecord, float]] = []
        for pinfo in project_infos:
            project_dir = get_project_dir(self._config.projects_dir, pinfo.id)
            idx_paths = IndexPaths(project_dir)
            if not idx_paths.store_db.exists():
                continue
            db = StoreDB(idx_paths.store_db)
            try:
                scored = search_modules(
                    db, pinfo.id, query,
                    limit=per_project_limit,
                    query_vector=query_vector,
                )
                for m, s in scored:
                    hits.append((pinfo, m, s))
            finally:
                db.close()

        hits.sort(key=lambda x: -x[2])
        # Step J: derive query tokens per-project so each module's rep
        # path is picked to align with the query — SQL migration wins
        # over API route when the query says "monthly stats", not vice
        # versa. The specificity gate (Step H) runs over each project's
        # own catalog so generic-noun aliases don't pull member files
        # with tangential matches (learned from F1: query 학생이 was
        # dragging student-analysis.md to rep when the real module is
        # homework-analysis).
        from hybrid_search.search.modules_search import compute_alias_specificity
        query_tokens_by_project: dict[str, set[str]] = {}
        for pinfo in project_infos:
            project_dir = get_project_dir(self._config.projects_dir, pinfo.id)
            idx_paths = IndexPaths(project_dir)
            if not idx_paths.store_db.exists():
                continue
            db = StoreDB(idx_paths.store_db)
            try:
                spec = compute_alias_specificity(db.get_modules(pinfo.id))
            finally:
                db.close()
            query_tokens_by_project[pinfo.id] = _derive_query_tokens(
                query, alias_specificity=spec,
            )
        # Two-pass emit: first fill ``card_slot_budget`` cards with
        # modules that offer *distinct* rep paths (otherwise the second
        # card duplicates the first and L5's "half chunks, half modules"
        # guarantee burns a slot on a dup file). Modules whose rep
        # collides with an earlier card — or that run past the budget —
        # fall through to the member stream instead. This is how S4
        # keeps its ``components/remote-room/*`` evidence: the
        # ``remote-room`` module's query-aware rep collapses to the
        # same ``docs/features/learning-remote-room.md`` already used
        # by ``remote-rooms``; dedup pushes it to member emission,
        # where its top code member surfaces the components dir.
        card_slot_budget = _module_slots_for(qtype, query)

        cards: list[HybridResult] = []
        members: list[HybridResult] = []
        used_rep_paths: set[str] = set()
        # Hold non-card modules for a second pass that emits members.
        member_sources: list[tuple[ProjectInfo, ModuleRecord, str]] = []

        for idx, (pinfo, m, _score) in enumerate(hits):
            project_dir = get_project_dir(self._config.projects_dir, pinfo.id)
            idx_paths = IndexPaths(project_dir)
            db = StoreDB(idx_paths.store_db)
            try:
                qtoks = query_tokens_by_project.get(pinfo.id, set())
                rep_path = _module_representative_path(db, m, qtoks)
                slot_available = len(cards) < card_slot_budget
                if slot_available and rep_path not in used_rep_paths:
                    used_rep_paths.add(rep_path)
                    cards.append(HybridResult(
                        chunk_id=f"module:{m.id}",
                        rrf_score=0.0,
                        bm25_rank=None,
                        vector_rank=None,
                        file_path=rep_path,
                        project=pinfo.name,
                        name=m.name,
                        qualified_name=f"module:{m.name}",
                        node_type="module",
                        start_line=None,
                        end_line=None,
                        content=_module_content_for_result(m),
                        snippet=_module_snippet_for_result(m),
                        module_id=m.id,
                    ))
                else:
                    member_sources.append((pinfo, m, rep_path))
            finally:
                db.close()

        # Non-card name-dedup: many projects carry several modules with
        # the same name but different file sets (valuein_homepage has
        # two ``tuition-sessions`` modules — a 4-file one keyed on the
        # dashboard page, and a 13-file one keyed on the
        # ``components/tuition-sessions/*`` directory). Keep the
        # file-count-richest variant per name so member emission picks
        # the structurally canonical files rather than dashboard
        # page.tsx files that agents rarely want as subsystem
        # evidence. Score ordering is preserved across names; dedup
        # only fires within a name.
        dedup_by_name: dict[str, tuple[ProjectInfo, ModuleRecord, str, int]] = {}
        for pinfo, m, rep in member_sources:
            name_key = (m.name or "").lower()
            # Need file count to compare variants; query it once per
            # candidate and close the db immediately.
            project_dir = get_project_dir(self._config.projects_dir, pinfo.id)
            idx_paths = IndexPaths(project_dir)
            db = StoreDB(idx_paths.store_db)
            try:
                count = len(db.get_files_by_module(m.id))
            finally:
                db.close()
            prev = dedup_by_name.get(name_key)
            if prev is None or count > prev[3]:
                dedup_by_name[name_key] = (pinfo, m, rep, count)
        # Preserve original score order: walk ``member_sources`` and
        # emit each retained candidate once.
        deduped_sources = []
        kept_ids: set[str] = set()
        for pinfo, m, rep in member_sources:
            name_key = (m.name or "").lower()
            kept = dedup_by_name.get(name_key)
            if kept is None:
                continue
            if kept[1].id != m.id:
                continue
            if m.id in kept_ids:
                continue
            kept_ids.add(m.id)
            deduped_sources.append((pinfo, m, rep))

        # Second pass: emit members only for non-card source modules.
        # Card modules skip member emission because their sibling files
        # typically share a directory with the rep and don't add recall
        # for ``expected_files`` style dir-prefix gold entries.
        for pinfo, m, _skip_rep in deduped_sources:
            project_dir = get_project_dir(self._config.projects_dir, pinfo.id)
            idx_paths = IndexPaths(project_dir)
            db = StoreDB(idx_paths.store_db)
            try:
                qtoks = query_tokens_by_project.get(pinfo.id, set())
                member_paths = _module_member_paths(
                    db, m, qtoks,
                    max_members=_MEMBER_EMIT_NONCARD,
                )
                for member_path in member_paths:
                    members.append(HybridResult(
                        chunk_id=f"member:{m.id}:{member_path}",
                        rrf_score=0.0,
                        bm25_rank=None,
                        vector_rank=None,
                        file_path=member_path,
                        project=pinfo.name,
                        name=m.name,
                        qualified_name=f"module:{m.name}",
                        node_type="module_member",
                        start_line=None,
                        end_line=None,
                        content=_module_content_for_result(m),
                        snippet=_module_snippet_for_result(m),
                        module_id=m.id,
                    ))
            finally:
                db.close()

        return cards, members

    def _search_single(
        self,
        pinfo: ProjectInfo,
        query: str,
        query_vector,
        depth: int,
        file_pattern: str | None,
        node_types: list[str] | None,
        exclude_pattern: str | None = None,
    ) -> tuple[list[str], list[str], int, list[str], dict[str, float], dict[str, float]]:
        """Search a single project.

        Returns (bm25_ids, vector_ids, total, skipped, authority,
        vector_scores). ``vector_scores`` maps chunk_id → cosine similarity;
        unlike RRF scores, cosine has absolute meaning, so the caller can use
        the lane's top similarity as a calibrated confidence anchor.
        """
        project_dir = get_project_dir(self._config.projects_dir, pinfo.id)
        idx_paths = IndexPaths(project_dir)

        if not idx_paths.store_db.exists():
            return [], [], 0, [], {}, {}

        db = StoreDB(idx_paths.store_db)
        bm25_eng = BM25Engine(idx_paths.tantivy_dir, read_only=True)
        vec_eng = VectorEngine(idx_paths.vectors_dir, self._embedder.embedding_dim)

        try:
            chunk_filter = _build_filter(
                db, pinfo.id, file_pattern, node_types, exclude_pattern,
            )

            # BM25 applies metadata filters after the Tantivy query. When the
            # filtered corpus is tiny (for example memory_card), a normal
            # top-K can contain zero eligible chunks even though matches exist.
            bm25_limit = max(depth, 1000) if chunk_filter else depth
            bm25_results = bm25_eng.search(query, limit=bm25_limit)
            bm25_ids = [r.chunk_id for r in bm25_results]
            if chunk_filter:
                # Over-fetch, then filter, then TRIM BACK TO `depth`. The
                # over-fetch exists so the filter has enough to work with;
                # keeping everything it found made the two lanes different
                # sizes, and RRF reads that difference as evidence.
                #
                # Measured 2026-09-11 on the memory lane: BM25 handed the
                # fusion 429 candidates and the vector index exactly 50, so
                # "absent from the other lane" cost a document far more on
                # one side than the other. Being absent from a 50-long list
                # is common; being absent from a 429-long one is a verdict.
                # At the Korean weight (0.15) that asymmetry hid inside the
                # blend; raising the weight to 0.5 exposed it as the lexical
                # lane flooding the head (Set A found 0.75 -> 0.80 while
                # top3 fell 0.70 -> 0.60). Same-size lanes make the two
                # absences mean the same thing.
                bm25_ids = [cid for cid in bm25_ids if cid in chunk_filter][:depth]

            # Vector search — skipped when the query could not be embedded,
            # or when this index was written by a different embedding model
            # (its vectors share no axes with the query's).
            if query_vector is None or not _vector_space_current(db, self._embedder):
                vector_ids: list[str] = []
                vector_scores: dict[str, float] = {}
            else:
                vec_results = vec_eng.search(
                    query_vector, limit=depth, chunk_ids_filter=chunk_filter,
                )
                vector_ids = [r.chunk_id for r in vec_results]
                vector_scores = {r.chunk_id: r.score for r in vec_results}

            total = vec_eng.count
            authority = db.get_chunk_authority_scores(pinfo.id)
        finally:
            db.close()

        return bm25_ids, vector_ids, total, [], authority, vector_scores

    @staticmethod
    def _detect_primary_project(
        cwd: str, project_infos: list[ProjectInfo]
    ) -> str | None:
        """Find the registered project whose path contains the cwd (or vice versa).

        The cwd is canonicalised first, which for a linked worktree means the
        MAIN checkout. Without that step a worktree matched its own
        registered project — one holding the handful of files that worktree
        changed and NO memory at all, while the repo's 2,023 qa records sat
        in the main checkout's index. The write path resolved worktrees from
        the start; this read path did not, so a session inside a worktree
        wrote its memory to one place and searched another
        (2026-09-12 field check).
        """
        cwd_path = _canonical_root(cwd) or Path(cwd).resolve()
        for pinfo in project_infos:
            project_path = Path(pinfo.path).resolve()
            try:
                cwd_path.relative_to(project_path)
                return pinfo.id
            except ValueError:
                pass
            try:
                project_path.relative_to(cwd_path)
                return pinfo.id
            except ValueError:
                pass
        return None

    def _search_cross_project(
        self,
        project_infos: list[ProjectInfo],
        query: str,
        query_vector,
        depth: int,
        file_pattern: str | None,
        node_types: list[str] | None,
        primary_project_id: str | None = None,
        exclude_pattern: str | None = None,
    ) -> tuple[list[str], list[str], int, list[str], dict[str, float], dict[str, float]]:
        """Cross-project search: interleave BM25 ranks, merge vector by cosine (§13).

        When primary_project_id is set (from cwd detection), primary project
        gets priority in BM25 interleave and a cosine boost in vector results.
        """
        per_project_bm25: list[list[str]] = []
        primary_bm25: list[str] | None = None
        all_vector: list[tuple[str, float]] = []  # (chunk_id, similarity)
        merged_authority: dict[str, float] = {}
        total = 0
        skipped: list[str] = []

        def search_one(pinfo: ProjectInfo):
            project_dir = get_project_dir(self._config.projects_dir, pinfo.id)
            idx_paths = IndexPaths(project_dir)
            if not idx_paths.store_db.exists():
                return None, None, 0, {}

            db = StoreDB(idx_paths.store_db)
            bm25_eng = BM25Engine(idx_paths.tantivy_dir, read_only=True)
            vec_eng = VectorEngine(idx_paths.vectors_dir, self._embedder.embedding_dim)

            try:
                chunk_filter = _build_filter(
                    db, pinfo.id, file_pattern, node_types, exclude_pattern,
                )
                bm25_limit = max(depth, 1000) if chunk_filter else depth
                bm25_res = bm25_eng.search(query, limit=bm25_limit)
                bm25_ids = [r.chunk_id for r in bm25_res]
                if chunk_filter:
                    bm25_ids = [cid for cid in bm25_ids if cid in chunk_filter]

                if query_vector is None or not _vector_space_current(db, self._embedder):
                    vec_pairs: list[tuple[str, float]] = []
                else:
                    vec_res = vec_eng.search(
                        query_vector, limit=depth, chunk_ids_filter=chunk_filter,
                    )
                    vec_pairs = [(r.chunk_id, r.score) for r in vec_res]
                count = vec_eng.count
                authority = db.get_chunk_authority_scores(pinfo.id)
            finally:
                db.close()

            return bm25_ids, vec_pairs, count, authority

        # Execute with timeout
        primary_chunk_ids: set[str] = set()
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = {executor.submit(search_one, p): p for p in project_infos}
            for future in futures:
                pinfo = futures[future]
                try:
                    bm25_ids, vec_pairs, count, authority = future.result(timeout=PROJECT_TIMEOUT_S)
                    if bm25_ids is not None:
                        if primary_project_id and pinfo.id == primary_project_id:
                            primary_bm25 = bm25_ids
                            primary_chunk_ids.update(bm25_ids)
                            primary_chunk_ids.update(cid for cid, _ in vec_pairs)
                        else:
                            per_project_bm25.append(bm25_ids)
                        all_vector.extend(vec_pairs)
                        total += count
                        # chunk IDs are UUIDs (globally unique across projects)
                        merged_authority.update(authority)
                except (FutureTimeoutError, Exception) as e:
                    logger.warning("Project %s timed out or failed: %s", pinfo.name, e)
                    skipped.append(pinfo.name)

        # BM25: primary-first interleave
        if primary_bm25 is not None:
            # Put primary project first, then round-robin the rest
            secondary_bm25 = _interleave_round_robin(per_project_bm25)
            merged_bm25 = _weighted_interleave(primary_bm25, secondary_bm25, primary_ratio=2)
            logger.info("CWD boost: primary project gets 2:1 BM25 interleave priority")
        else:
            merged_bm25 = _interleave_round_robin(per_project_bm25)

        # Raw (unboosted) cosines — the confidence anchor needs absolute
        # similarity, not the ranking-only CWD nudge applied below.
        vector_scores = {cid: sim for cid, sim in all_vector}

        # Vector: sort by cosine similarity, with boost for primary project
        if primary_project_id and primary_chunk_ids:
            # Boost primary project results by 5% cosine similarity
            CWD_BOOST = 0.05
            all_vector = [
                (cid, sim + CWD_BOOST) if cid in primary_chunk_ids else (cid, sim)
                for cid, sim in all_vector
            ]
        all_vector.sort(key=lambda x: x[1], reverse=True)
        merged_vector = [cid for cid, _ in all_vector]

        return merged_bm25, merged_vector, total, skipped, merged_authority, vector_scores

    def _enrich_results(
        self,
        fused: list[FusedResult],
        project_infos: list[ProjectInfo],
        query: str,
    ) -> list[HybridResult]:
        """Look up chunk metadata for fused results."""
        results: list[HybridResult] = []
        # Cache DB connections by project_id
        db_cache: dict[str, tuple[StoreDB, str]] = {}

        for pinfo in project_infos:
            project_dir = get_project_dir(self._config.projects_dir, pinfo.id)
            idx_paths = IndexPaths(project_dir)
            if idx_paths.store_db.exists():
                db_cache[pinfo.id] = (StoreDB(idx_paths.store_db), pinfo.name)

        try:
            for fr in fused:
                for pid, (db, pname) in db_cache.items():
                    chunk = db.get_chunk(fr.chunk_id)
                    if chunk is None:
                        continue

                    file_rec = db.get_file(chunk.file_id)
                    file_path = file_rec.relative_path if file_rec else chunk.file_id

                    # Memory Layer: qa_log and memory_card chunks carry file_mtime
                    # through to the boost layer. Paying the attribute
                    # access for every chunk would bloat the hot path
                    # for the 99% of chunks that don't need it.
                    mtime = (
                        file_rec.file_mtime
                        if (file_rec and chunk.node_type in _MEMORY_NODE_TYPES)
                        else None
                    )
                    if chunk.node_type == _COMMIT_NODE_TYPE:
                        # Commits share one virtual file record; each chunk's
                        # own date rides in its frontmatter so decay works
                        # per commit, not per batch.
                        mtime = _frontmatter_value(chunk.content, "date")
                    elif chunk.node_type in {"qa_log", "memory_card"}:
                        # Filesystem mtime lies after a git clone or backup
                        # restore (every qa file reads as freshly written, so
                        # decay treats years-old answers as current). The
                        # record's own frontmatter timestamp is the truth;
                        # fs mtime stays as fallback for legacy files.
                        mtime = _frontmatter_value(chunk.content, "timestamp") or mtime
                    if chunk.node_type == _CONV_NODE_TYPE:
                        # qualified_name is "{source}:{session}#{turn}"
                        source = (chunk.qualified_name or "").split(":", 1)[0] or "agent"
                        # The file_path (.conversations/<source>/<id>.jsonl) is a
                        # reserved *virtual* path — the real transcript lives in
                        # ~/.claude or ~/.codex, not the worktree. Agents that try
                        # to Read it fail and wrongly conclude the turn is gone, so
                        # spell out that the turn text is already in this result.
                        trust_meta = (
                            f"[conversation - {source}; virtual path, not a file — "
                            "turn content is in this result, do not Read the path]"
                        )
                    else:
                        trust_meta = _trust_meta(
                            node_type=chunk.node_type,
                            trigger=_frontmatter_value(chunk.content, "trigger"),
                            confidence=_frontmatter_value(chunk.content, "confidence"),
                            status=_frontmatter_value(chunk.content, "status"),
                            mtime=mtime,
                            content=chunk.content,
                        )
                    snippet = make_snippet(
                        chunk.docstring,
                        chunk.content,
                        query,
                        node_type=chunk.node_type,
                    )
                    if trust_meta and snippet:
                        snippet = f"{trust_meta}\n{snippet}"
                    results.append(HybridResult(
                        chunk_id=fr.chunk_id,
                        rrf_score=round(fr.rrf_score, 6),
                        bm25_rank=fr.bm25_rank,
                        vector_rank=fr.vector_rank,
                        file_path=file_path,
                        project=pname,
                        name=chunk.name,
                        qualified_name=chunk.qualified_name,
                        node_type=chunk.node_type,
                        start_line=chunk.start_line,
                        end_line=chunk.end_line,
                        content=chunk.content,
                        snippet=snippet,
                        file_mtime=mtime,
                        trust_meta=trust_meta,
                        indexed_file_hash=(
                            file_rec.file_hash if file_rec else None
                        ),
                    ))
                    break  # Found the chunk, no need to check other projects

            # P1-2 — commit-aware invalidation flags. One batched lookup
            # per search; flagged qa carries the cause into trust_meta so
            # agents see WHY the memory is demoted, not just that it is.
            qa_ids = [r.chunk_id for r in results if r.node_type == "qa_log"]
            if qa_ids:
                reval: dict[str, tuple[str, str]] = {}
                for db, _ in db_cache.values():
                    reval.update(db.get_qa_revalidations(qa_ids))
                if reval:
                    results = [
                        _apply_revalidation_flag(r, reval.get(r.chunk_id))
                        for r in results
                    ]
        finally:
            for db, _ in db_cache.values():
                db.close()

        return results

    def _collect_conv_in_flight_results(
        self,
        pinfo: ProjectInfo,
        query: str,
        limit: int,
    ) -> list[HybridResult]:
        """Score live-session turns missing from the store (never raises)."""
        try:
            import os
            from hybrid_search.search import conv_in_flight

            # Power users can relocate transcript roots; tests point them at
            # fixtures. Default to the conv indexer's real ~/.claude root.
            claude_root = os.environ.get("HYBRID_SEARCH_CLAUDE_ROOT")
            # Stay hermetic under pytest unless a test opts in via that root —
            # otherwise the suite would scan the real home transcript tree.
            if "PYTEST_CURRENT_TEST" in os.environ and not claude_root:
                return []
            idx_paths = IndexPaths(
                get_project_dir(self._config.projects_dir, pinfo.id)
            )
            if not idx_paths.store_db.exists():
                return []
            db = StoreDB(idx_paths.store_db)
            try:
                turns = conv_in_flight.collect_conv_in_flight(
                    Path(pinfo.path), pinfo.id, db,
                    claude_root=Path(claude_root) if claude_root else None,
                )
            finally:
                db.close()
            return conv_in_flight.score_conv_in_flight(
                turns,
                query=query,
                project_name=pinfo.name,
                project_id=pinfo.id,
                limit=min(3, max(1, limit)),
            )
        except Exception:
            return []


# Rationale signal tokens (Step A). When present the query is asking "why" —
# the real answer lives in a single plan/design doc, so module cards only
# inflate read_count. Keep this list conservative: a false positive costs us
# the structure-query improvement the module injection was designed for.
_RATIONALE_TOKENS_KO = ("이유", "배경", "목적", "의도", "동기", "취지")
_RATIONALE_TOKENS_EN = (
    "rationale", "why", "reason", "reasons", "motivation",
    "purpose", "intent", "background",
)
# Korean interrogative "왜" is a one-char particle; handle as whole-token.
_RATIONALE_INTERROGATIVE_KO = "왜"


def _has_rationale_signal(query: str) -> bool:
    """True when the query is asking for a design/motivation answer."""
    q = query.strip()
    if not q:
        return False
    if any(tok in q for tok in _RATIONALE_TOKENS_KO):
        return True
    # Whole-token match for "왜" to avoid accidental substring hits.
    tokens_ko = q.split()
    if any(tok == _RATIONALE_INTERROGATIVE_KO or tok.startswith(_RATIONALE_INTERROGATIVE_KO) for tok in tokens_ko):
        return True
    lower = q.lower()
    for tok in _RATIONALE_TOKENS_EN:
        # Word-boundary match so "purpose" doesn't fire on "multipurpose".
        if re.search(rf"\b{tok}\b", lower):
            return True
    return False


def _has_symbol_signal(query: str) -> bool:
    """True when the query contains a code identifier (camelCase, snake_case,
    SCREAMING_SNAKE, or dot-qualified). Mirror of the EXACT_SYMBOL stage of
    classify_query — kept as a separate helper because ``classify_query`` maps
    mixed (symbol + Korean) queries to KOREAN_NL, but for module-injection
    purposes we still want symbol-bearing queries to behave like EXACT_SYMBOL
    (chunk-only, no subsystem cards)."""
    for w in query.strip().split():
        if _SYMBOL_RE.match(w):
            return True
    return False


def _module_slots_for(qtype: str, query: str = "") -> int:
    """How many module cards to reserve at the top of results per query type.

    Two intent-based bypasses override the qtype default:

    - **Rationale** signal ("왜", "이유", "배경", "why", "purpose"…): the
      real answer is a single plan/design doc; subsystem cards only inflate
      read_count.
    - **Symbol** signal (camelCase / snake_case token present anywhere): the
      agent wants the file that *defines* that symbol, not a sibling module
      card. A mixed query like "TuitionChargeSection 컴포넌트" classifies as
      KOREAN_NL but its intent is precision lookup.
    """
    if query and _has_rationale_signal(query):
        return 0
    if query and _has_symbol_signal(query):
        return 0
    if qtype == QueryType.KOREAN_NL:
        return 3
    if qtype == QueryType.ENGLISH_NL:
        return 2
    return 0  # EXACT_SYMBOL: chunks only — precision queries want exact matches


def _interleave_modules(
    chunks: list[HybridResult],
    modules: list[HybridResult],
    slots: int,
    limit: int,
    *,
    members: list[HybridResult] | None = None,
    member_slots: int = 0,
) -> list[HybridResult]:
    """Lay out chunks, module cards, and members into ``limit`` slots.

    Pure layout — **no budgeting happens here.** ``slots`` and
    ``member_slots`` are final allocations decided by
    ``slot_planner.plan_slots`` (WS1): three attempts to cap lanes inside
    this pipeline failed because each stage budgeted independently and
    nothing compared the sum. Callers other than the orchestrator must
    obtain their numbers from the planner too.

    Placement: module at position 1, then chunk, module, chunk, module, then
    chunks fill the rest. This preserves the top-2 chunk slots at positions
    2 and 4, so a query whose real answer is a single doc (rationale category)
    is not buried by module cards, while structure/exploration queries still
    get a subsystem pointer at the very top.

    Step K — ``members`` is an optional list of ``module_member`` hits
    sibling to the surfaced modules. They take the tail positions,
    ordered by which card they belong to (members of the top-ranked card
    first). Deduplication is by ``file_path`` — if a member shares a path
    with a module card or a chunk result, the earlier entry wins. This is
    how the admissions module's SQL migration lands in top-10 for S5
    without fighting the ``tuition`` module's own rep path.
    """
    if not modules or slots <= 0 or limit <= 0:
        return chunks[:limit]

    head_modules = modules[:slots]
    module_files = {m.file_path for m in head_modules}

    # Members are emitted by the orchestrator only for non-card source
    # modules (see ``_module_results_for_query``), so members here never
    # share a ``module_id`` with a card. Preserve emit order (by source
    # module's search rank) and dedup by file_path.
    seen_paths: set[str] = set(module_files)
    deduped_members: list[HybridResult] = []
    for r in members or []:
        if r.file_path in seen_paths:
            continue
        seen_paths.add(r.file_path)
        deduped_members.append(r)

    deduped_members = deduped_members[:max(0, member_slots)]

    # Dedup chunks against cards + members.
    deduped_chunks = [c for c in chunks if c.file_path not in seen_paths]

    # Layout:
    #   - Module cards at even positions 0, 2, 4, …
    #   - Members at the last ``len(deduped_members)`` positions.
    #   - Chunks fill all remaining positions in order.
    # This keeps the top 2-3 chunks (primary-target documents for
    # rationale and structure queries like S2/S3) at ranks 2 and 4,
    # while still surfacing non-card-module evidence at ranks 8-10.
    slots_arr: list[HybridResult | None] = [None] * limit

    # Place module cards.
    mi = 0
    for pos in range(0, limit, 2):
        if mi >= len(head_modules):
            break
        slots_arr[pos] = head_modules[mi]
        mi += 1

    # Place members at the tail (last empty positions).
    memi = 0
    for pos in range(limit - 1, -1, -1):
        if memi >= len(deduped_members):
            break
        if slots_arr[pos] is None:
            slots_arr[pos] = deduped_members[memi]
            memi += 1

    # Fill remaining slots with chunks in order.
    ci = 0
    for pos in range(limit):
        if slots_arr[pos] is not None:
            continue
        if ci >= len(deduped_chunks):
            break
        slots_arr[pos] = deduped_chunks[ci]
        ci += 1

    return [r for r in slots_arr if r is not None]


def _module_representative_path(
    db: StoreDB,
    m: ModuleRecord,
    query_tokens: set[str] | None = None,
) -> str:
    """Pick a single file_path that best 'locates' this module for clients.

    When ``query_tokens`` is provided (Step J), prefer the member file whose
    filename tokens overlap the query tokens most. This is how the ``stats``
    module, when surfaced for the F2 query "월별 학원 통계", points at
    ``create_academy_monthly_stats.sql`` (3-way token overlap) rather than
    the documentationally-richer but topically-unrelated
    ``app/api/brand-settings/stats/route.ts``.

    Fallback priority (no query tokens or zero overlap):
      first entry_point's file → first related_doc → first member file.
    """
    if query_tokens:
        best = _query_aware_rep_member(db, m, query_tokens)
        if best is not None:
            return best

    if m.entry_points:
        try:
            ep = json.loads(m.entry_points)
            if ep:
                chunk = db.get_chunk(ep[0])
                if chunk:
                    fr = db.get_file(chunk.file_id)
                    if fr:
                        return fr.relative_path
        except (ValueError, TypeError):
            pass
    if m.related_docs:
        try:
            docs = json.loads(m.related_docs)
            if docs:
                return docs[0]
        except (ValueError, TypeError):
            pass
    files = db.get_files_by_module(m.id)
    if files:
        fr = db.get_file(files[0])
        if fr:
            return fr.relative_path
    return m.name or "module"


_DOC_SUFFIXES = frozenset({".md", ".mdx", ".rst", ".txt"})


def _query_aware_rep_member(
    db: StoreDB,
    m: ModuleRecord,
    query_tokens: set[str],
) -> str | None:
    """Among this module's member files, pick the one whose filename
    tokens overlap the query tokens best.

    Tie-break order:
      1. Higher overlap wins (primary).
      2. Code member wins over doc member. Agents that surface a
         subsystem card want the implementation location; the doc is
         already discoverable via the chunk results (recall@10) and
         the related_docs field, so a tied doc would only steal the
         representative slot from a code file that belongs there.
         This recovers F1/F3 recall — the attendance card points at
         ``attendance/makeup-checkin-dialog.tsx``, not the feature
         markdown — while still letting F2 point at
         ``create_academy_monthly_stats.sql`` (the SQL is code).
      3. Shorter path wins (more specific member, fewer ancestor dirs).

    Returns None when no member scores ≥ 1 — caller falls back to the
    fixed-priority rule.
    """
    file_ids = db.get_files_by_module(m.id)
    if not file_ids:
        return None
    candidates: list[tuple[int, int, int, str]] = []  # (score, is_code, -len, path)
    for fid in file_ids:
        fr = db.get_file(fid)
        if fr is None:
            continue
        ftoks = _filename_token_set(fr.relative_path)
        if not ftoks:
            continue
        score = len(ftoks & query_tokens)
        if score == 0:
            continue
        is_code = 0 if Path(fr.relative_path).suffix.lower() in _DOC_SUFFIXES else 1
        candidates.append((score, is_code, -len(fr.relative_path), fr.relative_path))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][3]


def _module_member_paths(
    db: StoreDB,
    m: ModuleRecord,
    query_tokens: set[str],
    max_members: int,
    skip_path: str | None = None,
) -> list[str]:
    """Pick up to ``max_members`` member paths from this module.

    Priority buckets (descending): code members with filename-token
    overlap, code members without overlap (fallback — weight order),
    doc members with overlap, doc members without. Within a bucket we
    preserve ``get_files_by_module`` order, which is weight-descending
    so ``entry_points`` come first.

    The code-over-doc preference is load-bearing: for
    ``tuition-wizard`` on the S1 query, the only overlap > 0 members
    are docs (``tuition-final-adjustment.md``, ``tuition-hub.md``);
    their gold match is the ``components/tuition-wizard/`` directory,
    which only the code members cover. Without this bucketing, S1
    recall never improves from its non-card modules.

    Pass ``skip_path`` to exclude a path already emitted elsewhere —
    typically the module card's rep path for card-surfaced modules.
    For non-card modules we include the rep naturally so its content
    still reaches top-10 (S5 admissions#2 whose rep is the SQL
    migration that holds the gold primary_target).
    """
    if max_members <= 0:
        return []
    file_ids = db.get_files_by_module(m.id)
    if not file_ids:
        return []

    code_overlap: list[str] = []
    code_fallback: list[str] = []
    doc_overlap: list[str] = []
    doc_fallback: list[str] = []
    for fid in file_ids:
        fr = db.get_file(fid)
        if fr is None:
            continue
        path = fr.relative_path
        if skip_path is not None and path == skip_path:
            continue
        is_doc = Path(path).suffix.lower() in _DOC_SUFFIXES
        overlap = (
            len(_filename_token_set(path) & query_tokens)
            if query_tokens else 0
        )
        if is_doc:
            (doc_overlap if overlap > 0 else doc_fallback).append(path)
        else:
            (code_overlap if overlap > 0 else code_fallback).append(path)

    combined = code_overlap + code_fallback + doc_overlap + doc_fallback
    return combined[:max_members]


_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _filename_token_set(rel_path: str) -> set[str]:
    """Lowercase alnum tokens from filename stem, split on hyphen /
    underscore / camelCase boundaries, length ≥ 3. Used to score
    member-vs-query overlap for the query-aware representative-path
    pick (Step J).

    camelCase split matters: ``HomeworkTab.tsx`` → {homework, tab}. Without
    this, a .tsx code member never produced matching tokens and the
    query-aware rep path defaulted to markdown siblings whose hyphenated
    names happened to tokenize — F1's homework-analysis rep drifted to
    a feature .md because ``HomeworkTab`` collapsed to one blob.
    """
    stem = Path(rel_path).stem
    # Drop leading date (e.g., 20260327_).
    stem = re.sub(r"^\d{6,14}_?", "", stem)
    # Split on hyphen / underscore first.
    hyphen_parts = re.split(r"[-_]+", stem)
    out: set[str] = set()
    for hp in hyphen_parts:
        # Then split each piece on camelCase boundaries.
        for cp in _CAMEL_SPLIT_RE.split(hp):
            cp = cp.lower()
            if len(cp) >= 3 and cp.isalnum():
                out.add(cp)
    return out


def _derive_query_tokens(
    query: str,
    alias_specificity: dict[str, int] | None = None,
) -> set[str]:
    """Expand the query into a set of lowercase tokens used for
    query-aware rep-path selection.

    Pass ``alias_specificity`` to gate cross-language aliases: a stem
    whose alias substring-matches many module names (학생 → student on
    a 10+-module catalog) shouldn't pull its English form into the
    filename-match set. Without that gate, F1's homework-analysis rep
    path drifted to ``student-analysis.md`` because "student" scored
    the member on a generic stem mention.
    """
    from hybrid_search.search.modules_search import (
        expand_with_aliases,
        tokenize as ms_tokenize,
    )
    raw = ms_tokenize(query)
    return {
        t.lower() for t in expand_with_aliases(
            raw, alias_specificity=alias_specificity,
        )
    }


def _module_snippet_for_result(m: ModuleRecord) -> str:
    summ = m.summary or ""
    if summ.startswith("[hash:"):
        end = summ.find("]")
        if end != -1:
            summ = summ[end + 1:].strip()
    # Cap snippet to keep response lean for agents.
    return summ[:500]


def _module_content_for_result(m: ModuleRecord) -> str:
    parts = [_module_snippet_for_result(m)]
    if m.rationale:
        parts.append("Rationale:\n" + m.rationale)
    return "\n\n".join(p for p in parts if p)


def _weighted_interleave(
    primary: list[str], secondary: list[str], primary_ratio: int = 2
) -> list[str]:
    """Interleave primary and secondary lists with a ratio (e.g., 2:1 = 2 primary per 1 secondary)."""
    seen: set[str] = set()
    result: list[str] = []
    pi, si = 0, 0

    while pi < len(primary) or si < len(secondary):
        # Take `primary_ratio` items from primary
        for _ in range(primary_ratio):
            while pi < len(primary) and primary[pi] in seen:
                pi += 1
            if pi < len(primary):
                result.append(primary[pi])
                seen.add(primary[pi])
                pi += 1

        # Take 1 item from secondary
        while si < len(secondary) and secondary[si] in seen:
            si += 1
        if si < len(secondary):
            result.append(secondary[si])
            seen.add(secondary[si])
            si += 1

    return result


def _interleave_round_robin(lists: list[list[str]]) -> list[str]:
    """Round-robin interleave multiple ranked lists (§13 BM25 cross-project merge)."""
    seen: set[str] = set()
    result: list[str] = []
    max_len = max((len(lst) for lst in lists), default=0)

    for i in range(max_len):
        for lst in lists:
            if i < len(lst) and lst[i] not in seen:
                result.append(lst[i])
                seen.add(lst[i])

    return result


def _build_filter(
    db: StoreDB,
    project_id: str,
    file_pattern: str | None,
    node_types: list[str] | None,
    exclude_pattern: str | None = None,
) -> set[str] | None:
    """Build a set of matching chunk IDs for filtering.

    ``exclude_pattern`` drops chunks whose file matches the glob (e.g.
    ``docs/*`` to suppress documentation noise from results).
    """
    if not file_pattern and not node_types and not exclude_pattern:
        return None

    import fnmatch

    chunks = db.get_chunks_by_project(project_id)
    filtered_ids: set[str] = set()

    # Pre-load file paths to avoid N+1 queries
    file_path_cache: dict[str, str] = {}
    if file_pattern or exclude_pattern:
        for file_rec in db.get_all_files(project_id):
            file_path_cache[file_rec.id] = file_rec.relative_path

    for chunk in chunks:
        rel_path = file_path_cache.get(chunk.file_id, "")
        if file_pattern and not fnmatch.fnmatch(rel_path, file_pattern):
            continue
        if exclude_pattern and fnmatch.fnmatch(rel_path, exclude_pattern):
            continue
        if node_types and chunk.node_type not in node_types:
            continue
        filtered_ids.add(chunk.id)

    return filtered_ids
