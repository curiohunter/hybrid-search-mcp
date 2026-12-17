"""One-line titles for decision records — what was decided, and on what proposal.

A decision record's question is the user's approval: "응 진행해", "1번으로
해", "응 그걸로 해". On the 2026-12-16 valuein corpus 56 of 74 decision
records had a question of twenty characters or less, so the record's title
said nothing a later "그때 왜 그렇게 정했지?" could match. The substance
lives in two places the record already has access to at save time:

- the assistant message the user was answering — the proposal, which
  usually states what and why and ends on the question being approved;
- the first sentence of the answer — what was actually done.

The title joins the two, deterministically. No LLM call: the embedding
backend may have no chat model, and decision records quote real people,
so sending them to an outside model is the owner's decision, not ours.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterator

from hybrid_search.memory.qa_log import TITLE_BODY_PREFIX, is_sensitive_query

ANSWER_HEAD_MAX = 120
PROPOSAL_MAX = 240
# A question paragraph shorter than this ("1번으로 갈까요?") names an option
# without saying what it is; the paragraph before it usually does.
_SHORT_QUESTION_PARA = 60

_SENTENCE_END_RE = re.compile(r"(?<=[.!?。])\s+")
_QUESTION_RE = re.compile(r"[?？]|까요|할까|될까|좋을까")
_SKIP_LINE_RE = re.compile(r"^\s*(?:#|```|\||- \*\*\w+\*\*:)")


def _flatten(text: str) -> str:
    return " ".join(text.split())


def answer_head(excerpt: str | None) -> str:
    """First prose sentence of the answer, bounded."""
    for para in re.split(r"\n\s*\n", excerpt or ""):
        lines = [ln for ln in para.splitlines() if ln.strip() and not _SKIP_LINE_RE.match(ln)]
        if not lines:
            continue
        flat = _flatten(" ".join(lines)).lstrip("-*> ")
        if not flat:
            continue
        first = _SENTENCE_END_RE.split(flat, maxsplit=1)[0].strip()
        return first[:ANSWER_HEAD_MAX].rstrip()
    return ""


def proposal_core(text: str | None) -> str:
    """The paragraph holding the proposal's last question, bounded.

    Falls back to the last paragraph when nothing reads as a question. Keeps
    the END when clipping: the question being approved is at the end.
    """
    paras = [p for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    if not paras:
        return ""
    idx = len(paras) - 1
    for i in range(len(paras) - 1, -1, -1):
        if _QUESTION_RE.search(paras[i]):
            idx = i
            break
    core = _flatten(paras[idx])
    if len(core) < _SHORT_QUESTION_PARA and idx > 0:
        core = _flatten(paras[idx - 1]) + " " + core
    if len(core) > PROPOSAL_MAX:
        core = "…" + core[-PROPOSAL_MAX:].lstrip()
    return core


def build_title(answer_excerpt: str | None, proposal: str | None) -> str | None:
    """``{what was done} ← {what was proposed}``; None when both are empty."""
    head = answer_head(answer_excerpt)
    core = proposal_core(proposal)
    if head and core:
        return f"{head} ← {core}"
    return head or core or None


# ── backfill: find the proposal in the session transcript ─────────────


def find_transcript(session_id: str, claude_root: Path | None = None) -> Path | None:
    """The session's transcript, under whichever project slug holds it.

    Claude Code changed how it encodes ``_`` in the slug once, so one
    project's sessions can live under two directories.
    """
    if not session_id or "/" in session_id or ".." in session_id:
        return None
    root = claude_root or (Path.home() / ".claude" / "projects")
    if not root.is_dir():
        return None
    for slug_dir in root.iterdir():
        candidate = slug_dir / f"{session_id}.jsonl"
        if candidate.is_file():
            return candidate
    return None


def iter_approvals(transcript: Path) -> Iterator[tuple[str, str, str]]:
    """Yield ``(prompt, timestamp, proposal)`` for every genuine user prompt.

    ``proposal`` is the last assistant text block before the prompt (empty
    on the first prompt). Streams the file one line at a time.
    """
    from hybrid_search.index.transcript_source import (
        _claude_assistant_blocks,
        _claude_user_text,
        _iter_jsonl,
    )

    last_text = ""
    for rec in _iter_jsonl(transcript):
        rtype = rec.get("type")
        if rtype == "assistant":
            text, _ = _claude_assistant_blocks(rec)
            if text.strip():
                last_text = text
        elif rtype == "user":
            prompt = _claude_user_text(rec)
            if prompt is None:
                continue
            yield prompt, str(rec.get("timestamp") or ""), last_text
            last_text = ""


_FM_QUERY_RE = re.compile(r'^query: "(.*)"$', re.M)
_FM_SESSION_RE = re.compile(r'^session: "(.*)"$', re.M)
_FM_TS_RE = re.compile(r"^timestamp: (\S+)$", re.M)
_ANSWER_RE = re.compile(r"^## Answer excerpt\n\n(.*?)(?=\n## |\Z)", re.M | re.S)
# The Stop hook writes the record after the turn ends; a prompt older than
# the record by more than a working day is not the same turn.
_MATCH_WINDOW_SECONDS = 24 * 3600


def _unescape(value: str) -> str:
    return value.replace('\\"', '"').replace("\\\\", "\\")


def _parse_ts(value: str):
    from datetime import datetime, timezone

    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _pending_records(qa_dir: Path) -> list[tuple[Path, str, str, str, str]]:
    """(path, query, session, timestamp, answer) of untitled decision records."""
    out = []
    for path in sorted(qa_dir.rglob("*.md")):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        end = text.find("\n---", 4)
        if not text.startswith("---\n") or end < 0:
            continue
        head = text[:end]
        if "\nmemory_type: decision" not in head or TITLE_BODY_PREFIX in text[end:]:
            continue
        q, sid, ts = _FM_QUERY_RE.search(head), _FM_SESSION_RE.search(head), _FM_TS_RE.search(head)
        if not q or "\n# Q: " not in text[end:]:
            continue  # no body heading to hang the indexed title line on
        ans = _ANSWER_RE.search(text)
        out.append((
            path, _unescape(q.group(1)), sid.group(1) if sid else "",
            ts.group(1) if ts else "", ans.group(1).strip() if ans else "",
        ))
    return out


def _proposals_for(transcript: Path, recs: list) -> dict[Path, str]:
    """For each record, the proposal before the LAST matching prompt at or
    before it. One streaming pass over the transcript per session."""
    wanted: dict[str, list] = {}
    for path, query, _, ts, _ in recs:
        wanted.setdefault(query.strip(), []).append((path, _parse_ts(ts)))
    found: dict[Path, str] = {}
    for prompt, ts, proposal in iter_approvals(transcript):
        targets = wanted.get(prompt.strip())
        if not targets:
            continue
        p_dt = _parse_ts(ts)
        for path, rec_dt in targets:
            # No time on either side → no way to tell which "응 진행해" this
            # was. Attach nothing rather than a guess.
            if rec_dt is None or p_dt is None:
                continue
            gap = (rec_dt - p_dt).total_seconds()
            if gap < -120 or gap > _MATCH_WINDOW_SECONDS:
                continue
            found[path] = proposal
    return found


def _insert_title(path: Path, title: str) -> None:
    """Title in the frontmatter (once) and as a body line under ``# Q:``.

    The body line is the one that reaches the index: markdown is hashed
    without its frontmatter, so a frontmatter-only edit is never re-embedded.
    """
    flat = " ".join(title.split())
    text = path.read_text(encoding="utf-8")
    end = text.find("\n---", 4)
    if "\ntitle: " not in text[:end]:
        line = 'title: "' + flat.replace("\\", "\\\\").replace('"', '\\"') + '"'
        m = _FM_QUERY_RE.search(text)
        text = text[:m.end()] + "\n" + line + text[m.end():]
    q_at = text.find("\n# Q: ")
    if q_at >= 0:
        eol = text.find("\n", q_at + 1)
        eol = len(text) if eol < 0 else eol
        text = text[:eol] + "\n\n" + TITLE_BODY_PREFIX + flat + text[eol:]
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def backfill(project_root: Path, *, dry_run: bool = False,
             claude_root: Path | None = None) -> dict:
    """Title every untitled decision record under ``project_root``.

    Reads each session transcript once, streaming. Records whose transcript
    is gone get the answer's first sentence alone.
    """
    qa_dir = project_root / ".hybrid-search" / "qa"
    pending = _pending_records(qa_dir) if qa_dir.is_dir() else []
    by_session: dict[str, list] = {}
    for rec in pending:
        by_session.setdefault(rec[2], []).append(rec)

    stats = {"pending": len(pending), "titled": 0, "with_proposal": 0,
             "no_transcript": 0, "failed": 0, "samples": []}
    for sid, recs in by_session.items():
        transcript = find_transcript(sid, claude_root) if sid else None
        if transcript is None:
            stats["no_transcript"] += len(recs)
        proposals = _proposals_for(transcript, recs) if transcript else {}
        for path, query, _, ts, answer in recs:
            proposal = proposals.get(path, "")
            title = build_title(answer, proposal)
            if not title:
                continue
            if is_sensitive_query(title):
                continue
            stats["titled"] += 1
            stats["with_proposal"] += bool(proposal)
            if len(stats["samples"]) < 5:
                stats["samples"].append((query, title))
            if not dry_run:
                try:
                    _insert_title(path, title)
                except (OSError, UnicodeError):
                    stats["failed"] += 1
                    stats["titled"] -= 1
                    stats["with_proposal"] -= bool(proposal)
    return stats
