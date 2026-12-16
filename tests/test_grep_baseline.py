"""The grep baseline's ranking rule. Fixtures are synthetic."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "benchmarks" / "grep_baseline.py"
_spec = importlib.util.spec_from_file_location("grep_baseline", _PATH)
gb = importlib.util.module_from_spec(_spec)
sys.modules["grep_baseline"] = gb
_spec.loader.exec_module(gb)


def _board(question: str, phrase: str, k: int = 2):
    return gb.Board(
        terms=[t.encode() for t in gb.query_terms(question)],
        phrases=[phrase.encode()],
        k=k,
        heap=[],
    )


def test_terms_drop_particles_and_question_words():
    assert gb.query_terms("결제 화면에서 환불 버튼을 숨긴 이유가 뭐였지?") == [
        "결제", "화면", "환불", "버튼", "숨긴",
    ]


def test_more_matching_terms_rank_first_and_ties_go_to_recent():
    b = _board("환불 버튼 숨긴 이유", "숨기기로 했다")
    b.offer("환불 얘기".encode(), "2026-01-01", "old-one-term")
    b.offer("환불 버튼 숨긴 건 숨기기로 했다".encode(), "2026-01-01", "three-terms")
    b.offer("환불 메모".encode(), "2026-02-01", "new-one-term")

    ranked = b.ranked()

    assert [r[2] for r in ranked] == ["three-terms", "new-one-term"]
    assert ranked[0][3] is True


def test_a_unit_with_no_term_never_ranks():
    b = _board("환불 버튼", "아무거나")
    b.offer("전혀 다른 내용".encode(), "2026-03-01", "unrelated")

    assert b.ranked() == []


def test_transcripts_are_found_by_the_claude_slug(tmp_path, monkeypatch):
    monkeypatch.setattr(gb.Path, "home", lambda: tmp_path)
    slug = gb.claude_slug("/p/my_proj")
    d = tmp_path / ".claude" / "projects" / slug
    d.mkdir(parents=True)
    (d / "s.jsonl").write_text(
        '{"timestamp":"2026-03-01T00:00:00Z","text":"환불 버튼은 숨기기로 했다"}\n',
        encoding="utf-8",
    )
    b = _board("환불 버튼", "숨기기로 했다")

    assert gb.scan_transcripts([b], "/p/my_proj") == 1
    assert b.ranked()[0][3] is True
