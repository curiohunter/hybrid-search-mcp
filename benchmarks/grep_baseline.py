"""The cheapest alternative to a memory layer: grep what is already on disk.

`run_conv_bench.py` asks whether hybrid_search surfaces the text that answers
a "why did we decide X" question. This runner asks the same of an agent that
has no memory layer at all and simply greps the raw record — Claude Code
transcripts and ``git log`` — with the words of the question. Same gold set,
same budget (top K units), same scoring (an ``any_of`` phrase verbatim,
case-sensitive, in a returned unit), so the two numbers are directly comparable.

    python benchmarks/grep_baseline.py --gold <gold.json> --out <result.json>
    python benchmarks/grep_baseline.py --gold <...> --with-docs   # + repo *.md

How it ranks, kept deliberately mechanical so nobody tunes it after seeing
results:

- **Terms**: the question split on whitespace and punctuation, one common
  Korean particle stripped from each word's end (never below two characters),
  words shorter than two characters and ``STOPWORDS`` dropped. Terms match
  case-insensitively, as ``grep -i`` would.
- **Units**: one message content block — an assistant or user text block, or a
  tool result's text — from a main-session transcript (sub-agent files and
  ``isSidechain`` lines excluded; the JSON envelope never counts). One commit
  (subject + body). With ``--with-docs``, one markdown file.
- **Score**: distinct terms present. Ties go to the most recent unit (all
  times UTC), then to the larger unit id, so a rerun ranks identically.
  Units with no term never rank.

Each row also records ``ceiling``: whether any unit of the corpus holds an
answer phrase at all, under the same matching. A miss with ``ceiling`` false
is "never recorded", not "not found".

Transcripts are read one line at a time and all questions are scored in one
pass; only each question's top K (scores and ids, not texts) stays in memory.
The gold set and results are **not committed** — they quote the corpus.
"""

from __future__ import annotations

import argparse
import heapq
import json
import re
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from hybrid_search.index.transcript_source import claude_slug_for  # noqa: E402

PARTICLES = sorted(
    ["으로", "에서", "에게", "하고", "이랑", "까지", "부터", "처럼", "보다", "은", "는",
     "이", "가", "을", "를", "에", "의", "도", "로", "와", "과", "랑", "야", "지", "요"],
    key=len,
    reverse=True,
)
STOPWORDS = frozenset(
    "왜 뭐 뭐야 뭐였지 뭘로 뭘 어떻게 어디 어디서 언제 했지 했었지 하기로 했어 거야 건데 그거 이거 "
    "그럼 근데 있어 있나 없나 되나 이유 이유가 결론 결국 나중에 다시 아니면 하는 했던 했다던데 "
    "what why how when where which did does the was were and for with".split()
)
_SPLIT_RE = re.compile(r"[\s\.,!?？·/()「」『』\"'“”‘’:;~\[\]{}<>]+")


def query_terms(question: str) -> list[str]:
    """Words of the question an agent would plausibly grep for."""
    terms: list[str] = []
    for raw in _SPLIT_RE.split(question.lower()):
        word = raw
        for p in PARTICLES:
            if word.endswith(p) and len(word) - len(p) >= 2:
                word = word[: -len(p)]
                break
        if len(word) >= 2 and word not in STOPWORDS and raw not in STOPWORDS and word not in terms:
            terms.append(word)
    return terms


def utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%S")


@dataclass
class Board:
    """One question's running top-K: (score, recency, unit_id, answered, size)."""

    terms: list[str]
    phrases: list[str]
    k: int
    heap: list[tuple[int, str, str, bool, int]] = field(default_factory=list)
    ceiling: bool = False

    def offer(self, text: str, low: str, recency: str, unit_id: str) -> None:
        answered = any(p in text for p in self.phrases)
        self.ceiling = self.ceiling or answered
        score = sum(1 for t in self.terms if t in low)
        if score == 0:
            return
        item = (score, recency, unit_id, answered, len(text))
        if len(self.heap) < self.k:
            heapq.heappush(self.heap, item)
        elif item[:3] > self.heap[0][:3]:
            heapq.heapreplace(self.heap, item)

    def ranked(self) -> list[tuple[int, str, str, bool, int]]:
        return sorted(self.heap, key=lambda x: x[:3], reverse=True)


def _block_texts(content) -> Iterator[str]:
    """The text of each content block: text, or a tool result's text."""
    if isinstance(content, str):
        yield content
        return
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            yield block["text"]
        elif kind == "tool_result":
            inner = block.get("content")
            if isinstance(inner, str):
                yield inner
            elif isinstance(inner, list):
                yield "\n".join(
                    b.get("text", "") for b in inner
                    if isinstance(b, dict) and isinstance(b.get("text"), str)
                )


