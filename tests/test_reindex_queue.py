"""Git hooks v3 — triggers queue, one worker drains (run for real in bash).

Each hook used to start its own background reindex, and a held lock meant
"skip". A merge burst kept the machine busy back to back and a trigger that
arrived mid-pass was lost. These tests run the generated scripts against
real git repos with a fake interpreter that logs how it was called.
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from hybrid_search import cli
from hybrid_search.index.scanner import parse_git_diff_name_status


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.email", "t@t")
    _git(r, "config", "user.name", "t")
    (r / ".hybrid-search").mkdir()
    return r


@pytest.fixture
def fake_python(tmp_path: Path) -> tuple[Path, Path]:
    """An interpreter stand-in that appends one line per call to a log."""
    return _make_fake_python(tmp_path, exit_code=0)


def _make_fake_python(tmp_path: Path, exit_code: int) -> tuple[Path, Path]:
    log = tmp_path / "calls.log"
    py = tmp_path / f"fakepy{exit_code}"
    py.write_text(
        "#!/bin/bash\n"
        'F="${HYBRID_SEARCH_CHANGED_STATUS_FILE:-}"\n'
        'if [ -n "$F" ]; then D="$(tr "\\n\\t" ";," < "$F")"; else D=__NOFILE__; fi\n'
        f'printf "ARGS:%s|DIFF:%s\\n" "$*" "$D" >> "{log}"\n'
        # gap detection must succeed; only the reindex call fails
        f'case "$*" in *" reindex "*) exit {exit_code};; esac\n'
    )
    py.chmod(0o755)
    return py, log


def _env(tmp_path: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "HYBRID_SEARCH_REINDEX_DEBOUNCE": "0",
    }


def _run(script: str, repo: Path, tmp_path: Path, *args: str) -> None:
    hook = tmp_path / f"hook-{time.monotonic_ns()}.sh"
    hook.write_text(script)
    hook.chmod(0o755)
    result = subprocess.run([str(hook), *args], cwd=repo, env=_env(tmp_path),
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def _wait_idle(repo: Path, timeout: float = 10.0) -> None:
    """Wait until the worker released the lock and drained the queue."""
    hs = repo / ".hybrid-search"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not (hs / ".reindex.lock").exists() and not (
            hs / ".reindex.pending"
        ).exists() and not (hs / ".reindex.pending.batch").exists():
            return
        time.sleep(0.05)
    raise AssertionError("reindex worker did not finish")


def _reindex_calls(log: Path) -> list[str]:
    if not log.exists():
        return []
    return [l for l in log.read_text().splitlines() if "cli reindex" in l]


def _commit(repo: Path, files: dict[str, str], msg: str) -> None:
    for name, body in files.items():
        (repo / name).write_text(body)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)


class TestPostCommit:
    def test_second_commit_queues_its_diff_and_runs_git_delta(
        self, repo, tmp_path, fake_python
    ):
        py, log = fake_python
        _commit(repo, {"a.py": "x = 1\n"}, "c1")
        _commit(repo, {"a.py": "x = 2\n", "b.py": "y = 3\n"}, "c2")

        _run(cli._build_post_commit_script(py), repo, tmp_path)
        _wait_idle(repo)

        calls = _reindex_calls(log)
        assert len(calls) == 1
        assert "--git-delta" in calls[0]
        assert "M,a.py" in calls[0] and "A,b.py" in calls[0]
        assert "--synthesize" not in calls[0]

    def test_initial_commit_queues_a_full_scan(self, repo, tmp_path, fake_python):
        py, log = fake_python
        _commit(repo, {"a.py": "x = 1\n"}, "initial")

        _run(cli._build_post_commit_script(py), repo, tmp_path)
        _wait_idle(repo)

        calls = _reindex_calls(log)
        assert len(calls) == 1
        assert "--git-delta" not in calls[0]

    def test_gap_detection_still_runs_synchronously(
        self, repo, tmp_path, fake_python
    ):
        py, log = fake_python
        _commit(repo, {"a.py": "x = 1\n"}, "c1")
        _commit(repo, {"a.py": "x = 2\n"}, "c2")

        _run(cli._build_post_commit_script(py), repo, tmp_path)
        _wait_idle(repo)

        assert any("detect-wiki-gaps" in l for l in log.read_text().splitlines())


class TestCoalescing:
    def test_triggers_during_a_held_lock_are_queued_not_lost(
        self, repo, tmp_path, fake_python
    ):
        py, log = fake_python
        hs = repo / ".hybrid-search"
        _commit(repo, {"a.py": "x = 1\n"}, "c1")
        _commit(repo, {"a.py": "x = 2\n"}, "c2")

        # A live worker holds the lock: the hook must only enqueue.
        (hs / ".reindex.lock").write_text(str(os.getpid()))
        _run(cli._build_post_commit_script(py), repo, tmp_path)
        _commit(repo, {"b.py": "y = 1\n"}, "c3")
        _run(cli._build_post_commit_script(py), repo, tmp_path)

        assert _reindex_calls(log) == []
        queued = (hs / ".reindex.pending").read_text()
        assert "a.py" in queued and "b.py" in queued

        # The lock frees up; the next trigger drains everything in one pass.
        (hs / ".reindex.lock").unlink()
        _run(cli._build_post_merge_script(py), repo, tmp_path)
        _wait_idle(repo)

        calls = _reindex_calls(log)
        assert len(calls) == 1, calls
        # a merge in the batch makes the whole pass a full scan
        assert "--git-delta" not in calls[0]

    def test_a_dead_lock_holder_does_not_block_forever(
        self, repo, tmp_path, fake_python
    ):
        py, log = fake_python
        hs = repo / ".hybrid-search"
        (hs / ".reindex.lock").write_text("999999999")

        _run(cli._build_post_merge_script(py), repo, tmp_path)
        _wait_idle(repo)

        assert len(_reindex_calls(log)) == 1


class TestBranchSwitch:
    def test_file_checkout_does_nothing(self, repo, tmp_path, fake_python):
        py, log = fake_python
        _run(cli._build_post_checkout_script(py), repo, tmp_path, "a", "b", "0")
        assert not (repo / ".hybrid-search/.reindex.pending").exists()
        assert _reindex_calls(log) == []

    def test_branch_switch_queues_a_full_scan(self, repo, tmp_path, fake_python):
        py, log = fake_python
        _run(cli._build_post_checkout_script(py), repo, tmp_path, "a", "b", "1")
        _wait_idle(repo)

        calls = _reindex_calls(log)
        assert len(calls) == 1
        assert "--git-delta" not in calls[0]


class TestSettleAgainstDisk:
    """A batch of several commits' diffs is judged against the disk now."""

    def test_added_then_deleted_in_one_batch_is_gone(self, tmp_path):
        diff = parse_git_diff_name_status("A\tx.py\nD\tx.py\n")
        present, gone = cli._settle_against_disk(diff, tmp_path)
        assert present == [] and gone == ["x.py"]

    def test_deleted_then_restored_is_present(self, tmp_path):
        (tmp_path / "x.py").write_text("x")
        diff = parse_git_diff_name_status("D\tx.py\nA\tx.py\n")
        present, gone = cli._settle_against_disk(diff, tmp_path)
        assert present == ["x.py"] and gone == []

    def test_single_commit_matches_the_status_letters(self, tmp_path):
        (tmp_path / "keep.py").write_text("k")
        (tmp_path / "new.py").write_text("n")
        diff = parse_git_diff_name_status("M\tkeep.py\nA\tnew.py\nD\told.py\n")
        present, gone = cli._settle_against_disk(diff, tmp_path)
        assert set(present) == {"keep.py", "new.py"} and gone == ["old.py"]

    def test_rename_moves_the_path(self, tmp_path):
        (tmp_path / "new.py").write_text("n")
        diff = parse_git_diff_name_status("R100\told.py\tnew.py\n")
        present, gone = cli._settle_against_disk(diff, tmp_path)
        assert present == ["new.py"] and gone == ["old.py"]


