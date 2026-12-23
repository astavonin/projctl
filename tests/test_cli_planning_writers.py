"""Tests for 'planning record-status', 'record-overview' and 'complete' through projctl.cli.main."""

import inspect
from pathlib import Path
from typing import List, Tuple

import pytest

from projctl.cli import main
from projctl.handlers import planning_status as ps
from tests.handlers.test_planning_writers import (
    FLAT,
    ITEM,
    MILESTONE_PATH,
    OVERVIEW_PATH,
    OTHER,
    PROGRESS,
    TODAY,
    unlink_overview_during_walk,
)
from tests.handlers.test_planning_writers import repo_fixture  # noqa: F401 - fixture used by name

REPO_ROOT = Path(__file__).resolve().parent.parent
PATHS = (MILESTONE_PATH, OVERVIEW_PATH, "planning/progress.md")


def _states(root: Path) -> List[Tuple[bytes, int]]:
    return [((root / rel).read_bytes(), (root / rel).stat().st_mtime_ns) for rel in PATHS]


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> Tuple[int, str, str]:
    code = main(["planning", *args])
    out, err = capsys.readouterr()
    return code, out, err


COMPLETE = ["complete", ITEM, "merged it", "--phase", "merged", "--notes", "n", "--overview", "o"]


class TestComplete:
    def test_all_written_prints_one_line_per_record_then_complete(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, err = _run(capsys, *COMPLETE)

        assert (code, err) == (0, "")
        assert out == (
            f"status: written: {ITEM}/ {MILESTONE_PATH}\n"
            f"overview: written: {ITEM}/ {OVERVIEW_PATH}\n"
            f"progress: written: {ITEM}/ planning/progress.md\n"
            "complete\n"
        )

    def test_second_call_prints_three_unchanged_lines(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run(capsys, *COMPLETE)

        code, out, _ = _run(capsys, *COMPLETE)

        assert code == 0
        assert out == (
            f"status: unchanged: {ITEM}/ {MILESTONE_PATH}\n"
            f"overview: unchanged: {ITEM}/ {OVERVIEW_PATH}\n"
            f"progress: unchanged: {ITEM}/ planning/progress.md\n"
            "complete\n"
        )

    def test_absent_records_print_absent_lines_and_the_summary_names_them(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        args = ["complete", FLAT, "t", "--phase", "p", "--notes", "n", "--overview", "o"]

        code, out, _ = _run(capsys, *args)

        assert code == 0
        assert out == (
            f"status: written: {FLAT}/ {FLAT}/status.md\n"
            f"overview: absent: {FLAT}/ — planning/f/overview.md does not exist\n"
            f"progress: written: {FLAT}/ planning/progress.md\n"
            "absent: overview\n"
        )

    @pytest.mark.parametrize("missing", ["--phase", "--notes", "--overview"])
    def test_missing_required_option_exits_2_with_stdout_empty_and_nothing_written(
        self, repo: Path, capsys: pytest.CaptureFixture[str], missing: str
    ) -> None:
        args = list(COMPLETE)
        index = args.index(missing)
        del args[index : index + 2]
        before = _states(repo)

        with pytest.raises(SystemExit) as exc:
            main(["planning", *args])

        out, err = capsys.readouterr()
        assert (exc.value.code, out) == (2, "")
        assert missing in err
        assert _states(repo) == before

    def test_dry_run_prints_would_write_and_writes_nothing(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        before = _states(repo)

        code, out, _ = _run(capsys, *COMPLETE, "--dry-run")

        assert code == 0
        assert out.splitlines() == [
            f"status: would write: {ITEM}/ {MILESTONE_PATH}",
            f"overview: would write: {ITEM}/ {OVERVIEW_PATH}",
            f"progress: would write: {ITEM}/ planning/progress.md",
            "complete",
        ]
        assert _states(repo) == before

    def test_finding_exits_1_with_the_findings_on_stdout(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (repo / "planning/progress.md").write_text("no heading\n", encoding="utf-8")

        code, out, err = _run(capsys, *COMPLETE)

        assert (code, err) == (1, "")
        assert out.splitlines()[-1].startswith("2 malformed planning records")

    def test_candidate_finding_prints_the_marker_line_first(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        args = ["record-status", ITEM, "--notes", f"`{OTHER}/`"]

        code, out, _ = _run(capsys, *args)

        assert code == 1
        assert out.splitlines()[0] == "findings after the edit, nothing written:"


class TestRecordStatus:
    def test_neither_option_exits_2_with_stdout_empty_and_nothing_written(
        self, repo: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
    ) -> None:
        before = _states(repo)

        code, out, _ = _run(capsys, "record-status", ITEM)

        assert (code, out) == (2, "")
        assert "--phase or --notes" in caplog.text
        assert _states(repo) == before

    def test_value_opening_with_a_dash_passes_through_the_equals_form(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = _run(capsys, "record-status", ITEM, "--phase=-x")

        assert (code, out) == (0, f"status: written: {ITEM}/ {MILESTONE_PATH}\n")
        assert f"| `{ITEM}/` | writers | -x | old notes |" in (repo / MILESTONE_PATH).read_text(
            encoding="utf-8"
        )

    def test_absent_prints_its_reason_and_exits_0(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (repo / MILESTONE_PATH).write_text("**Status:** A\n", encoding="utf-8")

        code, out, _ = _run(capsys, "record-status", ITEM, "--phase", "p")

        assert (code, out) == (
            0,
            f"status: absent: {ITEM}/ — {MILESTONE_PATH}: no row is keyed by the folder\n",
        )

    def test_unchanged_prints_unchanged(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = _run(capsys, "record-status", ITEM, "--phase", "`design`")

        assert (code, out) == (0, f"status: unchanged: {ITEM}/ {MILESTONE_PATH}\n")

    def test_pipe_in_a_value_exits_2(
        self, repo: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
    ) -> None:
        code, out, _ = _run(capsys, "record-status", ITEM, "--notes", "a|b")

        assert (code, out) == (2, "")
        assert "notes holds '|'" in caplog.text


class TestRecordOverview:
    def test_written_line(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        code, out, _ = _run(capsys, "record-overview", f"{ITEM}/", "work")

        assert (code, out) == (0, f"overview: written: {ITEM}/ {OVERVIEW_PATH}\n")

    def test_target_deleted_mid_call_exits_2_with_stdout_empty(
        self,
        repo: Path,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        unlink_overview_during_walk(monkeypatch, repo)

        code, out, _ = _run(capsys, "record-overview", ITEM, "work")

        assert (code, out) == (2, "")
        assert f"{OVERVIEW_PATH} changed during the call" in caplog.text

    def test_dry_run_prints_would_write(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        before = _states(repo)

        code, out, _ = _run(capsys, "record-overview", ITEM, "work", "--dry-run")

        assert (code, out) == (0, f"overview: would write: {ITEM}/ {OVERVIEW_PATH}\n")
        assert _states(repo) == before


class TestRecordUnaffected:
    def test_record_keeps_its_outcome_line(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = _run(capsys, "record", ITEM, "k", "v")

        assert (code, out) == (0, f"written: {ITEM}/ k\n")
        assert f"**Last Updated:** {TODAY}" in (repo / "planning/progress.md").read_text(
            encoding="utf-8"
        )


class TestReaderOutputUnchanged:
    def test_status_and_verify_print_the_same_bytes_with_and_without_keyed_structure(
        self, repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ps, "_run_git", lambda *_a: "# branch.head main\0")
        with_keys = [_run(capsys, *args) for args in (["verify"], ["status", "--all", "--json"])]
        (repo / OVERVIEW_PATH).write_text("# Goal\n", encoding="utf-8")
        milestone = (repo / MILESTONE_PATH).read_text(encoding="utf-8")
        (repo / MILESTONE_PATH).write_text(
            milestone.replace(f"`{ITEM}/`", "item").replace(f"`{OTHER}/`", "other"),
            encoding="utf-8",
        )
        (repo / "planning/progress.md").write_text(
            PROGRESS.replace("- `planning/g/old/` — shipped\n", ""), encoding="utf-8"
        )

        without_keys = [_run(capsys, *args) for args in (["verify"], ["status", "--all", "--json"])]

        assert with_keys == without_keys
        assert [code for code, _o, _e in with_keys] == [0, 0]


class TestDocumentation:
    def test_planning_help_lists_the_three_subcommands(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            main(["planning", "--help"])

        out = capsys.readouterr().out
        for name in ("record-status", "record-overview", "complete"):
            assert name in out
        assert "planning/<goal>/overview.md" in out and "status.md" in out

    @pytest.mark.parametrize("name", ["record-status", "record-overview", "complete"])
    def test_each_subcommand_help_describes_every_argument(
        self, capsys: pytest.CaptureFixture[str], name: str
    ) -> None:
        with pytest.raises(SystemExit):
            main(["planning", name, "--help"])

        out = capsys.readouterr().out
        assert "folder" in out and "--dry-run" in out

    def test_main_epilog_gives_an_example_per_subcommand(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            main(["--help"])

        out = capsys.readouterr().out
        for name in ("planning record-status", "planning record-overview", "planning complete"):
            assert name in out

    def test_module_docstring_names_the_files_the_writers_replace(self) -> None:
        doc = inspect.getdoc(ps) or ""

        for token in ("record-status", "record-overview", "complete", "overview.md", "status.md"):
            assert token in doc

    @pytest.mark.parametrize("rel", ["projctl/CLAUDE.md", "CLAUDE.md"])
    def test_claude_md_planning_sections_describe_the_writers(self, rel: str) -> None:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        section = text.split("### Planning Status", 1)[1].split("\n### ", 1)[0]

        for token in ("record-status", "record-overview", "complete", "absent"):
            assert token in section

    def test_projctl_claude_md_lists_r12_the_handler_methods_and_the_tree_comment(self) -> None:
        text = (REPO_ROOT / "projctl/CLAUDE.md").read_text(encoding="utf-8")

        assert "| R12 |" in text
        assert "`record_status()`, `record_overview()`, `complete()`" in text
        tree_line = next(line for line in text.split("\n") if "planning_status.py" in line)
        assert "record writers" in tree_line
