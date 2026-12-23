"""Tests for the planning record writers: record_status(), record_overview() and complete()."""

import fnmatch
import logging
import os
import stat
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from projctl.exceptions import PlatformError
from projctl.handlers import planning_status as ps
from projctl.handlers.planning_status import (
    OUTCOME_ABSENT,
    OUTCOME_UNCHANGED,
    OUTCOME_WRITTEN,
    PlanningRecordError,
    PlanningStatusHandler,
    WriteResult,
    complete_summary,
)
from projctl.handlers.sync import RSYNC_EXCLUDES

TODAY = "2026-12-23"
ITEM = "planning/g/m/issues/9-x"
OTHER = "planning/g/m/issues/two"
FLAT = "planning/f/3-flat"
LOOSE = "planning/f/notes-dir"
MILESTONE_PATH = "planning/g/m/status.md"
OVERVIEW_PATH = "planning/g/overview.md"
FLAT_STATUS_PATH = f"{FLAT}/status.md"
ROW_ITEM = f"| #9 | `{ITEM}/` | writers | `design` | old notes |"
ROW_OTHER = f"| — | `{OTHER}/` | piped \\| text | x | y |"
MILESTONE = (
    "# Milestone\n\n**Status:** Active\n**Updated:** 2026-12-01\n\n"
    "| ID | Folder | Issue | Phase | Notes |\n"
    "|----|--------|-------|:-----:|-------|\n"
    f"{ROW_ITEM}\n{ROW_OTHER}\n\ntrailing prose\n"
)
FLAT_STATUS = "# Flat\n\n**Status:** Implementing\n**Notes:** first\n\nbody\n"
OVERVIEW = "# Goal\n\n## Work items\n\n" f"- `{OTHER}/` — other work\n\n## Later\n\ntext\n"
PROGRESS = (
    "# Progress\n\n**Last Updated:** 2026-12-17\n\n## Active\n\n"
    f"- `{ITEM}/` — implementing\n  - design: approved\n"
    f"- `{OTHER}/` — other\n"
    f"- `{FLAT}/` — flat work\n\n"
    "## Next\n\n"
    f"- `{ITEM}/` — follow-up\n  - detail\n"
    f"- `{OTHER}/` — later\n"
    f"- see `{ITEM}/` — a mention\n\n"
    "## Recently merged\n\n- `planning/g/old/` — shipped\n\n## Done\n"
)