def transcript_units(path: Path) -> Iterator[tuple[str, str, str]]:
    """(text, utc timestamp, unit id) per content block, one line at a time."""
    with path.open("rb") as fh:
        for n, raw in enumerate(fh):
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("isSidechain"):
                continue
            msg = rec.get("message")
            if not isinstance(msg, dict):
                continue
            ts = (rec.get("timestamp") or "")[:19]
            for b, text in enumerate(_block_texts(msg.get("content"))):
                if text:
                    yield text, ts, f"conv:{path.stem[:8]}:{n:06d}:{b}"


def scan_transcripts(boards: list[Board], project_path: str) -> int:
    root = Path.home() / ".claude" / "projects" / claude_slug_for(Path(project_path))
    files = [p for p in sorted(root.glob("*.jsonl")) if not p.name.startswith("agent-")]
    for path in files:
        try:
            for text, ts, uid in transcript_units(path):
                low = text.lower()
                for b in boards:
                    b.offer(text, low, ts, uid)
        except OSError as exc:
            print(f"skip {path.name}: {exc}", file=sys.stderr)
    return len(files)


def git_commits(project_path: str) -> Iterator[tuple[str, str, str]]:
    """(subject + body, utc timestamp, sha) per commit, streamed."""
    proc = subprocess.Popen(
        ["git", "-C", project_path, "log", "--all", "--format=%H%x00%at%x00%s%n%b%x1e"],
        stdout=subprocess.PIPE,
    )
    assert proc.stdout is not None
    buf = b""
    for chunk in iter(lambda: proc.stdout.read(1 << 16), b""):
        buf += chunk
        *records, buf = buf.split(b"\x1e")
        for rec in records:
            parts = rec.strip(b"\n").split(b"\x00", 2)
            if len(parts) != 3:
                continue
            sha, epoch, body = parts
            yield body.decode("utf-8", "replace"), utc_iso(int(epoch)), sha.decode()[:9]
    if proc.wait() != 0:
        raise RuntimeError(f"git log failed in {project_path} (exit {proc.returncode})")


def scan_git(boards: list[Board], project_path: str) -> int:
    count = 0
    for text, ts, sha in git_commits(project_path):
        low = text.lower()
        for b in boards:
            b.offer(text, low, ts, f"commit:{sha}")
        count += 1
    if count == 0:
        print(f"WARNING: no commits read from {project_path}", file=sys.stderr)
    return count


def scan_docs(boards: list[Board], project_path: str) -> int:
    root = Path(project_path)
    files = [p for pat in ("docs/**/*.md", ".claude/**/*.md") for p in root.glob(pat)]
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            mtime = utc_iso(path.stat().st_mtime)
        except OSError:
            continue
        low = text.lower()
        for b in boards:
            b.offer(text, low, mtime, f"doc:{path.relative_to(root)}")
    return len(files)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gold", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--with-docs", action="store_true")
    args = ap.parse_args()

    gold = json.loads(Path(args.gold).read_text(encoding="utf-8"))
    project = gold["project_path"]
    queries = gold["queries"]
    boards = [Board(query_terms(q["query"]), list(q["any_of"]), args.limit) for q in queries]

    n_conv = scan_transcripts(boards, project)
    n_git = scan_git(boards, project)
    n_docs = scan_docs(boards, project) if args.with_docs else 0

    rows = []
    for q, b in zip(queries, boards):
        ranked = b.ranked()
        hit = next((i for i, r in enumerate(ranked, 1) if r[3]), None)
        rows.append({
            "id": q["id"],
            "source": q.get("source", ""),
            "terms": b.terms,
            "answered": hit is not None,
            "first_hit_rank": hit,
            "ceiling": b.ceiling,
            "top": [{"unit": r[2], "score": r[0], "answered": r[3], "chars": r[4]} for r in ranked],
            "top_chars": sum(r[4] for r in ranked),
        })
        print(f"{'✓' if hit else '✗'} [{q['id']}] rank={hit or '-'} "
              f"ceiling={'y' if b.ceiling else 'n'} terms={len(b.terms)}", flush=True)

    n = len(rows) or 1
    report = {
        "label": "grep baseline" + (" + docs" if args.with_docs else ""),
        "corpus": {"transcripts": n_conv, "commits": n_git, "docs": n_docs},
        "rules": {"particles": PARTICLES, "stopwords": sorted(STOPWORDS), "limit": args.limit},
        "answer_found": sum(r["answered"] for r in rows) / n,
        "ceiling": sum(r["ceiling"] for r in rows) / n,
        "n": len(rows),
        "rows": rows,
    }
    Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"answer_found {report['answer_found']:.3f}  ceiling {report['ceiling']:.3f} "
          f"(n={len(rows)}) → {args.out}")


if __name__ == "__main__":
    main()
