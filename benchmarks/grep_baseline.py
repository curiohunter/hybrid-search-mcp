"""The cheapest alternative to a memory layer: grep what is already on disk.

`run_conv_bench.py` asks whether hybrid_search surfaces the text that answers
a "why did we decide X" question. This runner asks the same of an agent that
has no memory layer at all and simply greps the raw record — Claude Code
transcripts and ``git log`` — with the words of the question. Same gold set,
same budget (top K units), same scoring (an ``any_of`` phrase verbatim in a
returned unit), so the two numbers are directly comparable.

    python benchmarks/grep_baseline.py --gold <gold.json> --out <result.json>
    python benchmarks/grep_baseline.py --gold <...> --with-docs   # + repo *.md

How it ranks, kept deliberately mechanical so nobody tunes it after seeing
results:

- **Terms**: the question split on whitespace and punctuation, a common Korean
  particle stripped from each word's end, words shorter than two characters
  and a small stoplist ("왜", "뭐였지", "how", "why" …) dropped.
- **Units**: one raw transcript line (exactly what ``grep`` prints — tool
  results included), one commit (subject + body), and with ``--with-docs`` one
  markdown file.
- **Score**: distinct terms present. Ties go to the most recent unit. Units
  with no term never rank.

Transcripts are read one line at a time, all questions scored in one pass;
nothing but each question's current top K (scores, not texts) stays in memory.
The gold set and results are **not committed** — they quote the corpus.
"""

from __future__ import annotations

import argparse
import heapq
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

_PARTICLES = sorted(
    ["으로", "에서", "에게", "하고", "이랑", "까지", "부터", "처럼", "보다", "은", "는",
     "이", "가", "을", "를", "에", "의", "도", "로", "와", "과", "랑", "야", "지", "요"],
    key=len,
    reverse=True,
)
_STOP = frozenset(
    "왜 뭐 뭐야 뭐였지 뭘로 뭘 어떻게 어디 어디서 언제 했지 했었지 하기로 했어 거야 건데 그거 이거 "
    "그럼 근데 있어 있나 없나 되나 이유 이유가 결론 결국 나중에 다시 아니면 하는 했던 했다던데 "
    "what why how when where which did does the was were and for with".split()
)
_SPLIT_RE = re.compile(r"[\s\.,!?？·/()「」『』\"'“”‘’:;~\[\]{}<>]+")
_TS_RE = re.compile(rb'"timestamp":"([^"]{19})')


def query_terms(question: str) -> list[str]:
    """Words of the question an agent would plausibly grep for."""
    terms: list[str] = []
    for raw in _SPLIT_RE.split(question.lower()):
        word = raw
        for p in _PARTICLES:
            if word.endswith(p) and len(word) - len(p) >= 2:
                word = word[: -len(p)]
                break
        if len(word) >= 2 and word not in _STOP and raw not in _STOP and word not in terms:
            terms.append(word)
    return terms


@dataclass
class Board:
    """One question's running top-K: (score, recency, unit_id, answered, size)."""

    terms: list[bytes]
    phrases: list[bytes]
    k: int
    heap: list[tuple[int, str, str, bool, int]]

    def offer(self, text: bytes, recency: str, unit_id: str) -> None:
        score = sum(1 for t in self.terms if t in text)
        if score == 0:
            return
        item = (score, recency, unit_id, any(p in text for p in self.phrases), len(text))
        if len(self.heap) < self.k:
            heapq.heappush(self.heap, item)
        elif item[:2] > self.heap[0][:2]:
            heapq.heapreplace(self.heap, item)

    def ranked(self) -> list[tuple[int, str, str, bool, int]]:
        return sorted(self.heap, key=lambda x: (x[0], x[1]), reverse=True)


def claude_slug(project_path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", project_path)


def scan_transcripts(boards: list[Board], project_path: str) -> int:
    root = Path.home() / ".claude" / "projects" / claude_slug(project_path)
    files = sorted(root.glob("*.jsonl"))
    for path in files:
        try:
            with path.open("rb") as fh:
                for n, line in enumerate(fh):
                    low = line.lower()
                    m = _TS_RE.search(line)
                    ts = m.group(1).decode() if m else ""
                    for b in boards:
                        b.offer(low, ts, f"conv:{path.stem[:8]}:{n}")
        except OSError as exc:
            print(f"skip {path.name}: {exc}", file=sys.stderr)
    return len(files)


def scan_git(boards: list[Board], project_path: str) -> int:
    proc = subprocess.Popen(
        ["git", "-C", project_path, "log", "--all", "--date=iso-strict",
         "--format=%H%x00%ad%x00%s%n%b%x1e"],
        stdout=subprocess.PIPE,
    )
    assert proc.stdout is not None
    count = 0
    buf = b""
    for chunk in iter(lambda: proc.stdout.read(1 << 16), b""):
        buf += chunk
        *records, buf = buf.split(b"\x1e")
        for rec in records:
            parts = rec.strip(b"\n").split(b"\x00", 2)
            if len(parts) != 3:
                continue
            sha, date, body = parts
            low = body.lower()
            for b in boards:
                b.offer(low, date.decode()[:19], f"commit:{sha.decode()[:9]}")
            count += 1
    proc.wait()
    return count


def scan_docs(boards: list[Board], project_path: str) -> int:
    root = Path(project_path)
    files = [p for pat in ("docs/**/*.md", ".claude/**/*.md") for p in root.glob(pat)]
    for path in files:
        try:
            text = path.read_bytes()
        except OSError:
            continue
        mtime = str(int(path.stat().st_mtime))
        for b in boards:
            b.offer(text.lower(), mtime, f"doc:{path.relative_to(root)}")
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
    boards = [
        Board(
            terms=[t.encode() for t in query_terms(q["query"])],
            phrases=[p.lower().encode() for p in q["any_of"]],
            k=args.limit,
            heap=[],
        )
        for q in queries
    ]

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
            "terms": [t.decode() for t in b.terms],
            "answered": hit is not None,
            "first_hit_rank": hit,
            "top": [{"unit": r[2], "score": r[0], "answered": r[3], "bytes": r[4]} for r in ranked],
            "top_bytes": sum(r[4] for r in ranked),
        })
        print(f"{'✓' if hit else '✗'} [{q['id']}] rank={hit or '-'} terms={len(b.terms)}",
              flush=True)

    n = len(rows) or 1
    report = {
        "label": "grep baseline" + (" + docs" if args.with_docs else ""),
        "corpus": {"transcripts": n_conv, "commits": n_git, "docs": n_docs},
        "answer_found": sum(r["answered"] for r in rows) / n,
        "n": len(rows),
        "rows": rows,
    }
    Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"answer_found {report['answer_found']:.3f} (n={len(rows)}) → {args.out}")


if __name__ == "__main__":
    main()
