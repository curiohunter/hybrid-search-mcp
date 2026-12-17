"""Q&A log — persist MCP search responses as markdown for cross-session recall.

MVP scope:
- Records each hybrid_search response as a markdown file (YAML frontmatter + body).
- Stored per-project under ``<project_root>/.hybrid-search/qa/YYYY/MM/<stamp>-<hash>.md``.
- Opt-in via env var ``HYBRID_SEARCH_QA_LOG=1`` (default off).
- Non-blocking: writes happen on a daemon thread; callers never wait or raise.

Design notes (MVP, not production):
- **Per-project storage**: matches existing ``.hybrid-search/wiki/`` convention,
  avoids cross-project leakage by default. Auto-scoped to the project whose path
  contains ``cwd``; falls back to ``cwd`` itself when no registered project matches.
- **YYYY/MM subdirs**: a single flat dir can balloon to 1000+ entries/month on
  active projects. Year/month keeps ``ls`` usable and matches how humans browse.
- **Timestamp + 8-char query hash**: sortable chronologically, collision-safe,
  no transliteration needed for Korean queries (slug would be lossy).
- **Frontmatter**: structured fields (query, query_type, weights, result ids)
  enable cheap grep-based lookup before we build a proper index.

Future work (explicitly out of scope for MVP):
- Semantic search over qa logs (re-embed the query+snippets).
- Cross-project qa search (aggregate across ``~/.hybrid-search/`` + per-project dirs).
- Link to Claude Code conversation index.
- Auto-cleanup / rotation policy (e.g. prune >90d, cap per month).
- Sensitive-query filter (drop queries matching secret patterns).
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)


ENV_TOGGLE = "HYBRID_SEARCH_QA_LOG"
"""Env var name. Opt-OUT via ``HYBRID_SEARCH_QA_LOG=0/false/no/off``.