def _write(root: Path, rel: str, text: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _read(root: Path, rel: str) -> str:
    return (root / rel).read_bytes().decode("utf-8")


def _state(root: Path, rel: str):
    path = root / rel
    return path.read_bytes(), path.stat().st_mtime_ns


@pytest.fixture(name="repo")
def repo_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(ps, "get_repo_root", lambda cwd=None, **_kw: tmp_path)
    monkeypatch.setattr(ps, "_run_git", lambda *_a: pytest.fail("git status ran"))
    monkeypatch.setattr(ps, "_today", lambda: TODAY)
    _write(tmp_path, "planning/progress.md", PROGRESS)
    _write(tmp_path, MILESTONE_PATH, MILESTONE)
    _write(tmp_path, OVERVIEW_PATH, OVERVIEW)
    _write(tmp_path, FLAT_STATUS_PATH, FLAT_STATUS)
    for folder in (ITEM, OTHER, LOOSE):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
    return tmp_path


def _handler(root: Path) -> PlanningStatusHandler:
    return PlanningStatusHandler(root)


def _status(
    root: Path,
    folder: str,
    phase: Optional[str] = None,
    notes: Optional[str] = None,
    dry_run: bool = False,
) -> WriteResult:
    return _handler(root).record_status(folder, phase=phase, notes=notes, dry_run=dry_run)


def _overview(root: Path, folder: str, text: str, dry_run: bool = False) -> WriteResult:
    return _handler(root).record_overview(folder, text, dry_run=dry_run)


def _complete(root: Path, folder: str = ITEM, text: str = "done", **kw) -> List[WriteResult]:
    values = {"phase": "merged", "notes": "shipped", "overview": "finished"}
    values.update(kw)
    dry_run = bool(values.pop("dry_run", False))
    return _handler(root).complete(folder, text, dry_run=dry_run, **values)


def _milestone_row(root: Path, folder: str = ITEM) -> str:
    return next(line for line in _read(root, MILESTONE_PATH).split("\n") if f"`{folder}/`" in line)


class TestStatusInFolder:
    def test_phase_and_notes_replace_the_status_line_and_the_notes_line_below_it(
        self, repo: Path
    ) -> None:
        result = _status(repo, FLAT, phase="Reviewing", notes="second")

        assert (result.outcome, result.folder, result.detail) == (
            OUTCOME_WRITTEN,
            FLAT,
            FLAT_STATUS_PATH,
        )
        assert _read(repo, FLAT_STATUS_PATH) == FLAT_STATUS.replace(
            "Implementing", "Reviewing"
        ).replace("first", "second")

    def test_notes_line_is_inserted_directly_below_status_when_absent(self, repo: Path) -> None:
        _write(repo, FLAT_STATUS_PATH, "# Flat\n\n**Status:** Implementing\n\nbody\n")

        _status(repo, FLAT, notes="n1")

        assert _read(repo, FLAT_STATUS_PATH) == (
            "# Flat\n\n**Status:** Implementing\n**Notes:** n1\n\nbody\n"
        )

    def test_status_on_line_20_gets_its_notes_on_line_21_which_the_next_call_replaces(
        self, repo: Path
    ) -> None:
        _write(repo, FLAT_STATUS_PATH, "x\n" * 19 + "**Status:** S\nlater\n")

        _status(repo, FLAT, notes="one")
        lines_after_first = _read(repo, FLAT_STATUS_PATH).split("\n")
        _status(repo, FLAT, notes="two")

        assert lines_after_first[20] == "**Notes:** one"
        lines = _read(repo, FLAT_STATUS_PATH).split("\n")
        assert (lines[19], lines[20], lines[21]) == ("**Status:** S", "**Notes:** two", "later")

    def test_repeat_call_is_unchanged_with_bytes_and_mtime_equal(self, repo: Path) -> None:
        _status(repo, FLAT, phase="Reviewing", notes="second")
        before = _state(repo, FLAT_STATUS_PATH)

        result = _status(repo, FLAT, phase="Reviewing", notes="second")

        assert result.outcome == OUTCOME_UNCHANGED
        assert _state(repo, FLAT_STATUS_PATH) == before

    def test_phase_only_into_a_file_without_notes_inserts_no_notes_line(self, repo: Path) -> None:
        _write(repo, FLAT_STATUS_PATH, "# Flat\n\n**Status:** Implementing\n\nbody\n")

        _status(repo, FLAT, phase="Done")

        assert _read(repo, FLAT_STATUS_PATH) == "# Flat\n\n**Status:** Done\n\nbody\n"

    def test_notes_only_leaves_the_status_line_byte_identical(self, repo: Path) -> None:
        _write(repo, FLAT_STATUS_PATH, "**Status:**   Odd  spacing \n**Notes:** a\n")

        _status(repo, FLAT, notes="b")

        assert _read(repo, FLAT_STATUS_PATH) == "**Status:**   Odd  spacing \n**Notes:** b\n"

    def test_phase_only_leaves_the_notes_line_byte_identical(self, repo: Path) -> None:
        _status(repo, FLAT, phase="Done")

        assert "**Notes:** first\n" in _read(repo, FLAT_STATUS_PATH)

    def test_file_with_no_status_line_in_20_lines_is_absent_for_an_unvalidated_folder(
        self, repo: Path
    ) -> None:
        rel = f"{LOOSE}/status.md"
        _write(repo, rel, "x\n" * 20 + "**Status:** late\n")
        before = _state(repo, rel)

        result = _status(repo, LOOSE, phase="p", notes="n")

        assert (result.outcome, result.detail) == (
            OUTCOME_ABSENT,
            f"{rel}: no **Status:** line in the first 20 lines",
        )
        assert _state(repo, rel) == before


class TestStatusAboveFolder:
    def test_keyed_rows_phase_and_notes_cells_are_replaced_and_every_other_byte_kept(
        self, repo: Path
    ) -> None:
        result = _status(repo, ITEM, phase="code review", notes="new notes")

        assert (result.outcome, result.detail) == (OUTCOME_WRITTEN, MILESTONE_PATH)
        assert _read(repo, MILESTONE_PATH) == MILESTONE.replace(
            ROW_ITEM, f"| #9 | `{ITEM}/` | writers | code review | new notes |"
        )

    def test_cell_already_holding_the_value_keeps_its_padding(self, repo: Path) -> None:
        padded = f"| #9 | `{ITEM}/` | writers |   `design`    | old notes |"
        _write(repo, MILESTONE_PATH, MILESTONE.replace(ROW_ITEM, padded))

        _status(repo, ITEM, phase="`design`", notes="fresh")

        assert _milestone_row(repo) == f"| #9 | `{ITEM}/` | writers |   `design`    | fresh |"

    def test_escaped_pipe_row_the_date_line_and_other_rows_stay_byte_identical(
        self, repo: Path
    ) -> None:
        _status(repo, ITEM, phase="p", notes="n")

        text = _read(repo, MILESTONE_PATH)
        assert ROW_OTHER in text.split("\n")
        assert "**Updated:** 2026-12-01\n" in text and text.endswith("\n\ntrailing prose\n")

    def test_value_ending_in_a_backslash_leaves_the_cell_count_unchanged(self, repo: Path) -> None:
        _status(repo, ITEM, notes="ends\\")

        row = _milestone_row(repo)
        assert row == f"| #9 | `{ITEM}/` | writers | `design` | ends\\ |"
        assert len(ps._table_cells(row)) == 5  # noqa: SLF001 — the parser the writer shares

    def test_phase_only_leaves_the_notes_cell_and_notes_only_the_phase_cell(
        self, repo: Path
    ) -> None:
        _status(repo, ITEM, phase="p1")
        after_phase = _milestone_row(repo)
        _status(repo, ITEM, notes="n1")

        assert after_phase == f"| #9 | `{ITEM}/` | writers | p1 | old notes |"
        assert _milestone_row(repo) == f"| #9 | `{ITEM}/` | writers | p1 | n1 |"

    def test_phase_only_on_a_table_with_no_notes_column_is_absent(self, repo: Path) -> None:
        _write(
            repo,
            MILESTONE_PATH,
            "**Status:** A\n\n| Folder | Phase |\n|---|---|\n" f"| `{ITEM}/` | x |\n",
        )
        before = _state(repo, MILESTONE_PATH)

        result = _status(repo, ITEM, phase="p")

        assert (result.outcome, result.detail) == (
            OUTCOME_ABSENT,
            f"{MILESTONE_PATH}: the keyed row has no Phase or Notes cell",
        )
        assert _state(repo, MILESTONE_PATH) == before

    def test_keyed_row_stopping_short_of_the_notes_cell_is_absent(self, repo: Path) -> None:
        _write(repo, MILESTONE_PATH, MILESTONE.replace(ROW_ITEM, f"| #9 | `{ITEM}/` | w | x |"))

        result = _status(repo, ITEM, notes="n")

        assert result.detail == f"{MILESTONE_PATH}: the keyed row has no Phase or Notes cell"

    @pytest.mark.parametrize(
        "cell",
        [
            "[`9-x`](issues/9-x/)",
            "`9-x/`",
            f"`{ITEM}`",
            f"{ITEM}/",
        ],
        ids=["link", "leaf-name", "no-trailing-slash", "no-backticks"],
    )
    def test_cell_that_is_not_exactly_the_key_matches_no_row(self, repo: Path, cell: str) -> None:
        _write(repo, MILESTONE_PATH, MILESTONE.replace(f"`{ITEM}/`", cell))
        before = _state(repo, MILESTONE_PATH)

        result = _status(repo, ITEM, phase="p")

        assert (result.outcome, result.detail) == (
            OUTCOME_ABSENT,
            f"{MILESTONE_PATH}: no row is keyed by the folder",
        )
        assert _state(repo, MILESTONE_PATH) == before

    def test_keyed_row_inside_a_fence_matches_no_row(self, repo: Path) -> None:
        fenced = MILESTONE.replace("| ID |", "```\n| ID |").replace(
            f"{ROW_OTHER}\n", f"{ROW_OTHER}\n```\n"
        )
        _write(repo, MILESTONE_PATH, fenced)

        result = _status(repo, ITEM, phase="p")

        assert result.detail == f"{MILESTONE_PATH}: no row is keyed by the folder"

    @pytest.mark.parametrize("header", ["phase", "Phase (now)"])
    def test_header_cell_not_reading_exactly_phase_matches_no_column(
        self, repo: Path, header: str
    ) -> None:
        _write(repo, MILESTONE_PATH, MILESTONE.replace("| Phase |", f"| {header} |"))

        result = _status(repo, ITEM, phase="p")

        assert result.outcome == OUTCOME_ABSENT
        assert result.detail.endswith("the keyed row has no Phase or Notes cell")

    def test_no_status_file_on_the_walk_is_absent(self, repo: Path) -> None:
        (repo / MILESTONE_PATH).unlink()

        result = _status(repo, ITEM, phase="p", notes="n")

        assert (result.outcome, result.detail) == (
            OUTCOME_ABSENT,
            "no status.md from the folder up to planning/",
        )
        assert not (repo / MILESTONE_PATH).exists()

    def test_repeat_call_is_unchanged(self, repo: Path) -> None:
        _status(repo, ITEM, phase="p", notes="n")
        before = _state(repo, MILESTONE_PATH)

        result = _status(repo, ITEM, phase="p", notes="n")

        assert result.outcome == OUTCOME_UNCHANGED
        assert _state(repo, MILESTONE_PATH) == before


class TestFolderSpelling:
    @pytest.mark.parametrize(
        "spelling",
        [ITEM, f"{ITEM}/", "planning/g/m/./issues/9-x/", "planning/g/m/issues/../issues/9-x"],
        ids=["no-trailing-slash", "trailing-slash", "dot-segment", "dot-dot-segment"],
    )
    def test_non_canonical_spelling_writes_the_canonical_folders_row(
        self, repo: Path, spelling: str
    ) -> None:
        result = _status(repo, spelling, phase="p")

        assert result.folder == ITEM
        assert _milestone_row(repo) == f"| #9 | `{ITEM}/` | writers | p | old notes |"

    def test_symlinked_folder_writes_the_targets_row(self, repo: Path) -> None:
        (repo / "planning/g/alias").symlink_to(repo / ITEM, target_is_directory=True)

        result = _overview(repo, "planning/g/alias", "via link")

        assert result.folder == ITEM
        assert f"- `{ITEM}/` — via link" in _read(repo, OVERVIEW_PATH)

    def test_dot_slash_prefix_is_refused_as_record_refuses_it(self, repo: Path) -> None:
        with pytest.raises(PlatformError, match="does not start with planning/"):
            _status(repo, f"./{ITEM}", phase="p")

    def test_flat_numbered_folder_writes_its_own_status_file(self, repo: Path) -> None:
        _status(repo, f"{FLAT}/", phase="flat phase")

        assert "**Status:** flat phase\n" in _read(repo, FLAT_STATUS_PATH)

    def test_three_layer_unnumbered_folder_writes_its_milestone_row(self, repo: Path) -> None:
        _status(repo, OTHER, notes="z")

        assert _milestone_row(repo, OTHER) == f"| — | `{OTHER}/` | piped \\| text | x | z |"


class TestInputRefusal:
    @pytest.fixture(autouse=True)
    def _no_root(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            ps, "get_repo_root", lambda *a, **kw: pytest.fail("the root was resolved")
        )

    @pytest.mark.parametrize("bad", ["a|b", "a\rb", "a\nb"], ids=["pipe", "cr", "lf"])
    @pytest.mark.parametrize("name", ["phase", "notes"])
    def test_pipe_or_line_break_in_a_cell_value_is_refused_before_the_tree_is_read(
        self, tmp_path: Path, name: str, bad: str
    ) -> None:
        with pytest.raises(PlatformError, match=name):
            _status(tmp_path, ITEM, **{name: bad})

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_blank_phase_is_refused(self, tmp_path: Path, blank: str) -> None:
        with pytest.raises(PlatformError, match="phase"):
            _status(tmp_path, ITEM, phase=blank)

    def test_record_status_with_neither_value_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(PlatformError, match="--phase or --notes"):
            _status(tmp_path, ITEM)

    @pytest.mark.parametrize("bad", ["", "a\nb"])
    def test_overview_text_empty_or_with_a_line_break_is_refused(
        self, tmp_path: Path, bad: str
    ) -> None:
        with pytest.raises(PlatformError, match="text"):
            _overview(tmp_path, ITEM, bad)

    @pytest.mark.parametrize(
        "kw",
        [{"text": ""}, {"overview": "a\nb"}, {"phase": "a|b"}, {"notes": "\r"}, {"phase": " "}],
    )
    def test_complete_refuses_each_bad_value(self, tmp_path: Path, kw: Dict[str, str]) -> None:
        with pytest.raises(PlatformError):
            _complete(tmp_path, **kw)

    @pytest.mark.parametrize("folder", ["docs/x", "planning/a`b", "planning/a\nb"])
    def test_bad_folder_is_refused(self, tmp_path: Path, folder: str) -> None:
        with pytest.raises(PlatformError):
            _overview(tmp_path, folder, "t")


class TestOverview:
    def test_keyed_line_is_replaced_keeping_its_crlf_ending(self, repo: Path) -> None:
        _write(repo, OVERVIEW_PATH, OVERVIEW.replace("\n", "\r\n"))

        _overview(repo, OTHER, "renamed")

        assert _read(repo, OVERVIEW_PATH) == OVERVIEW.replace("other work", "renamed").replace(
            "\n", "\r\n"
        )

    def test_keyed_line_with_another_separator_is_rewritten_then_unchanged(
        self, repo: Path
    ) -> None:
        _write(
            repo, OVERVIEW_PATH, OVERVIEW.replace(f"`{OTHER}/` — other work", f"`{OTHER}/` -- old")
        )

        first = _overview(repo, OTHER, "new")
        second = _overview(repo, OTHER, "new")

        assert _read(repo, OVERVIEW_PATH) == OVERVIEW.replace("other work", "new")
        assert (first.outcome, second.outcome) == (OUTCOME_WRITTEN, OUTCOME_UNCHANGED)

    def test_new_line_goes_above_the_sections_first_non_blank_line(self, repo: Path) -> None:
        _overview(repo, ITEM, "item work")

        assert _read(repo, OVERVIEW_PATH) == OVERVIEW.replace(
            f"- `{OTHER}/`", f"- `{ITEM}/` — item work\n- `{OTHER}/`"
        )

    def test_new_line_in_an_empty_section_goes_directly_below_the_heading(self, repo: Path) -> None:
        _write(repo, OVERVIEW_PATH, "# G\n\n## Work items\n\n## Later\n")

        _overview(repo, ITEM, "w")

        assert _read(repo, OVERVIEW_PATH) == f"# G\n\n## Work items\n- `{ITEM}/` — w\n\n## Later\n"

    @pytest.mark.parametrize(
        ("before", "after"),
        [
            ("# G\n\nprose\n", f"# G\n\nprose\n\n## Work items\n\n- `{ITEM}/` — w\n"),
            ("# G\n\n", f"# G\n\n## Work items\n\n- `{ITEM}/` — w\n"),
            ("# G\n\nprose", f"# G\n\nprose\n\n## Work items\n\n- `{ITEM}/` — w"),
            (
                "# G\r\n\r\nprose\r\n",
                f"# G\r\n\r\nprose\r\n\r\n## Work items\r\n\r\n- `{ITEM}/` — w\r\n",
            ),
            ("", f"## Work items\n\n- `{ITEM}/` — w\n"),
        ],
        ids=["non-blank-last-line", "blank-last-line", "unterminated", "crlf", "empty-file"],
    )
    def test_missing_section_is_appended_at_the_end(
        self, repo: Path, before: str, after: str
    ) -> None:
        _write(repo, OVERVIEW_PATH, before)

        _overview(repo, ITEM, "w")

        assert _read(repo, OVERVIEW_PATH) == after

    def test_work_items_heading_inside_a_fence_is_not_the_section(self, repo: Path) -> None:
        fenced = "# G\n\n```\n## Work items\n```\n"
        _write(repo, OVERVIEW_PATH, fenced)

        _overview(repo, ITEM, "w")

        assert _read(repo, OVERVIEW_PATH) == fenced + f"\n## Work items\n\n- `{ITEM}/` — w\n"

    def test_missing_overview_is_absent_and_stays_missing(self, repo: Path) -> None:
        (repo / OVERVIEW_PATH).unlink()

        result = _overview(repo, ITEM, "w")

        assert (result.outcome, result.detail) == (
            OUTCOME_ABSENT,
            f"{OVERVIEW_PATH} does not exist",
        )
        assert not (repo / OVERVIEW_PATH).exists()


def _progress(repo: Path) -> str:
    return _read(repo, "planning/progress.md")


def _set_progress(repo: Path, text: str) -> None:
    _write(repo, "planning/progress.md", text)


class TestCompletionEdit:
    def test_complete_removes_the_entry_and_keyed_next_bullets_and_adds_the_finished_line(
        self, repo: Path
    ) -> None:
        results = _complete(repo, text="writers merged")

        assert [r.record for r in results] == ["status", "overview", "progress"]
        assert _progress(repo) == (
            f"# Progress\n\n**Last Updated:** {TODAY}\n\n## Active\n\n"
            f"- `{OTHER}/` — other\n"
            f"- `{FLAT}/` — flat work\n\n"
            "## Next\n\n"
            f"- `{OTHER}/` — later\n"
            f"- see `{ITEM}/` — a mention\n\n"
            "## Recently merged\n\n"
            f"- `{ITEM}/` — writers merged\n"
            "- `planning/g/old/` — shipped\n\n## Done\n"
        )

    def test_entry_with_interior_blank_lines_is_removed_whole(self, repo: Path) -> None:
        _set_progress(
            repo,
            PROGRESS.replace("  - design: approved\n", "  - design: approved\n\n  - more: x\n"),
        )

        _complete(repo)

        assert "more: x" not in _progress(repo)
        assert f"## Active\n\n- `{OTHER}/` — other\n" in _progress(repo)

    def test_only_entry_removed_leaves_an_empty_active_section(self, repo: Path) -> None:
        _set_progress(
            repo,
            f"**Last Updated:** 2026-12-17\n\n## Active\n\n- `{ITEM}/` — x\n\n"
            "## Recently merged\n\n",
        )

        _complete(repo, text="t")

        assert _progress(repo) == (
            f"**Last Updated:** {TODAY}\n\n## Active\n\n\n## Recently merged\n- `{ITEM}/` — t\n\n"
        )
        _handler(repo).verify()

    def test_last_entry_removed_keeps_the_entries_above(self, repo: Path) -> None:
        _complete(repo, folder=FLAT)

        assert f"- `{OTHER}/` — other\n\n## Next" in _progress(repo)

    def test_keyed_next_bullets_go_with_their_indented_lines_and_others_stay(
        self, repo: Path
    ) -> None:
        _complete(repo)

        text = _progress(repo)
        assert "follow-up" not in text and "  - detail" not in text
        assert f"- `{OTHER}/` — later\n- see `{ITEM}/` — a mention\n" in text

    def test_next_bullet_is_removed_only_when_headed_by_the_key_and_an_em_dash(
        self, repo: Path
    ) -> None:
        upcoming = (
            "## Next\n\n"
            f"- `{ITEM}/` — remove\n  - continuation\n"
            f"- `{ITEM}/` -- keep\n  - kept detail\n"
            f"- `{ITEM}/`—tight\n"
            f"- `{ITEM}/` x\n"
            f"- `{OTHER}/` — later\n\n"
        )
        _set_progress(repo, PROGRESS.split("## Next")[0] + upcoming + "## Recently merged\n")

        _complete(repo, text="t")

        assert _progress(repo).split("## Next")[1].split("## Recently merged")[0] == (
            "\n\n"
            f"- `{ITEM}/` -- keep\n  - kept detail\n"
            f"- `{ITEM}/`—tight\n"
            f"- `{ITEM}/` x\n"
            f"- `{OTHER}/` — later\n\n"
        )

    def test_duplicated_keyed_next_bullets_are_all_removed(self, repo: Path) -> None:
        _set_progress(repo, PROGRESS.replace("## Next\n\n", f"## Next\n\n- `{ITEM}/` — again\n"))

        _complete(repo)

        assert "again" not in _progress(repo) and "follow-up" not in _progress(repo)

    def test_finished_heading_is_matched_ignoring_case(self, repo: Path) -> None:
        _set_progress(repo, PROGRESS.replace("## Recently merged", "## Recently Merged"))

        _complete(repo, text="t")

        assert f"## Recently Merged\n\n- `{ITEM}/` — t\n- `planning/g/old/`" in _progress(repo)

    def test_repeat_with_other_text_replaces_the_line_in_place_and_same_text_is_unchanged(
        self, repo: Path
    ) -> None:
        _complete(repo, text="first")
        _set_progress(repo, _progress(repo).replace("- `planning/g/old/` — shipped\n", ""))
        _set_progress(
            repo, _progress(repo).replace("## Recently merged\n\n", "## Recently merged\n\nx\n")
        )

        _complete(repo, text="second")
        middle = _progress(repo)
        results = _complete(repo, text="second")

        assert f"## Recently merged\n\nx\n- `{ITEM}/` — second\n" in middle
        assert [r.outcome for r in results] == [OUTCOME_UNCHANGED] * 3
        assert _progress(repo) == middle

    def test_finished_line_with_another_separator_is_rewritten_then_unchanged(
        self, repo: Path
    ) -> None:
        _set_progress(
            repo,
            PROGRESS.replace(
                "## Recently merged\n\n", f"## Recently merged\n\n- `{ITEM}/` -- old\n"
            ),
        )

        _complete(repo, text="new")
        first = _progress(repo)
        second = _complete(repo, text="new")[-1]

        assert f"## Recently merged\n\n- `{ITEM}/` — new\n- `planning/g/old/`" in first
        assert second.outcome == OUTCOME_UNCHANGED

    def test_missing_finished_heading_gets_a_new_section_after_the_active_section(
        self, repo: Path
    ) -> None:
        _set_progress(repo, PROGRESS.split("## Next")[0] + "## Done\n")

        _complete(repo, text="t")

        assert _progress(repo).endswith(
            f"- `{FLAT}/` — flat work\n\n## Recently merged\n\n- `{ITEM}/` — t\n\n## Done\n"
        )

    def test_missing_heading_when_the_removed_entry_was_the_last_one(self, repo: Path) -> None:
        _set_progress(repo, PROGRESS.split("## Next")[0] + "## Done\n")

        _complete(repo, folder=FLAT, text="t")

        assert _progress(repo).endswith(
            f"- `{OTHER}/` — other\n\n## Recently merged\n\n- `{FLAT}/` — t\n\n## Done\n"
        )

    def test_missing_heading_with_an_empty_active_section(self, repo: Path) -> None:
        _set_progress(repo, "**Last Updated:** 2026-12-17\n\n## Active\n\n## Done\n")

        _complete(repo, text="t")

        assert _progress(repo) == (
            f"**Last Updated:** {TODAY}\n\n## Active\n\n## Recently merged\n\n- `{ITEM}/` — t\n"
            "\n## Done\n"
        )

    def test_folder_with_no_entry_still_gets_its_finished_line(self, repo: Path) -> None:
        _set_progress(
            repo, PROGRESS.replace(f"- `{ITEM}/` — implementing\n  - design: approved\n", "")
        )

        _complete(repo, text="t")

        assert f"## Recently merged\n\n- `{ITEM}/` — t\n" in _progress(repo)

    def test_last_updated_below_the_edits_is_set_at_its_shifted_line(self, repo: Path) -> None:
        moved = PROGRESS.replace("**Last Updated:** 2026-12-17\n\n", "") + (
            "\n**Last Updated:** 2026-12-17\n"
        )
        _set_progress(repo, moved)

        _complete(repo, text="t")

        lines = _progress(repo).split("\n")
        assert lines[-2] == f"**Last Updated:** {TODAY}"
        assert lines.count(f"**Last Updated:** {TODAY}") == 1 and "2026-12-17" not in lines

    def test_last_updated_is_kept_when_progress_does_not_change(self, repo: Path) -> None:
        _complete(repo, text="t")
        _set_progress(repo, _progress(repo).replace(TODAY, "2026-12-01"))

        _complete(repo, text="t")

        assert "**Last Updated:** 2026-12-01" in _progress(repo)

    def test_complete_writes_status_and_overview_through_the_primitives_edits(
        self, repo: Path
    ) -> None:
        _complete(repo, phase="merged", notes="shipped", overview="finished")

        assert _milestone_row(repo) == f"| #9 | `{ITEM}/` | writers | merged | shipped |"
        assert f"- `{ITEM}/` — finished\n- `{OTHER}/`" in _read(repo, OVERVIEW_PATH)

    def test_absent_records_discard_their_values_and_the_summary_names_them(
        self, repo: Path
    ) -> None:
        (repo / MILESTONE_PATH).write_text("**Status:** A\n", encoding="utf-8")
        (repo / OVERVIEW_PATH).unlink()

        results = _complete(repo)

        assert [r.outcome for r in results] == [OUTCOME_ABSENT, OUTCOME_ABSENT, OUTCOME_WRITTEN]
        assert complete_summary(results) == "absent: status, overview"
        assert not (repo / OVERVIEW_PATH).exists()

    def test_summary_reads_complete_when_no_record_is_absent(self, repo: Path) -> None:
        assert complete_summary(_complete(repo)) == "complete"


BOM = "﻿"


class TestBytes:
    @pytest.mark.parametrize(
        ("folder", "rel", "original", "edited"),
        [
            (
                ITEM,
                MILESTONE_PATH,
                MILESTONE,
                MILESTONE.replace(ROW_ITEM, f"| #9 | `{ITEM}/` | writers | P | N |"),
            ),
            (
                FLAT,
                FLAT_STATUS_PATH,
                FLAT_STATUS,
                FLAT_STATUS.replace("Implementing\n**Notes:** first", "P\n**Notes:** N"),
            ),
        ],
        ids=["row", "in-folder"],
    )
    def test_crlf_bom_and_missing_final_newline_survive_record_status(
        self, repo: Path, folder: str, rel: str, original: str, edited: str
    ) -> None:
        def crlf(text: str) -> str:
            return (BOM + "x\n" + text).replace("\n", "\r\n").rstrip("\r\n")

        _write(repo, rel, crlf(original))

        result = _status(repo, folder, phase="P", notes="N")

        assert result.outcome == OUTCOME_WRITTEN
        assert _read(repo, rel) == crlf(edited)

    def test_crlf_bom_and_missing_final_newline_survive_record_overview(self, repo: Path) -> None:
        _write(repo, OVERVIEW_PATH, BOM + OVERVIEW.replace("\n", "\r\n").rstrip("\r\n"))

        _overview(repo, ITEM, "w")

        expected = BOM + OVERVIEW.replace(f"- `{OTHER}/`", f"- `{ITEM}/` — w\n- `{OTHER}/`")
        assert _read(repo, OVERVIEW_PATH) == expected.replace("\n", "\r\n").rstrip("\r\n")

    def test_crlf_bom_and_missing_final_newline_survive_complete(self, repo: Path) -> None:
        _set_progress(repo, BOM + PROGRESS.replace("\n", "\r\n").rstrip("\r\n"))

        results = _complete(repo, text="t")

        completed = (
            f"{BOM}# Progress\n\n**Last Updated:** {TODAY}\n\n## Active\n\n"
            f"- `{OTHER}/` — other\n"
            f"- `{FLAT}/` — flat work\n\n"
            "## Next\n\n"
            f"- `{OTHER}/` — later\n"
            f"- see `{ITEM}/` — a mention\n\n"
            "## Recently merged\n\n"
            f"- `{ITEM}/` — t\n"
            "- `planning/g/old/` — shipped\n\n## Done"
        )
        assert results[-1].outcome == OUTCOME_WRITTEN
        assert _progress(repo) == completed.replace("\n", "\r\n")

    def test_bom_before_status_on_line_1_leaves_that_line_unmatched(self, repo: Path) -> None:
        rel = f"{LOOSE}/status.md"
        _write(repo, rel, BOM + "**Status:** S\n")
        before = _state(repo, rel)

        result = _status(repo, LOOSE, phase="p")

        assert result.outcome == OUTCOME_ABSENT
        assert _state(repo, rel) == before

    def test_bom_before_work_items_on_line_1_leaves_that_line_and_appends_a_section(
        self, repo: Path
    ) -> None:
        _write(repo, OVERVIEW_PATH, BOM + "## Work items\n")

        _overview(repo, ITEM, "w")

        assert _read(repo, OVERVIEW_PATH) == (
            BOM + f"## Work items\n\n## Work items\n\n- `{ITEM}/` — w\n"
        )


def _spy_mkstemp(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    names: List[str] = []
    real_mkstemp = ps.tempfile.mkstemp

    def spy(*args, **kwargs):
        descriptor, name = real_mkstemp(*args, **kwargs)
        names.append(name)
        return descriptor, name

    monkeypatch.setattr(ps.tempfile, "mkstemp", spy)
    return names


class TestPerTarget:
    @pytest.mark.parametrize(
        ("rel", "call"),
        [
            (MILESTONE_PATH, lambda r: _status(r, ITEM, phase="p")),
            (OVERVIEW_PATH, lambda r: _overview(r, ITEM, "w")),
            (MILESTONE_PATH, _complete),
            (OVERVIEW_PATH, _complete),
            ("planning/progress.md", _complete),
        ],
        ids=["status", "overview", "complete-status", "complete-overview", "complete-progress"],
    )
    def test_write_keeps_mode_0640_and_uses_a_named_temporary_file_in_the_files_directory(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, rel: str, call
    ) -> None:
        (repo / rel).chmod(0o640)
        names = _spy_mkstemp(monkeypatch)

        call(repo)

        target = repo / rel
        assert stat.S_IMODE(target.stat().st_mode) == 0o640
        temps = [Path(n) for n in names if Path(n).parent == target.parent]
        assert len(temps) == 1
        assert temps[0].name.startswith(f".{target.name}.") and temps[0].name.endswith(".record~")
        assert any(fnmatch.fnmatch(temps[0].name, pattern) for pattern in RSYNC_EXCLUDES)
        assert not temps[0].exists()

    def test_verbose_logs_root_folder_targets_matches_and_both_passes(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger=ps.__name__)

        _complete(repo)

        log = caplog.text
        assert f"writer root: {repo}" in log
        assert f"writer folder: {ITEM}" in log
        assert f"status target: {repo / MILESTONE_PATH}" in log
        assert f"overview target: {repo / OVERVIEW_PATH}" in log
        assert "keyed row on line 8" in log
        assert "overview: inserting above line 5" in log
        assert "progress: removing lines 7-8" in log
        assert "disk pass: valid" in log and "candidate pass: valid" in log


class TestFindingsBlockWrites:
    def test_finding_anywhere_blocks_every_writer_with_nothing_changed(self, repo: Path) -> None:
        _write(repo, "planning/g/m/issues/two/design.md", "no marker\n")
        before = [
            _state(repo, rel) for rel in (MILESTONE_PATH, OVERVIEW_PATH, "planning/progress.md")
        ]

        for call in (
            lambda: _status(repo, ITEM, phase="p"),
            lambda: _overview(repo, ITEM, "w"),
            lambda: _complete(repo),
        ):
            with pytest.raises(PlanningRecordError) as err:
                call()
            assert not err.value.candidate

        after = [
            _state(repo, rel) for rel in (MILESTONE_PATH, OVERVIEW_PATH, "planning/progress.md")
        ]
        assert after == before

    def test_symlinked_target_is_refused_before_the_disk_pass(self, repo: Path) -> None:
        real = repo / "planning/g/real-overview.md"
        (repo / OVERVIEW_PATH).rename(real)
        (repo / OVERVIEW_PATH).symlink_to(real)

        with pytest.raises(PlatformError, match="symlink"):
            _overview(repo, ITEM, "w")

        assert (repo / OVERVIEW_PATH).is_symlink() and real.read_text(encoding="utf-8") == OVERVIEW


class TestR12:
    def test_duplicated_keyed_finished_line_is_one_finding_naming_both_lines(
        self, repo: Path
    ) -> None:
        _set_progress(repo, PROGRESS.replace("## Done", "- `planning/g/old/` — again\n\n## Done"))

        with pytest.raises(PlanningRecordError) as err:
            _handler(repo).verify()

        assert [f.render() for f in err.value.findings] == [
            "planning/progress.md:23: `planning/g/old/` also heads line 21 of the finished list"
            " — keep one line"
        ]

    def test_duplicated_work_items_line_in_a_validated_goals_overview_is_a_finding(
        self, repo: Path
    ) -> None:
        _write(
            repo,
            OVERVIEW_PATH,
            OVERVIEW.replace("\n\n## Later", f"\n- `{OTHER}/` — dup\n\n## Later"),
        )

        with pytest.raises(PlanningRecordError) as err:
            _handler(repo).verify()

        assert [f.render() for f in err.value.findings] == [
            f"{OVERVIEW_PATH}:6: `{OTHER}/` also heads line 5 under ## Work items — keep one line"
        ]

    def test_key_filling_two_rows_of_one_status_file_is_a_finding(self, repo: Path) -> None:
        _write(
            repo,
            MILESTONE_PATH,
            MILESTONE.replace(ROW_OTHER, f"{ROW_OTHER}\n| x | `{ITEM}/` | a | b | c |"),
        )

        with pytest.raises(PlanningRecordError) as err:
            _handler(repo).verify()

        assert [f.render() for f in err.value.findings] == [
            f"{MILESTONE_PATH}:10: `{ITEM}/` also fills the row on line 8 — keep the key in one row"
        ]

    @pytest.mark.parametrize(
        "extra",
        [
            ("## Next\n\n", f"## Next\n\n- `{OTHER}/` — dup\n"),
            ("## Done\n", f"## Done\n\n- `{ITEM}/` — a\n- `{ITEM}/` — b\n"),
            (
                "## Recently merged\n\n",
                "## Recently merged\n\n- `planning/g/old` — x\n- `planning/g/old` — y\n",
            ),
        ],
        ids=["next-bullets", "other-heading", "no-trailing-slash"],
    )
    def test_structures_r12_does_not_own_give_no_finding(self, repo: Path, extra) -> None:
        _set_progress(repo, PROGRESS.replace(*extra))

        _handler(repo).verify()

    def test_overview_that_is_a_directory_is_an_r12_finding(self, repo: Path) -> None:
        (repo / OVERVIEW_PATH).unlink()
        (repo / OVERVIEW_PATH).mkdir()

        with pytest.raises(PlanningRecordError) as err:
            _handler(repo).verify()

        assert [(f.rule, f.render()) for f in err.value.findings] == [
            (
                "R12",
                f"{OVERVIEW_PATH}: is not a regular file — remove the directory, then create the file",
            )
        ]

    def test_overview_that_is_not_utf8_is_an_r11_finding(self, repo: Path) -> None:
        (repo / OVERVIEW_PATH).write_bytes(b"# G\n\xff\n")

        with pytest.raises(PlanningRecordError) as err:
            _handler(repo).verify()

        assert [(f.rule, f.line) for f in err.value.findings] == [("R11", 2)]

    def test_overview_of_a_goal_holding_no_validated_folder_is_not_read(self, repo: Path) -> None:
        (repo / "planning/unused/overview.md").mkdir(parents=True)

        _handler(repo).verify()


class TestPassExtensions:
    def test_candidate_text_stands_in_for_any_file(self, repo: Path) -> None:
        path = repo / MILESTONE_PATH
        duplicated = MILESTONE.replace(ROW_OTHER, f"{ROW_OTHER}\n| x | `{ITEM}/` | a | b | c |")

        with pytest.raises(PlanningRecordError) as err:
            ps._ValidationPass(repo, candidates={path: duplicated}).run()

        assert err.value.candidate
        assert [f.rule for f in err.value.findings] == ["R12"]
        assert _read(repo, MILESTONE_PATH) == MILESTONE

    def test_candidate_value_making_another_key_fill_a_second_row_writes_nothing(
        self, repo: Path
    ) -> None:
        before = _state(repo, MILESTONE_PATH)

        with pytest.raises(PlanningRecordError) as err:
            _status(repo, ITEM, notes=f"`{OTHER}/`")

        assert err.value.candidate
        assert err.value.findings[0].problem.startswith(f"`{OTHER}/` also fills the row on line")
        assert _state(repo, MILESTONE_PATH) == before

    def test_target_no_validated_folder_reaches_is_still_checked(self, repo: Path) -> None:
        rel = f"{LOOSE}/status.md"
        key = f"`{LOOSE}/`"
        _write(
            repo,
            rel,
            f"| Folder | Phase | Notes |\n|---|---|---|\n| {key} | a | b |\n| {key} | c | d |\n",
        )
        _handler(repo).verify()

        with pytest.raises(PlanningRecordError) as err:
            _status(repo, LOOSE, phase="p")

        assert [f.rule for f in err.value.findings] == ["R12"]

    def test_target_status_file_is_not_checked_for_its_status_line(self, repo: Path) -> None:
        rel = f"{LOOSE}/status.md"
        _write(repo, rel, "# no marker here\n")

        result = _status(repo, LOOSE, phase="p")

        assert result.outcome == OUTCOME_ABSENT

    def test_targets_and_candidates_are_both_optional(self, repo: Path) -> None:
        validation = ps._ValidationPass(repo).run()

        assert [item.folder for item in validation.items] == [FLAT, ITEM, OTHER]

    def test_dry_run_reports_would_write_and_changes_nothing(self, repo: Path) -> None:
        paths = (MILESTONE_PATH, OVERVIEW_PATH, "planning/progress.md")
        before = [_state(repo, rel) for rel in paths]

        results = _complete(repo, dry_run=True)

        assert [r.render() for r in results] == [
            f"status: would write: {ITEM}/ {MILESTONE_PATH}",
            f"overview: would write: {ITEM}/ {OVERVIEW_PATH}",
            f"progress: would write: {ITEM}/ planning/progress.md",
        ]
        assert [_state(repo, rel) for rel in paths] == before

    def test_dry_run_still_detects_a_concurrent_change(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_run = ps._ValidationPass.run
        calls: List[int] = []

        def run(self):
            result = real_run(self)
            calls.append(1)
            if len(calls) == 2:
                (repo / OVERVIEW_PATH).write_text("changed\n", encoding="utf-8")
            return result

        monkeypatch.setattr(ps._ValidationPass, "run", run)

        with pytest.raises(PlatformError, match=f"{OVERVIEW_PATH} changed during the call"):
            _overview(repo, ITEM, "w", dry_run=True)


def unlink_overview_during_walk(monkeypatch: pytest.MonkeyPatch, repo: Path) -> None:
    """Delete the goal overview after the writers plan it and before the disk pass reads it."""
    real_walk = ps.walk

    def walk(root):
        (repo / OVERVIEW_PATH).unlink(missing_ok=True)
        yield from real_walk(root)

    monkeypatch.setattr(ps, "walk", walk)


class TestWriteFailures:
    def test_failed_replace_names_the_files_already_replaced(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_replace = os.replace

        def refuse_overview(src, dst):
            if str(dst).endswith("overview.md"):
                raise OSError(28, "No space left on device")
            real_replace(src, dst)

        monkeypatch.setattr(ps.os, "replace", refuse_overview)
        progress_before = _state(repo, "planning/progress.md")

        with pytest.raises(PlatformError, match=f"already replaced: {MILESTONE_PATH}; rerun"):
            _complete(repo)

        assert "merged" in _milestone_row(repo)
        assert _state(repo, "planning/progress.md") == progress_before
        assert not list((repo / "planning").rglob("*.record~"))

    def test_concurrent_change_after_a_replace_names_the_replaced_file(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_replace_file = ps._replace_file

        def replace_then_touch(path, text, mode):
            real_replace_file(path, text, mode)
            if path.name == "status.md":
                (repo / OVERVIEW_PATH).write_text("changed\n", encoding="utf-8")

        monkeypatch.setattr(ps, "_replace_file", replace_then_touch)

        with pytest.raises(PlatformError) as err:
            _complete(repo)

        assert str(err.value) == (
            f"{OVERVIEW_PATH} changed during the call; already replaced: {MILESTONE_PATH}; rerun"
        )

    def test_target_deleted_between_plan_and_disk_pass_is_a_concurrent_change(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        unlink_overview_during_walk(monkeypatch, repo)

        with pytest.raises(PlatformError, match=f"{OVERVIEW_PATH} changed during the call; rerun"):
            _overview(repo, ITEM, "w")

        assert not (repo / OVERVIEW_PATH).exists()

    def test_record_keeps_its_own_concurrent_change_message(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_run = ps._ValidationPass.run
        calls: List[int] = []

        def run(self):
            result = real_run(self)
            calls.append(1)
            if len(calls) == 2:
                _set_progress(repo, PROGRESS + "x\n")
            return result

        monkeypatch.setattr(ps._ValidationPass, "run", run)

        with pytest.raises(PlatformError) as err:
            _handler(repo).record(ITEM, "k", "v")

        assert str(err.value) == "progress.md changed during the call; rerun"


class TestRendering:
    @pytest.mark.parametrize(
        ("outcome", "dry_run", "line"),
        [
            (OUTCOME_WRITTEN, False, "status: written: planning/x/ planning/s.md"),
            (OUTCOME_WRITTEN, True, "status: would write: planning/x/ planning/s.md"),
            (OUTCOME_UNCHANGED, False, "status: unchanged: planning/x/ planning/s.md"),
            (OUTCOME_ABSENT, False, "status: absent: planning/x/ — planning/s.md"),
        ],
    )
    def test_each_outcome_renders_its_line(self, outcome: str, dry_run: bool, line: str) -> None:
        result = WriteResult("status", outcome, "planning/x", "planning/s.md", dry_run)

        assert result.render() == line


class TestParserEdges:
    def test_keyed_lines_inside_a_fence_under_work_items_are_not_keyed(self, repo: Path) -> None:
        fenced = OVERVIEW.replace("\n\n## Later", f"\n```\n- `{OTHER}/` — sample\n```\n\n## Later")
        _write(repo, OVERVIEW_PATH, fenced)

        _handler(repo).verify()
        _overview(repo, OTHER, "renamed")

        assert _read(repo, OVERVIEW_PATH) == fenced.replace("other work", "renamed")

    def test_unterminated_row_without_a_trailing_pipe_still_yields_its_last_cell(
        self, repo: Path
    ) -> None:
        table = f"**Status:** A\n\n| Folder | Phase | Notes |\n|---|---|---|\n| `{ITEM}/` | a | b"
        _write(repo, MILESTONE_PATH, table)

        _status(repo, ITEM, notes="c")

        assert _read(repo, MILESTONE_PATH) == table[: -len(" b")] + " c "

    def test_pipe_line_without_a_delimiter_row_is_no_table(self, repo: Path) -> None:
        _write(repo, MILESTONE_PATH, f"**Status:** A\n\n| `{ITEM}/` | a | b |\n\n|\n")

        result = _status(repo, ITEM, phase="p")

        assert result.detail == f"{MILESTONE_PATH}: no row is keyed by the folder"

    def test_overview_of_a_goal_with_no_validated_folder_is_written_and_checked(
        self, repo: Path
    ) -> None:
        folder = "planning/z/loose"
        (repo / folder).mkdir(parents=True)
        _write(repo, "planning/z/overview.md", "## Work items\n")
        _overview(repo, folder, "w")
        _write(
            repo,
            "planning/z/overview.md",
            f"## Work items\n- `{folder}/` — a\n- `{folder}/` — b\n",
        )
        _handler(repo).verify()

        with pytest.raises(PlanningRecordError) as err:
            _overview(repo, folder, "w")

        assert [f.render() for f in err.value.findings] == [
            f"planning/z/overview.md:3: `{folder}/` also heads line 2 under ## Work items"
            " — keep one line"
        ]
