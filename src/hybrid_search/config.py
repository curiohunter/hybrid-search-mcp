"""Configuration loading from ~/.hybrid-search/config.toml."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


DEFAULT_DATA_DIR = Path.home() / ".hybrid-search"

DEFAULT_EXCLUDE_PATTERNS = [
    "node_modules",
    ".git",
    "__pycache__",
    ".next",
    "dist",
    "build",
    ".venv",
    ".hybrid-search/qa-archive/",
    ".hybrid-search/qa-archive/**",
    "*.lock",
]

DEFAULT_SUPPORTED_EXTENSIONS = [
    ".ts", ".tsx", ".js", ".jsx", ".py", ".rs", ".go",
    ".rb", ".java", ".c", ".cpp", ".h", ".hpp",
    ".swift", ".kt", ".sql", ".css", ".scss",
    ".md", ".json", ".yaml", ".yml", ".toml",
]

DEFAULT_CONTENT_EXCLUDE_EXTENSIONS = [
    ".pdf", ".epub", ".docx", ".pptx", ".xlsx", ".zip",
    ".tar", ".gz", ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".mp3", ".mp4",
]

DEFAULT_CONTENT_ROOTS = [
    "docs/learning", "학습", "자료", "materials", "book", "책",
]

DEFAULT_ROUTER_CONFIDENCE = {
    "strong_score": 0.016081,
    "strong_gap": 0.000656,
    "weak_score": 0.014864,
    # Cosine similarity bar for the weak→mixed semantic rescue. 0.0 = off:
    # absolute cosine scales vary by embedding model and corpus, so the bar
    # only exists after `recalibrate` derives it from real queries.
    "cosine_anchor": 0.0,
}

# Known model token limits for auto-detection
MODEL_MAX_TOKENS: dict[str, int] = {
    "multilingual-e5-small": 512,
    "multilingual-e5-base": 512,
    "gte-multilingual-base": 8192,
    "bge-m3": 8192,
    "Qwen3-Embedding-0.6B": 8192,
    "Qwen3-Embedding": 8192,
}


@dataclass(frozen=True)
class EmbeddingConfig:
    openai_model: str = "text-embedding-3-small"
    batch_size: int = 100  # OpenAI supports up to 2048 inputs per request
    # Endpoint override for a provider that does not live at its default
    # address — a local Ollama on another machine, say. Config rather than
    # env only: the MCP server is spawned directly by the host, not through
    # a login shell, so it never sees ~/.zshenv.
    base_url: str = ""
    # Output width requested from providers that support it (Gemini/MRL).
    # 0 = use the provider default. Changing this invalidates the index.
    dimensions: int = 0
    # Legacy fields — kept for config.toml backwards compat
    ollama_model: str = ""
    model: str = ""
    model_revision: str = ""
    model_sha256: str = ""
    model_path: str = ""
    backend: str = "openai"
    max_tokens: int = 0
    device: str = ""
    onnx_threads: int = 0
    quantized: bool = False


@dataclass(frozen=True)
class RerankingConfig:
    # Legacy switch: return max_candidates results so the *agent* can
    # rerank. Distinct from the in-process lexical rerank below.
    enabled: bool = False
    max_candidates: int = 20
    # In-process second stage: re-score the top max_candidates by query
    # term coverage (substring match — survives Korean agglutination) on
    # top of the fused score. Deterministic, no API, no model.
    lexical: bool = True
    lexical_weight: float = 0.6


@dataclass(frozen=True)
class SearchConfig:
    default_limit: int = 10
    rrf_k: int = 60
    query_classifier: bool = True
    default_bm25_weight: float = 0.5
    # M1.v2 boost ceiling. L6 n=60 (2026-04-21): α=0.3 is best for
    # self-contained projects; α=0.5 is stronger on external-weighted
    # workloads (+0.094 vs +0.065 NDCG). Override per-project via config.
    authority_alpha: float = 0.3
    # How deep the retrievers go before fusion, independent of how many rows
    # the caller asked to see. Depth used to be ``limit * 3`` alone, which made
    # the answerable set a function of the display size: on 2026-09-08 a
    # consolidated note was absent from the top-10 at ``limit=10`` and ranked
    # first at ``limit=30``, because only the deeper pool reached it. What can
    # be found must not depend on how many rows are printed, so depth is a
    # floor; ``limit * 3`` only takes over once a caller asks for more rows
    # than the floor can serve.
    retrieval_depth_floor: int = 100
    reranking: RerankingConfig = field(default_factory=RerankingConfig)


@dataclass(frozen=True)
class IndexingConfig:
    exclude_patterns: tuple[str, ...] = tuple(DEFAULT_EXCLUDE_PATTERNS)
    max_file_size_kb: int = 512
    supported_extensions: tuple[str, ...] = tuple(DEFAULT_SUPPORTED_EXTENSIONS)
    # Sprint 3: self-reference for the Memory Layer. When True, the
    # scanner walks into ``.hybrid-search/qa/`` and
    # ``.hybrid-search/memory/cards/``. The resulting chunks are tagged
    # ``node_type="qa_log"`` / ``node_type="memory_card"`` so hybrid_search
    # can surface past queries and promoted memory alongside code. Default
    # **on** so the compounding-quality loop works out of the box — sensitive
    # queries are pre-filtered by
    # ``qa_log.is_sensitive_query`` before they ever hit disk, and users
    # who want their Q&A off-disk set ``HYBRID_SEARCH_QA_LOG=0``.
    index_qa_logs: bool = True
    content_exclude_extensions: tuple[str, ...] = tuple(
        DEFAULT_CONTENT_EXCLUDE_EXTENSIONS
    )
    content_allow_paths: tuple[str, ...] = ()
    content_md_max_bytes: int = 262144
    content_roots: tuple[str, ...] = tuple(DEFAULT_CONTENT_ROOTS)
    include_content: bool = False


@dataclass(frozen=True)
class ProjectEntry:
    name: str
    path: str


@dataclass(frozen=True)
class SynthesisConfig:
    enabled: bool = False


@dataclass(frozen=True)
class WikiConfig:
    max_pages_per_project: int = 100
    eviction_policy: str = "lru"  # "lru" only for now
    synthesis: SynthesisConfig = field(default_factory=SynthesisConfig)


@dataclass(frozen=True)
class MemoryIntegrityConfig:
    """v0.4.0 — semantic dedup + staleness + archive tier.

    Every reindex runs an integrity pass after the v0.2.0 auto-prune and
    v0.3.0 wiki-cleanup passes. The pass is deterministic (no LLM cost):
    it reuses the existing vector index to find near-duplicate qa_log
    pairs and scans each qa_log's referenced files against the store DB
    to catch stale entries. Both failure modes move files into
    ``.hybrid-search/qa-archive/`` rather than deleting outright, and
    archive entries are permanently removed after ``archive_ttl_days``.
    """
    enabled: bool = True
    dedup_threshold: float = 0.90
    archive_ttl_days: int = 30


@dataclass(frozen=True)
class MemoryConfig:
    """Retention for the qa_log Memory Layer.

    journald-style two-ceiling policy: whichever limit binds first prunes;
    0 turns a ceiling off. Both are off by default since 2026-12-16. The
    old 90 days / 2,000 files assumed ~20 records a day; a busy project
    writes over 1,000 a month, so the count ceiling kept only the last six
    or seven weeks and deleted (not archived) every older decision record —
    the memory this tool exists to keep. Low-value records are filtered by
    the quality gates at write time, not by age. Set a ceiling here if disk
    or index size matters more to you than old answers.
    """
    auto_prune: bool = True
    retention_days: int = 0
    max_files: int = 0
    # First-run safety: when True, the first auto-prune on a project is a
    # dry-run that reports what WOULD be deleted but doesn't touch disk. The
    # user must run ``hybrid-search qa-prune --confirm-first-run`` (or set
    # ``memory.confirmed = true`` in config) to activate. A touchfile
    # ``.hybrid-search/qa/.prune-confirmed`` records consent per project.
    require_first_run_confirm: bool = True
    integrity: MemoryIntegrityConfig = field(default_factory=MemoryIntegrityConfig)


@dataclass(frozen=True)
class RouterConfidenceConfig:
    strong_score: float = DEFAULT_ROUTER_CONFIDENCE["strong_score"]
    strong_gap: float = DEFAULT_ROUTER_CONFIDENCE["strong_gap"]
    weak_score: float = DEFAULT_ROUTER_CONFIDENCE["weak_score"]
    cosine_anchor: float = DEFAULT_ROUTER_CONFIDENCE["cosine_anchor"]

    def as_dict(self) -> dict[str, float]:
        return {
            "strong_score": self.strong_score,
            "strong_gap": self.strong_gap,
            "weak_score": self.weak_score,
            "cosine_anchor": self.cosine_anchor,
        }


@dataclass(frozen=True)
class RouterConfig:
    confidence: RouterConfidenceConfig = field(default_factory=RouterConfidenceConfig)


@dataclass(frozen=True)
class HooksConfig:
    """What the editor hooks do without being asked.

    ``prefetch``: search on every exploratory prompt and inject the hits
    before the agent sees the turn. Off by default since 2026-12-16 —
    in real use (valuein, 10/3~10/26) 7% of injections were used (18/245)
    against 44% when the agent called the tool itself (16/36), and every
    injection costs context and an embedding call. Turn it back on with
    ``[hooks] prefetch = true`` or ``HYBRID_SEARCH_PREFETCH=1``.
    """
    prefetch: bool = False


_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}


def _env_flag(name: str) -> bool | None:
    """``True``/``False`` when the env var is set to a recognised value."""
    raw = os.environ.get(name, "").strip().lower()
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    return None


def _toml_flag(value: object) -> bool:
    """A TOML boolean, tolerating the quoted form (``"false"`` is not true)."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in _TRUTHY