class TestFailureHandling:
    def test_a_failed_pass_requeues_full_and_releases_the_lock(
        self, repo, tmp_path
    ):
        py, log = _make_fake_python(tmp_path, exit_code=1)
        _commit(repo, {"a.py": "x = 1\n"}, "c1")
        _commit(repo, {"a.py": "x = 2\n"}, "c2")

        _run(cli._build_post_commit_script(py), repo, tmp_path)
        hs = repo / ".hybrid-search"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and (
            not _reindex_calls(log) or (hs / ".reindex.lock").exists()
        ):
            time.sleep(0.05)

        assert len(_reindex_calls(log)) == 1
        assert not (hs / ".reindex.lock").exists()
        assert (hs / ".reindex.pending").read_text().split() == ["FULL"]

    def test_a_batch_left_by_a_dead_worker_becomes_a_full_scan(
        self, repo, tmp_path, fake_python
    ):
        py, log = fake_python
        hs = repo / ".hybrid-search"
        (hs / ".reindex.pending.batch").write_text("M\tlost.py\n")
        _commit(repo, {"a.py": "x = 1\n"}, "c1")
        _commit(repo, {"a.py": "x = 2\n"}, "c2")

        _run(cli._build_post_commit_script(py), repo, tmp_path)
        _wait_idle(repo)

        calls = _reindex_calls(log)
        assert len(calls) == 1 and "--git-delta" not in calls[0]

    def test_an_old_lock_is_stale_even_if_its_pid_lives(
        self, repo, tmp_path, fake_python
    ):
        """After a reboot the PID in the lock can belong to anyone."""
        py, log = fake_python
        lock = repo / ".hybrid-search" / ".reindex.lock"
        lock.write_text(str(os.getpid()))
        old = time.time() - 7 * 3600
        os.utime(lock, (old, old))

        _run(cli._build_post_merge_script(py), repo, tmp_path)
        _wait_idle(repo)

        assert len(_reindex_calls(log)) == 1


