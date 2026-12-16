"""Auto-injection (UserPromptSubmit pre-fetch) is off unless asked for.

Real use 10/3~10/26: 7% of injections were used (18/245) against 44% when
the agent called the tool itself (16/36). Every injection still cost an
embedding call and context. Default off; ``[hooks] prefetch = true`` or
``HYBRID_SEARCH_PREFETCH=1`` turns it back on.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hybrid_search import codex_hooks, hooks
from hybrid_search.config import Config, load_config
from hybrid_search.memory import hook_runtime


def _write(path: Path, body: str = "") -> Path:
    path.write_text("[general]\nlog_level = \"info\"\n" + body)
    return path


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("HYBRID_SEARCH_PREFETCH", raising=False)


class TestConfig:
    def test_default_is_off(self):
        assert Config().hooks.prefetch is False

    def test_missing_section_is_off(self, tmp_path):
        assert load_config(_write(tmp_path / "c.toml")).hooks.prefetch is False

    def test_config_turns_it_on(self, tmp_path):
        cfg = _write(tmp_path / "c.toml", "[hooks]\nprefetch = true\n")
        assert load_config(cfg).hooks.prefetch is True

    @pytest.mark.parametrize("raw,expected", [("1", True), ("on", True),
                                              ("0", False), ("off", False)])
    def test_env_beats_config(self, tmp_path, monkeypatch, raw, expected):
        body = "[hooks]\nprefetch = true\n" if not expected else ""
        cfg = _write(tmp_path / "c.toml", body)
        monkeypatch.setenv("HYBRID_SEARCH_PREFETCH", raw)
        assert load_config(cfg).hooks.prefetch is expected

    def test_quoted_false_is_not_true(self, tmp_path):
        cfg = _write(tmp_path / "c.toml", '[hooks]\nprefetch = "false"\n')
        assert load_config(cfg).hooks.prefetch is False

    def test_unrecognised_env_falls_back_to_config(self, tmp_path, monkeypatch):
        cfg = _write(tmp_path / "c.toml", "[hooks]\nprefetch = true\n")
        monkeypatch.setenv("HYBRID_SEARCH_PREFETCH", "maybe")
        assert load_config(cfg).hooks.prefetch is True

    def test_first_run_default_file_says_off(self, tmp_path):
        cfg = tmp_path / "fresh.toml"
        assert load_config(cfg).hooks.prefetch is False
        assert "prefetch = false" in cfg.read_text()


class TestGate:
    def test_unreadable_config_means_off(self, monkeypatch):
        def boom(*_a, **_k):
            raise RuntimeError("bad toml")

        monkeypatch.setattr("hybrid_search.config.load_config", boom)
        assert hook_runtime.prefetch_enabled() is False


EXPLORATORY = "이 프로젝트 전체 구조를 설명해줘, 검색 흐름이 어떻게 구성돼 있는지"


class TestHooksStaySilentWhenOff:
    def test_claude_hook_never_searches(self, tmp_path, monkeypatch):
        monkeypatch.setattr(hook_runtime, "prefetch_enabled", lambda: False)
        searched = []
        monkeypatch.setattr(hooks, "_run_programmatic_search",
                            lambda *a, **k: searched.append(a))
        event = {"prompt": EXPLORATORY, "cwd": str(tmp_path)}

        assert hooks._handle_user_prompt_submit(event) is None
        assert searched == []

    def test_codex_hook_never_searches_but_keeps_the_pending_prompt(
        self, tmp_path, monkeypatch
    ):
        (tmp_path / ".hybrid-search").mkdir()
        (tmp_path / ".git").mkdir()
        monkeypatch.setattr(hook_runtime, "prefetch_enabled", lambda: False)
        built = []
        monkeypatch.setattr(hook_runtime, "build_user_prompt_context",
                            lambda *a, **k: built.append(a) or "ctx")
        out = codex_hooks._handle_user_prompt_submit({
            "prompt": EXPLORATORY, "cwd": str(tmp_path), "turn_id": "t1",
        })

        assert "hookSpecificOutput" not in out
        assert built == []
        # the Stop hook still needs the prompt to write its qa log
        pending = tmp_path / ".hybrid-search" / "runtime" / "codex-last-prompt.json"
        assert json.loads(pending.read_text())["prompt"] == EXPLORATORY
