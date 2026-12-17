"""Decision-record titles (2026-12-16) — synthetic data only."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from hybrid_search.hooks import _previous_assistant_text
from hybrid_search.memory import decision_title as dt
from hybrid_search.memory import qa_log

PROPOSAL = (
    "검사 결과를 정리했습니다.\n\n"
    "이 결과로 보면 2안이 맞습니다. 한 번에 맞힌 것만 바로 통과로 하고, "
    "다시 고른 것은 담당자 확인으로 남기는 방식입니다.\n\n"
    "2안으로 갈까요?"
)
ANSWER = "2안을 넣었습니다. 설정에 반영했고 모든 반에 같게 적용됩니다.\n\n- 세부 사항"


class TestBuildTitle:
    def test_joins_answer_head_and_question_paragraph(self):
        title = dt.build_title(ANSWER, PROPOSAL)
        assert title.startswith("2안을 넣었습니다.")
        # The short question paragraph pulls in the one that says what 2안 is.
        assert "다시 고른 것은 담당자 확인" in title
        assert title.endswith("2안으로 갈까요?")
        assert "\n" not in title

    def test_answer_only_when_no_proposal(self):
        assert dt.build_title(ANSWER, "") == "2안을 넣었습니다."

    def test_none_when_both_empty(self):
        assert dt.build_title("", None) is None

    def test_long_proposal_keeps_the_end(self):
        core = dt.proposal_core("가" * 500 + " 이대로 할까요?")
        assert len(core) <= dt.PROPOSAL_MAX + 1
        assert core.endswith("할까요?")

    def test_answer_head_skips_headings_and_metadata(self):
        excerpt = "## 요약\n\n- **query_type**: TURN\n\n실제 답입니다. 다음 문장."
        assert dt.answer_head(excerpt) == "실제 답입니다."


def _user(text: str, ts: str = "2026-01-02T00:00:00Z") -> dict:
    return {"type": "user", "timestamp": ts, "message": {"content": text}}


def _assistant(text: str) -> dict:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def _tool_result() -> dict:
    return {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}}


class TestPreviousAssistantText:
    def test_returns_text_before_prompt_across_tool_results(self):
        records = [_user("시작"), _assistant(PROPOSAL), _tool_result(), _user("응 진행해")]
        assert _previous_assistant_text(records, 3) == PROPOSAL

    def test_stops_at_previous_genuine_prompt(self):
        records = [_assistant("옛 글"), _user("다른 질문"), _user("응 진행해")]
        assert _previous_assistant_text(records, 2) == ""


class TestRecordTurnTitle:
    def _read(self, path: Path) -> str:
        return path.read_text(encoding="utf-8")

    def test_decision_record_gets_title(self, tmp_path: Path):
        (tmp_path / ".git").mkdir()
        path = qa_log.record_turn(
            query="응 진행해", cwd=str(tmp_path), answer_excerpt=ANSWER,
            proposal=PROPOSAL, dedup=False,
        )
        text = self._read(path)
        assert "memory_type: decision" in text
        title_line = next(ln for ln in text.splitlines() if ln.startswith("title: "))
        assert "2안을 넣었습니다." in title_line and "2안으로 갈까요?" in title_line

    def test_non_decision_record_has_no_title(self, tmp_path: Path):
        (tmp_path / ".git").mkdir()
        path = qa_log.record_turn(
            query="이 함수가 하는 일을 설명해줘", cwd=str(tmp_path),
            answer_excerpt=ANSWER, proposal=PROPOSAL, dedup=False,
        )
        assert "\ntitle: " not in self._read(path)


class TestBackfill:
    def _setup(self, tmp_path: Path, *, with_transcript: bool = True) -> tuple[Path, Path]:
        project = tmp_path / "proj"
        (project / ".git").mkdir(parents=True)
        claude_root = tmp_path / "claude"
        rec = qa_log.QARecord(
            query="응 진행해", query_type="TURN", effective_bm25_weight=0.0,
            query_time_ms=0.0, total_chunks_searched=0, results=[],
            timestamp=datetime(2026, 1, 2, 0, 1, tzinfo=timezone.utc),
            project_root=project, trigger="stop_hook", answer_excerpt=ANSWER,
            memory_type="decision", verification="accepted",
            worked_on={"session": "sess-1"},
        )
        qa_path = qa_log._persist(rec)
        if with_transcript:
            slug = claude_root / "-some-slug"
            slug.mkdir(parents=True)
            lines = [
                _user("응 진행해", "2025-12-01T00:00:00Z"),  # same words, a month earlier
                _assistant("다른 일에 대한 옛 제안입니다. 할까요?"),
                _user("검사해줘", "2026-01-01T23:50:00Z"),
                _assistant(PROPOSAL),
                _user("응 진행해", "2026-01-02T00:00:30Z"),
            ]
            # Note the order: the month-old prompt comes first in the file.
            (slug / "sess-1.jsonl").write_text(
                "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n",
                encoding="utf-8",
            )
        return qa_path, claude_root

    def test_titles_from_the_matching_turn(self, tmp_path: Path):
        qa_path, claude_root = self._setup(tmp_path)
        stats = dt.backfill(tmp_path / "proj", claude_root=claude_root)
        assert stats["titled"] == 1 and stats["with_proposal"] == 1
        text = qa_path.read_text(encoding="utf-8")
        assert "2안으로 갈까요?" in text
        assert "옛 제안" not in text

    def test_idempotent_and_dry_run_writes_nothing(self, tmp_path: Path):
        qa_path, claude_root = self._setup(tmp_path)
        before = qa_path.read_text(encoding="utf-8")
        assert dt.backfill(tmp_path / "proj", dry_run=True, claude_root=claude_root)["titled"] == 1
        assert qa_path.read_text(encoding="utf-8") == before
        dt.backfill(tmp_path / "proj", claude_root=claude_root)
        assert dt.backfill(tmp_path / "proj", claude_root=claude_root)["pending"] == 0

    def test_missing_transcript_falls_back_to_answer(self, tmp_path: Path):
        qa_path, claude_root = self._setup(tmp_path, with_transcript=False)
        stats = dt.backfill(tmp_path / "proj", claude_root=claude_root)
        assert stats["titled"] == 1 and stats["no_transcript"] == 1
        assert 'title: "2안을 넣었습니다."' in qa_path.read_text(encoding="utf-8")

    def test_rejects_path_like_session_ids(self, tmp_path: Path):
        assert dt.find_transcript("../etc", tmp_path) is None


class TestTitleReachesTheIndex:
    def test_backfill_changes_the_index_hash(self, tmp_path: Path):
        # Regression (2026-12-16): the first backfill wrote the title only
        # into the frontmatter, which the indexer strips before hashing —
        # 72 titled records, 0 re-embedded.
        from hybrid_search.index.scanner import compute_file_hash

        qa_path, claude_root = TestBackfill()._setup(tmp_path)
        before = compute_file_hash(qa_path)
        dt.backfill(tmp_path / "proj", claude_root=claude_root)
        assert compute_file_hash(qa_path) != before
        body = qa_path.read_text(encoding="utf-8").split("\n---", 1)[1]
        assert qa_log.TITLE_BODY_PREFIX + "2안을 넣었습니다." in body

    def test_frontmatter_only_record_is_completed_once(self, tmp_path: Path):
        qa_path, claude_root = TestBackfill()._setup(tmp_path)
        text = qa_path.read_text(encoding="utf-8")
        qa_path.write_text(text.replace('query: "응 진행해"', 'query: "응 진행해"\ntitle: "옛 제목"'), encoding="utf-8")
        assert dt.backfill(tmp_path / "proj", claude_root=claude_root)["titled"] == 1
        out = qa_path.read_text(encoding="utf-8")
        assert out.count("\ntitle: ") == 1 and out.count(qa_log.TITLE_BODY_PREFIX) == 1
        assert dt.backfill(tmp_path / "proj", claude_root=claude_root)["pending"] == 0

    def test_new_record_has_body_title(self, tmp_path: Path):
        (tmp_path / ".git").mkdir()
        path = qa_log.record_turn(query="응 진행해", cwd=str(tmp_path), answer_excerpt=ANSWER,
                                  proposal=PROPOSAL, dedup=False)
        body = path.read_text(encoding="utf-8").split("\n---", 1)[1]
        assert qa_log.TITLE_BODY_PREFIX in body


class TestBackfillEdges:
    def test_record_without_time_gets_no_proposal(self, tmp_path: Path):
        qa_path, claude_root = TestBackfill()._setup(tmp_path)
        text = qa_path.read_text(encoding="utf-8")
        qa_path.write_text("\n".join(
            ln for ln in text.splitlines() if not ln.startswith("timestamp: ")
        ) + "\n", encoding="utf-8")
        stats = dt.backfill(tmp_path / "proj", claude_root=claude_root)
        assert stats["titled"] == 1 and stats["with_proposal"] == 0
        assert "갈까요" not in qa_path.read_text(encoding="utf-8")

    def test_record_without_body_heading_is_skipped(self, tmp_path: Path):
        qa_path, claude_root = TestBackfill()._setup(tmp_path)
        text = qa_path.read_text(encoding="utf-8").replace("\n# Q: ", "\n# X: ")
        qa_path.write_text(text, encoding="utf-8")
        assert dt.backfill(tmp_path / "proj", claude_root=claude_root)["pending"] == 0

    def test_unwritable_record_is_counted_not_fatal(self, tmp_path: Path, monkeypatch):
        qa_path, claude_root = TestBackfill()._setup(tmp_path)

        def boom(path, title):
            raise OSError("read-only")
        monkeypatch.setattr(dt, "_insert_title", boom)
        stats = dt.backfill(tmp_path / "proj", claude_root=claude_root)
        assert stats["failed"] == 1 and stats["titled"] == 0