class TestDiffTransport:
    def test_the_diff_reaches_python_as_a_file_without_full_markers(
        self, repo, tmp_path, fake_python
    ):
        py, log = fake_python
        _commit(repo, {"a.py": "x = 1\n"}, "c1")
        _commit(repo, {"a.py": "x = 2\n"}, "c2")
        _run(cli._build_post_commit_script(py), repo, tmp_path)
        _wait_idle(repo)

        call = _reindex_calls(log)[0]
        assert "DIFF:M,a.py" in call and "FULL" not in call

    def test_non_ascii_paths_arrive_unquoted(self, repo, tmp_path, fake_python):
        py, log = fake_python
        _commit(repo, {"a.py": "x = 1\n"}, "c1")
        _commit(repo, {"한글.md": "본문\n"}, "c2")
        _run(cli._build_post_commit_script(py), repo, tmp_path)
        _wait_idle(repo)

        assert "A,한글.md" in _reindex_calls(log)[0]

    def test_python_reads_the_file_and_drops_full(self, tmp_path, monkeypatch):
        f = tmp_path / "batch"
        f.write_text("M\ta.py\nFULL\nD\tb.py\n")
        monkeypatch.setenv("HYBRID_SEARCH_CHANGED_STATUS_FILE", str(f))
        assert cli._hook_status_text() == "M\ta.py\nD\tb.py"

    def test_v2_hooks_still_pass_the_text(self, monkeypatch):
        monkeypatch.delenv("HYBRID_SEARCH_CHANGED_STATUS_FILE", raising=False)
        monkeypatch.setenv("HYBRID_SEARCH_CHANGED_STATUS", "M\ta.py")
        assert cli._hook_status_text() == "M\ta.py"