Memory Layer is on by default so the compounding-quality loop works out of
the box: every answered query becomes searchable context for the next
query. Privacy-sensitive users and CI environments opt out explicitly.
"""

# Cap snippets in frontmatter to keep files small and human-readable.
_SNIPPET_MAX_CHARS = 240
# Cap number of results persisted per log entry (top-k).
_MAX_RESULTS = 10
_ANSWER_EXCERPT_MAX_CHARS = 2000

# Queries matching these fragments never hit disk. Covers the most common
# shapes of "please look up the password/token for X" so that a secret
# pasted into a query doesn't get immortalized as a markdown file.
import re as _re
_SENSITIVE_QUERY_RE = _re.compile(
    r"(?i)("
    r"password|passwd|passphrase|"
    r"secret[_\-\s]?key|api[_\-\s]?key|access[_\-\s]?key|"
    r"bearer|private[_\-\s]?key|"
    r"credential|token|"
    r"authorization:|"
    r"AKIA[0-9A-Z]{16}|"      # AWS access key id shape
    r"sk-[A-Za-z0-9]{20,}|"   # openai-style keys
    r"ghp_[A-Za-z0-9]{30,}|"  # github PAT
    r"xoxb-|xoxp-"            # slack
    r")"
)


@dataclass(frozen=True)
class QARecord:
    """Immutable snapshot of a single search exchange.

    v2 (2026-04-23): optional trigger / tools_used / answer_chars fields
    carry non-MCP turn context when the record is produced by the Stop
    hook instead of the hybrid_search tool handler. Legacy writers that
    omit them remain valid — all three default to None / empty.
    """
    query: str
    query_type: str
    effective_bm25_weight: float
    query_time_ms: float
    total_chunks_searched: int
    results: list[dict[str, Any]]
    timestamp: datetime
    project_root: Path
    # v2
    trigger: str | None = None              # "mcp_tool" | "stop_hook" | "user_prompt_submit"
    tools_used: tuple[str, ...] = ()        # names of tools Claude invoked this turn
    answer_chars: int | None = None         # length of Claude's final text response
    answer_excerpt: str | None = None       # bounded, sanitized final-answer excerpt
    client: str | None = None               # "claude" | None for legacy; "codex" on records from the removed Codex hooks
    # v3 (P1-1) — typed memory schema; see memory/memory_types.py.
    memory_type: str | None = None          # observation|decision|hypothesis|task_state|procedure|review_finding
    verification: str | None = None         # verified|accepted|inferred|needs_revalidation|superseded
    # v5 (2026-09-04) — availability accounting: True when this exchange
    # was served BM25-only (vector lane down / embed deadline expired).
    # Lets the SessionStart scoreline report the degraded RATE, which is
    # the number that decides whether "graceful degradation" is a rare
    # safety net or the system half-dead (measured cost of one degraded
    # answer: valuein gold 18→15/25).
    degraded: bool = False
    # v4 (P1-2) — what the qa was actually grounded in:
    # {"hashes": {path: indexed_file_hash}} taken from the SEARCH RESULTS
    # (the index's content fingerprint at retrieval time — not the
    # working tree at write time, which may be ahead of the index). The
    # revalidation projection compares these against HEAD content.
    # None → legacy timestamp fallback.
    anchor_evidence: dict | None = None
    # v6 (2026-09-12) — what the turn ACTED ON:
    # {"session":..., "branch":..., "head":..., "files":[...]}.
    # Identity, not telemetry. Two turns whose wording is the same but
    # whose branch/commit/files do not intersect did different work, and
    # supersession must not treat the later one as an update of the
    # earlier (`memory/supersession._artifacts`). Every key is optional —
    # absence means "unknown", never "different".
    worked_on: dict | None = None
    # v7 (2026-12-16) — decision records only: what was decided, on what
    # proposal (memory/decision_title.py). The question of a decision is
    # an approval ("응 진행해") and matches nothing a later question asks.
    title: str | None = None


def is_enabled() -> bool:
    """Return True unless the user explicitly opted out.

    Default-on keeps the Memory Layer's compounding-quality loop alive for
    new users without configuration. The opt-out values below are the
    same ones accepted by every CLI flag in this codebase.
    """
    val = os.environ.get(ENV_TOGGLE, "").strip().lower()
    if val in {"0", "false", "no", "off"}:
        return False
    return True


def is_sensitive_query(query: str) -> bool:
    """True when the query looks like it carries a secret.

    False positives here are harmless (the query just isn't logged); false
    negatives leak a secret into a markdown file that may land in git.
    Bias the regex toward over-matching — password-adjacent language is
    not worth memorializing anyway.
    """
    return bool(query and _SENSITIVE_QUERY_RE.search(query))


def _hash_query(query: str) -> str:
    """Short, stable identifier for a query. 8 hex chars → 4B collision space."""
    return hashlib.sha256(query.encode("utf-8")).hexdigest()[:8]


def _truncate(text: str | None, limit: int = _SNIPPET_MAX_CHARS) -> str:
    if not text:
        return ""
    flat = text.replace("\n", " ").replace("\r", " ").strip()
    if len(flat) <= limit:
        return flat
    return flat[:limit].rstrip() + "…"


def _truncate_answer_excerpt(text: str | None, limit: int = _ANSWER_EXCERPT_MAX_CHARS) -> str:
    """Bound final-answer memory while preserving paragraph/sentence boundaries."""
    if not text:
        return ""
    clean = text.replace("\r", "").strip()
    if len(clean) <= limit:
        return clean
    window = clean[:limit]
    cut = max(window.rfind("\n\n"), window.rfind(". "), window.rfind("。"), window.rfind("다. "))
    if cut >= int(limit * 0.6):
        window = window[: cut + 1]
    return window.rstrip() + "…"


def _yaml_escape(value: str) -> str:
    """Minimal YAML escaping for double-quoted scalars."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _resolve_project_root(
    cwd: str | None,
    project_infos: Iterable[Any] | None = None,
) -> Path | None:
    """Pick the directory that should own this log entry.

    Priority:

    1. registered project whose path contains cwd;
    2. nearest git/worktree root;
    3. nearest existing ``.hybrid-search`` root;
    4. None.

    Never fall back to arbitrary ``cwd``. Stop/UserPromptSubmit hooks can fire
    while an agent is working in a nested data folder; creating a fresh
    ``.hybrid-search`` there pollutes user content.
    ``project_infos`` is an iterable of objects with a ``.path`` attribute
    (matches ``ProjectInfo``) — kept loosely typed so we don't import it here.
    """
    if cwd:
        try:
            cwd_path = Path(cwd).resolve()
        except (OSError, ValueError):
            return None

        if project_infos:
            for pinfo in project_infos:
                try:
                    project_path = Path(pinfo.path).resolve()
                except (OSError, ValueError, AttributeError):
                    continue
                try:
                    cwd_path.relative_to(project_path)
                    return project_path
                except ValueError:
                    pass

        git_root = _find_ancestor_with(cwd_path, ".git")
        if git_root is not None:
            return git_root

        memory_root = _find_ancestor_with(cwd_path, ".hybrid-search")
        if memory_root is not None:
            return memory_root

    return None


