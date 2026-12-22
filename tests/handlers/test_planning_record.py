"""Tests for PlanningStatusHandler.record() — the keyed writer for the progress file's Active section."""

import fnmatch
import os
import re
import shutil
import stat
import threading
from pathlib import Path
from typing import Callable, Dict, List

import pytest

from projctl.exceptions import PlatformError
from projctl.handlers import planning_status as ps
from projctl.handlers.planning_status import (
    OUTCOME_UNCHANGED,
    OUTCOME_WRITTEN,
    PlanningRecordError,
    PlanningStatusHandler,
)
from projctl.handlers.sync import RSYNC_EXCLUDES

TODAY = "2026-12-21"
FOLDER = "planning/g/m/issues/one"
PROGRESS = (
    "# Progress\n\n**Last Updated:** 2026-12-17\n\n## Active\n\n"
    f"- `{FOLDER}/` — in review\n  - on-device: run\n\n## Done\n"
)


def _write(root: Path, rel: str, text: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _progress(root: Path) -> Path:
    return root / "planning/progress.md"


def _set_progress(root: Path, data: str) -> None:
    _progress(root).write_bytes(data.encode("utf-8"))


def _text(root: Path) -> str:
    return _progress(root).read_bytes().decode("utf-8")


def _state(root: Path):
    path = _progress(root)
    return path.read_bytes(), path.stat().st_mtime_ns


@pytest.fixture(name="repo")
def repo_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(ps, "get_repo_root", lambda cwd=None, **_kw: tmp_path)
    monkeypatch.setattr(ps, "_run_git", lambda *_a: pytest.fail("git status ran"))
    monkeypatch.setattr(ps, "_today", lambda: TODAY)
    _write(tmp_path, "planning/progress.md", PROGRESS)
    (tmp_path / FOLDER).mkdir(parents=True)
    return tmp_path


def _record(root: Path, folder: str, key: str, text: str, dry_run: bool = False):
    return PlanningStatusHandler(root).record(folder, key, text, dry_run=dry_run)


def _active(body: str, updated: str = "**Last Updated:** 2026-12-17") -> str:
    return f"# P\n\n{updated}\n\n## Active\n\n{body}\n## Done\n"


def _run_on_second_pass(
    monkeypatch: pytest.MonkeyPatch, action: Callable[[], None], after_run: bool = True
) -> None:
    """Run `action` once, right after the candidate pass, before the re-read."""
    real_run = ps._ValidationPass.run  # noqa: SLF001 — the window under test sits between passes
    calls: List[int] = []

    def run(self):
        result = real_run(self)
        calls.append(1)
        if len(calls) == 2 and after_run:
            action()
        return result

    monkeypatch.setattr(
        ps._ValidationPass, "run", run
    )  # noqa: SLF001 — patches the pass under test


def _bounded(call: Callable[[], object], timeout: float = 5.0) -> List[BaseException]:
    """Run `call` in a thread; fail the test when it does not end within `timeout`."""
    raised: List[BaseException] = []

    def target() -> None:
        try:
            call()
        except BaseException as err:  # pylint: disable=broad-except  # handed back to the test
            raised.append(err)

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(timeout)
    assert not worker.is_alive(), "the call blocked"
    return raised


class TestInsertKeyedLine:
    def test_missing_key_is_inserted_below_the_entrys_last_line_and_verify_passes(
        self, repo: Path
    ) -> None:
        result = _record(repo, FOLDER, "design", "approved")

        assert (result.outcome, result.folder, result.key) == (OUTCOME_WRITTEN, FOLDER, "design")
        assert _text(repo) == PROGRESS.replace("2026-12-17", TODAY).replace(
            "  - on-device: run\n", "  - on-device: run\n  - design: approved\n"
        )
        PlanningStatusHandler(repo).verify()

    def test_blank_line_inside_the_entry_does_not_move_the_insertion_below_it(
        self, repo: Path
    ) -> None:
        _set_progress(repo, _active(f"- `{FOLDER}/` — x\n  - a: 1\n\n  - b: 2\n"))

        _record(repo, FOLDER, "c", "3")

        assert f"  - a: 1\n\n  - b: 2\n  - c: 3\n\n## Done" in _text(repo)

    def test_insertion_lands_before_the_next_entry(self, repo: Path) -> None:
        _write(repo, "planning/g/two/x.md")
        _set_progress(repo, _active(f"- `{FOLDER}/` — x\n- `planning/g/two/` — y\n"))

        _record(repo, FOLDER, "k", "v")

        assert f"- `{FOLDER}/` — x\n  - k: v\n- `planning/g/two/` — y\n" in _text(repo)


class TestReplaceKeyedLine:
    def test_key_on_an_indented_line_replaces_that_line_alone(self, repo: Path) -> None:
        _record(repo, FOLDER, "on-device", "declined by user")

        assert _text(repo) == PROGRESS.replace("2026-12-17", TODAY).replace(
            "on-device: run", "on-device: declined by user"
        )

    @pytest.mark.parametrize("spelling", [f"{FOLDER}/", FOLDER])
    def test_key_on_the_head_replaces_its_text_and_keeps_the_path_spelling(
        self, repo: Path, spelling: str
    ) -> None:
        _set_progress(repo, _active(f"- `{spelling}` — phase: design\n  - on-device: run\n"))

        _record(repo, FOLDER, "phase", "review")

        assert f"- `{spelling}` — phase: review\n  - on-device: run\n" in _text(repo)

    def test_key_never_matches_by_prefix(self, repo: Path) -> None:
        _set_progress(repo, _active(f"- `{FOLDER}/` — x\n  - design review: ok\n"))

        _record(repo, FOLDER, "design", "done")

        assert "  - design review: ok\n  - design: done\n" in _text(repo)

    def test_line_without_a_key_separator_never_matches(self, repo: Path) -> None:
        _set_progress(repo, _active(f"- `{FOLDER}/` — x\n  - design complete\n"))

        _record(repo, FOLDER, "design complete", "yes")

        assert "  - design complete\n  - design complete: yes\n" in _text(repo)

    def test_untouched_lines_keep_every_byte_around_an_in_place_edit(self, repo: Path) -> None:
        body = f"- `{FOLDER}/`   —   head  \n    - four: a\n\n\t- tab: b\n"
        _set_progress(repo, _active(body))

        _record(repo, FOLDER, "tab", "c")

        assert _text(repo) == _active(
            body.replace("tab: b", "tab: c"), f"**Last Updated:** {TODAY}"
        )

    def test_separator_less_head_yields_its_key_and_keeps_its_form(self, repo: Path) -> None:
        _set_progress(repo, _active(f"- `{FOLDER}/` phase: design\n"))

        _record(repo, FOLDER, "phase", "review")

        assert f"- `{FOLDER}/` phase: review\n" in _text(repo)

    def test_empty_head_gets_an_indented_line_and_stays_empty(self, repo: Path) -> None:
        _set_progress(repo, _active(f"- `{FOLDER}/`\n"))

        _record(repo, FOLDER, "k", "v")

        assert f"- `{FOLDER}/`\n  - k: v\n" in _text(repo)


class TestNewEntry:
    def test_new_entry_lands_after_the_last_entrys_last_line(self, repo: Path) -> None:
        (repo / "planning/g/two").mkdir(parents=True)

        _record(repo, "planning/g/two", "research", "done")

        assert "  - on-device: run\n- `planning/g/two/` — research: done\n\n## Done" in _text(repo)

    def test_new_entry_in_an_empty_section_lands_directly_after_the_heading(
        self, repo: Path
    ) -> None:
        _set_progress(repo, "**Last Updated:** x\n\n## Active\n\n## Done\n")

        _record(repo, FOLDER, "k", "v")

        assert _text(repo) == (
            f"**Last Updated:** {TODAY}\n\n## Active\n- `{FOLDER}/` — k: v\n\n## Done\n"
        )

    def test_symlink_argument_writes_the_target_folder(self, repo: Path) -> None:
        (repo / "planning/g/real").mkdir(parents=True)
        (repo / "planning/g/alias").symlink_to(repo / "planning/g/real")

        result = _record(repo, "planning/g/alias/", "k", "v")

        assert result.folder == "planning/g/real"
        assert "- `planning/g/real/` — k: v\n" in _text(repo)


class TestEntryLookup:
    @pytest.mark.parametrize("written, argument", [(f"{FOLDER}/", FOLDER), (FOLDER, f"{FOLDER}/")])
    def test_trailing_slash_does_not_change_which_entry_is_found(
        self, repo: Path, written: str, argument: str
    ) -> None:
        _set_progress(repo, _active(f"- `{written}` — x\n"))

        _record(repo, argument, "k", "v")

        assert _text(repo).count("- `planning/") == 1
        PlanningStatusHandler(repo).verify()

    def test_symlink_to_an_entrys_folder_finds_that_entry(self, repo: Path) -> None:
        (repo / "planning/alias").symlink_to(repo / FOLDER)

        _record(repo, "planning/alias", "k", "v")

        assert _text(repo).count("- `planning/") == 1
        assert "  - on-device: run\n  - k: v\n" in _text(repo)
        PlanningStatusHandler(repo).verify()


class TestNoOp:
    def test_same_call_twice_is_unchanged_with_bytes_and_mtime_equal(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _record(repo, FOLDER, "k", "v")
        before = _state(repo)
        monkeypatch.setattr(ps, "_today", lambda: "2026-12-22")

        result = _record(repo, FOLDER, "k", "v")

        assert result.outcome == OUTCOME_UNCHANGED
        assert _state(repo) == before

    @pytest.mark.parametrize(
        "key", [" lead", "trail ", "colon:", "- dash", "— emdash", "ключ é", "\tx"]
    )
    def test_boundary_key_round_trips_on_a_new_head_and_on_an_indented_line(
        self, repo: Path, key: str
    ) -> None:
        (repo / "planning/g/new").mkdir(parents=True)
        _record(repo, "planning/g/new", key, "v")
        _record(repo, FOLDER, key, "v")
        before = _state(repo)

        outcomes = [
            _record(repo, "planning/g/new", key, "v").outcome,
            _record(repo, FOLDER, key, "v").outcome,
        ]

        assert outcomes == [OUTCOME_UNCHANGED, OUTCOME_UNCHANGED]
        assert _state(repo) == before

    @pytest.mark.parametrize(
        "line, key",
        [
            (f"- `{FOLDER}/` —  lead: a", " lead"),
            (f"- `{FOLDER}/` — — x: a", "— x"),
            (f"- `{FOLDER}/` h\n    - - x: a", "- x"),
            (f"- `{FOLDER}/` h\n    \u00a0k: a", "\u00a0k"),
        ],
    )
    def test_boundary_key_already_on_a_line_is_replaced_there_and_then_unchanged(
        self, repo: Path, line: str, key: str
    ) -> None:
        _set_progress(repo, _active(f"{line}\n"))

        _record(repo, FOLDER, key, "c")
        second = _record(repo, FOLDER, key, "c")

        assert _text(repo) == _active(f"{line[:-1]}c\n", f"**Last Updated:** {TODAY}")
        assert second.outcome == OUTCOME_UNCHANGED


class TestLastUpdated:
    def test_write_sets_last_updated_to_today(self, repo: Path) -> None:
        _record(repo, FOLDER, "k", "v")

        assert f"**Last Updated:** {TODAY}\n" in _text(repo)
        assert "2026-12-17" not in _text(repo)

    def test_fenced_last_updated_and_active_lines_are_never_edited_or_followed(
        self, repo: Path
    ) -> None:
        fenced = "```\n**Last Updated:** fenced\n## Active\n```\n"
        _set_progress(repo, fenced + PROGRESS)

        _record(repo, FOLDER, "k", "v")

        text = _text(repo)
        assert text.startswith(fenced)
        assert f"**Last Updated:** {TODAY}\n" in text
        assert "  - on-device: run\n  - k: v\n" in text

    def test_last_updated_below_the_active_section_is_still_the_edited_line(
        self, repo: Path
    ) -> None:
        _set_progress(repo, f"## Active\n\n- `{FOLDER}/` — x\n\n## Meta\n**Last Updated:** old\n")

        _record(repo, FOLDER, "k", "v")

        assert _text(repo) == (
            f"## Active\n\n- `{FOLDER}/` — x\n  - k: v\n\n## Meta\n**Last Updated:** {TODAY}\n"
        )


class TestBytes:
    def test_crlf_file_stays_crlf_including_edited_lines(self, repo: Path) -> None:
        crlf = PROGRESS.replace("\n", "\r\n")
        _set_progress(repo, crlf)

        _record(repo, FOLDER, "on-device", "declined")
        _record(repo, FOLDER, "k", "v")

        assert _text(repo) == crlf.replace("2026-12-17", TODAY).replace(
            "on-device: run\r\n", "on-device: declined\r\n  - k: v\r\n"
        )

    def test_bom_is_kept(self, repo: Path) -> None:
        _set_progress(repo, "﻿" + PROGRESS)

        _record(repo, FOLDER, "k", "v")

        assert _progress(repo).read_bytes().startswith(b"\xef\xbb\xbf# Progress\n")

    def test_missing_final_newline_stays_missing(self, repo: Path) -> None:
        _set_progress(repo, PROGRESS.rstrip("\n"))

        _record(repo, FOLDER, "k", "v")

        assert _text(repo).endswith("\n## Done")

    def test_insert_after_unterminated_crlf_last_line_moves_the_ending_up(self, repo: Path) -> None:
        _set_progress(repo, f"**Last Updated:** x\r\n## Active\r\n- `{FOLDER}/` — h")

        _record(repo, FOLDER, "k", "v")

        assert (
            _text(repo)
            == f"**Last Updated:** {TODAY}\r\n## Active\r\n- `{FOLDER}/` — h\r\n  - k: v"
        )

    def test_line_separator_and_form_feed_leave_later_lines_unchanged(self, repo: Path) -> None:
        _write(repo, "planning/g/two/x.md")
        body = f"- `planning/g/two/` — a b\x0cc\n- `{FOLDER}/` — x\n  - k: old\n"
        _set_progress(repo, _active(body))

        _record(repo, FOLDER, "k", "new")

        assert _text(repo) == _active(
            body.replace("k: old", "k: new"), f"**Last Updated:** {TODAY}"
        )


class TestRefusals:
    @pytest.mark.parametrize(
        "folder, key, text, refusal",
        [
            ("planning/g/m`x/", "k", "v", "backtick"),
            ("planning/g/m`x/..", "k", "v", "backtick"),
            ("planning/g/m\nx/", "k", "v", "line break"),
            ("planning/g/m\nx/..", "k", "v", "line break"),
            ("docs/x", "k", "v", "does not start with planning/"),
            ("planning/../x", "k", "v", "does not resolve to a folder inside planning/"),
            ("/abs/planning/x", "k", "v", "does not start with planning/"),
            ("planning/", "k", "v", "does not resolve to a folder inside planning/"),
            ("planning/missing/", "k", "v", "not an existing folder"),
            ("planning/g/file.md", "k", "v", "not an existing folder"),
            (FOLDER, "a: b", "v", "holds ': '"),
            (FOLDER, "k\nx", "v", "line break"),
            (FOLDER, "k\rx", "v", "line break"),
            (FOLDER, "k", "v\nx", "line break"),
            (FOLDER, "k", "v\rx", "line break"),
            (FOLDER, "", "v", "is empty"),
            (FOLDER, "k", "", "is empty"),
            (FOLDER, "k\udcff", "v", "not valid UTF-8"),
            (FOLDER, "k", "v\udcff", "not valid UTF-8"),
            ("planning/g/\udcff/", "k", "v", "not valid UTF-8"),
        ],
    )
    @pytest.mark.parametrize("dry_run", [False, True])
    def test_refused_input_raises_platform_error_and_leaves_the_file(
        self, repo: Path, folder: str, key: str, text: str, refusal: str, dry_run: bool
    ) -> None:
        (repo / "planning/g/m").mkdir(parents=True, exist_ok=True)
        _write(repo, "planning/g/file.md")
        (repo / "x").mkdir()
        before = _state(repo)

        with pytest.raises(PlatformError, match=re.escape(refusal)):
            _record(repo, folder, key, text, dry_run)

        assert _state(repo) == before

    def test_folder_whose_resolved_name_holds_a_backtick_is_refused(self, repo: Path) -> None:
        (repo / "planning/g/a`b").mkdir(parents=True)
        (repo / "planning/g/alias").symlink_to(repo / "planning/g/a`b")
        before = _state(repo)

        with pytest.raises(PlatformError, match="backtick"):
            _record(repo, "planning/g/alias", "k", "v")

        assert _state(repo) == before

    def test_key_two_entry_lines_carry_is_refused_naming_both_lines(self, repo: Path) -> None:
        _set_progress(repo, _active(f"- `{FOLDER}/` — x\n  - on-device: run\n  - on-device: no\n"))
        before = _state(repo)

        with pytest.raises(PlatformError) as caught:
            _record(repo, FOLDER, "on-device", "run")

        assert str(caught.value) == "lines 8, 9 carry on-device; keep one, then rerun"
        assert _state(repo) == before


def _break(rule: str) -> Callable[[Path], None]:
    builds: Dict[str, Callable[[Path], None]] = {
        "R1": lambda r: _progress(r).unlink(),
        "R2": lambda r: _set_progress(r, PROGRESS.replace("**Last Updated:** 2026-12-17\n", "")),
        "R3": lambda r: _set_progress(r, PROGRESS.replace("## Active\n", "## Active Work\n")),
        "R4": lambda r: _set_progress(r, PROGRESS.replace("## Active\n\n", "## Active\n\nprose\n")),
        "R5": lambda r: _set_progress(r, PROGRESS.replace(FOLDER, "planning/zz")),
        "R10": lambda r: _set_progress(r, PROGRESS + "```\n"),
        "R11": lambda r: _progress(r).write_bytes(PROGRESS.encode() + b"\xff\n"),
    }
    return builds[rule]


class TestFindings:
    @pytest.mark.parametrize("rule", ["R1", "R2", "R3", "R4", "R5", "R10", "R11"])
    def test_malformed_progress_blocks_the_write_with_verifys_findings(
        self, repo: Path, rule: str
    ) -> None:
        _break(rule)(repo)
        with pytest.raises(PlanningRecordError) as verify:
            PlanningStatusHandler(repo).verify()
        before = _progress(repo).read_bytes() if _progress(repo).exists() else None

        with pytest.raises(PlanningRecordError) as caught:
            _record(repo, FOLDER, "k", "v")

        assert rule in [f.rule for f in caught.value.findings]
        assert caught.value.render() == verify.value.render()
        assert not caught.value.candidate
        after = _progress(repo).read_bytes() if _progress(repo).exists() else None
        assert after == before

    def test_malformed_record_in_another_folder_blocks_the_write(self, repo: Path) -> None:
        _write(repo, "planning/g/other/design.md", "no marker\n")
        _set_progress(repo, PROGRESS.replace("## Done", "- `planning/g/other/` — y\n\n## Done"))
        before = _state(repo)

        with pytest.raises(PlanningRecordError) as caught:
            _record(repo, FOLDER, "k", "v")

        assert [(f.rule, f.path) for f in caught.value.findings] == [
            ("R7", "planning/g/other/design.md")
        ]
        assert _state(repo) == before

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_new_entry_exposing_a_malformed_record_is_a_candidate_finding(
        self, repo: Path, dry_run: bool
    ) -> None:
        _write(repo, "planning/g/work/design.md", "no marker\n")
        PlanningStatusHandler(repo).verify()
        before = _state(repo)

        with pytest.raises(PlanningRecordError) as caught:
            _record(repo, "planning/g/work", "k", "v", dry_run)

        assert caught.value.candidate
        assert [(f.rule, f.path) for f in caught.value.findings] == [
            ("R7", "planning/g/work/design.md")
        ]
        assert _state(repo) == before
        PlanningStatusHandler(repo).verify()


class TestConcurrentChange:
    @pytest.mark.parametrize("dry_run", [False, True])
    def test_bytes_written_between_the_passes_and_the_reread_survive(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
    ) -> None:
        competing = PROGRESS + "\n"
        _run_on_second_pass(monkeypatch, lambda: _set_progress(repo, competing))

        with pytest.raises(PlatformError, match="changed during the call"):
            _record(repo, FOLDER, "k", "v", dry_run)

        assert _text(repo) == competing

    def test_fifo_swapped_in_before_the_reread_is_refused_without_blocking(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def swap() -> None:
            _progress(repo).unlink()
            os.mkfifo(_progress(repo))

        _run_on_second_pass(monkeypatch, swap)

        raised = _bounded(lambda: _record(repo, FOLDER, "k", "v"))

        assert isinstance(raised[0], PlatformError)
        assert stat.S_ISFIFO(os.lstat(_progress(repo)).st_mode)

    def test_symlink_to_an_identical_copy_swapped_in_is_refused(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        copy = repo / "planning/copy.md"

        def swap() -> None:
            shutil.copyfile(_progress(repo), copy)
            _progress(repo).unlink()
            _progress(repo).symlink_to(copy)

        _run_on_second_pass(monkeypatch, swap)

        with pytest.raises(PlatformError, match="changed during the call"):
            _record(repo, FOLDER, "k", "v")

        assert _progress(repo).is_symlink() and os.readlink(_progress(repo)) == str(copy)
        assert copy.read_text(encoding="utf-8") == PROGRESS

    def test_progress_unlinked_between_the_passes_is_refused_and_stays_absent(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _run_on_second_pass(monkeypatch, _progress(repo).unlink)

        with pytest.raises(PlatformError, match="changed during the call"):
            _record(repo, FOLDER, "k", "v")

        assert not _progress(repo).exists()

    def test_bytes_written_after_the_reread_are_overwritten(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_mkstemp = ps.tempfile.mkstemp

        def late_writer(*args, **kwargs):
            _set_progress(repo, "lost\n")
            return real_mkstemp(*args, **kwargs)

        monkeypatch.setattr(ps.tempfile, "mkstemp", late_writer)

        result = _record(repo, FOLDER, "k", "v")

        assert result.outcome == OUTCOME_WRITTEN
        assert "  - k: v\n" in _text(repo) and "lost" not in _text(repo)


class TestNonRegularProgress:
    def test_fifo_at_progress_gives_r1_within_a_bounded_wait(self, repo: Path) -> None:
        _progress(repo).unlink()
        os.mkfifo(_progress(repo))

        raised = _bounded(lambda: _record(repo, FOLDER, "k", "v"))

        assert isinstance(raised[0], PlanningRecordError)
        assert [(f.rule, f.problem) for f in raised[0].findings] == [
            ("R1", "is not a regular file")
        ]
        assert stat.S_ISFIFO(os.lstat(_progress(repo)).st_mode)

    def test_directory_at_progress_gives_r1(self, repo: Path) -> None:
        _progress(repo).unlink()
        _progress(repo).mkdir()

        with pytest.raises(PlanningRecordError) as caught:
            _record(repo, FOLDER, "k", "v")

        assert [(f.rule, f.problem) for f in caught.value.findings] == [
            ("R1", "is not a regular file")
        ]
        assert _progress(repo).is_dir() and not any(_progress(repo).iterdir())

    def test_fifo_swapped_in_between_the_pathname_check_and_the_open_gives_r1(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_open = os.open
        swapped: List[int] = []

        def swap_then_open(path, flags, *args, **kwargs):
            if Path(path).name == "progress.md" and not swapped:
                swapped.append(1)
                _progress(repo).unlink()
                os.mkfifo(_progress(repo))
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(ps.os, "open", swap_then_open)

        raised = _bounded(lambda: _record(repo, FOLDER, "k", "v"))

        assert swapped
        assert [(f.rule, f.problem) for f in raised[0].findings] == [
            ("R1", "is not a regular file")
        ]

    def test_symlinked_progress_is_refused_and_left_alone(self, repo: Path) -> None:
        target = repo / "planning/real.md"
        _progress(repo).rename(target)
        _progress(repo).symlink_to(target)

        with pytest.raises(PlatformError, match="symlink"):
            _record(repo, FOLDER, "k", "v")

        assert _progress(repo).is_symlink() and target.read_text(encoding="utf-8") == PROGRESS


class TestReplace:
    def test_temporary_file_name_matches_an_rsync_exclude(self, repo: Path) -> None:
        names: List[str] = []
        real_mkstemp = ps.tempfile.mkstemp

        def spy(*args, **kwargs):
            descriptor, name = real_mkstemp(*args, **kwargs)
            names.append(name)
            return descriptor, name

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(ps.tempfile, "mkstemp", spy)
            _record(repo, FOLDER, "k", "v")
        planted = Path(names[0])
        planted.write_text("leftover", encoding="utf-8")

        assert planted.parent == repo / "planning"
        assert any(fnmatch.fnmatch(planted.name, pattern) for pattern in RSYNC_EXCLUDES)

    def test_write_keeps_the_permission_bits(self, repo: Path) -> None:
        _progress(repo).chmod(0o640)

        _record(repo, FOLDER, "k", "v")

        assert stat.S_IMODE(_progress(repo).stat().st_mode) == 0o640

    def test_failed_rename_leaves_the_file_and_no_temporary_file(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        before = _state(repo)

        def refuse(*_a, **_kw):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(ps.os, "replace", refuse)

        with pytest.raises(PlatformError, match="No space left"):
            _record(repo, FOLDER, "k", "v")

        assert _state(repo) == before
        assert sorted(p.name for p in (repo / "planning").iterdir()) == ["g", "progress.md"]

    def test_failed_temporary_file_creation_leaves_the_file_and_no_temporary_file(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        before = _state(repo)

        def refuse(*_a, **_kw):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(ps.tempfile, "mkstemp", refuse)

        with pytest.raises(PlatformError, match="cannot write"):
            _record(repo, FOLDER, "k", "v")

        assert _state(repo) == before
        assert not list((repo / "planning").glob("*.record~"))

    def test_encoding_error_at_the_write_leaves_the_file_and_no_temporary_file(
        self, repo: Path
    ) -> None:
        before = _state(repo)

        with pytest.raises(PlatformError, match="cannot write"):
            ps._replace_file(_progress(repo), "bad \udcff", 0o644)  # noqa: SLF001 — the backstop

        assert _state(repo) == before
        assert sorted(p.name for p in (repo / "planning").iterdir()) == ["g", "progress.md"]


class TestDryRun:
    def test_changing_call_reports_written_and_writes_nothing(self, repo: Path) -> None:
        before = _state(repo)

        result = _record(repo, FOLDER, "k", "v", dry_run=True)

        assert (result.outcome, result.dry_run) == (OUTCOME_WRITTEN, True)
        assert _state(repo) == before

    def test_current_value_reports_unchanged(self, repo: Path) -> None:
        before = _state(repo)

        result = _record(repo, FOLDER, "on-device", "run", dry_run=True)

        assert result.outcome == OUTCOME_UNCHANGED
        assert _state(repo) == before


class TestRootResolution:
    def test_record_requires_the_main_checkout_and_runs_no_git_status(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: List[Dict[str, object]] = []
        monkeypatch.setattr(ps, "get_repo_root", lambda cwd=None, **kw: seen.append(kw) or repo)

        _record(repo, FOLDER, "k", "v")

        assert [kw.get("require_main_checkout") for kw in seen] == [True]

    def test_verify_and_report_keep_the_fallback_root(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: List[Dict[str, object]] = []
        monkeypatch.setattr(ps, "get_repo_root", lambda cwd=None, **kw: seen.append(kw) or repo)
        monkeypatch.setattr(ps, "_run_git", lambda *_a: "# branch.head main\0")

        PlanningStatusHandler(repo).verify()
        PlanningStatusHandler(repo).report()

        assert [kw.get("require_main_checkout") for kw in seen] == [False, False]