class TestNoTrailingExit:
    def test_a_section_appended_after_ours_still_runs(
        self, repo, tmp_path, fake_python
    ):
        py, _ = fake_python
        marker = tmp_path / "tail-ran"
        script = cli._build_post_merge_script(py) + f'\ntouch "{marker}"\n'
        _run(script, repo, tmp_path)
        _wait_idle(repo)
        assert marker.exists()


class TestHookState:
    def test_states(self, tmp_path):
        h = tmp_path / "post-commit"
        assert cli._hook_state(h) == "missing"
        h.write_text("#!/bin/sh\nother-tool\n")
        assert cli._hook_state(h) == "missing"
        h.write_text("# hybrid-search-mcp:hook v2 — post-commit\npython -m hybrid_search.cli reindex\n")
        assert cli._hook_state(h) == "outdated"
        h.write_text(cli._build_post_commit_script(Path("/v")))
        assert cli._hook_state(h) == "current"


def _case_insensitive(tmp_path: Path) -> bool:
    probe = tmp_path / "CaseProbe"
    probe.write_text("x")
    return (tmp_path / "caseprobe").exists()


def test_case_only_rename_drops_the_old_spelling(tmp_path):
    if not _case_insensitive(tmp_path):
        pytest.skip("case-sensitive filesystem")
    (tmp_path / "foo.py").write_text("x")
    diff = parse_git_diff_name_status("R100\tFoo.py\tfoo.py\n")
    present, gone = cli._settle_against_disk(diff, tmp_path)
    assert present == ["foo.py"] and gone == ["Foo.py"]


def test_nfd_korean_file_on_disk_is_present(tmp_path):
    """git reports NFC; a file can sit on disk in NFD (zip, old tools)."""
    import unicodedata

    nfd = unicodedata.normalize("NFD", "한글.md")
    (tmp_path / nfd).write_text("본문")
    nfc = unicodedata.normalize("NFC", "한글.md")
    if not (tmp_path / nfc).exists():
        # Linux filesystems keep NFC and NFD as different names, and git
        # there reports the bytes on disk — the mismatch cannot happen.
        pytest.skip("filesystem does not normalise Unicode names")
    diff = parse_git_diff_name_status(f"M\t{nfc}\n")
    present, gone = cli._settle_against_disk(diff, tmp_path)
    assert present == [nfc] and gone == []


def test_case_only_directory_rename_drops_the_old_spelling(tmp_path):
    if not _case_insensitive(tmp_path):
        pytest.skip("case-sensitive filesystem")
    (tmp_path / "Src").mkdir()
    (tmp_path / "Src" / "foo.py").write_text("x")
    diff = parse_git_diff_name_status("R100\tsrc/foo.py\tSrc/foo.py\n")
    present, gone = cli._settle_against_disk(diff, tmp_path)
    assert present == ["Src/foo.py"] and gone == ["src/foo.py"]


def test_a_losing_worker_does_not_free_the_winners_lock(repo, tmp_path):
    """A failing worker releases the lock only if it still owns it."""
    hs = repo / ".hybrid-search"
    ran = tmp_path / "swapped"
    # Stand-in for python: mid-pass another worker takes the lock (we write
    # the test's own live PID into it), then this pass fails.
    swap = tmp_path / "swap.sh"
    swap.write_text(
        "#!/bin/bash\n"
        'case "$*" in *" reindex "*)\n'
        f'  echo {os.getpid()} > "{hs}/.reindex.lock"; touch "{ran}"; exit 1;;\n'
        "esac\n"
    )
    swap.chmod(0o755)

    _run(cli._build_post_merge_script(swap), repo, tmp_path)
    deadline = time.monotonic() + 10
    while not ran.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert ran.exists(), "the queued pass never ran"
    time.sleep(0.5)  # let the failing worker finish its exit path

    assert (hs / ".reindex.lock").read_text().strip() == str(os.getpid())
    assert (hs / ".reindex.pending").read_text().split() == ["FULL"]