def _find_ancestor_with(start: Path, marker: str) -> Path | None:
    """Return nearest ancestor containing ``marker`` file/dir."""
    for path in (start, *start.parents):
        if (path / marker).exists():
            return path
    return None


def _format_record(record: QARecord) -> str:
    """Render record as YAML frontmatter + markdown body."""
    ts_iso = record.timestamp.isoformat(timespec="seconds")
    lines = [
        "---",
        f'query: "{_yaml_escape(record.query)}"',
    ]
    if record.title:
        lines.append(f'title: "{_yaml_escape(_flat_title(record.title))}"')
    lines += [
        f"query_type: {record.query_type}",
        f"effective_bm25_weight: {record.effective_bm25_weight}",
        f"query_time_ms: {record.query_time_ms}",
        f"total_chunks_searched: {record.total_chunks_searched}",
        f"timestamp: {ts_iso}",
        f"result_count: {len(record.results)}",
    ]
    if record.trigger:
        lines.append(f"trigger: {record.trigger}")
    if record.tools_used:
        tools_str = ", ".join(f'"{_yaml_escape(t)}"' for t in record.tools_used)
        lines.append(f"tools_used: [{tools_str}]")
    if record.answer_chars is not None:
        lines.append(f"answer_chars: {record.answer_chars}")
    if record.answer_excerpt:
        lines.append(f"answer_excerpt_chars: {len(record.answer_excerpt)}")
    if record.client:
        lines.append(f"client: {record.client}")
    if record.degraded:
        lines.append("degraded: true")
    if record.memory_type:
        lines.append(f"memory_type: {record.memory_type}")
    if record.verification:
        lines.append(f"verification: {record.verification}")
    if record.worked_on:
        w = record.worked_on
        for key in ("session", "branch", "head"):
            if w.get(key):
                lines.append(f'{key}: "{_yaml_escape(str(w[key]))}"')
        if w.get("files"):
            joined = ", ".join(f'"{_yaml_escape(f)}"' for f in w["files"])
            lines.append(f"touched: [{joined}]")
    if record.anchor_evidence and record.anchor_evidence.get("hashes"):
        import json as _json
        # The algo marker versions the hash semantics: "index" = the
        # scanner's content fingerprint (compute_content_hash), taken
        # from the search results themselves. Readers must ignore
        # evidence whose algo they don't recognise.
        lines.append("anchor_hash_algo: index")
        # Single-quoted so the JSON's double quotes survive the
        # frontmatter reader's quote stripping.
        lines.append(
            "anchor_hashes: '"
            + _json.dumps(record.anchor_evidence["hashes"], ensure_ascii=False)
            + "'"
        )
    lines += [
        "---",
        "",
        f"# Q: {record.query}",
        "",
    ]
    if record.title:
        # In the body too: the indexer hashes markdown WITHOUT frontmatter,
        # so a title that lived only up there would never reach the index
        # when added to an existing record.
        lines += [f"{TITLE_BODY_PREFIX}{_flat_title(record.title)}", ""]
    lines += [
        f"- **query_type**: {record.query_type}",
        f"- **bm25_weight**: {record.effective_bm25_weight}",
        f"- **time**: {record.query_time_ms} ms",
        f"- **chunks_searched**: {record.total_chunks_searched}",
    ]
    if record.trigger:
        lines.append(f"- **trigger**: {record.trigger}")
    if record.tools_used:
        lines.append(f"- **tools**: {', '.join(record.tools_used)}")
    if record.answer_chars is not None:
        lines.append(f"- **answer_chars**: {record.answer_chars}")
    if record.answer_excerpt:
        lines.append(f"- **answer_excerpt_chars**: {len(record.answer_excerpt)}")
    if record.client:
        lines.append(f"- **client**: {record.client}")
    if record.answer_excerpt:
        lines += [
            "",
            "## Answer excerpt",
            "",
            record.answer_excerpt,
        ]
    lines += [
        "",
        "## Top results",
        "",
    ]
    if not record.results:
        lines.append("_(no results)_")
    for idx, r in enumerate(record.results, start=1):
        chunk_id = r.get("chunk_id", "?")
        path = r.get("file_path", "?")
        start = r.get("start_line")
        end = r.get("end_line")
        name = r.get("name") or r.get("qualified_name") or ""
        loc = f":{start}-{end}" if start and end else ""
        snippet = _truncate(r.get("snippet") or r.get("content"))
        header = f"### {idx}. `{path}{loc}`"
        if name:
            header += f" — {name}"
        lines.append(header)
        lines.append(f"- chunk_id: `{chunk_id}`")
        if snippet:
            lines.append("")
            lines.append(f"> {snippet}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


TITLE_BODY_PREFIX = "**결정**: "


def _flat_title(title: str) -> str:
    """One line, always — the frontmatter reader is line-based."""
    return " ".join(title.split())


def _write_atomic(target: Path, content: str) -> None:
    """Write then rename — avoids partial reads if another process tails the dir."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(target)


def _build_path(root: Path, ts: datetime, query_hash: str) -> Path:
    """``<root>/.hybrid-search/qa/YYYY/MM/<HHMMSS>-<hash>.md``."""
    return (
        root
        / ".hybrid-search"
        / "qa"
        / f"{ts.year:04d}"
        / f"{ts.month:02d}"
        / f"{ts.strftime('%d-%H%M%S')}-{query_hash}.md"
    )


def _persist(record: QARecord) -> Path | None:
    """Serialize and write the record. Returns the file path or None on failure."""
    try:
        query_hash = _hash_query(record.query)
        path = _build_path(record.project_root, record.timestamp, query_hash)
        content = _format_record(record)
        _write_atomic(path, content)
        return path
    except Exception as exc:  # pragma: no cover — logged, never raised
        logger.debug("qa_log write failed: %s", exc)
        return None


def record(
    *,
    query: str,
    response: Any,
    cwd: str | None,
    project_infos: Iterable[Any] | None = None,
    async_write: bool = True,
    trigger: str = "mcp_tool",
) -> Path | None:
    """Record a hybrid_search response to disk (fire-and-forget).

    Contract:
    - Returns immediately when the toggle is off.
    - Never raises; failures are logged at DEBUG.
    - When ``async_write`` is True (default), disk I/O happens on a daemon
      thread so the hot search path is untouched.
    - When ``async_write`` is False (used by tests), returns the file path.
    - ``trigger`` is persisted in the frontmatter (``mcp_tool`` /
      ``user_prompt_submit``) so downstream analytics can tell which
      code path produced the record.
    """
    if not is_enabled():
        return None
    if is_sensitive_query(query):
        # Never persist secrets to disk. The search still runs and returns
        # normally to the caller; we just don't immortalize the query.
        return None
    from hybrid_search.memory.quality import is_harness_noise, is_junk_query

    # Harness debris is never a question, whichever path wrote it. Before
    # this gate, a `<task-notification>` body arriving through the pre-fetch
    # went into the corpus and came back as a quoted memory hit (2026-09-05).
    if is_harness_noise(query):
        return None
    # The rest of the junk filter describes a *user prompt* — too short, a
    # bare path, a divider. It applies to the pre-fetch, whose query is the
    # prompt itself, but not to the MCP tool path, where a deliberate
    # three-character search is a legitimate thing to remember.
    if trigger == "user_prompt_submit" and is_junk_query(query):
        return None

    try:
        root = _resolve_project_root(cwd, project_infos)
        if root is None:
            return None

        # Flatten the response to plain dicts so the writer thread doesn't
        # keep references to live search objects.
        raw_results = getattr(response, "results", []) or []
        results_payload: list[dict[str, Any]] = []
        for r in raw_results[:_MAX_RESULTS]:
            results_payload.append({
                "chunk_id": getattr(r, "chunk_id", None),
                "file_path": getattr(r, "file_path", None),
                "project": getattr(r, "project", None),
                "name": getattr(r, "name", None),
                "qualified_name": getattr(r, "qualified_name", None),
                "node_type": getattr(r, "node_type", None),
                "start_line": getattr(r, "start_line", None),
                "end_line": getattr(r, "end_line", None),
                "snippet": getattr(r, "snippet", None),
                "indexed_file_hash": getattr(r, "indexed_file_hash", None),
            })

        from hybrid_search.memory import memory_types

        mtype, verification = memory_types.classify(
            query=query, answer_excerpt=None, trigger=trigger,
        )
        # Anchor evidence = the index content hashes the search RESULTS
        # actually carried (round-2 review: hashing the working tree here
        # records what the disk looked like, not what the qa was grounded
        # in — and the git subprocesses blocked the hot path). Zero
        # subprocess calls: the hashes rode in on the results.
        # Only SOURCE-GROUNDED results anchor (round-2 final P0):
        # qa_log/conv_turn/commit/memory lanes live at virtual paths that
        # git HEAD never contains — anchoring on them would flag every
        # recall-of-a-recall as deleted on the next reindex. Each anchor
        # keeps its project so the projection never compares another
        # project's path against this repo's HEAD.
        from hybrid_search.memory.revalidation import is_source_anchor

        anchor_hashes: dict[str, dict[str, str]] = {}
        for r in results_payload:
            p, h = r.get("file_path"), r.get("indexed_file_hash")
            if not (p and h) or p in anchor_hashes:
                continue
            if not is_source_anchor(r.get("node_type"), p):
                continue
            entry: dict[str, str] = {"h": h}
            if r.get("project"):
                entry["p"] = r["project"]
            anchor_hashes[p] = entry
            if len(anchor_hashes) >= 3:
                break
        evidence = {"hashes": anchor_hashes} if anchor_hashes else None
        rec = QARecord(
            query=query,
            query_type=getattr(response, "query_type", "UNKNOWN"),
            effective_bm25_weight=float(getattr(response, "effective_bm25_weight", 0.0)),
            query_time_ms=float(getattr(response, "query_time_ms", 0.0)),
            total_chunks_searched=int(getattr(response, "total_chunks_searched", 0)),
            results=results_payload,
            timestamp=datetime.now(timezone.utc),
            project_root=root,
            trigger=trigger,
            memory_type=mtype,
            verification=verification,
            anchor_evidence=evidence,
            degraded=bool(getattr(response, "degraded", False)),
        )
    except Exception as exc:  # pragma: no cover
        logger.debug("qa_log prepare failed: %s", exc)
        return None

    if async_write:
        threading.Thread(target=_persist, args=(rec,), daemon=True).start()
        return None
    return _persist(rec)


# Dedup window for Stop-hook writes. When the hybrid_search MCP tool already
# saved a record ≤ this many seconds ago with the same query hash, Stop hook
# skips to avoid double-persistence of the same turn.
_DEDUP_WINDOW_SECONDS = 5


# Near-duplicate window for turn saves: a re-asked question inside this
# window refreshes nothing — the earlier entry already serves recall, and a
# second copy only adds gap-collapsing noise to the index.
_NEAR_DUP_WINDOW_DAYS = 7
_NEAR_DUP_JACCARD = 0.85
_NEAR_DUP_SCAN_CAP = 200


def _near_dup_qa_exists(
    project_root: Path, query: str, *, incoming_has_answer: bool = False,
) -> bool:
    """True when a recent qa entry asks (nearly) the same question AND
    already carries at least as much information as the incoming record.

    Token-Jaccard on the frontmatter query — no embeddings, so it is cheap
    enough for the fire-and-forget hook path. Scans newest-first, capped.

    The asymmetry matters (2026-07 Mac-mini E2E, F4): the prompt-submit
    prefetch writes a question+results record FIRST; the Stop hook's
    answer-bearing record for the same query then looked like a near-dup
    and was silently dropped — so the corpus knew what was ASKED but
    never what was ANSWERED, which is the half the cross-agent handoff
    actually needs. An answer-bearing incoming record is only suppressed
    by a dup that also has an answer.
    """
    from hybrid_search.memory import quality, reader

    tokens = quality.query_tokens(query)
    if not tokens:
        return False
    now = datetime.now(timezone.utc)
    scanned = 0
    try:
        for idx in reader.iter_qa_indexes(project_root):
            scanned += 1
            if scanned > _NEAR_DUP_SCAN_CAP:
                break
            if idx.timestamp is not None:
                age_days = (now - idx.timestamp).total_seconds() / 86400.0
                if age_days > _NEAR_DUP_WINDOW_DAYS:
                    break  # newest-first: everything after is older
            if quality.jaccard(tokens, quality.query_tokens(idx.query)) >= _NEAR_DUP_JACCARD:
                if incoming_has_answer and not (idx.answer_excerpt_chars or 0):
                    continue  # question-only dup must not eat the answer
                return True
    except Exception:  # pragma: no cover — never block a save on read errors
        return False
    return False


def _recent_qa_hash_exists(
    project_root: Path,
    query_hash: str,
    within_seconds: int | None = None,
    *,
    incoming_has_answer: bool = False,
) -> bool:
    """True when a qa file with the given hash was written in the last N seconds.

    Cheap directory scan — qa dirs are small (at most thousands of entries
    even on very active projects; auto-prune caps at 2000). Skips the scan
    silently if the qa dir doesn't exist. Same F4 asymmetry as the
    near-dup check: a question-only record inside the window must not
    suppress the answer-bearing record for the same turn.
    """
    # Read the module constant at call time so it stays one knob — a default
    # argument would bind at import and silently ignore any later change.
    if within_seconds is None:
        within_seconds = _DEDUP_WINDOW_SECONDS
    qa_root = project_root / ".hybrid-search" / "qa"
    if not qa_root.is_dir():
        return False
    try:
        now_ts = datetime.now(timezone.utc).timestamp()
    except Exception:
        return False
    threshold = now_ts - within_seconds
    for year in qa_root.iterdir():
        if not year.is_dir() or not year.name.isdigit():
            continue
        for month in year.iterdir():
            if not month.is_dir() or not month.name.isdigit():
                continue
            for md in month.glob(f"*-{query_hash}.md"):
                try:
                    if md.stat().st_mtime >= threshold:
                        if incoming_has_answer:
                            try:
                                head = md.read_text(encoding="utf-8")[:2000]
                            except OSError:
                                head = ""
                            if "answer_excerpt_chars:" not in head:
                                continue  # question-only — don't eat the answer
                        return True
                except OSError:
                    continue
    return False


def record_turn(
    *,
    query: str,
    cwd: str | None,
    tools_used: Iterable[str] = (),
    answer_chars: int | None = None,
    answer_excerpt: str | None = None,
    trigger: str = "stop_hook",
    project_infos: Iterable[Any] | None = None,
    async_write: bool = False,
    dedup: bool = True,
    client: str | None = None,
    worked_on: dict | None = None,
    proposal: str | None = None,
) -> Path | None:
    """Persist a conversation turn that did NOT go through the MCP tool.

    Called by the Claude Code Stop hook so every turn — including those
    where Claude only used Grep/Read/Bash — ends up in qa_log. Uses a
    short dedup window against the MCP tool's save path so turns that DID
    also fire the MCP don't end up double-saved.

    Never raises.
    """
    if not is_enabled():
        return None
    if is_sensitive_query(query):
        return None
    from hybrid_search.memory.quality import is_junk_query

    if is_junk_query(query):
        return None
    try:
        root = _resolve_project_root(cwd, project_infos)
        if root is None:
            return None

        excerpt = _truncate_answer_excerpt(answer_excerpt)
        if excerpt and is_sensitive_query(excerpt):
            excerpt = None
        has_answer = bool(excerpt and excerpt.strip())

        if dedup and _recent_qa_hash_exists(
            root, _hash_query(query), incoming_has_answer=has_answer,
        ):
            return None
        if dedup and _near_dup_qa_exists(
            root, query, incoming_has_answer=has_answer,
        ):
            return None

        from hybrid_search.memory import memory_types

        mtype, verification = memory_types.classify(
            query=query,
            answer_excerpt=excerpt,
            tools_used=tuple(tools_used),
            trigger=trigger,
            client=client,
        )
        rec = QARecord(
            query=query,
            query_type="TURN",
            effective_bm25_weight=0.0,
            query_time_ms=0.0,
            total_chunks_searched=0,
            results=[],
            timestamp=datetime.now(timezone.utc),
            project_root=root,
            trigger=trigger,
            tools_used=tuple(tools_used),
            answer_chars=answer_chars,
            answer_excerpt=excerpt,
            client=client,
            memory_type=mtype,
            verification=verification,
            worked_on=worked_on,
            title=_decision_title(mtype, excerpt, proposal),
        )
    except Exception as exc:  # pragma: no cover
        logger.debug("qa_log record_turn prepare failed: %s", exc)
        return None

    if async_write:
        threading.Thread(target=_persist, args=(rec,), daemon=True).start()
        return None
    return _persist(rec)


def _decision_title(mtype: str, excerpt: str | None, proposal: str | None) -> str | None:
    """Title for decision records; None for every other kind."""
    if mtype != "decision":
        return None
    from hybrid_search.memory import decision_title

    title = decision_title.build_title(excerpt, proposal)
    if title and is_sensitive_query(title):
        return None
    return title
