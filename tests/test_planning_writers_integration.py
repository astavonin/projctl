"""`projctl planning record-status`, `record-overview` and `complete` against real git."""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

from projctl import cli
from projctl.cli import main
from projctl.handlers import planning_status as ps
from tests.guard_harness import Sandbox
from tests.handlers.test_planning_writers import (
    FLAT_STATUS,
    ITEM,
    MILESTONE,
    MILESTONE_PATH,
    OVERVIEW,
    OVERVIEW_PATH,
    PROGRESS,
)

pytestmark = pytest.mark.integration

FIXTURES = Path(__file__).parent / "fixtures" / "planning_status"
ROLLOUT = "planning/gizmos/rollout"
TREE = {
    "planning/progress.md": PROGRESS,
    MILESTONE_PATH: MILESTONE,
    OVERVIEW_PATH: OVERVIEW,
    "planning/f/3-flat/status.md": FLAT_STATUS,
    f"{ITEM}/design.md": "**Status:** Approved\n",
    "planning/g/m/issues/two/design.md": "**Status:** Draft\n",
}
TARGETS = (MILESTONE_PATH, OVERVIEW_PATH, "planning/progress.md")
COMPLETE = ["complete", ITEM, "merged", "--phase", "p", "--notes", "n", "--overview", "o"]
EACH = [
    ["record-status", ITEM, "--phase", "p"],
    ["record-overview", ITEM, "w"],
    COMPLETE,
]


def _commit(sandbox: Sandbox, repo: Path) -> None:
    (repo / ".gitignore").write_text("planning/\n", encoding="utf-8")
    sandbox.git(repo, "add", "-A")
    sandbox.git(repo, "commit", "-q", "-m", "fixture")


def _repo(sandbox: Sandbox, name: str = "repo") -> Path:
    repo = sandbox.init_repo(name)
    for rel, text in TREE.items():
        sandbox.write(repo, rel, text)
    _commit(sandbox, repo)
    return repo


def _run(sandbox: Sandbox, cwd: Path, *args: str) -> "subprocess.CompletedProcess[str]":
    return sandbox.projctl(cwd, "planning", *args)


def _snapshot(repo: Path) -> Dict[str, Tuple[bytes, int]]:
    return {
        path.relative_to(repo).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(repo.rglob("*"))
        if path.is_file() and ".git" not in path.relative_to(repo).parts
    }


def _changed(before: Dict[str, Tuple[bytes, int]], after: Dict[str, Tuple[bytes, int]]):
    return {rel for rel in before.keys() | after.keys() if before.get(rel) != after.get(rel)}