@dataclass(frozen=True)
class Config:
    data_dir: Path = DEFAULT_DATA_DIR
    log_level: str = "info"
    embedding: EmbeddingConfig = field(default_factory=EmbeddingConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    indexing: IndexingConfig = field(default_factory=IndexingConfig)
    wiki: WikiConfig = field(default_factory=WikiConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    router: RouterConfig = field(default_factory=RouterConfig)
    hooks: HooksConfig = field(default_factory=HooksConfig)
    projects: tuple[ProjectEntry, ...] = ()

    @property
    def models_dir(self) -> Path:
        return self.data_dir / "models"

    @property
    def projects_dir(self) -> Path:
        return self.data_dir / "projects"

    @property
    def global_dir(self) -> Path:
        return self.data_dir / "global"


def load_config(config_path: Path | None = None) -> Config:
    """Load configuration from TOML file. Creates default if missing."""
    if config_path is None:
        config_path = DEFAULT_DATA_DIR / "config.toml"

    if not config_path.exists():
        return _create_default_config(config_path)

    with open(config_path, "rb") as f:
        raw = tomllib.load(f)

    general = raw.get("general", {})
    data_dir = Path(general.get("data_dir", str(DEFAULT_DATA_DIR))).expanduser()

    emb_raw = raw.get("embedding", {})
    embedding = EmbeddingConfig(
        openai_model=emb_raw.get("openai_model", "text-embedding-3-small"),
        base_url=emb_raw.get("base_url", ""),
        dimensions=int(emb_raw.get("dimensions", 0)),
        batch_size=emb_raw.get("batch_size", 100),
        ollama_model=emb_raw.get("ollama_model", ""),
        model=emb_raw.get("model", ""),
        model_revision=emb_raw.get("model_revision", ""),
        model_sha256=emb_raw.get("model_sha256", ""),
        model_path=emb_raw.get("model_path", ""),
        backend=emb_raw.get("backend", "openai"),
        max_tokens=emb_raw.get("max_tokens", 0),
        device=emb_raw.get("device", ""),
        onnx_threads=emb_raw.get("onnx_threads", 0),
        quantized=emb_raw.get("quantized", False),
    )

    search_raw = raw.get("search", {})
    rerank_raw = search_raw.get("reranking", {})
    reranking = RerankingConfig(
        enabled=rerank_raw.get("enabled", False),
        max_candidates=rerank_raw.get("max_candidates", 20),
        lexical=rerank_raw.get("lexical", True),
        lexical_weight=float(rerank_raw.get("lexical_weight", 0.6)),
    )
    search = SearchConfig(
        default_limit=search_raw.get("default_limit", 10),
        rrf_k=search_raw.get("rrf_k", 60),
        query_classifier=search_raw.get("query_classifier", True),
        default_bm25_weight=search_raw.get("default_bm25_weight", 0.5),
        authority_alpha=float(search_raw.get("authority_alpha", 0.3)),
        retrieval_depth_floor=int(search_raw.get("retrieval_depth_floor", 100)),
        reranking=reranking,
    )

    idx_raw = raw.get("indexing", {})
    scanner_exclude_raw = raw.get("scanner", {}).get("exclude", {})
    env_index_qa = os.environ.get("HYBRID_SEARCH_INDEX_QA", "").strip().lower()
    indexing = IndexingConfig(
        exclude_patterns=tuple(idx_raw.get("exclude_patterns", DEFAULT_EXCLUDE_PATTERNS)),
        max_file_size_kb=idx_raw.get("max_file_size_kb", 512),
        supported_extensions=tuple(
            idx_raw.get("supported_extensions", DEFAULT_SUPPORTED_EXTENSIONS)
        ),
        # Memory Layer default-on: qa_log chunks participate in search by
        # default. Env var wins over config file (``HYBRID_SEARCH_INDEX_QA=0``
        # opts out for a single shell); config file ``index_qa_logs: false``
        # opts out persistently for a project.
        index_qa_logs=(
            env_index_qa not in {"0", "false", "no", "off"}
            if env_index_qa
            else bool(idx_raw.get("index_qa_logs", True))
        ),
        content_exclude_extensions=tuple(
            dict.fromkeys(
                [
                    *DEFAULT_CONTENT_EXCLUDE_EXTENSIONS,
                    *scanner_exclude_raw.get("extensions", []),
                ]
            )
        ),
        content_allow_paths=tuple(scanner_exclude_raw.get("allow_paths", [])),
        content_md_max_bytes=int(scanner_exclude_raw.get("content_md_max_bytes", 262144)),
        content_roots=tuple(scanner_exclude_raw.get("content_roots", DEFAULT_CONTENT_ROOTS)),
    )

    wiki_raw = raw.get("wiki", {})
    synth_raw = wiki_raw.get("synthesis", {})
    synthesis = SynthesisConfig(
        enabled=synth_raw.get("enabled", False),
    )
    wiki = WikiConfig(
        max_pages_per_project=wiki_raw.get("max_pages_per_project", 100),
        eviction_policy=wiki_raw.get("eviction_policy", "lru"),
        synthesis=synthesis,
    )

    mem_raw = raw.get("memory", {})
    integ_raw = mem_raw.get("integrity", {})
    integrity = MemoryIntegrityConfig(
        enabled=bool(integ_raw.get("enabled", True)),
        dedup_threshold=float(integ_raw.get("dedup_threshold", 0.90)),
        archive_ttl_days=int(integ_raw.get("archive_ttl_days", 30)),
    )
    memory = MemoryConfig(
        auto_prune=bool(mem_raw.get("auto_prune", True)),
        retention_days=int(mem_raw.get("retention_days", 0)),
        max_files=int(mem_raw.get("max_files", 0)),
        require_first_run_confirm=bool(
            mem_raw.get("require_first_run_confirm", True)
        ),
        integrity=integrity,
    )

    router_raw = raw.get("router", {})
    confidence_raw = router_raw.get("confidence", {})
    router = RouterConfig(
        confidence=RouterConfidenceConfig(
            strong_score=float(
                confidence_raw.get(
                    "strong_score", DEFAULT_ROUTER_CONFIDENCE["strong_score"]
                )
            ),
            strong_gap=float(
                confidence_raw.get(
                    "strong_gap", DEFAULT_ROUTER_CONFIDENCE["strong_gap"]
                )
            ),
            weak_score=float(
                confidence_raw.get(
                    "weak_score", DEFAULT_ROUTER_CONFIDENCE["weak_score"]
                )
            ),
            cosine_anchor=float(
                confidence_raw.get(
                    "cosine_anchor", DEFAULT_ROUTER_CONFIDENCE["cosine_anchor"]
                )
            ),
        )
    )

    hooks_raw = raw.get("hooks", {})
    env_prefetch = _env_flag("HYBRID_SEARCH_PREFETCH")
    hooks = HooksConfig(
        prefetch=(
            env_prefetch
            if env_prefetch is not None
            else _toml_flag(hooks_raw.get("prefetch", False))
        ),
    )

    projects = tuple(
        ProjectEntry(name=p["name"], path=p["path"])
        for p in raw.get("projects", [])
        if "name" in p and "path" in p
    )

    return Config(
        data_dir=data_dir,
        log_level=general.get("log_level", "info"),
        embedding=embedding,
        search=search,
        indexing=indexing,
        wiki=wiki,
        memory=memory,
        router=router,
        hooks=hooks,
        projects=projects,
    )


def _create_default_config(config_path: Path) -> Config:
    """Create default config file and return default Config."""
    config_path.parent.mkdir(parents=True, exist_ok=True)

    default_toml = """\
[general]
data_dir = "~/.hybrid-search"
log_level = "info"

[embedding]
# backend: which OpenAI-shaped provider serves embeddings AND the KO→EN
# translation lane. "openai" (OPENAI_API_KEY), "gemini" (GEMINI_API_KEY,
# via Google's /v1beta/openai compatibility surface), or "ollama" (no key;
# local or self-hosted — add base_url = "http://<host>:11434/v1" if it is
# not on localhost; it has no translation lane).
# Switching providers invalidates every stored vector — the width may
# match, but the semantic space does not. Run `index . --force` and then
# `recalibrate` after changing this.
backend = "openai"
openai_model = "text-embedding-3-small"
# model: embedding model for non-OpenAI backends. Empty = provider
# default (gemini -> gemini-embedding-2, 8192-token inputs). Pin
# "gemini-embedding-001" only to reproduce an older index; its input
# ceiling is 2048 and Gemini truncates past it without an error.
model = ""
# dimensions: output width for providers that support MRL truncation.
# 0 = provider default (1536 here, matching the existing index layout).
dimensions = 0
batch_size = 100

[search]
default_limit = 10
rrf_k = 60
query_classifier = true
default_bm25_weight = 0.5
# authority_alpha: call-graph boost ceiling (M1.v2). α=0.3 = default.
# Try 0.5 for external-weighted workloads (+0.094 vs +0.065 NDCG at L6 n=15).
authority_alpha = 0.3

[indexing]
exclude_patterns = [
    "node_modules", ".git", "__pycache__", ".next",
    "dist", "build", ".venv",
    ".hybrid-search/qa-archive/", ".hybrid-search/qa-archive/**",
    "*.lock"
]
max_file_size_kb = 512
supported_extensions = [
    ".ts", ".tsx", ".js", ".jsx", ".py", ".rs", ".go",
    ".rb", ".java", ".c", ".cpp", ".h", ".hpp",
    ".swift", ".kt", ".sql", ".css", ".scss",
    ".md", ".json", ".yaml", ".yml", ".toml"
]

[scanner.exclude]
# Extends the built-in content/noise list (.pdf, .epub, media, archives, Office files).
extensions = []
# Paths listed here bypass the content/noise filter.
allow_paths = []
# Large markdown files are skipped only under these content roots.
content_md_max_bytes = 262144
content_roots = ["docs/learning", "학습", "자료", "materials", "book", "책"]

[memory]
# Memory Layer retention policy. Two ceilings, either can trigger prune.
# auto_prune: apply the policy automatically on every reindex.
auto_prune = true
# retention_days: delete qa logs older than this. 0 = keep forever.
retention_days = 0
# max_files: keep at most this many qa logs (newest first). 0 = no ceiling.
# Off by default: old decision records are the point of this memory.
max_files = 0
# require_first_run_confirm: the first auto-prune on a project runs dry-run
# and asks the user to confirm by running `hybrid-search qa-prune
# --older-than 90d --confirm-first-run` once. Set to false to skip the gate.
require_first_run_confirm = true

[router.confidence]
strong_score = 0.016081
strong_gap = 0.000656
weak_score = 0.014864
# cosine_anchor: weak→mixed semantic rescue bar. 0.0 = off until
# `recalibrate` derives it from a representative query battery.
cosine_anchor = 0.0

[hooks]
# prefetch: search on every exploratory prompt and inject the hits into the
# turn. Off by default — the agent calling `hybrid_search` itself is used far
# more often than unasked injection. HYBRID_SEARCH_PREFETCH=1 overrides.
prefetch = false

# [[projects]]
# name = "my-project"
# path = "/path/to/project"
"""
    config_path.write_text(default_toml)
    return Config(
        hooks=HooksConfig(prefetch=_env_flag("HYBRID_SEARCH_PREFETCH") is True)
    )
