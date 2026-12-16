"""The grep baseline's ranking rule and readers. Fixtures are synthetic."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "benchmarks" / "grep_baseline.py"
_spec = importlib.util.spec_from_file_location("grep_baseline", _PATH)
gb = importlib.util.module_from_spec(_spec)
sys.modules["grep_baseline"] = gb
_spec.loader.exec_module(gb)


def _board(question: str, phrase: str, k: int = 2):
    return gb.Board(gb.query_terms(question), [phrase], k)


def _offer(board, text: str, ts: str, uid: str) -> None:
    board.offer(text, text.lower(), ts, uid)


def test_terms_drop_particles_and_question_words():
    assert gb.query_terms("결제 화면에서 환불 버튼을 숨긴 이유가 뭐였지?") == [
        "결제", "화면", "환불", "버튼", "숨긴",
    ]


def test_more_matching_terms_rank_first_and_ties_go_to_recent():
    b = _board("환불 버튼 숨긴 이유", "숨기기로 했다")
    _offer(b, "환불 얘기", "2026-01-01T00:00:00", "old-one-term")
    _offer(b, "환불 버튼 숨긴 건 숨기기로 했다", "2026-01-01T00:00:00", "three-terms")
    _offer(b, "환불 메모", "2026-02-01T00:00:00", "new-one-term")

    ranked = b.ranked()

    assert [r[2] for r in ranked] == ["three-terms", "new-one-term"]
    assert ranked[0][3] is True


def test_full_ties_break_on_unit_id_whatever_the_order():
    a, b = _board("환불", "x", k=1), _board("환불", "x", k=1)
    _offer(a, "환불", "2026-01-01T00:00:00", "u1")
    _offer(a, "환불", "2026-01-01T00:00:00", "u2")
    _offer(b, "환불", "2026-01-01T00:00:00", "u2")
    _offer(b, "환불", "2026-01-01T00:00:00", "u1")

    assert a.ranked() == b.ranked()


def test_ceiling_sees_an_answer_that_never_ranks():
    b = _board("환불 버튼", "숨기기로 했다")
    _offer(b, "전혀 다른 내용인데 숨기기로 했다", "2026-03-01T00:00:00", "unrelated")

    assert b.ranked() == []
    assert b.ceiling is True


def test_phrases_are_case_sensitive_terms_are_not():
    b = _board("Cache 정책", "Cache Layer")
    _offer(b, "the cache layer 정책", "2026-03-01T00:00:00", "lower")

    (top,) = b.ranked()
    assert top[0] == 2 and top[3] is False


def test_transcript_units_skip_envelope_and_sidechains(tmp_path, monkeypatch):
    monkeypatch.setattr(gb.Path, "home", lambda: tmp_path)
    d = tmp_path / ".claude" / "projects" / gb.claude_slug_for(Path("/p/my_proj"))
    d.mkdir(parents=True)
    lines = [
        {"type": "user", "cwd": "/p/환불", "timestamp": "2026-03-01T00:00:00Z",
         "message": {"role": "user", "content": "버튼 얘기"}},
        {"type": "assistant", "timestamp": "2026-03-01T00:00:01Z",
         "message": {"content": [{"type": "text", "text": "환불 버튼은 숨기기로 했다"}]}},
        {"type": "user", "timestamp": "2026-03-01T00:00:02Z", "message": {"content": [
            {"type": "tool_result", "content": [{"type": "text", "text": "환불 로그"}]}]}},
        {"type": "assistant", "isSidechain": True, "timestamp": "2026-03-01T00:00:03Z",
         "message": {"content": [{"type": "text", "text": "환불 버튼 사이드체인"}]}},
    ]
    (d / "s.jsonl").write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")
    (d / "agent-x.jsonl").write_text(
        json.dumps(lines[1], ensure_ascii=False) + "\n", encoding="utf-8")
    b = _board("환불 버튼", "숨기기로 했다", k=10)

    assert gb.scan_transcripts([b], "/p/my_proj") == 1
    ranked = b.ranked()
    # "버튼 얘기" scores 1 on its text alone: the envelope's cwd "환불" never counts.
    assert sorted((r[0], r[3]) for r in ranked) == [(1, False), (1, False), (2, True)]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                        "GIT_AUTHOR_DATE": "2026-03-01T09:00:00+09:00",
                        "GIT_COMMITTER_DATE": "2026-03-01T09:00:00+09:00",
                        "PATH": "/usr/bin:/bin:/opt/homebrew/bin"})


def test_git_commits_parse_across_buffer_boundaries_in_utc(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    big = "본문 " * 40_000  # > 64 KB, so one record spans several reads
    msg = tmp_path / "msg.txt"  # Linux caps one argv string at 128 KB: pass a file
    msg.write_text("첫 커밋\n\n" + big, encoding="utf-8")
    _git(repo, "commit", "-q", "--allow-empty", "-F", str(msg))
    _git(repo, "commit", "-q", "--allow-empty", "-m", "환불 버튼 숨김")

    commits = list(gb.git_commits(str(repo)))

    assert [c[0].splitlines()[0] for c in commits] == ["환불 버튼 숨김", "첫 커밋"]
    assert len(commits[1][0]) > 64_000
    assert {c[1] for c in commits} == {"2026-03-01T00:00:00"}


def test_git_failure_is_loud(tmp_path):
    with pytest.raises(RuntimeError):
        list(gb.git_commits(str(tmp_path / "not-a-repo")))