@pytest.fixture(name="in_process")
def in_process_fixture(sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = _repo(sandbox)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("HOME", str(sandbox.home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(sandbox.home / ".gitconfig"))
    return repo


class TestComplete:
    def test_three_layer_complete_writes_three_files_and_a_rerun_changes_nothing(
        self, sandbox: Sandbox
    ) -> None:
        repo = _repo(sandbox)
        before = _snapshot(repo)

        first = _run(sandbox, repo, *COMPLETE)
        middle = _snapshot(repo)
        second = _run(sandbox, repo, *COMPLETE)

        assert (first.returncode, first.stderr) == (0, "")
        assert first.stdout.splitlines()[-1] == "complete"
        assert _changed(before, middle) == set(TARGETS)
        assert second.stdout.count(": unchanged: ") == 3
        assert _snapshot(repo) == middle
        assert _run(sandbox, repo, "verify").returncode == 0

    def test_flat_unnumbered_folder_without_overview_reports_overview_absent(
        self, sandbox: Sandbox
    ) -> None:
        repo = sandbox.init_repo("flat")
        shutil.copytree(FIXTURES / "valid", repo, dirs_exist_ok=True)
        _commit(sandbox, repo)
        args = [
            "complete",
            ROLLOUT,
            "rolled out",
            "--phase",
            "p",
            "--notes",
            "n",
            "--overview",
            "o",
        ]

        result = _run(sandbox, repo, *args)

        assert result.returncode == 0
        assert result.stdout == (
            f"status: written: {ROLLOUT}/ {ROLLOUT}/status.md\n"
            f"overview: absent: {ROLLOUT}/ — planning/gizmos/overview.md does not exist\n"
            f"progress: written: {ROLLOUT}/ planning/progress.md\n"
            "absent: overview\n"
        )
        assert (repo / ROLLOUT / "status.md").read_text(encoding="utf-8") == (
            "# Rollout\n\n**Status:** p\n**Notes:** n\n"
        )

    def test_finding_anywhere_stops_each_subcommand_with_exit_1_and_no_change(
        self, sandbox: Sandbox
    ) -> None:
        repo = _repo(sandbox)
        sandbox.write(repo, "planning/g/m/issues/two/design.md", "no marker\n")
        before = _snapshot(repo)

        results = [_run(sandbox, repo, *args) for args in EACH]

        assert [r.returncode for r in results] == [1, 1, 1]
        assert all("malformed planning record" in r.stdout for r in results)
        assert _snapshot(repo) == before

    def test_symlinked_target_is_refused_with_exit_2_and_left_alone(self, sandbox: Sandbox) -> None:
        repo = _repo(sandbox)
        real = repo / "planning/g/m/real-status.md"
        (repo / MILESTONE_PATH).rename(real)
        (repo / MILESTONE_PATH).symlink_to(real.name)
        before = _snapshot(repo)

        result = _run(sandbox, repo, "record-status", ITEM, "--phase", "p")

        assert (result.returncode, result.stdout) == (2, "")
        assert "symlink" in result.stderr
        assert (repo / MILESTONE_PATH).is_symlink() and _snapshot(repo) == before

    def test_each_subcommand_from_a_linked_worktree_writes_the_main_checkouts_files(
        self, sandbox: Sandbox, tmp_path: Path
    ) -> None:
        repo = _repo(sandbox)
        worktree = tmp_path / "wt"
        sandbox.git(repo, "worktree", "add", "-q", "-b", "topic", str(worktree))

        changed = []
        for args in EACH:
            before = _snapshot(repo)
            assert _run(sandbox, worktree, *args).returncode == 0
            changed.append(_changed(before, _snapshot(repo)))

        assert changed[0] == {MILESTONE_PATH}
        assert changed[1] == {OVERVIEW_PATH}
        assert changed[2] == {MILESTONE_PATH, OVERVIEW_PATH, "planning/progress.md"}
        assert not (worktree / "planning").exists()


class TestFailuresMidCall:
    def test_change_between_the_candidate_pass_and_its_replace_exits_2_and_a_rerun_converges(
        self,
        in_process: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        repo = in_process
        real_replace_file = ps._replace_file  # noqa: SLF001 — the window under test

        def replace_then_touch(path: Path, text: str, mode: int) -> None:
            real_replace_file(path, text, mode)
            if path.name == "status.md":
                overview = repo / OVERVIEW_PATH
                overview.write_text(overview.read_text(encoding="utf-8") + "\nedit\n", "utf-8")

        with monkeypatch.context() as patch:
            patch.setattr(ps, "_replace_file", replace_then_touch)
            code = main(["planning", *COMPLETE])
        out = capsys.readouterr().out
        rerun = main(["planning", *COMPLETE])
        rerun_out = capsys.readouterr().out

        assert (code, out) == (2, "")
        assert (
            f"{OVERVIEW_PATH} changed during the call; already replaced: {MILESTONE_PATH}"
            in caplog.text
        )
        assert rerun == 0
        assert rerun_out.splitlines() == [
            f"status: unchanged: {ITEM}/ {MILESTONE_PATH}",
            f"overview: written: {ITEM}/ {OVERVIEW_PATH}",
            f"progress: written: {ITEM}/ planning/progress.md",
            "complete",
        ]

    def test_replace_failure_on_overview_leaves_status_written_and_progress_untouched(
        self,
        in_process: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        repo = in_process
        progress_before = (repo / "planning/progress.md").read_bytes()
        real_replace = os.replace

        def refuse_overview(src, dst) -> None:
            if str(dst).endswith("overview.md"):
                raise OSError(28, "No space left on device")
            real_replace(src, dst)

        monkeypatch.setattr(ps.os, "replace", refuse_overview)

        code = main(["planning", *COMPLETE])

        out = capsys.readouterr().out
        assert (code, out) == (2, "") and "No space left" in caplog.text
        assert "| p | n |" in (repo / MILESTONE_PATH).read_text(encoding="utf-8")
        assert (repo / OVERVIEW_PATH).read_text(encoding="utf-8") == OVERVIEW
        assert (repo / "planning/progress.md").read_bytes() == progress_before
        assert not list((repo / "planning").rglob("*.record~"))


class TestOffline:
    def test_each_subcommand_builds_no_config_and_starts_no_process_but_git(
        self, in_process: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        started: List[str] = []
        real_popen = subprocess.Popen

        def spy(cmd, *args, **kwargs):
            started.append(cmd[0])
            return real_popen(cmd, *args, **kwargs)

        def no_config(*_a, **_kw):
            raise AssertionError("Config was constructed")

        monkeypatch.setattr(subprocess, "Popen", spy)
        monkeypatch.setattr(cli, "Config", no_config)

        codes = [main(["planning", *args]) for args in EACH]

        assert codes == [0, 0, 0]
        assert started and set(started) == {"git"}
